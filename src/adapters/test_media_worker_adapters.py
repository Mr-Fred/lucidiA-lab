"""Hermetic unit tests for Track B HTTP media worker adapters and FFmpeg compositor."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import struct
import sys
import zlib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.adapters.fakes.fake_ports import FakeStorage
from src.adapters.ffmpeg_broll_compositor import (
    build_broll_compositor_args,
    compose_media_overlays,
    merge_sfx_into_postprod_config,
)
from src.adapters.ffmpeg_postprod import AudioPostProdConfig
from src.adapters.manim_renderer_adapter import SubprocessResult
from src.adapters.media_worker_http_adapter import (
    HttpSfxGeneratorAdapter,
    HttpVideoGeneratorAdapter,
    HttpVisualAssetAdapter,
    MediaWorkerHttpClient,
    validate_media_magic_bytes,
)
from src.curation.exceptions import BudgetExceededError, UrlPolicyError
from src.ports.media_worker_port import (
    MediaOverlayCue,
    SfxAssetRequest,
    SfxAssetResult,
    SfxGeneratorPort,
    VideoClipRequest,
    VideoGeneratorPort,
    VisualAssetPort,
    VisualAssetRequest,
)
from src.ports.media_worker_profiles import MediaWorkerEndpointSpec, get_media_worker_profile
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect


# Block real outbound sockets so all adapter tests stay strictly hermetic.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block network sockets while allowing asyncio self-pipe socketpairs.

    Args:
        monkeypatch: Pytest fixture patching stdlib `socket` primitives.
    """
    in_self_pipe = False

    # Allow local AF_UNIX (POSIX) or loopback (Windows) self-pipe socketpairs only.
    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Permit asyncio event-loop self-pipes.

        Args:
            *args: Positional arguments passed to `socket.socketpair`.
            **kwargs: Keyword arguments passed to `socket.socketpair`.

        Returns:
            Connected local self-pipe socket pair.
        """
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

    # Fail closed on any socket creation outside guarded self-pipe setup.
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

    # Fail closed on outbound TCP/UDP connect attempts outside Windows self-pipe setup.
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


# Helper emitting a real minimal 1x1 PNG with valid CRC32 chunks.
def _make_png() -> bytes:
    """Build valid 1x1 RGB PNG bytes.

    Returns:
        Real minimal PNG byte payload with valid chunk CRC32s.
    """

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        """Wrap one PNG chunk payload with length prefix and CRC32 trailer."""
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x11\x22\x33")
    return (
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    )


# Minimal fake budget guard recording checks and optionally raising BudgetExceededError.
class _FakeBudgetGuard:
    """Recorder implementing `StudioBudgetGuardPort`."""

    def __init__(self, *, reject: bool = False) -> None:
        """Initialize optional rejection flag and call history.

        Args:
            reject: When True, raise `BudgetExceededError` on every check.
        """
        self.calls: list[tuple[str, float, bool]] = []
        self._reject = reject

    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float:
        """Record projected spend check or raise `BudgetExceededError`.

        Args:
            billing_month: Active `YYYY-MM` period.
            estimated_next_usd: Projected USD cost of the call.
            allow_soft_override: Whether soft cap override is allowed.

        Returns:
            Remaining mock budget in USD.
        """
        self.calls.append((billing_month, estimated_next_usd, allow_soft_override))
        if self._reject:
            raise BudgetExceededError("Monthly hard cap reached.")
        return 25.0


# Fake PostProdRunner recording argv, env, cwd, and timeout while writing dummy MP4 output.
class _FakeCompositorRunner:
    """Hermetic `PostProdRunner` stub for FFmpeg overlay compositor tests."""

    def __init__(self, *, rc: int = 0, stderr: str = "") -> None:
        """Initialize forced exit code and recorded invocation list.

        Args:
            rc: Simulated subprocess exit code.
            stderr: Simulated subprocess stderr text.
        """
        self._rc = rc
        self._stderr = stderr
        self.calls: list[tuple[list[str], Path, dict[str, str], float]] = []

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Record subprocess metadata and emit stub output MP4 on exit code 0.

        Args:
            argv: Subprocess command sequence.
            cwd: Working directory passed to runner.
            env: Scrubbed environment mapping.
            timeout_seconds: Execution timeout bound.
            input_text: Optional stdin text.

        Returns:
            Simulated `SubprocessResult`.
        """
        del input_text
        cmd = list(argv)
        self.calls.append((cmd, cwd, dict(env), float(timeout_seconds)))
        if self._rc == 0:
            out_path = Path(cmd[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"fake-composited-mp4")
        return SubprocessResult(self._rc, "", self._stderr)


# Counting async byte stream used to prove non-200 error body reads stop at 4096 bytes.
class _CountingErrorStream(httpx.AsyncByteStream):
    """Async stream tracking how many bytes were pulled by the HTTP client."""

    def __init__(self, chunk_size: int = 1024, chunk_count: int = 100) -> None:
        """Initialize synthetic stream dimensions.

        Args:
            chunk_size: Bytes per yielded chunk.
            chunk_count: Total chunks available.
        """
        self._chunk_size = chunk_size
        self._chunk_count = chunk_count
        self.bytes_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """Yield repeated error chunks while tracking cumulative byte count."""
        payload = b"E" * self._chunk_size
        for _ in range(self._chunk_count):
            self.bytes_yielded += len(payload)
            yield payload


# 1. Verify magic-byte verification across PNG, JPEG, WebP, MP4, and WAV.
def test_validate_media_magic_bytes_accepts_valid_and_rejects_bad() -> None:
    """Confirm strict binary signature checks reject HTML/empty/mismatched payloads."""
    png = _make_png()
    assert validate_media_magic_bytes(png, "image") == "image/png"
    assert validate_media_magic_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 16, "image") == "image/jpeg"
    assert validate_media_magic_bytes(b"RIFF\x00\x00\x00\x00WEBP", "image") == "image/webp"
    assert validate_media_magic_bytes(b"\x00\x00\x00\x10ftypmp42", "video") == "video/mp4"
    assert validate_media_magic_bytes(b"RIFF\x00\x00\x00\x00WAVE", "sfx") == "audio/wav"

    for bad_data, mod in (
        (b"", "image"),
        (b"<html>error</html>", "image"),
        (png, "video"),
        (b"RIFF\x00\x00\x00\x00WEBP", "sfx"),
    ):
        with pytest.raises(RenderError):
            validate_media_magic_bytes(bad_data, mod)  # type: ignore[arg-type]


