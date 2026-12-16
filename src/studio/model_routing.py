"""Role-based tiered model routing profiles and Attempt-3 escalation (`P2-EC-13`).

Maps each Studio pipeline role (`NodeRole`) to a concrete provider, model name,
and cost tier across `cloud_gemini_v1`, `local_ollama_gpu_v1`, and
`hybrid_ultra_v1`, escalating `SCENE_CODER_INITIAL` to `SCENE_CODER_ESCALATION`
from attempt 3 onward.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from enum import StrEnum
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    ValidationError,
    field_validator,
)

from src.studio.exceptions import ModelRoutingError

logger = logging.getLogger(__name__)

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Default loopback Ollama endpoint matching `src/adapters/ollama_transport.py`.
_DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"


# Enumerate every pipeline node role eligible for independent model routing.
class NodeRole(StrEnum):
    """Logical pipeline node roles independently assigned to model endpoints."""

    # Zero-LLM deterministic checks (static guards, audio QA, Gate A pixels).
    DETERMINISTIC_GATES = "DETERMINISTIC_GATES"
    # Context A batched editorial triage and metadata packaging roles.
    STAGE1_BATCH_TRIAGE = "STAGE1_BATCH_TRIAGE"
    METADATA_PACKAGING = "METADATA_PACKAGING"
    # Context B script, localization, narration, scene coding, and Gate B critic roles.
    BLUEPRINT_ARCHITECT = "BLUEPRINT_ARCHITECT"
    LOCALE_TRANSLATOR = "LOCALE_TRANSLATOR"
    TTS_NARRATOR_DRAFT = "TTS_NARRATOR_DRAFT"
    TTS_NARRATOR_FINAL = "TTS_NARRATOR_FINAL"
    SCENE_CODER_INITIAL = "SCENE_CODER_INITIAL"
    SCENE_CODER_ESCALATION = "SCENE_CODER_ESCALATION"
    VISION_CRITIC_GATE_B = "VISION_CRITIC_GATE_B"


# Enumerate cost/capability tiers across zero-LLM, local, and cloud endpoints.
class ModelTier(StrEnum):
    """Cost and capability tiers for Studio and Curation node routing."""

    ZERO_LLM = "ZERO_LLM"
    LITE_FAST = "LITE_FAST"
    FRONTIER_FLASH = "FRONTIER_FLASH"
    HEAVY_REASONING_VISION = "HEAVY_REASONING_VISION"
    TTS_NARRATION = "TTS_NARRATION"


# Immutable endpoint binding for a single pipeline role.
class ModelEndpointSpec(BaseModel):
    """Immutable endpoint specification bound to a `NodeRole`."""

    model_config = _STRICT_CONFIG

    provider: Literal["none", "gemini", "ollama", "piper", "agy_sdk"]
    model_name: str
    tier: ModelTier
    zero_cost_local: StrictBool
    temperature: StrictFloat = Field(default=0.1, ge=0.0, le=2.0)
    timeout_seconds: StrictFloat = Field(default=120.0, gt=0.0)
    base_url: str | None = None

    @field_validator("model_name")
    @classmethod
    def _validate_model_name(cls, value: str) -> str:
        """Reject blank `model_name` strings.

        Args:
            value: Raw model identifier.

        Returns:
            Stripped non-empty model name.

        Raises:
            ValueError: If `value` is empty or whitespace-only.
        """
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("model_name must not be blank.")
        return cleaned

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        """Normalize optional `base_url` and reject blank non-None strings.

        Args:
            value: Optional endpoint base URL.

        Returns:
            Stripped base URL or `None`.

        Raises:
            ValueError: If `value` is a blank non-None string.
        """
        # Preserve None for cloud/in-process providers; strip non-empty URLs.
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("base_url must not be blank when provided.")
        return cleaned


# Immutable profile mapping each `NodeRole` to an endpoint with attempt escalation.
class ModelRoutingProfile(BaseModel):
    """Named routing profile mapping `NodeRole` entries to `ModelEndpointSpec`s."""

    model_config = _STRICT_CONFIG

    profile_id: str
    routes: dict[NodeRole, ModelEndpointSpec]

    @field_validator("profile_id")
    @classmethod
    def _validate_profile_id(cls, value: str) -> str:
        """Reject blank `profile_id` values.

        Args:
            value: Profile identifier string.

        Returns:
            Stripped non-empty `profile_id`.

        Raises:
            ValueError: If `value` is blank.
        """
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("profile_id must not be blank.")
        return cleaned

    @field_validator("routes")
    @classmethod
    def _copy_and_sort_routes(
        cls, value: dict[NodeRole, ModelEndpointSpec]
    ) -> dict[NodeRole, ModelEndpointSpec]:
        """Copy the input dict so caller mutations cannot leak into the frozen profile.

        Args:
            value: Mapping of `NodeRole` to `ModelEndpointSpec`.

        Returns:
            Fresh sorted `dict[NodeRole, ModelEndpointSpec]` copy.
        """
        # Defensive sorted copy prevents external dict mutation from mutating routes.
        return dict(sorted(value.items(), key=lambda kv: kv[0].value))

    def resolve(self, role: NodeRole, *, attempt: int = 1) -> ModelEndpointSpec:
        """Resolve the endpoint for `role`, escalating initial scene coding at attempt >= 3.

        Args:
            role: Target `NodeRole` to execute.
            attempt: 1-based execution attempt counter.

        Returns:
            Configured `ModelEndpointSpec` for the effective role.

        Raises:
            ModelRoutingError: If `attempt < 1` (or bool), `role` is invalid, or
                the effective role is missing from `self.routes`.
        """
        # Reject bools explicitly because `isinstance(True, int)` evaluates to True.
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise ModelRoutingError(f"attempt must be an integer >= 1, got {attempt!r}.")
        try:
            normalized_role = NodeRole(role)
        except (ValueError, TypeError) as err:
            raise ModelRoutingError(f"Unknown node role: {role!r}.") from err
        # Escalate repeated scene coding failures from initial tier to escalation tier.
        effective_role = (
            NodeRole.SCENE_CODER_ESCALATION
            if (normalized_role == NodeRole.SCENE_CODER_INITIAL and attempt >= 3)
            else normalized_role
        )
        endpoint = self.routes.get(effective_role)
        if endpoint is None:
            raise ModelRoutingError(
                f"Missing route for role {effective_role.value!r} in profile {self.profile_id!r}."
            )
        return endpoint


# Helper constructing validated endpoint presets without repeating boilerplate.
def _ep(
    provider: Literal["none", "gemini", "ollama", "piper", "agy_sdk"],
    model_name: str,
    tier: ModelTier,
    *,
    zero_cost_local: bool,
    base_url: str | None = None,
    timeout_seconds: float = 120.0,
) -> ModelEndpointSpec:
    """Build a `ModelEndpointSpec` concisely for built-in routing tables.

    Args:
        provider: Model provider identifier.
        model_name: Target model name.
        tier: Cost and capability tier.
        zero_cost_local: Whether execution is local with zero API cost.
        base_url: Optional local transport base URL.
        timeout_seconds: Per-RPC timeout limit in seconds.

    Returns:
        Validated `ModelEndpointSpec` instance.
    """
    return ModelEndpointSpec(
        provider=provider,
        model_name=model_name,
        tier=tier,
        zero_cost_local=zero_cost_local,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
    )


# Shared zero-cost deterministic gate endpoint.
_NONE_GATE = _ep("none", "none", ModelTier.ZERO_LLM, zero_cost_local=True)
# Shared local Piper TTS endpoint for drafts and local GPU mode.
_PIPER_DRAFT = _ep("piper", "fr_FR-siwis-medium", ModelTier.TTS_NARRATION, zero_cost_local=True)
# Shared Gemini cloud endpoints across fast, frontier, and heavy reasoning/vision tiers.
_GEMINI_HEAVY = _ep(
    "gemini",
    "gemini-3.8-flash",
    ModelTier.HEAVY_REASONING_VISION,
    zero_cost_local=False,
)
_GEMINI_FLASH = _ep(
    "gemini",
    "gemini-3.8-flash",
    ModelTier.FRONTIER_FLASH,
    zero_cost_local=False,
)
_GEMINI_LITE = _ep(
    "gemini",
    "gemini-3.5-flash-lite",
    ModelTier.LITE_FAST,
    zero_cost_local=False,
)
_GEMINI_TTS_LITE = _ep(
    "gemini",
    "gemini-3.8-flash-lite-tts",
    ModelTier.TTS_NARRATION,
    zero_cost_local=False,
)
_GEMINI_TTS_FINAL = _ep(
    "gemini",
    "gemini-3.8-flash-tts",
    ModelTier.TTS_NARRATION,
    zero_cost_local=False,
)
# Shared local Ollama loopback endpoints (`zero_cost_local=True`).
_OLLAMA_LITE = _ep(
    "ollama",
    "gemma4",
    ModelTier.LITE_FAST,
    zero_cost_local=True,
    base_url=_DEFAULT_OLLAMA_BASE_URL,
)
_OLLAMA_26B = _ep(
    "ollama",
    "gemma4:26b",
    ModelTier.FRONTIER_FLASH,
    zero_cost_local=True,
    base_url=_DEFAULT_OLLAMA_BASE_URL,
    timeout_seconds=180.0,
)
_OLLAMA_31B = _ep(
    "ollama",
    "gemma4:31b",
    ModelTier.HEAVY_REASONING_VISION,
    zero_cost_local=True,
    base_url=_DEFAULT_OLLAMA_BASE_URL,
    timeout_seconds=180.0,
)

# Built-in 10-role routing profiles aligned with Phase 2 PR #6a specification.
_PROFILES: dict[str, dict[NodeRole, ModelEndpointSpec]] = {
    # All-cloud Gemini profile with dedicated lite/frontier/heavy/TTS assignments.
    "cloud_gemini_v1": {
        NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
        NodeRole.STAGE1_BATCH_TRIAGE: _GEMINI_LITE,
        NodeRole.METADATA_PACKAGING: _GEMINI_LITE,
        NodeRole.BLUEPRINT_ARCHITECT: _GEMINI_HEAVY,
        NodeRole.LOCALE_TRANSLATOR: _GEMINI_FLASH,
        NodeRole.TTS_NARRATOR_DRAFT: _GEMINI_TTS_LITE,
        NodeRole.TTS_NARRATOR_FINAL: _GEMINI_TTS_FINAL,
        NodeRole.SCENE_CODER_INITIAL: _GEMINI_FLASH,
        NodeRole.SCENE_CODER_ESCALATION: _GEMINI_HEAVY,
        NodeRole.VISION_CRITIC_GATE_B: _GEMINI_HEAVY,
    },
    # All-local zero-API-cost profile using Ollama Gemma4 and Piper TTS.
    "local_ollama_gpu_v1": {
        NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
        NodeRole.STAGE1_BATCH_TRIAGE: _OLLAMA_LITE,
        NodeRole.METADATA_PACKAGING: _OLLAMA_LITE,
        NodeRole.BLUEPRINT_ARCHITECT: _OLLAMA_31B,
        NodeRole.LOCALE_TRANSLATOR: _OLLAMA_26B,
        NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
        NodeRole.TTS_NARRATOR_FINAL: _PIPER_DRAFT,
        NodeRole.SCENE_CODER_INITIAL: _OLLAMA_26B,
        NodeRole.SCENE_CODER_ESCALATION: _OLLAMA_31B,
        NodeRole.VISION_CRITIC_GATE_B: _OLLAMA_31B,
    },
    # Hybrid profile pairing local Gemma4 coding/triage with cross-family Gemini Gate B critic.
    "hybrid_ultra_v1": {
        NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
        NodeRole.STAGE1_BATCH_TRIAGE: _OLLAMA_26B,
        NodeRole.METADATA_PACKAGING: _OLLAMA_LITE,
        NodeRole.BLUEPRINT_ARCHITECT: _GEMINI_HEAVY,
        NodeRole.LOCALE_TRANSLATOR: _GEMINI_FLASH,
        NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
        NodeRole.TTS_NARRATOR_FINAL: _GEMINI_TTS_FINAL,
        NodeRole.SCENE_CODER_INITIAL: _OLLAMA_26B,
        NodeRole.SCENE_CODER_ESCALATION: _GEMINI_HEAVY,
        NodeRole.VISION_CRITIC_GATE_B: _GEMINI_HEAVY,
    },
}


# Public profile factory supporting deterministic per-role endpoint overrides.
def get_model_routing_profile(
    profile_id: str, *, overrides: Mapping[NodeRole, ModelEndpointSpec] | None = None
) -> ModelRoutingProfile:
    """Resolve a built-in `ModelRoutingProfile` with optional per-role overrides.

    Args:
        profile_id: Profile name (`cloud_gemini_v1`, `local_ollama_gpu_v1`, or
            `hybrid_ultra_v1`).
        overrides: Optional mapping of role overrides applied atop the base profile.

    Returns:
        Validated immutable `ModelRoutingProfile`.

    Raises:
        ModelRoutingError: If `profile_id` is unknown or `overrides` fails
            strict profile validation.
    """
    key = profile_id.strip()
    base_routes = _PROFILES.get(key)
    if base_routes is None:
        # Use lazy `%s` logging formatting per repository compliance rules.
        logger.warning("Unknown model routing profile requested: %s", profile_id)
        raise ModelRoutingError(f"Unknown model routing profile: {profile_id!r}")
    merged = dict(base_routes)
    if overrides is not None:
        merged.update(overrides)
    try:
        return ModelRoutingProfile(profile_id=key, routes=merged)
    except ValidationError as err:
        raise ModelRoutingError(f"Invalid routing overrides for {key!r}: {err}") from err


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "ModelEndpointSpec",
    "ModelRoutingProfile",
    "ModelTier",
    "NodeRole",
    "get_model_routing_profile",
]
