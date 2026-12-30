"""Local Graceful Tool Failure JSON tools for Blueprint Architect."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from src.adapters.agent_runtime import ToolSpec, graceful_tool_error, wrap_graceful_tool
from src.adapters.agents.blueprint_architect.schemas import (
    BlueprintSubmission,
    materialize_blueprint,
)
from src.curation.exceptions import SchemaValidationError
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm
from src.studio.exceptions import StudioError

# Match lowercase ASCII segments joined by single underscore, dot, or hyphen.
_KEY_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
# Optional beat and media_cue fields auto-stripped when an LLM passes explicit JSON null.
_OPTIONAL_BEAT_FIELDS = frozenset({"code_snippet", "math_tex", "media_cue"})
_OPTIONAL_CUE_FIELDS = frozenset({"mode", "ken_burns", "opacity", "broll_preset_id", "media_mode"})
# Max BeatMediaCue backdrop opacity (planner promotes >= 0.45 to 0.92 for Remotion).
_BACKDROP_MODEL_MAX_OPACITY = 0.5


# Strip explicit null optional fields and normalize Beat 1 backdrop opacity cleanly.
def _normalize_raw_beats(beats: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return shallow-normalized beat dicts safe for strict `BlueprintSubmission` validation.

    Args:
        beats: Raw beat dictionaries submitted by the LLM tool call.

    Returns:
        Normalized list of beat dicts with `None` optional fields stripped and
        `mode="backdrop"` opacity defaulted/clamped to `0.5` (auto-promoted to
        `0.92` by `_media_enrichment_planner` for `REMOTION_MOTION`).
    """
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(beats):
        if not isinstance(raw, dict):
            normalized.append(raw)
            continue
        # Remove explicit null optional fields so LLM JSON nulls never fail schema checks.
        beat = {k: v for k, v in raw.items() if not (k in _OPTIONAL_BEAT_FIELDS and v is None)}
        raw_cue = beat.get("media_cue")
        if isinstance(raw_cue, dict):
            cue = {
                k: v for k, v in raw_cue.items() if not (k in _OPTIONAL_CUE_FIELDS and v is None)
            }
            # Allow minimal media_mode='none' cues where an LLM emits explicit null kind/prompt.
            if cue.get("media_mode") == "none":
                if cue.get("kind") is None:
                    cue.pop("kind", None)
                if cue.get("prompt") is None:
                    cue.pop("prompt", None)
            if cue.get("mode") == "backdrop":
                op = cue.get("opacity")
                is_first = idx == 0 or beat.get("beat_id") == "b1_intro_hook"
                # Default omitted backdrop opacity (and clamp Beat 1 > 0.5 such as 0.92) to 0.5.
                if op is None or (
                    is_first
                    and isinstance(op, (int, float))
                    and not isinstance(op, bool)
                    and _BACKDROP_MODEL_MAX_OPACITY < float(op) <= 1.0
                ):
                    cue["opacity"] = _BACKDROP_MODEL_MAX_OPACITY
            beat["media_cue"] = cue
        normalized.append(beat)
    return normalized