# 2. Verify local loopback (no Auth!), paid HF envelope, pooling, and ledger logs.
def test_http_media_adapters_local_and_paid_hf_happy_paths(tmp_path: Path) -> None:
    """Verify loopback `$0.00` (no Auth), HF JSON envelope, pooling, and SHA-256."""
    png = _make_png()
    mp4 = b"\x00\x00\x00\x10ftypmp42mdat"
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt "
    seen: list[httpx.Request] = []

    # Route mock HTTP responses by path suffix matching each modality.
    def _handler(req: httpx.Request) -> httpx.Response:
        """Return matching synthetic media bytes for each endpoint path."""
        seen.append(req)
        if req.url.path.endswith("/generate/image") or "FLUX" in req.url.path:
            return httpx.Response(200, content=png)
        if req.url.path.endswith("/generate/video"):
            return httpx.Response(200, content=mp4)
        return httpx.Response(200, content=wav)

    storage = FakeStorage()
    guard = _FakeBudgetGuard()
    client = MediaWorkerHttpClient(
        http_transport=httpx.MockTransport(_handler),
        api_token="hf_secret_tok",
        storage=storage,
        budget_guard=guard,
        billing_month_fn=lambda: "2026-12",
        dns_resolver=lambda _h: ("93.184.216.34",),
        default_output_dir=tmp_path,
    )
    img_adp = HttpVisualAssetAdapter(client)
    vid_adp = HttpVideoGeneratorAdapter(client)
    sfx_adp = HttpSfxGeneratorAdapter(client)
    assert isinstance(img_adp, VisualAssetPort)
    assert isinstance(vid_adp, VideoGeneratorPort)
    assert isinstance(sfx_adp, SfxGeneratorPort)

    local_prof = get_media_worker_profile("local_l4_v2")
    hf_prof = get_media_worker_profile("hf_inference_v1")

    async def _run() -> None:
        """Invoke pooled client across local and paid HF endpoints."""
        async with client:
            first_pool = client._client
            r_img = await img_adp.generate_visual(
                VisualAssetRequest("b1", "nodes", AspectProfile.LANDSCAPE_16X9, 512, 512, 7),
                local_prof.image_endpoint,
            )
            r_vid = await vid_adp.generate_video_clip(
                VideoClipRequest("b2", "flow", AspectProfile.LANDSCAPE_16X9, 640, 368, 2.0, 8),
                local_prof.video_endpoint,
            )
            r_sfx = await sfx_adp.generate_sfx(
                SfxAssetRequest("b1", "chime", 1.0, 9), local_prof.sfx_endpoint
            )
            r_hf = await img_adp.generate_visual(
                VisualAssetRequest("b3", "hero", AspectProfile.LANDSCAPE_16X9, 512, 512, 10),
                hf_prof.image_endpoint,
            )
            # Confirm pooled AsyncClient instance was reused across all 4 calls.
            assert first_pool is not None and client._client is first_pool
            assert r_img.cost_usd == 0.0 and r_vid.cost_usd == 0.0 and r_sfx.cost_usd == 0.0
            assert r_img.sha256 == hashlib.sha256(png).hexdigest()
            assert r_vid.sha256 == hashlib.sha256(mp4).hexdigest()
            assert r_sfx.sha256 == hashlib.sha256(wav).hexdigest()
            assert r_hf.cost_usd == hf_prof.image_endpoint.estimated_cost_usd
        assert client._client is None

        # Loopback requests MUST NOT carry Authorization even when api_token is set.
        for local_req in seen[:3]:
            assert "Authorization" not in local_req.headers
        # Local uses flat JSON; HF Router uses {"inputs": ..., "parameters": {...}}.
        local_body = json.loads(seen[0].content.decode("utf-8"))
        assert "prompt" in local_body and "inputs" not in local_body
        hf_body = json.loads(seen[3].content.decode("utf-8"))
        assert hf_body["inputs"] == "hero" and hf_body["parameters"]["width"] == 512
        assert seen[3].headers.get("Authorization") == "Bearer hf_secret_tok"
        assert guard.calls == [("2026-12", hf_prof.image_endpoint.estimated_cost_usd, False)]
        assert len(storage.budget_entries) == 4
        assert sum(e.estimated_usd for e in storage.budget_entries) == pytest.approx(0.02)

    asyncio.run(_run())


