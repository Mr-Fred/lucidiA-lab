"""Clean-room Manim CE `v0.20+` layout, timing, and component kit (`lucidia_manim_kit`).

Exports pure Python layout/clock/localization/SRT helpers alongside lazily
loaded Manim component builders so CI stays fast without `manim` installed.
"""

from __future__ import annotations

# Re-export Manim CE v0.20+ lazy component builders.
from lucidia_manim_kit.components import (
    architecture_dag,
    attribution_footer,
    code_card,
    dim_and_reveal_tex,
    feature_cards,
    safe_text,
)

# Re-export pure Python layout, BeatClock, BeatStage, localization, and SRT primitives.
from lucidia_manim_kit.layout import (
    BeatClock,
    CanvasLayout,
    LocaleStringTable,
    load_scene_workspace,
    srt_from_alignment,
    wrap_localized_text,
)
from lucidia_manim_kit.stage import BeatStage

# Explicit alphabetically sorted package exports required by Ruff RUF022.
__all__ = [
    "BeatClock",
    "BeatStage",
    "CanvasLayout",
    "LocaleStringTable",
    "architecture_dag",
    "attribution_footer",
    "code_card",
    "dim_and_reveal_tex",
    "feature_cards",
    "load_scene_workspace",
    "safe_text",
    "srt_from_alignment",
    "wrap_localized_text",
]
