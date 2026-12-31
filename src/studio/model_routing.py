"""Role-based tiered model routing profiles and Attempt-3 escalation (`P2-EC-13`).

Maps each Studio pipeline role (`NodeRole`) to a concrete provider, model name,
and cost tier across `cloud_gemini_v1`, `local_ollama_gpu_v1`, `hybrid_ultra_v1`,
`local_a100_v2`, `local_l4_v2`, and `local_t4_v2`, escalating
`SCENE_CODER_INITIAL` to `SCENE_CODER_ESCALATION` from attempt 3 onward.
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
    StrictInt,
    ValidationError,
    field_validator,
)

from src.studio.exceptions import ModelRoutingError

logger = logging.getLogger(__name__)

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Default loopback Ollama and vLLM/OpenAI-compatible base URLs.
_DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
_DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000/v1"
_DEFAULT_HF_ROUTER_BASE_URL = "https://router.huggingface.co/v1"
_DEFAULT_CONTEXT_LENGTH = 16384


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

    provider: Literal[
        "none",
        "gemini",
        "ollama",
        "openai_compat",
        "piper",
        "kokoro",
        "chatterbox",
        "agy_sdk",
        "agy_cli",
    ]
    model_name: str
    tier: ModelTier
    zero_cost_local: StrictBool
    temperature: StrictFloat = Field(default=0.1, ge=0.0, le=2.0)
    timeout_seconds: StrictFloat = Field(default=120.0, gt=0.0)
    base_url: str | None = None
    num_ctx: StrictInt | None = Field(default=None, ge=1024)
    fallback: ModelEndpointSpec | None = None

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

    @field_validator("fallback")
    @classmethod
    def _validate_fallback(cls, value: ModelEndpointSpec | None) -> ModelEndpointSpec | None:
        """Disallow nested fallback chains so provider degradation stays single-hop."""
        if value is not None and value.fallback is not None:
            raise ValueError("Nested endpoint fallback chains are not permitted.")
        return value


# Resolve forward self-reference on `ModelEndpointSpec.fallback` cleanly under Pydantic v2.
ModelEndpointSpec.model_rebuild()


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
    provider: Literal[
        "none", "gemini", "ollama", "openai_compat", "piper", "kokoro", "chatterbox", "agy_sdk"
    ],
    model_name: str,
    tier: ModelTier,
    *,
    zero_cost_local: bool,
    temperature: float = 0.1,
    base_url: str | None = None,
    timeout_seconds: float = 120.0,
    num_ctx: int | None = None,
) -> ModelEndpointSpec:
    """Build a `ModelEndpointSpec` concisely for built-in routing tables.

    Args:
        provider: Model provider identifier.
        model_name: Target model name.
        tier: Cost and capability tier.
        zero_cost_local: Whether execution is local with zero API cost.
        temperature: Sampling temperature (defaults to `0.1` for v1 presets).
        base_url: Optional local transport base URL.
        timeout_seconds: Per-RPC timeout limit in seconds.
        num_ctx: Optional Ollama context window override (`>= 1024`).

    Returns:
        Validated `ModelEndpointSpec` instance.
    """
    return ModelEndpointSpec(
        provider=provider,
        model_name=model_name,
        tier=tier,
        zero_cost_local=zero_cost_local,
        temperature=temperature,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
        num_ctx=num_ctx,
    )


# Helper constructing zero-cost loopback Ollama presets with explicit temperature.
def _ollama_ep(
    model_name: str,
    tier: ModelTier,
    *,
    temperature: float,
    timeout_seconds: float = 180.0,
    num_ctx: int | None = None,
) -> ModelEndpointSpec:
    """Build a zero-cost loopback Ollama `ModelEndpointSpec`."""
    return _ep(
        "ollama",
        model_name,
        tier,
        zero_cost_local=True,
        temperature=temperature,
        base_url=_DEFAULT_OLLAMA_BASE_URL,
        timeout_seconds=timeout_seconds,
        num_ctx=num_ctx,
    )


# Helper constructing OpenAI-compatible vLLM/SGLang or HF Router endpoints.
def _oai_ep(
    model_name: str,
    tier: ModelTier,
    *,
    base_url: str,
    zero_cost_local: bool,
    temperature: float,
    timeout_seconds: float = 180.0,
) -> ModelEndpointSpec:
    """Build an `openai_compat` `ModelEndpointSpec` for vLLM, SGLang, or HF Router."""
    return _ep(
        "openai_compat",
        model_name,
        tier,
        zero_cost_local=zero_cost_local,
        temperature=temperature,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
    )


# Apply GPU-tier `num_ctx` cleanly across all Ollama routes in a v2 profile.
def _with_ollama_num_ctx(
    routes: dict[NodeRole, ModelEndpointSpec], num_ctx: int
) -> dict[NodeRole, ModelEndpointSpec]:
    """Return a copy of `routes` binding `num_ctx` onto every Ollama endpoint."""
    return {
        role: (ep.model_copy(update={"num_ctx": num_ctx}) if ep.provider == "ollama" else ep)
        for role, ep in routes.items()
    }


# Shared zero-cost deterministic gate and local Piper / Kokoro TTS endpoints.
_NONE_GATE = _ep("none", "none", ModelTier.ZERO_LLM, zero_cost_local=True)
_PIPER_DRAFT = _ep("piper", "fr_FR-siwis-medium", ModelTier.TTS_NARRATION, zero_cost_local=True)
_CHATTERBOX_FINAL = _ep(
    "chatterbox", "chatterbox-french-v1", ModelTier.TTS_NARRATION, zero_cost_local=True
)
# Shared Gemini cloud endpoints across fast, frontier, heavy, and TTS tiers.
_GEMINI_HEAVY = _ep(
    "gemini", "gemini-3.8-flash", ModelTier.HEAVY_REASONING_VISION, zero_cost_local=False
)
_GEMINI_FLASH = _ep("gemini", "gemini-3.8-flash", ModelTier.FRONTIER_FLASH, zero_cost_local=False)
_GEMINI_LITE = _ep("gemini", "gemini-3.5-flash-lite", ModelTier.LITE_FAST, zero_cost_local=False)
_GEMINI_TTS_LITE = _ep(
    "gemini", "gemini-3.8-flash-lite-tts", ModelTier.TTS_NARRATION, zero_cost_local=False
)
_GEMINI_TTS_FINAL = _ep(
    "gemini", "gemini-3.8-flash-tts", ModelTier.TTS_NARRATION, zero_cost_local=False
)
# Shared v1 local Ollama loopback endpoints preserving default temperature=0.1.
_OLLAMA_LITE = _ollama_ep("gemma4", ModelTier.LITE_FAST, temperature=0.1, timeout_seconds=120.0)
_OLLAMA_26B = _ollama_ep("gemma4:26b", ModelTier.FRONTIER_FLASH, temperature=0.1)
_OLLAMA_31B = _ollama_ep("gemma4:31b", ModelTier.HEAVY_REASONING_VISION, temperature=0.1)
# Reusable v2 local Ollama endpoints (temp=0.0 deterministic/critic, temp=0.2 authoring/code).
_V2_QWEN38_27B_DET = _ollama_ep("qwen3.8:27b", ModelTier.HEAVY_REASONING_VISION, temperature=0.0)
_V2_QWEN38_27B_GEN = _ollama_ep("qwen3.8:27b", ModelTier.HEAVY_REASONING_VISION, temperature=0.2)
_V2_GEMMA4_31B_GEN = _ollama_ep("gemma4:31b", ModelTier.HEAVY_REASONING_VISION, temperature=0.2)
_V2_GEMMA4_31B_CRITIC = _ollama_ep("gemma4:31b", ModelTier.HEAVY_REASONING_VISION, temperature=0.0)
_V2_QWEN3_CODER_30B = _ollama_ep(
    "qwen3-coder:30b", ModelTier.HEAVY_REASONING_VISION, temperature=0.2
)
_V2_GEMMA4_26B_DET = _ollama_ep("gemma4:26b", ModelTier.FRONTIER_FLASH, temperature=0.0)
_V2_GEMMA4_26B_GEN = _ollama_ep("gemma4:26b", ModelTier.FRONTIER_FLASH, temperature=0.2)
_V2_GEMMA4_12B_DET = _ollama_ep("gemma4:12b", ModelTier.LITE_FAST, temperature=0.0)
_V2_GEMMA4_12B_GEN = _ollama_ep("gemma4:12b", ModelTier.FRONTIER_FLASH, temperature=0.2)
# Extended-timeout T4 escalation spec staying strictly inside T4's 14 GB disk cap.
_V2_GEMMA4_12B_ESCALATION = _ollama_ep(
    "gemma4:12b", ModelTier.HEAVY_REASONING_VISION, temperature=0.2, timeout_seconds=240.0
)
_V2_QWEN3_VL_8B_CRITIC = _ollama_ep(
    "qwen3-vl:8b-instruct", ModelTier.HEAVY_REASONING_VISION, temperature=0.0
)


# Helper building zero-marginal-cost headless `agy` CLI endpoint specifications.
def _agy_ep(
    model_name: str,
    tier: ModelTier,
    *,
    timeout_seconds: float = 120.0,
    fallback: ModelEndpointSpec | None = None,
) -> ModelEndpointSpec:
    """Create a headless `agy_cli` endpoint backed by an optional local Ollama fallback."""
    return ModelEndpointSpec(
        provider="agy_cli",
        model_name=model_name,
        tier=tier,
        zero_cost_local=True,
        temperature=0.1,
        timeout_seconds=timeout_seconds,
        fallback=fallback,
    )


# Pre-bound L4 Ollama fallbacks (`num_ctx=24576`) shared by `hybrid_agy_*` profiles.
_L4_FB_GEMMA_DET = _V2_GEMMA4_26B_DET.model_copy(update={"num_ctx": 24576})
_L4_FB_GEMMA_GEN = _V2_GEMMA4_26B_GEN.model_copy(update={"num_ctx": 24576})
_L4_FB_QWEN_CODER = _V2_QWEN3_CODER_30B.model_copy(update={"num_ctx": 24576})
_L4_FB_QWEN_VL = _V2_QWEN3_VL_8B_CRITIC.model_copy(update={"num_ctx": 24576})
_HYBRID_AGY_BASE_ROUTES: dict[NodeRole, ModelEndpointSpec] = {
    NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
    NodeRole.STAGE1_BATCH_TRIAGE: _agy_ep(
        "gemini-4-hydrogen-low", ModelTier.LITE_FAST, fallback=_L4_FB_GEMMA_DET
    ),
    NodeRole.METADATA_PACKAGING: _agy_ep(
        "gemini-4-hydrogen-low", ModelTier.LITE_FAST, fallback=_L4_FB_GEMMA_DET
    ),
    NodeRole.BLUEPRINT_ARCHITECT: _agy_ep(
        "gemini-4-carbon-medium",
        ModelTier.FRONTIER_FLASH,
        timeout_seconds=120.0,
        fallback=_L4_FB_GEMMA_GEN,
    ),
    NodeRole.LOCALE_TRANSLATOR: _agy_ep(
        "gemini-4-hydrogen-low",
        ModelTier.LITE_FAST,
        timeout_seconds=120.0,
        fallback=_L4_FB_GEMMA_GEN,
    ),
    NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
    NodeRole.TTS_NARRATOR_FINAL: _CHATTERBOX_FINAL,
    NodeRole.SCENE_CODER_INITIAL: _agy_ep(
        "claude-sonnet-5-5-medium",
        ModelTier.HEAVY_REASONING_VISION,
        timeout_seconds=150.0,
        fallback=_L4_FB_QWEN_CODER,
    ),
    NodeRole.SCENE_CODER_ESCALATION: _agy_ep(
        "claude-opus-5-5-low",
        ModelTier.HEAVY_REASONING_VISION,
        timeout_seconds=180.0,
        fallback=_L4_FB_QWEN_CODER,
    ),
    NodeRole.VISION_CRITIC_GATE_B: _L4_FB_QWEN_VL,
}


# Built-in 10-role routing profiles covering v1 presets and v2 Colab GPU tiers.
_BUILT_IN_PROFILES: dict[str, dict[NodeRole, ModelEndpointSpec]] = {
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
    # Colab A100 (>= 35 GB VRAM): qwen3.8:27b + gemma4:31b + qwen3-coder:30b (32K context).
    "local_a100_v2": _with_ollama_num_ctx(
        {
            NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
            NodeRole.STAGE1_BATCH_TRIAGE: _V2_QWEN38_27B_DET,
            NodeRole.METADATA_PACKAGING: _V2_QWEN38_27B_DET,
            NodeRole.BLUEPRINT_ARCHITECT: _V2_QWEN38_27B_GEN,
            NodeRole.LOCALE_TRANSLATOR: _V2_GEMMA4_31B_GEN,
            NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
            NodeRole.TTS_NARRATOR_FINAL: _CHATTERBOX_FINAL,
            NodeRole.SCENE_CODER_INITIAL: _V2_QWEN3_CODER_30B,
            # Escalate Attempt >= 3 from Qwen3-Coder 30B to Gemma4 31B for cross-family repair.
            NodeRole.SCENE_CODER_ESCALATION: _V2_GEMMA4_31B_GEN,
            NodeRole.VISION_CRITIC_GATE_B: _V2_GEMMA4_31B_CRITIC,
        },
        32768,
    ),
    # Colab L4 (24 GB VRAM, ~42 GB disk): gemma4:26b + qwen3-coder:30b + qwen3-vl:8b-instruct.
    "local_l4_v2": _with_ollama_num_ctx(
        {
            NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
            NodeRole.STAGE1_BATCH_TRIAGE: _V2_GEMMA4_26B_DET,
            NodeRole.METADATA_PACKAGING: _V2_GEMMA4_26B_DET,
            NodeRole.BLUEPRINT_ARCHITECT: _V2_GEMMA4_26B_GEN,
            NodeRole.LOCALE_TRANSLATOR: _V2_GEMMA4_26B_GEN,
            NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
            NodeRole.TTS_NARRATOR_FINAL: _CHATTERBOX_FINAL,
            NodeRole.SCENE_CODER_INITIAL: _V2_QWEN3_CODER_30B,
            # Escalate Attempt >= 3 from Qwen3-Coder 30B to Gemma4 26B without extra disk pulls.
            NodeRole.SCENE_CODER_ESCALATION: _V2_GEMMA4_26B_GEN,
            NodeRole.VISION_CRITIC_GATE_B: _V2_QWEN3_VL_8B_CRITIC,
        },
        24576,
    ),
    # Colab T4 (16 GB VRAM, ~14 GB disk): gemma4:12b + qwen3-vl:8b-instruct (16K context).
    "local_t4_v2": _with_ollama_num_ctx(
        {
            NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
            NodeRole.STAGE1_BATCH_TRIAGE: _V2_GEMMA4_12B_DET,
            NodeRole.METADATA_PACKAGING: _V2_GEMMA4_12B_DET,
            NodeRole.BLUEPRINT_ARCHITECT: _V2_GEMMA4_12B_GEN,
            NodeRole.LOCALE_TRANSLATOR: _V2_GEMMA4_12B_GEN,
            NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
            NodeRole.TTS_NARRATOR_FINAL: _CHATTERBOX_FINAL,
            NodeRole.SCENE_CODER_INITIAL: _V2_GEMMA4_12B_GEN,
            # Escalate Attempt >= 3 on T4 with heavier tier and 240s extended repair timeout.
            NodeRole.SCENE_CODER_ESCALATION: _V2_GEMMA4_12B_ESCALATION,
            NodeRole.VISION_CRITIC_GATE_B: _V2_QWEN3_VL_8B_CRITIC,
        },
        16384,
    ),
    # Local vLLM / SGLang OpenAI-compatible server ($0.00 loopback).
    "local_vllm_v1": {
        NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
        NodeRole.STAGE1_BATCH_TRIAGE: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.0,
        ),
        NodeRole.METADATA_PACKAGING: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.0,
        ),
        NodeRole.BLUEPRINT_ARCHITECT: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.2,
        ),
        NodeRole.LOCALE_TRANSLATOR: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.2,
        ),
        NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
        NodeRole.TTS_NARRATOR_FINAL: _CHATTERBOX_FINAL,
        NodeRole.SCENE_CODER_INITIAL: _oai_ep(
            "Qwen/Qwen3-Coder-30B-A3B-Instruct",
            ModelTier.HEAVY_REASONING_VISION,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.2,
        ),
        # Cross-family Attempt >= 3 repair escalation from Qwen3-Coder to Gemma 4 26B.
        NodeRole.SCENE_CODER_ESCALATION: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.HEAVY_REASONING_VISION,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.2,
        ),
        NodeRole.VISION_CRITIC_GATE_B: _oai_ep(
            "Qwen/Qwen3-VL-8B-Instruct",
            ModelTier.HEAVY_REASONING_VISION,
            base_url=_DEFAULT_VLLM_BASE_URL,
            zero_cost_local=True,
            temperature=0.0,
        ),
    },
    # Remote Hugging Face Inference Providers router (paid, budget-guarded).
    "hf_inference_v1": {
        NodeRole.DETERMINISTIC_GATES: _NONE_GATE,
        NodeRole.STAGE1_BATCH_TRIAGE: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.0,
            timeout_seconds=120.0,
        ),
        NodeRole.METADATA_PACKAGING: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.0,
            timeout_seconds=120.0,
        ),
        NodeRole.BLUEPRINT_ARCHITECT: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.2,
            timeout_seconds=120.0,
        ),
        NodeRole.LOCALE_TRANSLATOR: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.FRONTIER_FLASH,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.2,
            timeout_seconds=120.0,
        ),
        NodeRole.TTS_NARRATOR_DRAFT: _PIPER_DRAFT,
        NodeRole.TTS_NARRATOR_FINAL: _CHATTERBOX_FINAL,
        NodeRole.SCENE_CODER_INITIAL: _oai_ep(
            "Qwen/Qwen3-Coder-30B-A3B-Instruct",
            ModelTier.HEAVY_REASONING_VISION,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.2,
            timeout_seconds=120.0,
        ),
        NodeRole.SCENE_CODER_ESCALATION: _oai_ep(
            "google/gemma-4-26B-A4B-it",
            ModelTier.HEAVY_REASONING_VISION,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.2,
            timeout_seconds=120.0,
        ),
        NodeRole.VISION_CRITIC_GATE_B: _oai_ep(
            "Qwen/Qwen3-VL-8B-Instruct",
            ModelTier.HEAVY_REASONING_VISION,
            base_url=_DEFAULT_HF_ROUTER_BASE_URL,
            zero_cost_local=False,
            temperature=0.0,
            timeout_seconds=120.0,
        ),
    },
    # Hybrid headless `agy` CLI (Gemini 4 + Claude 5.5) with local L4 Ollama Vision & fallbacks.
    "hybrid_agy_v1": dict(_HYBRID_AGY_BASE_ROUTES),
    # Full frontier headless `agy` CLI including ephemeral PNG Gate B vision critique + fallback.
    "hybrid_agy_full_v1": {
        **_HYBRID_AGY_BASE_ROUTES,
        NodeRole.VISION_CRITIC_GATE_B: _agy_ep(
            "gemini-4-carbon-medium",
            ModelTier.HEAVY_REASONING_VISION,
            timeout_seconds=120.0,
            fallback=_L4_FB_QWEN_VL,
        ),
    },
}


# Public profile factory supporting deterministic per-role endpoint overrides.
def get_model_routing_profile(
    profile_id: str, *, overrides: Mapping[NodeRole, ModelEndpointSpec] | None = None
) -> ModelRoutingProfile:
    """Resolve a built-in `ModelRoutingProfile` with optional per-role overrides.

    Args:
        profile_id: Built-in profile name (`cloud_gemini_v1`, `local_ollama_gpu_v1`,
            `hybrid_ultra_v1`, `local_a100_v2`, `local_l4_v2`, `local_t4_v2`,
            `local_vllm_v1`, or `hf_inference_v1`).
        overrides: Optional mapping of role overrides applied atop the base profile.

    Returns:
        Validated immutable `ModelRoutingProfile`.

    Raises:
        ModelRoutingError: If `profile_id` is unknown or `overrides` fails
            strict profile validation.
    """
    key = profile_id.strip()
    base_routes = _BUILT_IN_PROFILES.get(key)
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


# Public helper enumerating unique Ollama tags required to pre-pull a routing profile.
def list_profile_ollama_models(profile_id: str) -> tuple[str, ...]:
    """Return unique Ollama model tags referenced by `profile_id` in pipeline order.

    Args:
        profile_id: Built-in routing profile identifier.

    Returns:
        Deduplicated tuple of Ollama `model_name` strings in `NodeRole` declaration order.

    Raises:
        ModelRoutingError: If `profile_id` is unknown.
    """
    profile = get_model_routing_profile(profile_id)
    seen: list[str] = []
    # Iterate NodeRole declaration order because `profile.routes` is sorted alphabetically.
    for role in NodeRole:
        ep = profile.routes.get(role)
        if ep is None:
            continue
        for cand in (ep, ep.fallback):
            if cand is not None and cand.provider == "ollama" and cand.model_name not in seen:
                seen.append(cand.model_name)
    return tuple(seen)


# Public helper returning the target Ollama context window for a routing profile.
def context_length_for_profile(profile_id: str) -> int:
    """Return the GPU-tier Ollama context length (`num_ctx`) for `profile_id`.

    Args:
        profile_id: Built-in routing profile identifier.

    Returns:
        Configured `num_ctx` (`32768` A100, `24576` L4, `16384` T4 / v1 fallback).

    Raises:
        ModelRoutingError: If `profile_id` is unknown.
    """
    profile = get_model_routing_profile(profile_id)
    for role in NodeRole:
        ep = profile.routes.get(role)
        if ep is None:
            continue
        for cand in (ep, ep.fallback):
            if cand is not None and cand.provider == "ollama" and cand.num_ctx is not None:
                return int(cand.num_ctx)
    return _DEFAULT_CONTEXT_LENGTH


# Apply explicit or auto TTS provider override while keeping model_routing 100% pure.
def apply_tts_provider_override(
    profile: ModelRoutingProfile,
    provider: str,
    *,
    chatterbox_available: bool,
) -> ModelRoutingProfile:
    """Return a `ModelRoutingProfile` with `TTS_NARRATOR_FINAL` adjusted for `provider`.

    Args:
        profile: Base resolved `ModelRoutingProfile`.
        provider: Desired provider mode (`"auto"`, `"chatterbox"`, or `"piper"`).
        chatterbox_available: Whether local Chatterbox + CUDA runtime is available.

    Returns:
        Updated immutable `ModelRoutingProfile` (or `profile` unchanged when no-op).

    Raises:
        ModelRoutingError: If `provider` is outside `{"auto", "chatterbox", "piper"}`.
    """
    token = provider.strip().lower()
    if token not in {"auto", "chatterbox", "piper"}:
        raise ModelRoutingError(
            f"Unsupported TTS provider {provider!r}; expected one of: auto, chatterbox, piper."
        )
    current = profile.resolve(NodeRole.TTS_NARRATOR_FINAL)
    # In auto mode, downgrade only Chatterbox routes when GPU/package is unavailable.
    if token == "auto":
        if current.provider == "chatterbox" and not chatterbox_available:
            updated = dict(profile.routes)
            updated[NodeRole.TTS_NARRATOR_FINAL] = _PIPER_DRAFT
            return ModelRoutingProfile(profile_id=profile.profile_id, routes=updated)
        return profile
    target = _CHATTERBOX_FINAL if token == "chatterbox" else _PIPER_DRAFT
    updated = dict(profile.routes)
    updated[NodeRole.TTS_NARRATOR_FINAL] = target
    return ModelRoutingProfile(profile_id=profile.profile_id, routes=updated)


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "ModelEndpointSpec",
    "ModelRoutingProfile",
    "ModelTier",
    "NodeRole",
    "apply_tts_provider_override",
    "context_length_for_profile",
    "get_model_routing_profile",
    "list_profile_ollama_models",
]