# 3. Verify SSRF, zero_cost_local, redirects, token checks, comfyui, I2V, and bounded errors.
def test_http_media_worker_ssrf_redirects_budget_scrub_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirm every security, provider, redirect, and streaming guardrail fails closed."""
    png = _make_png()
    hf_ep = get_media_worker_profile("hf_inference_v1").image_endpoint
    local_ep = get_media_worker_profile("local_l4_v2").image_endpoint
    local_vid_ep = get_media_worker_profile("local_l4_v2").video_endpoint

    # 3a. Cross-origin 302 redirect strips Authorization header cleanly.
    redirect_reqs: list[httpx.Request] = []

    def _redir_handler(req: httpx.Request) -> httpx.Response:
        """Redirect router request to cross-origin HTTPS CDN."""
        redirect_reqs.append(req)
        if req.url.host == "router.huggingface.co":
            return httpx.Response(302, headers={"location": "https://cdn.example.org/out.png"})
        return httpx.Response(200, content=png)

    async def _run_security() -> None:
        """Run all SSRF, redirect, provider, token, and streaming cap checks."""
        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(_redir_handler),
            api_token="super-secret-token",
            dns_resolver=lambda _h: ("93.184.216.34",),
            default_output_dir=tmp_path,
        ) as redir_client:
            res = await HttpVisualAssetAdapter(redir_client).generate_visual(
                VisualAssetRequest("b1", "nodes", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
            )
            assert Path(res.image_path).is_file()
            assert redirect_reqs[0].headers.get("Authorization") == "Bearer super-secret-token"
            assert "Authorization" not in redirect_reqs[1].headers

            # Traversal model name fails closed before network.
            traversal_ep = MediaWorkerEndpointSpec(
                modality="image",
                provider="hf_inference",
                model_name="../secret",
                base_url="https://router.huggingface.co/hf-inference/models",
                zero_cost_local=False,
                estimated_cost_usd=0.01,
            )
            with pytest.raises(UrlPolicyError):
                await HttpVisualAssetAdapter(redir_client).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                    traversal_ep,
                )

            # zero_cost_local=True with remote HTTPS URL raises UrlPolicyError.
            remote_local_ep = MediaWorkerEndpointSpec(
                modality="image",
                provider="local_http",
                model_name="m",
                base_url="https://router.huggingface.co/hf-inference/models",
                zero_cost_local=True,
                estimated_cost_usd=0.0,
            )
            with pytest.raises(UrlPolicyError, match="zero_cost_local"):
                await HttpVisualAssetAdapter(redir_client).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                    remote_local_ep,
                )

            # comfyui provider and I2V reference_image_path fail closed explicitly.
            comfy_ep = MediaWorkerEndpointSpec(
                modality="image",
                provider="comfyui",
                model_name="wf",
                base_url="http://127.0.0.1:8188",
                zero_cost_local=True,
            )
            with pytest.raises(RenderError, match="comfyui"):
                await HttpVisualAssetAdapter(redir_client).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                    comfy_ep,
                )
            with pytest.raises(RenderError, match="reference_image_path"):
                await HttpVideoGeneratorAdapter(redir_client).generate_video_clip(
                    VideoClipRequest(
                        "b1",
                        "p",
                        AspectProfile.LANDSCAPE_16X9,
                        512,
                        512,
                        2.0,
                        1,
                        reference_image_path=str(tmp_path / "ref.png"),
                    ),
                    local_vid_ep,
                )

        # 3b. Pre-allowlist check stops unallowlisted host BEFORE DNS is called.
        dns_called = False

        def _spy_dns(_host: str) -> tuple[str, ...]:
            """Record accidental DNS resolution on unallowlisted hostnames."""
            nonlocal dns_called
            dns_called = True
            return ("93.184.216.34",)

        evil_ep = MediaWorkerEndpointSpec(
            modality="image",
            provider="hf_inference",
            model_name="m",
            base_url="https://evil.example/models",
            zero_cost_local=False,
            estimated_cost_usd=0.01,
        )
        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=png)),
            api_token="tok",
            dns_resolver=_spy_dns,
            default_output_dir=tmp_path,
        ) as c_evil:
            with pytest.raises(UrlPolicyError):
                await HttpVisualAssetAdapter(c_evil).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                    evil_ep,
                )
        assert not dns_called

        # DNS OSError wraps cleanly as UrlPolicyError.
        def _fail_dns(_host: str) -> tuple[str, ...]:
            """Simulate resolver OSError."""
            raise OSError("temporary DNS failure")

        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=png)),
            api_token="tok",
            dns_resolver=_fail_dns,
            default_output_dir=tmp_path,
        ) as c_dns:
            with pytest.raises(UrlPolicyError, match="DNS resolution failed"):
                await HttpVisualAssetAdapter(c_dns).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
                )

        # 3c. Missing HF token fails closed when both env vars are absent.
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("HUGGINGFACE_HUB_TOKEN", raising=False)
        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=png)),
            dns_resolver=lambda _h: ("93.184.216.34",),
            default_output_dir=tmp_path,
        ) as c_notok:
            with pytest.raises(RenderError, match="Missing Hugging Face API token"):
                await HttpVisualAssetAdapter(c_notok).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
                )

        # 3d. Block loopback redirect, downgrade, non-443, trailing-dot, `@`, 307, meta IP, loop.
        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(
                lambda _r: httpx.Response(302, headers={"location": "https://cdn.example.org/x"})
            ),
            default_output_dir=tmp_path,
        ) as c_loop:
            with pytest.raises(UrlPolicyError, match="loopback"):
                await HttpVisualAssetAdapter(c_loop).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                    local_ep,
                )

        bad_redirects = (
            (302, "http://cdn.example.org/x.png", lambda _h: ("93.184.216.34",)),
            (302, "https://cdn.example.org:8443/x.png", lambda _h: ("93.184.216.34",)),
            (302, "https://cdn.example.org./x.png", lambda _h: ("93.184.216.34",)),
            (302, "https://user@cdn.example.org/x.png", lambda _h: ("93.184.216.34",)),
            (307, "https://cdn.example.org/x.png", lambda _h: ("93.184.216.34",)),
            (302, "https://cdn.example.org/loop", lambda _h: ("93.184.216.34",)),
            (
                302,
                "https://meta.internal/x.png",
                lambda h: ("169.254.169.254",) if h == "meta.internal" else ("93.184.216.34",),
            ),
        )
        for status, loc, resolver in bad_redirects:
            async with MediaWorkerHttpClient(
                http_transport=httpx.MockTransport(
                    lambda _r, s=status, target=loc: httpx.Response(s, headers={"location": target})
                ),
                api_token="tok",
                dns_resolver=resolver,
                default_output_dir=tmp_path,
            ) as c_bad:
                with pytest.raises(UrlPolicyError):
                    await HttpVisualAssetAdapter(c_bad).generate_visual(
                        VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                        hf_ep,
                    )

        # 3e. BudgetExceededError stops paid request before transport runs.
        hit_transport = False

        def _never_hit(_r: httpx.Request) -> httpx.Response:
            """Fail test if transport executes past budget guard."""
            nonlocal hit_transport
            hit_transport = True
            return httpx.Response(200, content=png)

        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(_never_hit),
            api_token="tok",
            budget_guard=_FakeBudgetGuard(reject=True),
            dns_resolver=lambda _h: ("93.184.216.34",),
            default_output_dir=tmp_path,
        ) as blocked_client:
            with pytest.raises(BudgetExceededError):
                await HttpVisualAssetAdapter(blocked_client).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
                )
        assert not hit_transport

        # 3f. Bounded 4096-byte non-200 error stream + Bearer secret scrubbing.
        err_stream = _CountingErrorStream(chunk_size=1024, chunk_count=100)
        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(lambda _r: httpx.Response(500, stream=err_stream)),
            api_token="secret_tok_999",
            dns_resolver=lambda _h: ("93.184.216.34",),
            default_output_dir=tmp_path,
        ) as err_client:
            with pytest.raises(RenderError) as exc_info:
                await HttpVisualAssetAdapter(err_client).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
                )
        assert err_stream.bytes_yielded <= 4096
        assert "secret_tok_999" not in str(exc_info.value)

        # Oversize 200 payload rejected cleanly against max_response_bytes.
        tiny_ep = MediaWorkerEndpointSpec(
            modality="image",
            provider="local_http",
            model_name="m",
            base_url="http://127.0.0.1:8090",
            zero_cost_local=True,
            max_response_bytes=1024,
        )
        async with MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"x" * 2048)),
            default_output_dir=tmp_path,
        ) as big_client:
            with pytest.raises(RenderError, match="exceeded"):
                await HttpVisualAssetAdapter(big_client).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                    tiny_ep,
                )

    asyncio.run(_run_security())


# 4. Verify FFmpeg overlay compositor commands, preview scaling, Ken Burns, and guards.
def test_ffmpeg_broll_compositor_and_sfx_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirm safe-zone scaling, Ken Burns sync, collision/opacity guards, and env scrubbing."""
    monkeypatch.setenv("GEMINI_API_KEY", "secret-never-leaks")
    monkeypatch.setenv("HF_TOKEN", "hf-never-leaks")

    # Verify SFX merge preserves existing BGM and appends new cues cleanly.
    base_cfg = AudioPostProdConfig(bgm_path="bgm.wav", sfx_events=(("old.wav", 0.5),))
    merged = merge_sfx_into_postprod_config(
        base_cfg,
        (
            SfxAssetResult(
                beat_id="b2",
                audio_path="whoosh.wav",
                mime_type="audio/wav",
                duration_seconds=1.0,
                cue_time_seconds=3.2,
                seed=5,
                sha256="b" * 64,
                model_name="mmaudio",
            ),
        ),
    )
    assert merged.bgm_path == "bgm.wav"
    assert merged.sfx_events == (("old.wav", 0.5), ("whoosh.wav", 3.2))

    # Build real dummy inputs inside tmp_path.
    base_mp4 = tmp_path / "base.mp4"
    key_png = tmp_path / "k.png"
    broll_mp4 = tmp_path / "b.mp4"
    out_mp4 = tmp_path / "out.mp4"
    for p in (base_mp4, key_png, broll_mp4):
        p.write_bytes(b"stub")

    # Empty overlays list returns base path cleanly with zero subprocess calls.
    runner = _FakeCompositorRunner()
    noop = asyncio.run(
        compose_media_overlays(
            base_mp4,
            out_mp4,
            (),
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
            runner=runner,
        )
    )
    assert noop == str(base_mp4) and runner.calls == []

    # Composite pip_card + cutaway (Ken Burns) + backdrop across 16:9 and verify argv.
    cues = (
        MediaOverlayCue("b1", "keyframe", str(key_png), 1.5, 4.0, mode="cutaway", ken_burns=True),
        MediaOverlayCue("b2", "broll", str(broll_mp4), 4.5, 6.5, mode="pip_card", opacity=0.85),
        MediaOverlayCue("b3", "keyframe", str(key_png), 7.0, 9.0, mode="backdrop", opacity=0.35),
    )
    args = build_broll_compositor_args(
        base_mp4, out_mp4, cues, aspect_profile=AspectProfile.LANDSCAPE_16X9, work_dir=tmp_path
    )
    fc = args[args.index("-filter_complex") + 1]
    # Ken Burns cutaway must omit `-loop 1`, sync to 150 frames, center-anchor, and shift PTS.
    assert args[args.index(str(key_png)) - 2] != "-loop"
    assert "zoompan=z='min(1+0.08*on/150,1.08)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'" in fc
    assert "d=150:s=1920x1080:fps=60,setpts=PTS+1.5/TB" in fc
    assert "overlay=x=1376:y=56:enable='between(t,4.5,6.5)'" in fc
    # Looped overlays cap with `:shortest=1`; finite Ken Burns omits it and global flag is gone.
    assert "enable='between(t,1.5,4)':eof_action=pass[v1]" in fc
    assert "enable='between(t,4.5,6.5)':eof_action=pass:shortest=1[v2]" in fc
    assert "-shortest" not in args
    assert args[args.index("-colorspace") + 1] == "bt709"
    assert args[args.index("-color_primaries") + 1] == "bt709"
    assert args[args.index("-color_trc") + 1] == "bt709"
    assert "colorchannelmixer=aa=0.85" in fc and "colorchannelmixer=aa=0.35" in fc
    assert "0:a?" in args and "copy" in args
    assert "0:s?" in args and "-c:s" in args

    # Proportional even-aligned PiP scaling on 854x480 preview canvas.
    prev_args = build_broll_compositor_args(
        base_mp4,
        out_mp4,
        cues[1:2],
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        work_dir=tmp_path,
        canvas_size=(854, 480),
    )
    prev_fc = prev_args[prev_args.index("-filter_complex") + 1]
    assert "scale=200:112" in prev_fc and "overlay=x=612:y=24" in prev_fc

    # Portrait 9:16 uses stacked safe-zone PiP coordinates.
    p_args = build_broll_compositor_args(
        base_mp4, out_mp4, cues[:2], aspect_profile=AspectProfile.PORTRAIT_9X16, work_dir=tmp_path
    )
    assert "480:480" in p_args[p_args.index("-filter_complex") + 1]

    # Full compose_media_overlays resolves inputs and scrubs secrets from child env.
    res_path = asyncio.run(
        compose_media_overlays(
            base_mp4,
            out_mp4,
            cues,
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
            runner=runner,
        )
    )
    assert res_path == str(out_mp4.resolve())
    assert "GEMINI_API_KEY" not in runner.calls[0][2]
    assert "HF_TOKEN" not in runner.calls[0][2]

    # Reject backdrop opacity=1.0, in-place collisions, bad canvas_size, flag/URL paths.
    with pytest.raises(RenderError, match="Backdrop overlay opacity"):
        build_broll_compositor_args(
            base_mp4,
            out_mp4,
            (MediaOverlayCue("b3", "keyframe", str(key_png), 0.0, 2.0, mode="backdrop"),),
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
        )
    with pytest.raises(RenderError, match="base_video_path"):
        build_broll_compositor_args(
            base_mp4,
            base_mp4,
            cues[1:2],
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
        )
    with pytest.raises(RenderError, match="overlay asset"):
        build_broll_compositor_args(
            base_mp4,
            broll_mp4,
            cues[1:2],
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
        )
    for bad_size in ((853, 480), (100, 100), (True, 480)):
        with pytest.raises(RenderError, match="canvas_size"):
            build_broll_compositor_args(
                base_mp4,
                out_mp4,
                cues[1:2],
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                work_dir=tmp_path,
                canvas_size=bad_size,
            )
    for bad_input in ("-flag.mp4", "https://evil.example/a.mp4"):
        with pytest.raises(RenderError):
            build_broll_compositor_args(
                bad_input,
                out_mp4,
                cues[1:2],
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                work_dir=tmp_path,
            )
    with pytest.raises(RenderError, match="escapes"):
        build_broll_compositor_args(
            base_mp4,
            tmp_path / ".." / "escape.mp4",
            cues[:1],
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
        )
    with pytest.raises(RenderError, match="in \\[1, 8\\]"):
        build_broll_compositor_args(
            base_mp4,
            out_mp4,
            cues[:1] * 9,
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            work_dir=tmp_path,
        )
    with pytest.raises(RenderError, match="timeout_seconds"):
        asyncio.run(
            compose_media_overlays(
                base_mp4,
                out_mp4,
                cues[:1],
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                work_dir=tmp_path,
                timeout_seconds=61.0,
                runner=runner,
            )
        )
    with pytest.raises(RenderError, match="not found"):
        asyncio.run(
            compose_media_overlays(
                base_mp4,
                out_mp4,
                (MediaOverlayCue("b1", "keyframe", str(tmp_path / "missing.png"), 0.0, 2.0),),
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                work_dir=tmp_path,
                runner=runner,
            )
        )


