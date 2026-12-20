"""Phase 2 Studio Core & ADK 2.0 Graph package (`src.studio`).

Exposes immutable domain contracts, model routing tables, localized script
packs, static AST/regex scene guards, Unicode audio QA, Gate A pixel QA,
pure ADK-free graph state models, and the quarantined ADK 2.0 orchestrator.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

# Re-export audio QA models and scoring helpers.
from src.studio.audio_qa import (
    AudioQaMetrics,
    score_transcript_alignment,
    tokenize_unicode_words,
)

# Re-export Studio exception hierarchy.
from src.studio.exceptions import (
    AudioQaError,
    ModelRoutingError,
    PixelQaError,
    RenderError,
    StaticGuardError,
    StudioError,
)

# Re-export pure ADK-free graph state models and Gate 2 helpers.
from src.studio.graph_state import (
    LocaleSceneResult,
    PendingHitlInterrupt,
    StudioGraphResult,
    StudioGraphStatus,
    order_locales_french_first,
    write_gate2_review_sheet,
)

# Re-export localization pack contracts and term-masking helpers.
from src.studio.locale_pack import (
    LocalizedScriptPack,
    PhoneticEntry,
    mask_preserved_terms,
    render_hitl_gate2_review_markdown,
    restore_preserved_terms,
)

# Re-export role-based tiered model routing contracts.
from src.studio.model_routing import (
    ModelEndpointSpec,
    ModelRoutingProfile,
    ModelTier,
    NodeRole,
    get_model_routing_profile,
    list_profile_ollama_models,
)

# Re-export core Studio storyboard, alignment, critique, and artifact models.
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneArtifact,
    SceneBeatSpec,
    SceneBlueprint,
    VisualCritiqueVerdict,
    VisualStyle,
    WordTiming,
)

# Re-export deterministic Gate A pixel telemetry validator.
from src.studio.pixel_qa import (
    BoundingBox,
    FrameTelemetry,
    GateAReport,
    evaluate_gate_a,
)

# Re-export static AST and regex scene guards.
from src.studio.static_guard import (
    validate_js_scene_source,
    validate_manim_source,
    validate_scene_source,
)

if TYPE_CHECKING:
    from src.studio.graph import StudioGraphOrchestrator, build_studio_workflow

# Quarantined ADK 2.0 exports resolved lazily so Context A stays free of google-adk.
_LAZY_GRAPH_EXPORTS: frozenset[str] = frozenset(
    {"StudioGraphOrchestrator", "build_studio_workflow"}
)


def __getattr__(name: str) -> Any:
    """Lazily resolve quarantined ADK 2.0 workflow symbols from `src.studio.graph`.

    Args:
        name: Public attribute name requested on `src.studio`.

    Returns:
        Resolved `StudioGraphOrchestrator` class or `build_studio_workflow` factory.

    Raises:
        AttributeError: If `name` is not a lazy Studio graph export.
    """
    if name in _LAZY_GRAPH_EXPORTS:
        # Defer importing `src.studio.graph` until callers explicitly access ADK orchestration.
        module = importlib.import_module("src.studio.graph")
        return getattr(module, name)
    raise AttributeError(f"module 'src.studio' has no attribute {name!r}")


# Explicit alphabetically sorted package exports required by Ruff RUF022.
__all__ = [
    "AlignmentTrack",
    "AspectProfile",
    "AudioQaError",
    "AudioQaMetrics",
    "BoundingBox",
    "FrameTelemetry",
    "GateAReport",
    "LocaleSceneResult",
    "LocalizedScriptPack",
    "ModelEndpointSpec",
    "ModelRoutingError",
    "ModelRoutingProfile",
    "ModelTier",
    "NodeRole",
    "PendingHitlInterrupt",
    "PhoneticEntry",
    "PixelQaError",
    "RenderError",
    "SceneArtifact",
    "SceneBeatSpec",
    "SceneBlueprint",
    "StaticGuardError",
    "StudioError",
    "StudioGraphOrchestrator",
    "StudioGraphResult",
    "StudioGraphStatus",
    "VisualCritiqueVerdict",
    "VisualStyle",
    "WordTiming",
    "build_studio_workflow",
    "evaluate_gate_a",
    "get_model_routing_profile",
    "list_profile_ollama_models",
    "mask_preserved_terms",
    "order_locales_french_first",
    "render_hitl_gate2_review_markdown",
    "restore_preserved_terms",
    "score_transcript_alignment",
    "tokenize_unicode_words",
    "validate_js_scene_source",
    "validate_manim_source",
    "validate_scene_source",
    "write_gate2_review_sheet",
]
