"""Hermetic purity, contract, profile, and fake tests for Track B media worker ports."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import socket
import struct
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

from src.adapters.fakes.fake_media_worker_ports import (
    FakeSfxGeneratorPort,
    FakeVideoGeneratorPort,
    FakeVisualAssetPort,
)
from src.ports import media_worker_port, media_worker_profiles
from src.ports.media_worker_port import (
    DEFAULT_NEGATIVE_PROMPT,
    MediaOverlayCue,
    SfxAssetRequest,
    SfxAssetResult,
    SfxGeneratorPort,
    VideoClipRequest,
    VideoClipResult,
    VideoGeneratorPort,
    VisualAssetPort,
    VisualAssetRequest,
    VisualAssetResult,
    derive_media_seed,
)
from src.ports.media_worker_profiles import (
    MediaWorkerEndpointSpec,
    get_media_worker_profile,
    list_media_worker_profiles,
)
from src.studio.exceptions import ModelRoutingError, RenderError
from src.studio.models import AspectProfile

_PORTS_DIR = Path(__file__).resolve().parent
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect
_FORBIDDEN_IMPORTS = frozenset(
    {
        "httpx",
        "requests",
        "urllib.request",
        "sqlite3",
        "playwright",
        "subprocess",
        "google.adk",
        "google.genai",
        "torch",
        "diffusers",
        "src.adapters",
    }
)


# Block real network sockets while permitting asyncio local self-pipe socketpairs.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enforce strictly hermetic execution with zero real network sockets."""
    in_self_pipe = False

    # Allow only local AF_UNIX (POSIX) or loopback (Windows) self-pipe pairs.
    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Permit asyncio self-pipe socketpairs only."""
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed.add(af_unix)
            if args and args[0] not in allowed:
                raise AssertionError("Non-loopback socketpair forbidden.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-AF_UNIX socketpair forbidden.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    # Fail immediately on any real socket creation outside asyncio self-pipes.
    class _GuardedSocket(_ORIG_SOCKET):
        """Socket subclass blocking direct construction outside event-loop `socketpair`."""

        def __new__(
            cls,
            family: int = socket.AF_INET,
            type_: int = socket.SOCK_STREAM,
            proto: int = 0,
            fileno: int | None = None,
        ) -> _GuardedSocket:
            """Allocate a socket strictly while `_guarded_socketpair` is active.

            Args:
                family: Socket address family.
                type_: Socket type constant.
                proto: Protocol number.
                fileno: Optional pre-existing file descriptor from `socketpair`.

            Returns:
                Self-pipe socket created strictly during `_guarded_socketpair`.

            Raises:
                AssertionError: On any direct socket construction attempt.
            """
            # Allow socket allocation solely inside `_guarded_socketpair`.
            if (
                sys.platform == "win32"
                and in_self_pipe
                and family in {socket.AF_INET, socket.AF_INET6}
            ):
                return super().__new__(cls)
            if (
                sys.platform != "win32"
                and in_self_pipe
                and family == getattr(socket, "AF_UNIX", None)
                and fileno is not None
            ):
                return super().__new__(cls)
            raise AssertionError("Real socket creation forbidden in hermetic tests.")

    # Fail immediately on outbound socket connect calls outside Windows self-pipe setup.
    def _blocked_connect(self: socket.socket, address: Any) -> None:
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup.

        Args:
            self: Socket instance on which `connect` was invoked.
            address: Target address tuple or filesystem socket path.

        Raises:
            AssertionError: On any non-loopback or non-self-pipe connect attempt.
        """
        # Allow loopback self-pipe connects on Windows; block all external targets.
        if (
            sys.platform == "win32"
            and in_self_pipe
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in {"127.0.0.1", "::1"}
        ):
            _ORIG_CONNECT(self, address)
            return
        raise AssertionError("Real socket connect forbidden in hermetic tests.")

    monkeypatch.setattr(_ORIG_SOCKET, "connect", _blocked_connect)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)