# PR #54 Slice 2: worker acquires flux_worker lock, /health stays lock-free, HTTP client lock-free.
def test_pr54_worker_gpu_lock_single_acquisition_health_responsive_and_client_lock_free(
    tmp_path: Path,
) -> None:
    """Verify worker dispatch acquires `flux_worker` once, `/health` never blocks, zero deadlock."""
    import ast
    import threading
    import time

    from src.adapters.colab_media_worker_server import dispatch_worker_request
    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
    from src.adapters.media_worker_http_adapter import MediaWorkerHttpClient
    from src.ports.media_worker_profiles import get_media_worker_profile

    # AST invariant: media_worker_http_adapter.py MUST NEVER import or acquire GpuResourceLock.
    client_src = Path("src/adapters/media_worker_http_adapter.py").read_text(encoding="utf-8")
    tree = ast.parse(client_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "gpu_resource_lock" in node.module:
            raise AssertionError("media_worker_http_adapter must not import gpu_resource_lock")
    assert "GpuResourceLock" not in client_src

    rec = GpuLockRecorder()
    lock = GpuResourceLock(tmp_path / "worker.lock", poll_interval_s=0.005, recorder=rec)
    profile = get_media_worker_profile("local_l4_v2")
    in_gen = threading.Event()
    release_gen = threading.Event()
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    def _slow_image(_payload: dict[str, Any]) -> bytes:
        in_gen.set()
        release_gen.wait(timeout=3.0)
        return fake_png

    gens: dict[str, Callable[[dict[str, Any]], bytes]] = {"image": _slow_image}

    # Bridge MediaWorkerHttpClient directly to dispatch_worker_request (zero real sockets).
    def _mock_handler(req: httpx.Request) -> httpx.Response:
        status, ctype, data = dispatch_worker_request(
            req.method,
            req.url.path,
            req.content,
            profile=profile,
            generators=gens,
            gpu_lock=lock,
        )
        return httpx.Response(status, headers={"Content-Type": ctype}, content=data)

    ep = profile.image_endpoint
    client = MediaWorkerHttpClient(http_transport=httpx.MockTransport(_mock_handler))
    result_box: list[Path] = []
    err_box: list[Exception] = []

    def _invoke_client() -> None:
        try:
            res = asyncio.run(
                client.invoke(
                    endpoint=ep,
                    expected_modality="image",
                    beat_id="b1",
                    seed=7,
                    payload={"prompt": "test ceramic block", "width": 512, "height": 512},
                    output_dir=str(tmp_path / "out"),
                )
            )
            result_box.append(Path(res[0]))
        except Exception as err:
            err_box.append(err)
        finally:
            asyncio.run(client.aclose())

    t_req = threading.Thread(target=_invoke_client)
    t_req.start()
    assert in_gen.wait(timeout=2.0)
    # While flux_worker holds GPU lock, GET /health must respond immediately without blocking.
    t0 = time.monotonic()
    h_status, _ctype, _body = dispatch_worker_request(
        "GET", "/health", b"", profile=profile, generators=gens, gpu_lock=lock
    )
    assert h_status == 200
    assert (time.monotonic() - t0) < 0.5
    release_gen.set()
    t_req.join(timeout=5.0)
    assert not err_box
    assert len(result_box) == 1 and result_box[0].is_file()
    # Exactly 1 flux_worker acquisition recorded across the full client -> worker round-trip.
    assert [ev.holder for ev in rec.events] == ["flux_worker"]
