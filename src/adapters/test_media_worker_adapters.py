"""Hermetic unit tests for Track B HTTP media worker adapters and FFmpeg compositor."""

from __future__ import annotations

import asyncio
import hashlib
import socket
import struct
import sys
import zlib
from collections.abc import Mapping, Sequence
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


# Block real outbound sockets so all adapter tests stay strictly hermetic.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block network sockets while allowing asyncio self-pipe socketpairs."""
    in_self_pipe = False

    # Allow local AF_UNIX (POSIX) or loopback (Windows) self-pipe socketpairs only.
    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Permit asyncio event-loop self-pipes."""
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
    def _blocked_socket(*args: Any, **kwargs: Any) -> socket.socket:
        """Reject outbound network socket creation."""
        if in_self_pipe:
            return _ORIG_SOCKET(*args, **kwargs)
        raise AssertionError("Real socket creation forbidden in hermetic tests.")

    # Fail closed on outbound TCP/UDP connect attempts.
    def _blocked_connect(*args: Any, **kwargs: Any) -> None:
        """Reject outbound network connects."""
        raise AssertionError("Real socket connect forbidden in hermetic tests.")

    monkeypatch.setattr(_ORIG_SOCKET, "connect", _blocked_connect)
    monkeypatch.setattr(socket, "socket", _blocked_socket)
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)


# Helper emitting a real minimal 1x1 PNG with valid CRC32 chunks.
def _make_png() -> bytes:
    """Build valid 1x1 RGB PNG bytes."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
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
        """Initialize optional rejection flag and call history."""
        self.calls: list[tuple[str, float, bool]] = []
        self._reject = reject

    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float:
        """Record projected spend check or raise `BudgetExceededError`."""
        self.calls.append((billing_month, estimated_next_usd, allow_soft_override))
        if self._reject:
            raise BudgetExceededError("Monthly hard cap reached.")
        return 25.0


