"""Pure hexagonal media worker ports and DTOs for Phase 3 Track B.

Defines `@runtime_checkable` async protocols (`VisualAssetPort`,
`VideoGeneratorPort`, `SfxGeneratorPort`), strict frozen request/result DTOs,
`MediaOverlayCue`, `DEFAULT_NEGATIVE_PROMPT`, and article-scoped deterministic
seed derivation (`derive_media_seed`). Zero external I/O or ML SDK imports.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from src.ports.media_worker_profiles import MediaWorkerEndpointSpec
from src.studio.models import AspectProfile

# Keep diffusion imagery strictly free of text so coder agents own all typography.
DEFAULT_NEGATIVE_PROMPT = (
    "text, letters, typography, watermark, logo, UI labels, caption, blurry, lowres"
)

# Canonical asset kinds and FFmpeg overlay placement modes.
type MediaAssetKind = Literal["keyframe", "broll", "sfx"]
type OverlayMode = Literal["pip_card", "cutaway", "backdrop"]

# Safe filesystem slug and lowercase SHA-256 hex patterns.
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_SEED = 0x7FFFFFFF


# Reject blank strings and return stripped content.
def _require_non_blank(value: str, name: str) -> str:
    """Validate that `value` contains non-whitespace characters."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{name} must not be blank.")
    return cleaned


# Reject traversal tokens and unsafe path characters in logical IDs.
def _require_slug(value: str, name: str) -> str:
    """Validate a filesystem-safe identifier rejecting traversal segments."""
    cleaned = _require_non_blank(value, name)
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned or not _SAFE_SLUG_RE.fullmatch(cleaned):
        raise ValueError(f"{name} must be a safe slug, got {value!r}.")
    return cleaned


# Enforce 64-character lowercase SHA-256 hex digests on generated asset results.
def _require_sha256(value: str, name: str) -> None:
    """Validate lowercase 64-character SHA-256 hex digest."""
    if _SHA256_HEX_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-char lowercase hex SHA-256 digest.")


# Reject booleans and out-of-range integers.
def _require_int_bound(value: int, name: str, *, lo: int, hi: int) -> None:
    """Validate non-bool integer within `[lo, hi]`."""
    if isinstance(value, bool) or not isinstance(value, int) or value < lo or value > hi:
        raise ValueError(f"{name} must be an int in [{lo}, {hi}], got {value!r}.")


# Enforce diffusion-friendly image/video dimensions divisible by 8.
def _require_dim(value: int, name: str) -> None:
    """Validate pixel dimension within `[256, 1920]` and divisible by 8."""
    _require_int_bound(value, name, lo=256, hi=1920)
    if value % 8 != 0:
        raise ValueError(f"{name} must be divisible by 8, got {value!r}.")