# Enforce visual variety across multi-beat storyboards without breaking 1-2 beat fixtures.
def _check_visual_variety(
    beats: Sequence[sm.SceneBeatSpec],
) -> tuple[list[str], list[str]]:
    """Reject `>= 3` consecutive identical archetypes or `< 2` non-hook archetypes.

    Args:
        beats: Validated ordered `SceneBeatSpec` entries from a materialized blueprint.

    Returns:
        Pair `(issues, fix_hints)` suitable for `graceful_tool_error`.
    """
    issues: list[str] = []
    fix_hints: list[str] = []
    # Reject runs of >= 3 consecutive identical visual_archetype values.
    run_arch: str | None = None
    run_len = 0
    run_start_id = ""
    flagged_run = False
    for beat in beats:
        arch = beat.visual_archetype
        if arch is not None and arch == run_arch:
            run_len += 1
        else:
            run_arch = arch
            run_len = 1 if arch is not None else 0
            run_start_id = beat.beat_id
        if run_len == 3 and not flagged_run:
            flagged_run = True
            issues.append(
                f"Monotonous visual_archetype sequence: >= 3 consecutive {arch!r} beats "
                f"starting at {run_start_id!r}."
            )
            fix_hints.append(
                f"Vary visual_archetype so at most 2 consecutive beats share {arch!r} "
                "(mix e.g. 'dag', 'comparison', 'cards', 'code', 'diagram', or 'timeline')."
            )
    # For >= 3-beat storyboards, require at least 2 distinct non-hook visual archetypes.
    if len(beats) >= 3:
        non_hook_archs = sorted(
            {b.visual_archetype for b in beats[1:] if b.visual_archetype is not None}
        )
        if len(non_hook_archs) < 2:
            issues.append(
                f"Insufficient visual variety in {len(beats)}-beat storyboard: non-hook beats "
                f"use only {non_hook_archs} (need >= 2 distinct non-hook archetypes)."
            )
            fix_hints.append(
                "Use at least 2 distinct visual_archetype values across Beats 2..N "
                "(e.g. pair 'dag' or 'comparison' with 'cards', 'code', 'diagram', or 'timeline')."
            )
    return issues, fix_hints


