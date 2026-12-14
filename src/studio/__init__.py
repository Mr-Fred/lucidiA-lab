"""Pure Phase 2 Studio Core package (`src.studio`).

Exposes immutable domain contracts, model routing tables, localized script
packs, static AST/regex scene guards, Unicode audio QA, and Gate A pixel QA
with zero external I/O or SDK dependencies.
"""

from __future__ import annotations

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

# Explicit alphabetically sorted package exports required by Ruff RUF022.
__all__ = [
    "AlignmentTrack",
    "AspectProfile",
    "AudioQaError",
    "AudioQaMetrics",
    "BoundingBox",
    "FrameTelemetry",
    "GateAReport",
    "LocalizedScriptPack",
    "ModelEndpointSpec",
    "ModelRoutingError",
    "ModelRoutingProfile",
    "ModelTier",
    "NodeRole",
    "PhoneticEntry",
    "PixelQaError",
    "RenderError",
    "SceneArtifact",
    "SceneBeatSpec",
    "SceneBlueprint",
    "StaticGuardError",
    "StudioError",
    "VisualCritiqueVerdict",
    "VisualStyle",
    "WordTiming",
    "evaluate_gate_a",
    "get_model_routing_profile",
    "mask_preserved_terms",
    "render_hitl_gate2_review_markdown",
    "restore_preserved_terms",
    "score_transcript_alignment",
    "tokenize_unicode_words",
    "validate_js_scene_source",
    "validate_manim_source",
    "validate_scene_source",
]
