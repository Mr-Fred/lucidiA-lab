"""Local Graceful Tool Failure JSON submission tool for Episode Planner."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from src.adapters.agent_runtime import ToolSpec, graceful_tool_error, wrap_graceful_tool
from src.adapters.agents.episode_planner.schemas import (
    EpisodePlanSubmission,
    materialize_episode_plan,
)
from src.curation.exceptions import SchemaValidationError
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.episode_models import EpisodeConfig
from src.studio.exceptions import StudioError


# Normalize optional null transition strings emitted by local LLMs before strict validation.
def _normalize_raw_chapters(
    chapters: Sequence[dict[str, Any]],
    default_style: str,
) -> list[dict[str, Any]]:
    """Fill optional omitted transition/style fields safely without hiding schema errors."""
    normalized: list[dict[str, Any]] = []
    for item in chapters:
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        cleaned = dict(item)
        # Convert explicit JSON null transitions to empty strings while leaving types strict.
        if cleaned.get("transition_from_prev") is None:
            cleaned["transition_from_prev"] = ""
        if cleaned.get("transition_to_next") is None:
            cleaned["transition_to_next"] = ""
        if cleaned.get("recommended_visual_style") is None:
            cleaned["recommended_visual_style"] = default_style
        # Convert integer durations (e.g. 55) to strict float (55.0) cleanly.
        raw_dur = cleaned.get("target_duration_seconds")
        if isinstance(raw_dur, int) and not isinstance(raw_dur, bool):
            cleaned["target_duration_seconds"] = float(raw_dur)
        normalized.append(cleaned)
    return normalized


# Build the terminal submit_episode_plan ToolSpec with deterministic repair hints.
def build_submit_episode_plan_tool(
    brief: SynthesisBrief,
    config: EpisodeConfig,
) -> ToolSpec:
    """Create the `submit_episode_plan` terminal `ToolSpec` for `episode_planner`.

    Args:
        brief: Verified source `SynthesisBrief` grounding attribution and terms.
        config: Target `EpisodeConfig` enforcing duration and style invariants.

    Returns:
        Terminal `ToolSpec` emitting `{"ok": True, "terminal": "submission", "episode_plan": ...}`
        or Graceful Tool Failure JSON with targeted repair hints.
    """

    def _submit(
        episode_id: str,
        title: str,
        art_direction_seed: str,
        chapters: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Validate and materialize an `EpisodePlan` from structured tool arguments."""
        try:
            clean_chapters = (
                _normalize_raw_chapters(chapters, config.visual_style.value)
                if isinstance(chapters, list)
                else chapters
            )
            sub = EpisodePlanSubmission.model_validate(
                {
                    "episode_id": episode_id,
                    "title": title,
                    "art_direction_seed": art_direction_seed,
                    "chapters": clean_chapters,
                }
            )
            plan = materialize_episode_plan(sub, brief, config)
        except ValidationError as err:
            # Translate Pydantic validation errors into compact targeted repair hints.
            errors = err.errors()
            issues = [
                f"{'.'.join(str(p) for p in item['loc'])}: {item['msg']}" for item in errors
            ]
            joined = " ".join(issues)
            hints: list[str] = []
            if "+/-15%" in joined:
                lo = round(float(config.target_total_seconds) * 0.85, 1)
                hi = round(float(config.target_total_seconds) * 1.15, 1)
                hints.append(
                    f"Adjust chapter target_duration_seconds (each in 30..75s) so their sum "
                    f"falls in [{lo}s, {hi}s] (+/-15% of {config.target_total_seconds:.0f}s)."
                )
            if "duplicate the same core topic" in joined:
                hints.append(
                    "Give every chapter a distinct title and sub-topic with no overlap."
                )
            if "expected sequential index" in joined:
                hints.append("Number chapter_index sequentially starting at 1 (1, 2, 3, ...).")
            if "key_points" in joined:
                hints.append("Include at least 2 concise non-blank key_points per chapter.")
            if not hints:
                hints.append(
                    "Provide safe lowercase slug episode_id/chapter_id, non-blank title and "
                    "art_direction_seed, and 4-6 sequential chapters within +/-15% of target."
                )
            return graceful_tool_error("EPISODE_PLAN_SCHEMA_INVALID", issues or [str(err)], hints)
        # Return terminal submission payload consumed by run_episode_planner.
        return {
            "ok": True,
            "terminal": "submission",
            "episode_plan": plan.model_dump(mode="json"),
        }

    return ToolSpec(
        name="submit_episode_plan",
        description=(
            "Validate and submit the complete multi-chapter EpisodePlan JSON with episode_id, "
            "title, art_direction_seed, and ordered chapters (chapter_id, chapter_index, title, "
            "target_duration_seconds, source_excerpt, key_points, transition_from_prev, "
            "transition_to_next, recommended_visual_style)."
        ),
        handler=wrap_graceful_tool(_submit, catch=(ValueError, StudioError, SchemaValidationError)),
        is_terminal=True,
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["build_submit_episode_plan_tool"]