# Fake PostProdRunner recording argv, env, cwd, and timeout while writing dummy MP4 output.
class _FakeCompositorRunner:
    """Hermetic `PostProdRunner` stub for FFmpeg overlay compositor tests."""

    def __init__(self, *, rc: int = 0, stderr: str = "") -> None:
        """Initialize forced exit code and recorded invocation list."""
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
        """Record subprocess metadata and emit stub output MP4 on exit code 0."""
        del input_text
        cmd = list(argv)
        self.calls.append((cmd, cwd, dict(env), float(timeout_seconds)))
        if self._rc == 0:
            out_path = Path(cmd[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"fake-composited-mp4")
        return SubprocessResult(self._rc, "", self._stderr)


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


# 2. Verify local loopback and paid HF happy paths, protocol conformance, and ledger logs.
def test_http_media_adapters_local_and_paid_hf_happy_paths(tmp_path: Path) -> None:
    """Verify loopback `$0.00` routing, paid HF budget guard, and SHA-256 writes."""
    png = _make_png()
    mp4 = b"\x00\x00\x00\x10ftypmp42mdat"
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt "
    seen: list[httpx.Request] = []

    # Route mock HTTP responses by path suffix matching each modality.
    def _handler(req: httpx.Request) -> httpx.Response:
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
    # Confirm runtime_checkable Protocol satisfaction.
    assert isinstance(img_adp, VisualAssetPort)
    assert isinstance(vid_adp, VideoGeneratorPort)
    assert isinstance(sfx_adp, SfxGeneratorPort)

    local_prof = get_media_worker_profile("local_l4_v2")
    hf_prof = get_media_worker_profile("hf_inference_v1")

    async def _run() -> None:
        """Invoke local image/video/sfx plus one paid HF image request."""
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
        assert r_img.cost_usd == 0.0 and r_vid.cost_usd == 0.0 and r_sfx.cost_usd == 0.0
        assert r_img.sha256 == hashlib.sha256(png).hexdigest()
        assert r_vid.sha256 == hashlib.sha256(mp4).hexdigest()
        assert r_sfx.sha256 == hashlib.sha256(wav).hexdigest()
        assert r_hf.cost_usd == hf_prof.image_endpoint.estimated_cost_usd
        # Budget guard must be called ONLY for paid HF endpoint, not local loopback.
        assert guard.calls == [("2026-12", hf_prof.image_endpoint.estimated_cost_usd, False)]
        assert seen[3].headers.get("Authorization") == "Bearer hf_secret_tok"
        assert len(storage.budget_entries) == 4
        assert sum(e.estimated_usd for e in storage.budget_entries) == pytest.approx(0.02)

    asyncio.run(_run())


# 3. Verify SSRF, redirects, cross-origin Auth stripping, budget block, scrubbing, and caps.
def test_http_media_worker_ssrf_redirects_budget_scrub_and_caps(tmp_path: Path) -> None:
    """Confirm every security and budget guardrail fails closed before persisting files."""
    png = _make_png()
    hf_ep = get_media_worker_profile("hf_inference_v1").image_endpoint

    # 3a. Cross-origin HTTPS redirect strips Authorization header cleanly.
    redirect_reqs: list[httpx.Request] = []

    def _redir_handler(req: httpx.Request) -> httpx.Response:
        redirect_reqs.append(req)
        if req.url.host == "router.huggingface.co":
            return httpx.Response(302, headers={"location": "https://cdn.example.org/out.png"})
        return httpx.Response(200, content=png)

    redir_client = MediaWorkerHttpClient(
        http_transport=httpx.MockTransport(_redir_handler),
        api_token="super-secret-token",
        dns_resolver=lambda _h: ("93.184.216.34",),
        default_output_dir=tmp_path,
    )
    res = asyncio.run(
        HttpVisualAssetAdapter(redir_client).generate_visual(
            VisualAssetRequest("b1", "nodes", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
        )
    )
    assert Path(res.image_path).is_file()
    assert redirect_reqs[0].headers.get("Authorization") == "Bearer super-secret-token"
    assert "Authorization" not in redirect_reqs[1].headers

    # 3b. Block metadata IP on redirect, HTTPS->HTTP downgrade, >3 redirects, and traversal model.
    def _bad_redir_http(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://cdn.example.org/x.png"})

    def _loop_redir(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://cdn.example.org/loop"})

    for handler, resolver in (
        (_bad_redir_http, lambda _h: ("93.184.216.34",)),
        (_loop_redir, lambda _h: ("93.184.216.34",)),
        (
            lambda _r: httpx.Response(302, headers={"location": "https://meta.internal/x.png"}),
            lambda h: ("169.254.169.254",) if h == "meta.internal" else ("93.184.216.34",),
        ),
    ):
        c = MediaWorkerHttpClient(
            http_transport=httpx.MockTransport(handler),
            dns_resolver=resolver,
            default_output_dir=tmp_path,
        )
        with pytest.raises(UrlPolicyError):
            asyncio.run(
                HttpVisualAssetAdapter(c).generate_visual(
                    VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
                )
            )

    traversal_ep = MediaWorkerEndpointSpec(
        modality="image",
        provider="hf_inference",
        model_name="../secret",
        base_url="https://router.huggingface.co/hf-inference/models",
        zero_cost_local=False,
        estimated_cost_usd=0.01,
    )
    with pytest.raises(UrlPolicyError):
        asyncio.run(
            HttpVisualAssetAdapter(redir_client).generate_visual(
                VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1),
                traversal_ep,
            )
        )

    # 3c. BudgetExceededError stops paid request before transport runs.
    hit_transport = False

    def _never_hit(_r: httpx.Request) -> httpx.Response:
        nonlocal hit_transport
        hit_transport = True
        return httpx.Response(200, content=png)

    blocked_client = MediaWorkerHttpClient(
        http_transport=httpx.MockTransport(_never_hit),
        budget_guard=_FakeBudgetGuard(reject=True),
        dns_resolver=lambda _h: ("93.184.216.34",),
        default_output_dir=tmp_path,
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            HttpVisualAssetAdapter(blocked_client).generate_visual(
                VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
            )
        )
    assert not hit_transport

    # 3d. Secret scrubbed from HTTP 500 error; oversize body and bad magic rejected.
    err_client = MediaWorkerHttpClient(
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(500, text="Bearer secret_tok_999 failed")
        ),
        api_token="secret_tok_999",
        dns_resolver=lambda _h: ("93.184.216.34",),
        default_output_dir=tmp_path,
    )
    with pytest.raises(RenderError) as exc_info:
        asyncio.run(
            HttpVisualAssetAdapter(err_client).generate_visual(
                VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), hf_ep
            )
        )
    assert "secret_tok_999" not in str(exc_info.value)

    tiny_ep = MediaWorkerEndpointSpec(
        modality="image",
        provider="local_http",
        model_name="m",
        base_url="http://127.0.0.1:8090",
        zero_cost_local=True,
        max_response_bytes=1024,
    )
    big_client = MediaWorkerHttpClient(
        http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"x" * 2048)),
        default_output_dir=tmp_path,
    )
    with pytest.raises(RenderError, match="exceeded"):
        asyncio.run(
            HttpVisualAssetAdapter(big_client).generate_visual(
                VisualAssetRequest("b1", "p", AspectProfile.LANDSCAPE_16X9, 512, 512, 1), tiny_ep
            )
        )


# 4. Verify FFmpeg overlay compositor commands, SFX merge, containment, and scrubbed env.
def test_ffmpeg_broll_compositor_and_sfx_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirm safe-zone overlay graphs, audio copy, no-op path, and env scrubbing."""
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

    # Composite pip_card + cutaway (Ken Burns) + backdrop across 16:9 and check argv.
    cues = (
        MediaOverlayCue("b1", "keyframe", str(key_png), 0.0, 2.5, mode="cutaway", ken_burns=True),
        MediaOverlayCue("b2", "broll", str(broll_mp4), 3.0, 5.5, mode="pip_card", opacity=0.85),
        MediaOverlayCue("b3", "keyframe", str(key_png), 6.0, 8.0, mode="backdrop", opacity=0.35),
    )
    args = build_broll_compositor_args(
        base_mp4, out_mp4, cues, aspect_profile=AspectProfile.LANDSCAPE_16X9, work_dir=tmp_path
    )
    fc = args[args.index("-filter_complex") + 1]
    assert "zoompan=" in fc and "between(t,0,2.5)" in fc and "between(t,3,5.5)" in fc
    assert "colorchannelmixer=aa=0.85" in fc and "colorchannelmixer=aa=0.35" in fc
    assert "0:a?" in args and "copy" in args

    # Portrait 9:16 uses stacked safe-zone PiP coordinates.
    p_args = build_broll_compositor_args(
        base_mp4, out_mp4, cues[:2], aspect_profile=AspectProfile.PORTRAIT_9X16, work_dir=tmp_path
    )
    assert "480:480" in p_args[p_args.index("-filter_complex") + 1]

    # Full compose_media_overlays scrubs secrets from child env.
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

    # Reject workspace escape, > 8 overlays, bad timeout, and missing overlay file.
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