# Reject booleans, NaN/Inf, and out-of-bounds floats.
def _require_float_bound(
    value: float, name: str, *, lo: float, hi: float, lo_inclusive: bool = True
) -> None:
    """Validate finite non-bool float within optional inclusive/exclusive bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite float, got {value!r}.")
    too_low = value < lo if lo_inclusive else value <= lo
    if too_low or value > hi:
        raise ValueError(f"{name} out of range [{lo}, {hi}], got {value!r}.")


# Compute a reproducible article- and beat-scoped 31-bit seed for fresh imagery.
def derive_media_seed(brief_id: str, scene_id: str, beat_id: str, *, variant: int = 0) -> int:
    """Derive a deterministic 31-bit seed from article, scene, beat, and variant IDs.

    Args:
        brief_id: Slug-safe `SynthesisBrief` identifier.
        scene_id: Slug-safe scene identifier.
        beat_id: Slug-safe beat identifier.
        variant: Optional non-negative variant index for intentional re-rolls.

    Returns:
        Deterministic integer seed in `[0, 2**31 - 1]`.

    Raises:
        ValueError: If any ID is unsafe/blank or `variant` is invalid.
    """
    b_id = _require_slug(brief_id, "brief_id")
    s_id = _require_slug(scene_id, "scene_id")
    bt_id = _require_slug(beat_id, "beat_id")
    _require_int_bound(variant, "variant", lo=0, hi=1_000_000)
    # Hash full identity tuple so identical articles reproduce and new ones stay fresh.
    digest = hashlib.sha256(f"{b_id}|{s_id}|{bt_id}|{variant}".encode()).digest()
    return int.from_bytes(digest[:4], "big") & _MAX_SEED


# Frozen image keyframe request consumed by `VisualAssetPort`.
@dataclass(frozen=True)
class VisualAssetRequest:
    """Immutable request for one text-free editorial keyframe image."""

    beat_id: str
    prompt: str
    aspect_profile: AspectProfile
    width: int
    height: int
    seed: int
    negative_prompt: str = DEFAULT_NEGATIVE_PROMPT
    style_preset: str = "editorial_minimal"
    output_dir: str | None = None

    def __post_init__(self) -> None:
        """Validate slug, prompt, dimensions, seed, and optional output directory."""
        _require_slug(self.beat_id, "VisualAssetRequest.beat_id")
        _require_non_blank(self.prompt, "VisualAssetRequest.prompt")
        _require_non_blank(self.style_preset, "VisualAssetRequest.style_preset")
        _require_dim(self.width, "VisualAssetRequest.width")
        _require_dim(self.height, "VisualAssetRequest.height")
        _require_int_bound(self.seed, "VisualAssetRequest.seed", lo=0, hi=_MAX_SEED)
        if self.output_dir is not None:
            _require_non_blank(self.output_dir, "VisualAssetRequest.output_dir")


# Frozen keyframe output returned by `VisualAssetPort`.
@dataclass(frozen=True)
class VisualAssetResult:
    """Verified local image artifact returned by `VisualAssetPort`."""

    beat_id: str
    image_path: str
    mime_type: Literal["image/png", "image/jpeg", "image/webp"]
    width: int
    height: int
    seed: int
    sha256: str
    model_name: str
    cost_usd: float = 0.0

    def __post_init__(self) -> None:
        """Validate path, MIME type, dimensions, SHA-256 digest, and cost."""
        _require_slug(self.beat_id, "VisualAssetResult.beat_id")
        _require_non_blank(self.image_path, "VisualAssetResult.image_path")
        _require_non_blank(self.model_name, "VisualAssetResult.model_name")
        if self.mime_type not in ("image/png", "image/jpeg", "image/webp"):
            raise ValueError(f"Unsupported image mime_type: {self.mime_type!r}.")
        _require_dim(self.width, "VisualAssetResult.width")
        _require_dim(self.height, "VisualAssetResult.height")
        _require_int_bound(self.seed, "VisualAssetResult.seed", lo=0, hi=_MAX_SEED)
        _require_sha256(self.sha256, "VisualAssetResult.sha256")
        _require_float_bound(self.cost_usd, "VisualAssetResult.cost_usd", lo=0.0, hi=10.0)


# Frozen short B-roll video request consumed by `VideoGeneratorPort`.
@dataclass(frozen=True)
class VideoClipRequest:
    """Immutable request for one short muted B-roll video clip."""

    beat_id: str
    prompt: str
    aspect_profile: AspectProfile
    width: int
    height: int
    duration_seconds: float
    seed: int
    fps: int = 24
    reference_image_path: str | None = None
    negative_prompt: str = DEFAULT_NEGATIVE_PROMPT
    output_dir: str | None = None

    def __post_init__(self) -> None:
        """Validate slug, prompt, dimensions, duration, fps, seed, and optional paths."""
        _require_slug(self.beat_id, "VideoClipRequest.beat_id")
        _require_non_blank(self.prompt, "VideoClipRequest.prompt")
        _require_dim(self.width, "VideoClipRequest.width")
        _require_dim(self.height, "VideoClipRequest.height")
        _require_float_bound(
            self.duration_seconds, "VideoClipRequest.duration_seconds", lo=1.0, hi=12.0
        )
        _require_int_bound(self.fps, "VideoClipRequest.fps", lo=8, hi=60)
        _require_int_bound(self.seed, "VideoClipRequest.seed", lo=0, hi=_MAX_SEED)
        if self.reference_image_path is not None:
            _require_non_blank(self.reference_image_path, "VideoClipRequest.reference_image_path")
        if self.output_dir is not None:
            _require_non_blank(self.output_dir, "VideoClipRequest.output_dir")


# Frozen B-roll output returned by `VideoGeneratorPort`.
@dataclass(frozen=True)
class VideoClipResult:
    """Verified local MP4 B-roll artifact returned by `VideoGeneratorPort`."""

    beat_id: str
    video_path: str
    mime_type: Literal["video/mp4"]
    width: int
    height: int
    duration_seconds: float
    fps: int
    seed: int
    sha256: str
    model_name: str
    cost_usd: float = 0.0

    def __post_init__(self) -> None:
        """Validate output path, MP4 MIME type, dimensions, duration, digest, and cost."""
        _require_slug(self.beat_id, "VideoClipResult.beat_id")
        _require_non_blank(self.video_path, "VideoClipResult.video_path")
        _require_non_blank(self.model_name, "VideoClipResult.model_name")
        if self.mime_type != "video/mp4":
            raise ValueError(f"Unsupported video mime_type: {self.mime_type!r}.")
        _require_dim(self.width, "VideoClipResult.width")
        _require_dim(self.height, "VideoClipResult.height")
        _require_float_bound(
            self.duration_seconds, "VideoClipResult.duration_seconds", lo=0.5, hi=15.0
        )
        _require_int_bound(self.fps, "VideoClipResult.fps", lo=8, hi=60)
        _require_int_bound(self.seed, "VideoClipResult.seed", lo=0, hi=_MAX_SEED)
        _require_sha256(self.sha256, "VideoClipResult.sha256")
        _require_float_bound(self.cost_usd, "VideoClipResult.cost_usd", lo=0.0, hi=10.0)


# Frozen Foley/transition SFX request consumed by `SfxGeneratorPort`.
@dataclass(frozen=True)
class SfxAssetRequest:
    """Immutable request for one short WAV sound effect aligned to a beat cue."""

    beat_id: str
    prompt: str
    duration_seconds: float
    seed: int
    cue_time_seconds: float = 0.0
    output_dir: str | None = None

    def __post_init__(self) -> None:
        """Validate slug, prompt, duration, cue offset, seed, and optional output dir."""
        _require_slug(self.beat_id, "SfxAssetRequest.beat_id")
        _require_non_blank(self.prompt, "SfxAssetRequest.prompt")
        _require_float_bound(
            self.duration_seconds, "SfxAssetRequest.duration_seconds", lo=0.5, hi=10.0
        )
        _require_float_bound(
            self.cue_time_seconds, "SfxAssetRequest.cue_time_seconds", lo=0.0, hi=3600.0
        )
        _require_int_bound(self.seed, "SfxAssetRequest.seed", lo=0, hi=_MAX_SEED)
        if self.output_dir is not None:
            _require_non_blank(self.output_dir, "SfxAssetRequest.output_dir")


# Frozen SFX output returned by `SfxGeneratorPort`.
@dataclass(frozen=True)
class SfxAssetResult:
    """Verified local WAV audio artifact returned by `SfxGeneratorPort`."""

    beat_id: str
    audio_path: str
    mime_type: Literal["audio/wav"]
    duration_seconds: float
    cue_time_seconds: float
    seed: int
    sha256: str
    model_name: str
    cost_usd: float = 0.0

    def __post_init__(self) -> None:
        """Validate output path, WAV MIME type, duration, cue offset, digest, and cost."""
        _require_slug(self.beat_id, "SfxAssetResult.beat_id")
        _require_non_blank(self.audio_path, "SfxAssetResult.audio_path")
        _require_non_blank(self.model_name, "SfxAssetResult.model_name")
        if self.mime_type != "audio/wav":
            raise ValueError(f"Unsupported audio mime_type: {self.mime_type!r}.")
        _require_float_bound(
            self.duration_seconds, "SfxAssetResult.duration_seconds", lo=0.1, hi=15.0
        )
        _require_float_bound(
            self.cue_time_seconds, "SfxAssetResult.cue_time_seconds", lo=0.0, hi=3600.0
        )
        _require_int_bound(self.seed, "SfxAssetResult.seed", lo=0, hi=_MAX_SEED)
        _require_sha256(self.sha256, "SfxAssetResult.sha256")
        _require_float_bound(self.cost_usd, "SfxAssetResult.cost_usd", lo=0.0, hi=10.0)


# Frozen timeline placement descriptor consumed by the FFmpeg overlay compositor (PR B2).
@dataclass(frozen=True)
class MediaOverlayCue:
    """Timed visual overlay cue placing a keyframe or B-roll clip onto a base render."""

    beat_id: str
    asset_kind: Literal["keyframe", "broll"]
    asset_path: str
    start_seconds: float
    end_seconds: float
    mode: OverlayMode = "pip_card"
    ken_burns: bool = False
    opacity: float = 1.0

    def __post_init__(self) -> None:
        """Validate beat slug, kind, timing interval, overlay mode, and opacity."""
        _require_slug(self.beat_id, "MediaOverlayCue.beat_id")
        _require_non_blank(self.asset_path, "MediaOverlayCue.asset_path")
        if self.asset_kind not in ("keyframe", "broll"):
            raise ValueError(f"Unsupported overlay asset_kind: {self.asset_kind!r}.")
        if self.mode not in ("pip_card", "cutaway", "backdrop"):
            raise ValueError(f"Unsupported overlay mode: {self.mode!r}.")
        _require_float_bound(self.start_seconds, "MediaOverlayCue.start_seconds", lo=0.0, hi=3600.0)
        _require_float_bound(self.end_seconds, "MediaOverlayCue.end_seconds", lo=0.0, hi=3600.0)
        if self.end_seconds <= self.start_seconds:
            raise ValueError("MediaOverlayCue.end_seconds must be > start_seconds.")
        _require_float_bound(
            self.opacity, "MediaOverlayCue.opacity", lo=0.0, hi=1.0, lo_inclusive=False
        )


# Port 1: Text-free editorial keyframe image generator.
@runtime_checkable
class VisualAssetPort(Protocol):
    """Async hexagonal port generating text-free keyframe artwork."""

    async def generate_visual(
        self, request: VisualAssetRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VisualAssetResult:
        """Generate one keyframe image matching `request` on `endpoint`.

        Args:
            request: Immutable keyframe generation request.
            endpoint: Target image worker endpoint specification.

        Returns:
            Verified local `VisualAssetResult` with SHA-256 digest.
        """
        ...


# Port 2: Short muted B-roll video generator (T2V or I2V).
@runtime_checkable
class VideoGeneratorPort(Protocol):
    """Async hexagonal port generating short muted B-roll MP4 clips."""

    async def generate_video_clip(
        self, request: VideoClipRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VideoClipResult:
        """Generate one short B-roll video clip matching `request` on `endpoint`.

        Args:
            request: Immutable B-roll video generation request.
            endpoint: Target video worker endpoint specification.

        Returns:
            Verified local `VideoClipResult` with SHA-256 digest.
        """
        ...


# Port 3: Transition/Foley WAV sound effect generator.
@runtime_checkable
class SfxGeneratorPort(Protocol):
    """Async hexagonal port generating short WAV sound effects."""

    async def generate_sfx(
        self, request: SfxAssetRequest, endpoint: MediaWorkerEndpointSpec
    ) -> SfxAssetResult:
        """Generate one WAV sound effect matching `request` on `endpoint`.

        Args:
            request: Immutable sound effect generation request.
            endpoint: Target SFX worker endpoint specification.

        Returns:
            Verified local `SfxAssetResult` with SHA-256 digest.
        """
        ...


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_NEGATIVE_PROMPT",
    "MediaAssetKind",
    "MediaOverlayCue",
    "OverlayMode",
    "SfxAssetRequest",
    "SfxAssetResult",
    "SfxGeneratorPort",
    "VideoClipRequest",
    "VideoClipResult",
    "VideoGeneratorPort",
    "VisualAssetPort",
    "VisualAssetRequest",
    "VisualAssetResult",
    "derive_media_seed",
]
