"""Strict Pydantic v2 schemas and grounded prompt builder for Blueprint Architect."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from src.curation.content_models import VideoFormat
from src.curation.content_normalizer import (
    fence_untrusted_content,
    filter_grounded_tech_terms,
    strip_related_sections,
)
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm

# Strict Pydantic v2 config preventing unexpected keys or NaN/Inf floats.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

# Minimum distinct string_keys per non-hook beat archetype so multi-slot visuals stay unique.
_MIN_KEYS_BY_ARCHETYPE: dict[str, int] = {
    "dag": 4,
    "comparison": 5,
    "cards": 5,
    "timeline": 3,
}

# Format-driven duration windows (seconds): Shorts and per-chapter explainers both target 30-60s.
_SHORT_DURATION_RANGE: tuple[float, float] = (30.0, 60.0)
_CHAPTER_DURATION_RANGE: tuple[float, float] = (30.0, 60.0)


# Derive target duration bounds purely from video format and aspect profile.
def resolve_target_duration_range(
    target_format: VideoFormat,
    aspect_profile: sm.AspectProfile,
) -> tuple[float, float]:
    """Return `(min_seconds, max_seconds)` pacing bounds for a storyboard scene.

    Args:
        target_format: Approved publishing format from `SynthesisBrief.target_format`.
        aspect_profile: Target aspect ratio profile (`16:9` or `9:16`).

    Returns:
        Two-tuple `(min_seconds, max_seconds)` guiding scene pacing without
        hardcoding beat-count ceilings in system prompts.
    """
    # Vertical Shorts and SHORT_ONLY explainers target 30-60s; long-form chapters match per scene.
    if target_format == VideoFormat.SHORT_ONLY or aspect_profile == sm.AspectProfile.PORTRAIT_9X16:
        return _SHORT_DURATION_RANGE
    return _CHAPTER_DURATION_RANGE


# Strict beat submission schema enforcing required visual_archetype and non-static camera_action.
class BlueprintBeatSubmission(BaseModel):
    """Strict beat schema emitted inside `BlueprintSubmission`."""

    model_config = _STRICT_CONFIG

    beat_id: str
    string_keys: tuple[str, ...]
    visual_intent: str
    code_snippet: str | None = None
    math_tex: str | None = None
    visual_archetype: Literal[
        "cards", "dag", "code", "equation", "timeline", "diagram", "callout", "comparison"
    ]
    camera_action: Literal["focus_zoom", "dock_and_zoom", "step_reveal"]
    # Optional Track B art-direction hint forwarded when present.
    media_cue: sm.BeatMediaCue | None = None

    @field_validator("beat_id", "visual_intent")
    @classmethod
    def _validate_non_blank(cls, value: str, info: ValidationInfo) -> str:
        """Strip and reject blank `beat_id` or `visual_intent` strings."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"{info.field_name or 'field'} must not be blank.")
        return cleaned

    @field_validator("string_keys")
    @classmethod
    def _validate_string_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Strip and reject blank entries inside `string_keys`."""
        cleaned: list[str] = []
        for item in value:
            tok = item.strip()
            if not tok:
                raise ValueError("string_keys[] must not be blank.")
            cleaned.append(tok)
        return tuple(cleaned)

    @field_validator("camera_action", mode="before")
    @classmethod
    def _reject_static_camera_action(cls, value: object) -> object:
        """Emit an explicit actionable error when `'static'` is passed for `camera_action`."""
        # Disallow static camera_action so every beat pairs visual progression with camera motion.
        if isinstance(value, str) and value.strip().lower() == "static":
            raise ValueError(
                "camera_action='static' is disallowed; choose 'focus_zoom', "
                "'dock_and_zoom', or 'step_reveal'."
            )
        return value


# Strict structured submission envelope validated inside submit_blueprint.
class BlueprintSubmission(BaseModel):
    """Strict submission schema emitted by the `blueprint_architect` agent."""

    model_config = _STRICT_CONFIG

    scene_id: str = Field(min_length=1)
    target_duration_seconds: float = Field(gt=0.0)
    beats: tuple[BlueprintBeatSubmission, ...] = Field(min_length=1)

    @field_validator("beats")
    @classmethod
    def _validate_intro_hook_beat(
        cls, value: tuple[BlueprintBeatSubmission, ...]
    ) -> tuple[BlueprintBeatSubmission, ...]:
        """Enforce mandatory Beat 1 `b1_intro_hook` with at least one `string_key`."""
        # Require Beat 1 to introduce the topic hook before diving into problem details.
        first = value[0]
        if first.beat_id != "b1_intro_hook":
            raise ValueError(
                "Beat 1 (beats[0].beat_id) must be 'b1_intro_hook' "
                f"(displaying topic title + visual hook before Beat 2), got {first.beat_id!r}."
            )
        if not first.string_keys:
            raise ValueError(
                "Beat 1 ('b1_intro_hook') must declare at least 1 string_key "
                "(e.g., intro_title or hook_label)."
            )
        # Ensure cross-beat string_keys are disjoint and multi-slot beats have enough unique keys.
        seen_keys: set[str] = set()
        for idx, beat in enumerate(value):
            # Reject cross-beat string_keys reuse so downstream scene_stage_lint never traps coder.
            dups = sorted(seen_keys.intersection(beat.string_keys))
            if dups:
                raise ValueError(
                    f"Beat {beat.beat_id!r} reuses string_keys {dups} from an earlier beat; "
                    "every beat must declare disjoint string_keys."
                )
            seen_keys.update(beat.string_keys)
            if idx == 0:
                continue
            min_keys = _MIN_KEYS_BY_ARCHETYPE.get(beat.visual_archetype)
            if min_keys is None:
                continue
            unique_count = len(set(beat.string_keys))
            if unique_count < min_keys:
                raise ValueError(
                    f"Beat {beat.beat_id!r} (visual_archetype={beat.visual_archetype!r}) "
                    f"must declare at least {min_keys} distinct string_keys (got {unique_count}) "
                    "so every visual node, card side, or timeline step has its own label."
                )
        return value


# Construct IPI-fenced user prompt incorporating format-driven pacing and optional human_notes.
def build_blueprint_prompt(
    brief: SynthesisBrief,
    visual_style: sm.VisualStyle,
    aspect_profile: sm.AspectProfile,
    human_notes: Sequence[str] = (),
    *,
    target_duration_range: tuple[float, float] | None = None,
) -> str:
    """Build the grounded user prompt for `blueprint_architect`.

    Args:
        brief: Immutable `SynthesisBrief` carrying source markdown and terms.
        visual_style: Target clean-room visual engine.
        aspect_profile: Target aspect ratio profile (`16:9` or `9:16`).
        human_notes: Optional reviewer feedback from prior clarification or Gate 2.
        target_duration_range: Optional `(min_seconds, max_seconds)` override; when omitted,
            derived from `brief.target_format` and `aspect_profile`.

    Returns:
        Grounded prompt string with XML-fenced source content, format pacing, and terms.
    """
    # Clean related-post trailers & ground terms without mutating cached SynthesisBrief.
    cleaned_md = strip_related_sections(brief.merged_source_markdown)
    grounded_terms = filter_grounded_tech_terms(cleaned_md, brief.preserved_tech_terms)
    fenced = fence_untrusted_content(brief.brief_id, brief.primary_url, cleaned_md)
    terms_json = json.dumps(list(grounded_terms), ensure_ascii=False)
    min_dur, max_dur = (
        target_duration_range
        if target_duration_range is not None
        else resolve_target_duration_range(brief.target_format, aspect_profile)
    )
    lines = [
        f"brief_id={brief.brief_id} style={visual_style.value} aspect={aspect_profile.value} "
        f"format={brief.target_format.value} content_archetype={brief.content_archetype.value}",
        f"target_duration_range=[{min_dur:.1f}, {max_dur:.1f}] "
        f"locales={','.join(brief.target_locales)} preserved_tech_terms={terms_json}",
    ]
    cleaned_notes = [n.strip() for n in human_notes if n.strip()]
    if cleaned_notes:
        notes_json = json.dumps(cleaned_notes, ensure_ascii=False)
        lines.append(f"human_notes={notes_json}")
    lines.append(fenced)
    return "\n".join(lines)


# Materialize validated domain SceneBlueprint from tool submission payload.
def materialize_blueprint(
    submission: BlueprintSubmission,
    brief: SynthesisBrief,
    visual_style: sm.VisualStyle,
    aspect_profile: sm.AspectProfile,
) -> sm.SceneBlueprint:
    """Convert validated `BlueprintSubmission` fields into an immutable `SceneBlueprint`.

    Args:
        submission: Validated `BlueprintSubmission` model.
        brief: Source `SynthesisBrief` providing `brief_id`.
        visual_style: Target clean-room visual engine.
        aspect_profile: Target aspect ratio profile.

    Returns:
        Validated immutable `SceneBlueprint` domain object.
    """
    # Project agent-strict beat models into backward-compatible domain SceneBeatSpec tuples.
    domain_beats = tuple(
        sm.SceneBeatSpec(
            beat_id=b.beat_id,
            string_keys=b.string_keys,
            visual_intent=b.visual_intent,
            code_snippet=b.code_snippet,
            math_tex=b.math_tex,
            visual_archetype=b.visual_archetype,
            camera_action=b.camera_action,
            media_cue=b.media_cue,
        )
        for b in submission.beats
    )
    return sm.SceneBlueprint(
        brief_id=brief.brief_id,
        scene_id=submission.scene_id,
        visual_style=visual_style,
        aspect_profile=aspect_profile,
        beats=domain_beats,
        target_duration_seconds=float(submission.target_duration_seconds),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "BlueprintBeatSubmission",
    "BlueprintSubmission",
    "build_blueprint_prompt",
    "materialize_blueprint",
    "resolve_target_duration_range",
]
