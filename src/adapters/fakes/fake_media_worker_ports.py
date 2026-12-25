"""Stateful hermetic fakes for Phase 3 Track B media worker ports.

Provides `FakeVisualAssetPort`, `FakeVideoGeneratorPort`, and
`FakeSfxGeneratorPort` with frozen call logs, FIFO scripted outcome/exception
queues, modality fail-closed checks, and deterministic valid magic-byte outputs
(PNG, MP4 `ftyp`, PCM WAV) parameterized by `seed`. Zero real sockets or GPUs.
"""

from __future__ import annotations

import hashlib
import io
import logging
import struct
import tempfile
import wave
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from src.ports.media_worker_port import (
    SfxAssetRequest,
    SfxAssetResult,
    VideoClipRequest,
    VideoClipResult,
    VisualAssetRequest,
    VisualAssetResult,
)
from src.ports.media_worker_profiles import MediaModality, MediaWorkerEndpointSpec
from src.studio.exceptions import RenderError

logger = logging.getLogger(__name__)


# Pop a scripted return value / exception or fall back to deterministic default.
def _pop_or_default[T](queue: deque[T | Exception], default_factory: Callable[[], T]) -> T:
    """Return next scripted FIFO outcome/exception or build a default."""
    if queue:
        item = queue.popleft()
        if isinstance(item, Exception):
            raise item
        return item
    return default_factory()


# Reject mismatched endpoint modalities before generating or logging fake outputs.
def _require_modality(endpoint: MediaWorkerEndpointSpec, expected: MediaModality) -> None:
    """Raise `RenderError` when `endpoint.modality` differs from `expected`."""
    if endpoint.modality != expected:
        logger.warning(
            "Rejected mismatched media endpoint modality %s (expected %s)",
            endpoint.modality,
            expected,
        )
        raise RenderError(f"Expected endpoint modality {expected!r}, got {endpoint.modality!r}.")


# Build deterministic minimal PNG bytes whose SHA-256 depends on `seed`.
def _fake_png_bytes(seed: int) -> bytes:
    """Emit valid PNG signature + IHDR + deterministic seed trailer."""
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    seed_bytes = struct.pack(">I", seed & 0xFFFFFFFF)
    return (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + seed_bytes
    )


# Build deterministic minimal MP4 bytes carrying an ISO BMFF `ftyp` box.
def _fake_mp4_bytes(seed: int) -> bytes:
    """Emit minimal MP4 `ftypmp42` header followed by deterministic seed payload."""
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"mp42", 0)
    seed_bytes = struct.pack(">I", seed & 0xFFFFFFFF)
    return ftyp + b"mdat" + seed_bytes


# Build deterministic 16-bit mono 16 kHz PCM WAV bytes using stdlib `wave`.
def _fake_wav_bytes(seed: int, duration_seconds: float) -> bytes:
    """Emit minimal valid PCM WAV bytes parameterized by `seed`."""
    sample_rate = 16000
    # Cap generated PCM samples so unit tests stay fast while preserving valid headers.
    n_samples = max(160, min(sample_rate, int(sample_rate * min(duration_seconds, 0.05))))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        amp = (seed % 2000) + 100
        frames = b"".join(
            struct.pack("<h", amp if (i % 16) < 8 else -amp) for i in range(n_samples)
        )
        wf.writeframes(frames)
    return buf.getvalue()


# Resolve output target directory safely (request.output_dir -> default_dir -> tempdir).
def _write_fake_asset(
    output_dir: str | None, default_dir: Path | None, filename: str, data: bytes
) -> tuple[str, str]:
    """Write fake asset bytes and return `(path_str, sha256_hex)`."""
    if output_dir is not None:
        base = Path(output_dir)
    elif default_dir is not None:
        base = default_dir
    else:
        base = Path(tempfile.mkdtemp(prefix="lucidia_fake_media_"))
    base.mkdir(parents=True, exist_ok=True)
    target = base / filename
    target.write_bytes(data)
    return str(target), hashlib.sha256(data).hexdigest()


# Frozen call records supporting exact assertion checks in unit and pipeline tests.
@dataclass(frozen=True)
class VisualAssetCall:
    """Recorded invocation on `FakeVisualAssetPort`."""

    request: VisualAssetRequest
    endpoint: MediaWorkerEndpointSpec


@dataclass(frozen=True)
class VideoClipCall:
    """Recorded invocation on `FakeVideoGeneratorPort`."""

    request: VideoClipRequest
    endpoint: MediaWorkerEndpointSpec


@dataclass(frozen=True)
class SfxAssetCall:
    """Recorded invocation on `FakeSfxGeneratorPort`."""

    request: SfxAssetRequest
    endpoint: MediaWorkerEndpointSpec


