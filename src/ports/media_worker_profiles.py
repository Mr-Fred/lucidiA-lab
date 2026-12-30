"""Pure GPU-tier endpoint specifications and profile registry for media workers.

Defines immutable endpoint configs and built-in T4/L4/A100 loopback plus
Hugging Face Inference profiles for image keyframes, video B-roll, and SFX
synthesis without importing `torch`, `diffusers`, `httpx`, or adapters.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from src.studio.exceptions import ModelRoutingError

# Supported transport protocols and modalities for Phase 3 Track B workers.
type MediaProviderKind = Literal["local_http", "comfyui", "hf_inference"]
type MediaModality = Literal["image", "video", "sfx"]

# Default local loopback worker base URL and Hugging Face Router endpoint.
_DEFAULT_LOCAL_WORKER_URL = "http://127.0.0.1:8090"
_DEFAULT_HF_MEDIA_URL = "https://router.huggingface.co/hf-inference/models"
_DEFAULT_MAX_RESPONSE_BYTES = 50 * 1024 * 1024
_MIN_RESPONSE_BYTES = 1024
_MAX_RESPONSE_BYTES = 100 * 1024 * 1024
_MAX_TIMEOUT_SECONDS = 600.0


# Reject bool subclasses, NaN/Inf, and out-of-range floats fail-closed.
def _require_float_range(
    value: float, name: str, *, lo: float, hi: float, lo_inclusive: bool = True
) -> None:
    """Validate finite non-bool float bounds on endpoint specifications.

    Args:
        value: Numeric value to check.
        name: Field label included in error messages.
        lo: Lower bound.
        hi: Inclusive upper bound.
        lo_inclusive: Whether `lo` itself is allowed.

    Raises:
        ValueError: If `value` is bool, non-finite, or outside bounds.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite float, got {value!r}.")
    too_low = value < lo if lo_inclusive else value <= lo
    if too_low or value > hi:
        raise ValueError(f"{name} out of range [{lo}, {hi}], got {value!r}.")