# 1. Verify AST hexagonal purity, export completeness, and <= 350 logical LOC.
def test_media_worker_ports_ast_purity_and_exports() -> None:
    """Ensure new port modules stay pure, small, and export all `__all__` symbols."""
    for mod, fname in (
        (media_worker_port, "media_worker_port.py"),
        (media_worker_profiles, "media_worker_profiles.py"),
    ):
        path = _PORTS_DIR / fname
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        # Inspect every Import and ImportFrom node for forbidden I/O or ML SDKs.
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for bad in _FORBIDDEN_IMPORTS:
                        assert not alias.name.startswith(bad), f"{fname} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                for bad in _FORBIDDEN_IMPORTS:
                    assert not node.module.startswith(bad), f"{fname} imports {node.module}"
        # Keep non-comment physical lines strictly under the 350-line ideal cap.
        code_lines = [
            ln for ln in source.splitlines() if ln.strip() and not ln.strip().startswith("#")
        ]
        assert len(code_lines) <= 350, f"{fname} has {len(code_lines)} code lines"
        for sym in mod.__all__:
            assert hasattr(mod, sym), f"{fname} missing exported symbol {sym}"


# 2. Verify deterministic article-scoped seeds stay reproducible and fresh.
def test_derive_media_seed_determinism_freshness_and_guards() -> None:
    """Confirm seeds repeat identically per brief/beat and change across articles."""
    s1 = derive_media_seed("brief-alpha", "scene-1", "b1_intro_hook")
    s1_again = derive_media_seed("brief-alpha", "scene-1", "b1_intro_hook")
    s_other_brief = derive_media_seed("brief-beta", "scene-1", "b1_intro_hook")
    s_other_beat = derive_media_seed("brief-alpha", "scene-1", "b2_flow")
    s_variant_1 = derive_media_seed("brief-alpha", "scene-1", "b1_intro_hook", variant=1)

    assert s1 == s1_again
    assert 0 <= s1 <= 0x7FFFFFFF
    assert len({s1, s_other_brief, s_other_beat, s_variant_1}) == 4

    # Reject blank, traversal, negative, and bool seed inputs fail-closed.
    for args in (
        ("", "scene-1", "b1", 0),
        ("../escape", "scene-1", "b1", 0),
        ("brief-1", "a/b", "b1", 0),
        ("brief-1", "scene-1", "b1", -1),
        ("brief-1", "scene-1", "b1", True),
    ):
        with pytest.raises(ValueError):
            derive_media_seed(args[0], args[1], args[2], variant=args[3])


# 3. Verify GPU-tier worker profile registry and endpoint spec validation.
def test_media_worker_profiles_registry_and_endpoint_validation() -> None:
    """Confirm built-in local loopback and paid HF profiles enforce strict invariants."""
    assert list_media_worker_profiles() == (
        "hf_inference_v1",
        "local_a100_v2",
        "local_l4_v2",
        "local_t4_v2",
    )
    # Local profiles must bind loopback URLs at exactly $0.00.
    for pid in ("local_t4_v2", "local_l4_v2", "local_a100_v2"):
        prof = get_media_worker_profile(pid)
        assert prof.max_vram_gb > 0
        for ep in (prof.image_endpoint, prof.video_endpoint, prof.sfx_endpoint):
            assert ep.zero_cost_local is True
            assert ep.estimated_cost_usd == 0.0
            assert ep.base_url.startswith("http://127.0.0.1:")

    # Paid HF profile uses HTTPS router with non-zero cost estimates.
    hf = get_media_worker_profile("hf_inference_v1")
    assert hf.max_vram_gb == 0
    for ep in (hf.image_endpoint, hf.video_endpoint, hf.sfx_endpoint):
        assert ep.zero_cost_local is False
        assert ep.estimated_cost_usd > 0.0
        assert ep.base_url.startswith("https://router.huggingface.co/")

    # Unknown and blank profile names raise ModelRoutingError.
    for bad_id in ("", "   ", "unknown_gpu_v9"):
        with pytest.raises(ModelRoutingError):
            get_media_worker_profile(bad_id)

    # Reject non-HTTP(S) schemes, missing hostnames, and plaintext non-local endpoints.
    for bad_url, is_local in (
        ("file:///etc/passwd", True),
        ("http://", True),
        ("http://router.huggingface.co/hf-inference/models", False),
    ):
        with pytest.raises(ValueError):
            MediaWorkerEndpointSpec(
                modality="image",
                provider="local_http" if is_local else "hf_inference",
                model_name="m",
                base_url=bad_url,
                zero_cost_local=is_local,
                estimated_cost_usd=0.0 if is_local else 0.02,
            )

    # Reject non-zero cost on zero_cost_local endpoints and invalid timeouts/byte caps.
    with pytest.raises(ValueError):
        MediaWorkerEndpointSpec(
            modality="image",
            provider="local_http",
            model_name="m",
            base_url="http://127.0.0.1:8090",
            zero_cost_local=True,
            estimated_cost_usd=0.05,
        )
    for bad_timeout in (0.0, -1.0, 601.0, True, float("nan")):
        with pytest.raises(ValueError):
            MediaWorkerEndpointSpec(
                modality="image",
                provider="local_http",
                model_name="m",
                base_url="http://127.0.0.1:8090",
                zero_cost_local=True,
                timeout_seconds=bad_timeout,
            )
    with pytest.raises(ValueError):
        MediaWorkerEndpointSpec(
            modality="image",
            provider="local_http",
            model_name="m",
            base_url="http://127.0.0.1:8090",
            zero_cost_local=True,
            max_response_bytes=True,
        )


