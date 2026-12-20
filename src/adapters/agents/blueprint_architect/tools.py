"""Local Graceful Tool Failure JSON tools for Blueprint Architect."""

from __future__ import annotations

import re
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
            beats: Ordered list of beat dicts with required `beat_id`, `string_keys`,
                and `visual_intent`, plus optional `code_snippet`, `math_tex`,
                `visual_archetype`, and `camera_action` fields.

        Returns:
            Terminal submission payload or Graceful Tool Failure error JSON.
        """
        try:
            # Forward optional beat fields (including visual_archetype / camera_action) verbatim.
            sub = BlueprintSubmission.model_validate(
                {
                    "scene_id": scene_id,
                    "target_duration_seconds": target_duration_seconds,
                    "beats": beats,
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
                        "(no dots, hyphens, or spaces), e.g. b1_setup, intro_title, beat_1."
                    ],
                )
        except ValidationError as err:
            # Convert field validation failures into structured repair hints inside the loop.
            issues = [
                f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
                for item in err.errors()
            ]
            return graceful_tool_error(
                "BLUEPRINT_SCHEMA_INVALID",
                issues or [str(err)],
                [
                    "Ensure scene_id is non-empty, target_duration_seconds > 0, and each beat "
                    "includes beat_id, string_keys, and visual_intent (plus optional "
                    "code_snippet, math_tex, visual_archetype, camera_action) with no extra fields."
                ],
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
            "Validate and submit the complete SceneBlueprint JSON (beats support optional "
            "code_snippet, math_tex, visual_archetype, and camera_action)."
        ),
        handler=wrap_graceful_tool(_submit, catch=(ValueError, StudioError, SchemaValidationError)),
        is_terminal=True,
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_submit_blueprint_tool"]
