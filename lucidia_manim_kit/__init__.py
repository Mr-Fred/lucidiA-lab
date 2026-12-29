"""Clean-room Manim CE `v0.20+` layout, timing, and component kit (`lucidia_manim_kit`).

Exports pure Python layout/clock/localization/SRT helpers alongside lazily
loaded Manim component builders so CI stays fast without `manim` installed.
"""

from __future__ import annotations

from lucidia_manim_kit.camera_stage import CameraStage

# Re-export Manim CE v0.20+ lazy component builders.
from lucidia_manim_kit.components import (
    architecture_dag,
    attribution_footer,
    code_card,
    dim_and_reveal_tex,
    feature_cards,
    safe_text,
)
from lucidia_manim_kit.diagrams import (
    barrier_split,
    callout_pointer,
    markup_highlight,
    mini_bar_chart,
)

# Re-export pure Python layout, BeatClock, BeatStage, localization, and SRT primitives.
from lucidia_manim_kit.layout import (
    BeatClock,
    CanvasLayout,
    LocaleStringTable,
    SceneWorkspace,
    load_scene_workspace,
    srt_from_alignment,
    wrap_localized_text,
)

# Re-export native Track B ImageMobject framing and workspace asset helpers.
from lucidia_manim_kit.media import (
    framed_media_card,
    load_workspace_media_assets,
    media_backdrop_layer,
)

# Re-export deterministic beat-paced Manim motion choreography primitives.
from lucidia_manim_kit.motion import (
    animate_flow,
    highlight_code_lines,
    morph_beat,
    resolve_cue_times,
    spotlight_sequence,
)
from lucidia_manim_kit.palettes import (
    EDITORIAL_LIGHT,
    STUDIO_DARK,
    LucidiaPalette,
    lucide_icon,
    resolve_palette,
)

# Re-export palette, diagram, and camera-stage helpers cleanly.
from lucidia_manim_kit.stage import BeatStage

# Explicit alphabetically sorted package exports required by Ruff RUF022.
__all__ = [
    "EDITORIAL_LIGHT",
    "STUDIO_DARK",
    "BeatClock",
    "BeatStage",
    "CameraStage",
    "CanvasLayout",
    "LocaleStringTable",
    "LucidiaPalette",
    "SceneWorkspace",
    "animate_flow",
    "architecture_dag",
    "attribution_footer",
    "barrier_split",
    "callout_pointer",
    "code_card",
    "dim_and_reveal_tex",
    "feature_cards",
    "framed_media_card",
    "highlight_code_lines",
    "load_scene_workspace",
    "load_workspace_media_assets",
    "lucide_icon",
    "markup_highlight",
    "media_backdrop_layer",
    "mini_bar_chart",
    "morph_beat",
    "resolve_cue_times",
    "resolve_palette",
    "safe_text",
    "spotlight_sequence",
    "srt_from_alignment",
    "wrap_localized_text",
]