# 4. Verify DTO bounds fail closed on traversal slugs, bad dims, NaNs, and overlays.
def test_media_worker_dtos_fail_closed_on_invalid_inputs() -> None:
    """Reject unsafe slugs, non-multiple-of-8 dims, NaN durations, and invalid overlays."""
    assert "text" in DEFAULT_NEGATIVE_PROMPT
    valid_sha = "a" * 64

    # Bad dimensions (below 256, indivisible by 8, > 1920, bool).
    for bad_dim in (250, 257, 4096, True):
        with pytest.raises(ValueError):
            VisualAssetRequest(
                beat_id="b1_hook",
                prompt="Abstract network nodes",
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                width=bad_dim,
                height=512,
                seed=1,
            )

    # Bad beat slug and invalid VideoClipRequest duration/fps.
    with pytest.raises(ValueError):
        VisualAssetRequest(
            beat_id="../escape",
            prompt="Abstract nodes",
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            width=512,
            height=512,
            seed=1,
        )
    for bad_dur in (0.0, 13.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            VideoClipRequest(
                beat_id="b2_flow",
                prompt="Flowing light",
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                width=640,
                height=360 if 360 % 8 == 0 else 368,
                duration_seconds=bad_dur,
                seed=2,
            )
    with pytest.raises(ValueError):
        VideoClipRequest(
            beat_id="b2_flow",
            prompt="Flowing light",
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            width=640,
            height=368,
            duration_seconds=3.0,
            seed=2,
            fps=120,
        )

    # Bad SHA-256 and negative/NaN cost rejected across result DTOs.
    with pytest.raises(ValueError):
        VisualAssetResult("b1", "a.png", "image/png", 512, 512, 1, "badsha", "m", 0.0)
    with pytest.raises(ValueError):
        VideoClipResult("b1", "a.mp4", "video/mp4", 512, 512, 3.0, 24, 1, valid_sha, "m", -0.1)
    with pytest.raises(ValueError):
        SfxAssetResult("b1", "a.wav", "audio/wav", 1.0, 0.0, 1, valid_sha, "m", float("nan"))

    # Overlay interval and opacity bounds enforced fail-closed.
    with pytest.raises(ValueError):
        MediaOverlayCue("b1", "keyframe", "a.png", 3.0, 3.0)
    with pytest.raises(ValueError):
        MediaOverlayCue("b1", "broll", "a.mp4", 0.0, 2.0, opacity=0.0)
    with pytest.raises(ValueError):
        MediaOverlayCue("b1", "broll", "a.mp4", 0.0, 2.0, opacity=1.5)


# 5. Verify protocol conformance, valid magic bytes, SHA-256 integrity, and FIFO queues.
def test_fake_media_worker_ports_magic_bytes_queues_and_modality_guards(tmp_path: Path) -> None:
    """Exercise all 3 hermetic fakes end-to-end with zero sockets or GPUs."""
    prof = get_media_worker_profile("local_l4_v2")
    img_fake = FakeVisualAssetPort(default_dir=tmp_path)
    vid_fake = FakeVideoGeneratorPort(default_dir=tmp_path)
    sfx_fake = FakeSfxGeneratorPort(default_dir=tmp_path)

    # Confirm runtime_checkable Protocol conformance.
    assert isinstance(img_fake, VisualAssetPort)
    assert isinstance(vid_fake, VideoGeneratorPort)
    assert isinstance(sfx_fake, SfxGeneratorPort)

    async def _run() -> None:
        """Invoke all three fakes across distinct seeds and verify outputs."""
        img1 = await img_fake.generate_visual(
            VisualAssetRequest(
                "b1_hook", "Minimal nodes", AspectProfile.LANDSCAPE_16X9, 512, 512, 10
            ),
            prof.image_endpoint,
        )
        img2 = await img_fake.generate_visual(
            VisualAssetRequest(
                "b1_hook", "Minimal nodes", AspectProfile.LANDSCAPE_16X9, 512, 512, 20
            ),
            prof.image_endpoint,
        )
        img_bytes = Path(img1.image_path).read_bytes()
        assert img_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        # Parse every PNG chunk and verify CRC32s plus decompressible IDAT scanline.
        chunks: dict[bytes, bytes] = {}
        pos = 8
        while pos < len(img_bytes):
            c_len = struct.unpack(">I", img_bytes[pos : pos + 4])[0]
            c_type = img_bytes[pos + 4 : pos + 8]
            c_data = img_bytes[pos + 8 : pos + 8 + c_len]
            c_crc = struct.unpack(">I", img_bytes[pos + 8 + c_len : pos + 12 + c_len])[0]
            assert c_crc == (zlib.crc32(c_type + c_data) & 0xFFFFFFFF)
            chunks[c_type] = c_data
            pos += 12 + c_len
        assert {b"IHDR", b"IDAT", b"IEND"} <= set(chunks)
        assert zlib.decompress(chunks[b"IDAT"]) == bytes([0, 10, 0, 0])
        assert hashlib.sha256(img_bytes).hexdigest() == img1.sha256
        assert img1.sha256 != img2.sha256

        # Confirm fallback temp dir is cached once per fake instance when dirs are omitted.
        no_dir_fake = FakeVisualAssetPort()
        f1 = await no_dir_fake.generate_visual(
            VisualAssetRequest("b1_hook", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
            prof.image_endpoint,
        )
        f2 = await no_dir_fake.generate_visual(
            VisualAssetRequest("b1_hook", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 2),
            prof.image_endpoint,
        )
        assert Path(f1.image_path).parent == Path(f2.image_path).parent

        vid1 = await vid_fake.generate_video_clip(
            VideoClipRequest(
                "b2_flow", "Soft motion", AspectProfile.LANDSCAPE_16X9, 640, 368, 3.0, 11
            ),
            prof.video_endpoint,
        )
        vid_bytes = Path(vid1.video_path).read_bytes()
        assert vid_bytes[4:8] == b"ftyp"
        assert hashlib.sha256(vid_bytes).hexdigest() == vid1.sha256

        sfx1 = await sfx_fake.generate_sfx(
            SfxAssetRequest("b1_hook", "Soft chime", 1.2, 12, cue_time_seconds=0.5),
            prof.sfx_endpoint,
        )
        sfx_bytes = Path(sfx1.audio_path).read_bytes()
        assert sfx_bytes[:4] == b"RIFF" and sfx_bytes[8:12] == b"WAVE"
        assert hashlib.sha256(sfx_bytes).hexdigest() == sfx1.sha256

        # Verify recorded call logs match invocation counts.
        assert len(img_fake.calls) == 2
        assert len(vid_fake.calls) == 1
        assert len(sfx_fake.calls) == 1

        # Reject mismatched endpoint modalities fail-closed.
        with pytest.raises(RenderError):
            await img_fake.generate_visual(
                VisualAssetRequest("b1_hook", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                prof.video_endpoint,
            )
        with pytest.raises(RenderError):
            await vid_fake.generate_video_clip(
                VideoClipRequest("b1_hook", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 2.0, 1),
                prof.sfx_endpoint,
            )
        with pytest.raises(RenderError):
            await sfx_fake.generate_sfx(
                SfxAssetRequest("b1_hook", "p", 1.0, 1), prof.image_endpoint
            )

        # Scripted FIFO queue raises injected exceptions cleanly.
        err_fake = FakeVisualAssetPort([RuntimeError("boom")])
        with pytest.raises(RuntimeError, match="boom"):
            await err_fake.generate_visual(
                VisualAssetRequest("b1_hook", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                prof.image_endpoint,
            )

    asyncio.run(_run())


# Verify local GPU profiles tolerate cross-process GPU mutex queueing during concurrent renders.
def test_pr54_local_worker_profiles_allow_gpu_lock_queue_wait() -> None:
    """Confirm local GPU worker image endpoints have >= 420s HTTP read timeout."""
    for pid in ("local_t4_v2", "local_l4_v2", "local_a100_v2"):
        prof = get_media_worker_profile(pid)
        assert prof.image_endpoint.timeout_seconds >= 420.0
        assert prof.video_endpoint.timeout_seconds >= 480.0
        assert prof.sfx_endpoint.timeout_seconds >= 300.0
