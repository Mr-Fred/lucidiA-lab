"""Strict Pydantic v2 submission schemas and prompt builder for Episode Planner."""

from __future__ import annotations

import json
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, field_validator

from src.curation.content_normalizer import (
    fence_untrusted_content,
    filter_grounded_tech_terms,
    strip_related_sections,
)
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.episode_models import (
    ChapterBrief,
    EpisodeConfig,
    EpisodePlan,
    EpisodeStyleSheet,
)
from src.studio.models import VisualStyle

# Strict Pydantic v2 config rejecting unexpected fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


# Strict per-chapter submission payload emitted by the episode_planner tool call.
class ChapterSubmission(BaseModel):
    """Strict chapter schema inside `EpisodePlanSubmission`."""

    model_config = _STRICT_CONFIG

    chapter_id: str = Field(min_length=1)
    chapter_index: StrictInt = Field(ge=1)
    title: str = Field(min_length=1)
    target_duration_seconds: StrictFloat = Field(ge=30.0, le=75.0)
    source_excerpt: str = Field(min_length=1)
    key_points: tuple[str, ...] = Field(min_length=2)
    transition_from_prev: str = ""
    transition_to_next: str = ""
    recommended_visual_style: VisualStyle = VisualStyle.REMOTION_MOTION

    @field_validator("recommended_visual_style", mode="before")
    @classmethod
    def _normalize_style(cls, value: object) -> object:
        """Normalize lowercase or whitespace-padded style names into `VisualStyle`."""
        if isinstance(value, str):
            return value.strip().upper()
        return value


# Top-level submission payload accepted by submit_episode_plan.
class EpisodePlanSubmission(BaseModel):
    """Strict top-level submission emitted by the `episode_planner` agent."""

    model_config = _STRICT_CONFIG

    episode_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    art_direction_seed: str = Field(min_length=1)
    chapters: tuple[ChapterSubmission, ...] = Field(min_length=2)


# Build the IPI-fenced prompt instructing EpisodePlanner to decompose a source article.
def build_episode_planner_prompt(
    brief: SynthesisBrief,
    config: EpisodeConfig,
    *,
    human_notes: Sequence[str] = (),
) -> str:
    """Build the grounded user prompt for `episode_planner`.

    Args:
        brief: Verified Context A `SynthesisBrief` supplying the full article text.
        config: Target `EpisodeConfig` (duration, aspect, palette, style, locale).
        human_notes: Optional human editorial guidance notes.

    Returns:
        UTF-8 user prompt with untrusted article text fenced for IPI defense.
    """
    cleaned_md = strip_related_sections(brief.merged_source_markdown)
    # Fence untrusted article markdown to defend against indirect prompt injection.
    fenced_source = fence_untrusted_content(brief.brief_id, brief.primary_url, cleaned_md)
    grounded_terms = filter_grounded_tech_terms(cleaned_md, brief.preserved_tech_terms)
    lo_s = round(float(config.target_total_seconds) * 0.85, 1)
    hi_s = round(float(config.target_total_seconds) * 1.15, 1)
    lines: list[str] = [
        f"brief_id={brief.brief_id}",
        f"target_total_seconds={config.target_total_seconds:.1f} (sum_range=[{lo_s}, {hi_s}])",
        f"aspect={config.aspect_profile.value}",
        f"palette={config.palette_name}",
        f"locale={config.locale}",
        # Propagate Context A content archetype to route chapter narrative arcs.
        f"content_archetype={brief.content_archetype.value}",
        f"default_visual_style={config.visual_style.value}",
        f"preserved_tech_terms={json.dumps(list(grounded_terms), ensure_ascii=False)}",
    ]
    if human_notes:
        lines.append(f"human_notes={json.dumps(list(human_notes), ensure_ascii=False)}")
    lines.append(fenced_source)
    return "\n".join(lines)


# Convert a validated LLM EpisodePlanSubmission into the immutable domain EpisodePlan.
def materialize_episode_plan(
    submission: EpisodePlanSubmission,
    brief: SynthesisBrief,
    config: EpisodeConfig,
) -> EpisodePlan:
    """Materialize an immutable `EpisodePlan` locked to `brief` and `config`.

    Args:
        submission: Validated `EpisodePlanSubmission` from `submit_episode_plan`.
        brief: Verified source `SynthesisBrief` supplying attribution and terms.
        config: Target `EpisodeConfig` locking palette, aspect, locale, and voice.

    Returns:
        Validated immutable `EpisodePlan`.
    """
    cleaned_md = strip_related_sections(brief.merged_source_markdown)
    grounded_terms = filter_grounded_tech_terms(cleaned_md, brief.preserved_tech_terms)
    attribution = " | ".join(brief.cc_by_attribution_lines)
    style_sheet = EpisodeStyleSheet(
        palette_name=config.palette_name,
        aspect_profile=config.aspect_profile,
        locale=config.locale,
        voice_id=config.voice_id,
        attribution_footer=attribution,
        preserved_tech_terms=tuple(grounded_terms),
        art_direction_seed=submission.art_direction_seed,
    )
    chapters = tuple(
        ChapterBrief(
            chapter_id=ch.chapter_id,
            chapter_index=ch.chapter_index,
            title=ch.title,
            target_duration_seconds=ch.target_duration_seconds,
            source_excerpt=ch.source_excerpt,
            key_points=ch.key_points,
            transition_from_prev=ch.transition_from_prev,
            transition_to_next=ch.transition_to_next,
            recommended_visual_style=ch.recommended_visual_style,
        )
        for ch in submission.chapters
    )
    return EpisodePlan(
        episode_id=submission.episode_id,
        title=submission.title,
        target_total_seconds=config.target_total_seconds,
        style_sheet=style_sheet,
        chapters=chapters,
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "ChapterSubmission",
    "EpisodePlanSubmission",
    "build_episode_planner_prompt",
    "materialize_episode_plan",
]