# Build bound submit_blueprint terminal ToolSpec with Graceful Tool Failure validation.
def build_submit_blueprint_tool(
    brief: SynthesisBrief,
    visual_style: sm.VisualStyle,
    aspect_profile: sm.AspectProfile,
) -> ToolSpec:
    """Create the terminal `submit_blueprint` `ToolSpec` for `blueprint_architect`.

    Args:
        brief: Source `SynthesisBrief` defining target `brief_id`.
        visual_style: Requested `VisualStyle` for the materialized blueprint.
        aspect_profile: Requested `AspectProfile` for the materialized blueprint.

    Returns:
        Terminal `ToolSpec` validating storyboard payloads into `SceneBlueprint` JSON.
    """

    def _submit(
        scene_id: str,
        target_duration_seconds: float,
        beats: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Validate and materialize a `SceneBlueprint`, returning Graceful Tool Failure JSON.

        Args:
            scene_id: Lowercase identifier for the storyboard scene.
            target_duration_seconds: Positive target runtime in seconds.
            beats: Ordered list of beat dicts starting with `b1_intro_hook`. Each beat
                dict requires `beat_id` (str), `string_keys` (list[str] of snake_case keys),
                `visual_intent` (plain str sentence, NOT a dict), `visual_archetype` (str),
                and non-static `camera_action` (str); optional `code_snippet` (str),
                `math_tex` (str), and `media_cue` (`{kind, prompt, mode, ken_burns, media_mode}`).

        Returns:
            Terminal submission payload or Graceful Tool Failure error JSON.
        """
        try:
            # Strip null optional fields and normalize Beat 1 backdrop opacity before validation.
            clean_beats = _normalize_raw_beats(beats) if isinstance(beats, list) else beats
            sub = BlueprintSubmission.model_validate(
                {
                    "scene_id": scene_id,
                    "target_duration_seconds": target_duration_seconds,
                    "beats": clean_beats,
                }
            )
            bp = materialize_blueprint(sub, brief, visual_style, aspect_profile)
            # Enforce unified lowercase ASCII key syntax across beat_id and string_keys.
            bad = [
                tok
                for b in bp.beats
                for tok in (b.beat_id, *b.string_keys)
                if not _KEY_RE.fullmatch(tok)
            ]
            if bad:
                return graceful_tool_error(
                    "BLUEPRINT_SCHEMA_INVALID",
                    [
                        "Invalid beat_id/string_keys identifiers "
                        f"(use lowercase snake_case [a-z0-9_]): {bad}"
                    ],
                    [
                        "Use compact lowercase snake_case identifiers with underscores only "
                        "(no dots, hyphens, or spaces), e.g. b1_intro_hook, intro_title, beat_1."
                    ],
                )
            # Enforce visual variety on multi-beat storyboards inside the tool boundary.
            variety_issues, variety_hints = _check_visual_variety(bp.beats)
            if variety_issues:
                return graceful_tool_error(
                    "BLUEPRINT_VARIETY_INVALID",
                    variety_issues,
                    variety_hints,
                )
        except ValidationError as err:
            # Convert field validation failures into targeted repair hints inside the loop.
            errors = err.errors()
            issues = [
                f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in errors
            ]
            joined = " ".join(issues)
            fix_hints: list[str] = []
            # Flag disallowed extra keys explicitly so LLMs rename typos like visual_media_cue.
            extra_keys = sorted(
                {
                    str(item["loc"][-1])
                    for item in errors
                    if item.get("type") == "extra_forbidden" and item.get("loc")
                }
            )
            if extra_keys:
                fix_hints.append(
                    f"Remove or rename disallowed extra field(s) {extra_keys}; allowed beat keys "
                    "are ONLY 'beat_id', 'string_keys', 'visual_intent', 'visual_archetype', "
                    "'camera_action', 'code_snippet', 'math_tex', 'media_cue'."
                )
            if "visual_archetype" in joined:
                fix_hints.append(
                    "Set required visual_archetype on every beat to one of: "
                    "'cards', 'dag', 'code', 'equation', 'timeline', 'diagram', "
                    "'callout', 'comparison'."
                )
            if "camera_action" in joined or "static" in joined:
                fix_hints.append(
                    "Set required non-static camera_action on every beat to 'focus_zoom', "
                    "'dock_and_zoom', or 'step_reveal' ('static' is disallowed)."
                )
            if "visual_intent" in joined:
                fix_hints.append(
                    "Set each beat's visual_intent to a single concise descriptive string "
                    "(NEVER a dict/object), and place all slot names in string_keys as a "
                    "JSON list of snake_case strings (e.g. ['intro_title', 'hook_label'])."
                )
            if "media_cue" in joined or "description" in joined:
                fix_hints.append(
                    "Format media_cue as {'kind': 'keyframe', 'prompt': '<visual subject>', "
                    "'mode': 'backdrop' | 'pip_card', 'ken_burns': true, "
                    "'media_mode': 'keyframe' | 'broll_hero'} or {'media_mode': 'none'} "
                    "(use 'prompt', never 'description')."
                )
            if "b1_intro_hook" in joined or "beats" in joined or "string_keys" in joined:
                fix_hints.append(
                    "Make Beat 1 (beats[0]) use beat_id='b1_intro_hook' with >= 1 snake_case "
                    "string_key (e.g. ['intro_title', 'beat_1']; 2 recommended: title + hook). "
                    "For non-hook beats, supply >= 5 unique string_keys for 'cards'/'comparison', "
                    ">= 4 for 'dag', and >= 3 for 'timeline'."
                )
            fix_hints.append(
                "Ensure scene_id is non-empty, target_duration_seconds > 0, Beat 1 is "
                "b1_intro_hook, and each beat includes beat_id, string_keys, visual_intent, "
                "visual_archetype, and non-static camera_action (plus optional code_snippet, "
                "math_tex, media_cue) with no extra fields."
            )
            return graceful_tool_error(
                "BLUEPRINT_SCHEMA_INVALID",
                issues or [str(err)],
                fix_hints,
            )
        # Return terminal submission payload consumed by run_blueprint_architect.
        return {
            "ok": True,
            "terminal": "submission",
            "blueprint": bp.model_dump(mode="json"),
        }

    # Wrap submission tool so unexpected domain errors also return Graceful Tool Failure JSON.
    return ToolSpec(
        name="submit_blueprint",
        description=(
            "Validate and submit the complete SceneBlueprint JSON. Beat 1 must be b1_intro_hook; "
            "each beat dict requires beat_id (str), string_keys (list[str]), visual_intent "
            "(str sentence, not dict), visual_archetype (str), and non-static camera_action (str); "
            "optional media_cue uses {kind, prompt, mode, ken_burns}."
        ),
        handler=wrap_graceful_tool(_submit, catch=(ValueError, StudioError, SchemaValidationError)),
        is_terminal=True,
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_submit_blueprint_tool"]