# Reject bool subclasses and out-of-range integer bounds fail-closed.
def _require_int_range(value: int, name: str, *, lo: int, hi: int) -> None:
    """Validate non-bool integer bounds on endpoint/profile specifications.

    Args:
        value: Integer value to check.
        name: Field label included in error messages.
        lo: Inclusive lower bound.
        hi: Inclusive upper bound.

    Raises:
        ValueError: If `value` is bool, non-int, or outside `[lo, hi]`.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}.")
    if value < lo or value > hi:
        raise ValueError(f"{name} out of range [{lo}, {hi}], got {value!r}.")


# Immutable endpoint binding for a single image, video, or SFX worker model.
@dataclass(frozen=True)
class MediaWorkerEndpointSpec:
    """Immutable specification binding one media modality to a worker endpoint."""

    modality: MediaModality
    provider: MediaProviderKind
    model_name: str
    base_url: str
    zero_cost_local: bool
    timeout_seconds: float = 120.0
    estimated_cost_usd: float = 0.0
    max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        """Validate non-blank identifiers, cost consistency, and numeric bounds.

        Raises:
            ValueError: If any field violates modality, cost, timeout, or byte caps.
        """
        if not self.model_name.strip():
            raise ValueError("MediaWorkerEndpointSpec.model_name must not be blank.")
        if not self.base_url.strip():
            raise ValueError("MediaWorkerEndpointSpec.base_url must not be blank.")
        # Enforce HTTP(S) scheme with hostname, and require HTTPS for non-local endpoints.
        parsed = urlparse(self.base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                f"MediaWorkerEndpointSpec.base_url must be a valid HTTP(S) URL: {self.base_url!r}."
            )
        if not self.zero_cost_local and parsed.scheme != "https":
            raise ValueError(
                f"Non-local endpoint base_url must use https://, got {self.base_url!r}."
            )
        if self.modality not in ("image", "video", "sfx"):
            raise ValueError(f"Unsupported modality: {self.modality!r}.")
        if self.provider not in ("local_http", "comfyui", "hf_inference"):
            raise ValueError(f"Unsupported provider: {self.provider!r}.")
        _require_float_range(
            self.timeout_seconds,
            "timeout_seconds",
            lo=0.0,
            hi=_MAX_TIMEOUT_SECONDS,
            lo_inclusive=False,
        )
        _require_float_range(self.estimated_cost_usd, "estimated_cost_usd", lo=0.0, hi=10.0)
        # Local loopback GPU workers must always report exactly zero USD per call.
        if self.zero_cost_local and self.estimated_cost_usd != 0.0:
            raise ValueError("zero_cost_local endpoints must have estimated_cost_usd == 0.0.")
        _require_int_range(
            self.max_response_bytes,
            "max_response_bytes",
            lo=_MIN_RESPONSE_BYTES,
            hi=_MAX_RESPONSE_BYTES,
        )


# Bundled image, video, and SFX endpoint profile sized for a GPU tier or cloud API.
@dataclass(frozen=True)
class MediaWorkerProfile:
    """Cohesive set of image, video B-roll, and SFX worker endpoints."""

    profile_id: str
    description: str
    image_endpoint: MediaWorkerEndpointSpec
    video_endpoint: MediaWorkerEndpointSpec
    sfx_endpoint: MediaWorkerEndpointSpec
    max_vram_gb: int

    def __post_init__(self) -> None:
        """Verify profile metadata, VRAM cap, and endpoint modality alignment.

        Raises:
            ValueError: If identifiers are blank, VRAM is negative, or modalities mismatch.
        """
        if not self.profile_id.strip():
            raise ValueError("MediaWorkerProfile.profile_id must not be blank.")
        if not self.description.strip():
            raise ValueError("MediaWorkerProfile.description must not be blank.")
        _require_int_range(self.max_vram_gb, "max_vram_gb", lo=0, hi=256)
        if self.image_endpoint.modality != "image":
            raise ValueError("image_endpoint must have modality='image'.")
        if self.video_endpoint.modality != "video":
            raise ValueError("video_endpoint must have modality='video'.")
        if self.sfx_endpoint.modality != "sfx":
            raise ValueError("sfx_endpoint must have modality='sfx'.")


# Helper keeping built-in local loopback GPU profile definitions concise.
def _local_ep(modality: MediaModality, model_name: str, timeout: float) -> MediaWorkerEndpointSpec:
    """Build a zero-cost loopback worker endpoint spec."""
    return MediaWorkerEndpointSpec(
        modality=modality,
        provider="local_http",
        model_name=model_name,
        base_url=_DEFAULT_LOCAL_WORKER_URL,
        zero_cost_local=True,
        timeout_seconds=timeout,
        estimated_cost_usd=0.0,
    )


# Helper keeping paid Hugging Face Inference endpoint definitions concise.
def _hf_ep(
    modality: MediaModality, model_name: str, cost_usd: float, timeout: float
) -> MediaWorkerEndpointSpec:
    """Build a paid Hugging Face Inference endpoint spec guarded by MonthlyBudgetGuard."""
    return MediaWorkerEndpointSpec(
        modality=modality,
        provider="hf_inference",
        model_name=model_name,
        base_url=_DEFAULT_HF_MEDIA_URL,
        zero_cost_local=False,
        timeout_seconds=timeout,
        estimated_cost_usd=cost_usd,
    )


# Built-in GPU-tier and cloud inference profiles documented in Design 0012.
_PROFILES: dict[str, MediaWorkerProfile] = {
    "local_t4_v2": MediaWorkerProfile(
        profile_id="local_t4_v2",
        description="Colab T4 (16 GB VRAM): Z-Image-Turbo + Wan 2.2 5B + MMAudio small.",
        image_endpoint=_local_ep("image", "Tongyi-MAI/Z-Image-Turbo", 420.0),
        video_endpoint=_local_ep("video", "Wan-AI/Wan2.2-TI2V-5B-Diffusers", 480.0),
        sfx_endpoint=_local_ep("sfx", "hkchengrex/MMAudio-small-16k", 300.0),
        max_vram_gb=16,
    ),
    "local_l4_v2": MediaWorkerProfile(
        profile_id="local_l4_v2",
        description="Colab L4 (24 GB VRAM): FLUX.2 klein 4B + Wan 2.2 5B + MMAudio medium.",
        image_endpoint=_local_ep("image", "black-forest-labs/FLUX.2-klein-4B", 420.0),
        video_endpoint=_local_ep("video", "Wan-AI/Wan2.2-TI2V-5B-Diffusers", 480.0),
        sfx_endpoint=_local_ep("sfx", "hkchengrex/MMAudio-medium-44k", 300.0),
        max_vram_gb=24,
    ),
    "local_a100_v2": MediaWorkerProfile(
        profile_id="local_a100_v2",
        description="Colab A100 (40 GB VRAM): FLUX.2 klein 4B + LTX-2.5 + MMAudio large.",
        image_endpoint=_local_ep("image", "black-forest-labs/FLUX.2-klein-4B", 420.0),
        video_endpoint=_local_ep("video", "Lightricks/LTX-2.5", 480.0),
        sfx_endpoint=_local_ep("sfx", "hkchengrex/MMAudio-large-44k", 300.0),
        max_vram_gb=40,
    ),
    "hf_inference_v1": MediaWorkerProfile(
        profile_id="hf_inference_v1",
        description="Hugging Face Router cloud inference guarded by MonthlyBudgetGuard.",
        image_endpoint=_hf_ep("image", "black-forest-labs/FLUX.2-klein-4B", 0.02, 120.0),
        video_endpoint=_hf_ep("video", "Wan-AI/Wan2.2-TI2V-5B-Diffusers", 0.08, 300.0),
        sfx_endpoint=_hf_ep("sfx", "hkchengrex/MMAudio-medium-44k", 0.01, 90.0),
        max_vram_gb=0,
    ),
}


# Return sorted canonical IDs of all registered media worker profiles.
def list_media_worker_profiles() -> tuple[str, ...]:
    """Return sorted tuple of available `MediaWorkerProfile` identifiers.

    Returns:
        Sorted tuple of registered profile IDs.
    """
    return tuple(sorted(_PROFILES))


# Resolve a media worker profile fail-closed by canonical identifier.
def get_media_worker_profile(profile_id: str) -> MediaWorkerProfile:
    """Look up a `MediaWorkerProfile` by identifier or fail closed.

    Args:
        profile_id: Canonical profile name (e.g. `"local_l4_v2"`).

    Returns:
        Matching immutable `MediaWorkerProfile`.

    Raises:
        ModelRoutingError: If `profile_id` is blank or unknown.
    """
    key = profile_id.strip()
    if not key or key not in _PROFILES:
        valid = ", ".join(list_media_worker_profiles())
        raise ModelRoutingError(f"Unknown media worker profile {profile_id!r}; valid={valid}.")
    return _PROFILES[key]


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "MediaModality",
    "MediaProviderKind",
    "MediaWorkerEndpointSpec",
    "MediaWorkerProfile",
    "get_media_worker_profile",
    "list_media_worker_profiles",
]