# Stateful fake implementing `VisualAssetPort`.
class FakeVisualAssetPort:
    """In-memory `VisualAssetPort` emitting deterministic PNG keyframes."""

    def __init__(
        self,
        outcomes: Sequence[VisualAssetResult | Exception] = (),
        *,
        default_dir: Path | None = None,
    ) -> None:
        """Initialize optional scripted FIFO outcomes and default output directory."""
        self._queue: deque[VisualAssetResult | Exception] = deque(outcomes)
        self._default_dir = default_dir
        self.calls: list[VisualAssetCall] = []

    async def generate_visual(
        self, request: VisualAssetRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VisualAssetResult:
        """Record call, verify modality, and return scripted or synthetic PNG result."""
        _require_modality(endpoint, "image")
        self.calls.append(VisualAssetCall(request=request, endpoint=endpoint))

        def _default() -> VisualAssetResult:
            """Synthesize valid seed-dependent PNG file and result DTO."""
            payload = _fake_png_bytes(request.seed)
            fname = f"keyframe_{request.beat_id}_{request.seed}.png"
            out_path, digest = _write_fake_asset(
                request.output_dir, self._default_dir, fname, payload
            )
            return VisualAssetResult(
                beat_id=request.beat_id,
                image_path=out_path,
                mime_type="image/png",
                width=request.width,
                height=request.height,
                seed=request.seed,
                sha256=digest,
                model_name=endpoint.model_name,
                cost_usd=endpoint.estimated_cost_usd,
            )

        return _pop_or_default(self._queue, _default)


# Stateful fake implementing `VideoGeneratorPort`.
class FakeVideoGeneratorPort:
    """In-memory `VideoGeneratorPort` emitting deterministic MP4 B-roll stubs."""

    def __init__(
        self,
        outcomes: Sequence[VideoClipResult | Exception] = (),
        *,
        default_dir: Path | None = None,
    ) -> None:
        """Initialize optional scripted FIFO outcomes and default output directory."""
        self._queue: deque[VideoClipResult | Exception] = deque(outcomes)
        self._default_dir = default_dir
        self.calls: list[VideoClipCall] = []

    async def generate_video_clip(
        self, request: VideoClipRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VideoClipResult:
        """Record call, verify modality, and return scripted or synthetic MP4 result."""
        _require_modality(endpoint, "video")
        self.calls.append(VideoClipCall(request=request, endpoint=endpoint))

        def _default() -> VideoClipResult:
            """Synthesize valid seed-dependent MP4 `ftyp` file and result DTO."""
            payload = _fake_mp4_bytes(request.seed)
            fname = f"broll_{request.beat_id}_{request.seed}.mp4"
            out_path, digest = _write_fake_asset(
                request.output_dir, self._default_dir, fname, payload
            )
            return VideoClipResult(
                beat_id=request.beat_id,
                video_path=out_path,
                mime_type="video/mp4",
                width=request.width,
                height=request.height,
                duration_seconds=request.duration_seconds,
                fps=request.fps,
                seed=request.seed,
                sha256=digest,
                model_name=endpoint.model_name,
                cost_usd=endpoint.estimated_cost_usd,
            )

        return _pop_or_default(self._queue, _default)


# Stateful fake implementing `SfxGeneratorPort`.
class FakeSfxGeneratorPort:
    """In-memory `SfxGeneratorPort` emitting deterministic PCM WAV clips."""

    def __init__(
        self,
        outcomes: Sequence[SfxAssetResult | Exception] = (),
        *,
        default_dir: Path | None = None,
    ) -> None:
        """Initialize optional scripted FIFO outcomes and default output directory."""
        self._queue: deque[SfxAssetResult | Exception] = deque(outcomes)
        self._default_dir = default_dir
        self.calls: list[SfxAssetCall] = []

    async def generate_sfx(
        self, request: SfxAssetRequest, endpoint: MediaWorkerEndpointSpec
    ) -> SfxAssetResult:
        """Record call, verify modality, and return scripted or synthetic WAV result."""
        _require_modality(endpoint, "sfx")
        self.calls.append(SfxAssetCall(request=request, endpoint=endpoint))

        def _default() -> SfxAssetResult:
            """Synthesize valid seed-dependent PCM WAV file and result DTO."""
            payload = _fake_wav_bytes(request.seed, request.duration_seconds)
            fname = f"sfx_{request.beat_id}_{request.seed}.wav"
            out_path, digest = _write_fake_asset(
                request.output_dir, self._default_dir, fname, payload
            )
            return SfxAssetResult(
                beat_id=request.beat_id,
                audio_path=out_path,
                mime_type="audio/wav",
                duration_seconds=request.duration_seconds,
                cue_time_seconds=request.cue_time_seconds,
                seed=request.seed,
                sha256=digest,
                model_name=endpoint.model_name,
                cost_usd=endpoint.estimated_cost_usd,
            )

        return _pop_or_default(self._queue, _default)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "FakeSfxGeneratorPort",
    "FakeVideoGeneratorPort",
    "FakeVisualAssetPort",
    "SfxAssetCall",
    "VideoClipCall",
    "VisualAssetCall",
]
