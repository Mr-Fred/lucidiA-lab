"""Local static_guard + scene_linter tools for Scene Coder."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from src.adapters.agent_runtime import ToolSpec, graceful_tool_error, wrap_graceful_tool
from src.studio import models as sm
from src.studio.exceptions import StaticGuardError, StudioError
from src.studio.scene_linter import lint_scene_candidate
from src.studio.static_guard import validate_scene_source


# Shared static guard + pre-Manim AST linter check returning Graceful Tool Failure JSON.
def _check_scene(
    source_code: str,
    visual_style: sm.VisualStyle,
    allowed_keys: tuple[str, ...],
) -> dict[str, Any]:
    """Run `validate_scene_source` and `lint_scene_candidate` without raising on violations."""
    if not source_code.strip():
        return graceful_tool_error(
            "STATIC_GUARD_FAILED",
            ["source_code must not be empty."],
            ["Generate a complete Python Manim Scene class implementing construct(self)."],
        )
    # Enforce hard security allowlist before running AST/signature ergonomics lint.
    try:
        validate_scene_source(source_code, visual_style)
    except StaticGuardError as err:
        return graceful_tool_error(
            "STATIC_GUARD_FAILED",
            [str(err)],
            ["Keep imports within manim, lucidia_manim_kit, math, numpy, typing, __future__."],
        )
    rpt = lint_scene_candidate(source_code, visual_style, allowed_string_keys=allowed_keys)
    if not rpt.passed:
        return graceful_tool_error(
            "LINT_FAILED",
            list(rpt.issues),
            [rpt.format_feedback(source_code)],
        )
    return {"ok": True}


# Build verify_manim_scene and terminal submit_scene_code ToolSpecs.
def build_scene_coder_tools(
    visual_style: sm.VisualStyle,
    allowed_string_keys: Sequence[str],
) -> tuple[ToolSpec, ToolSpec]:
    """Create verification and terminal submission `ToolSpec`s for `scene_coder`.

    Args:
        visual_style: Target `VisualStyle` selecting static security/lint rules.
        allowed_string_keys: Permitted `strings.get(...)` keys from `LocalizedScriptPack`.

    Returns:
        Two-tuple `(verify_tool, submit_tool)` returning Graceful Tool Failure JSON.
    """
    keys = tuple(allowed_string_keys)

    def _verify(source_code: str) -> dict[str, Any]:
        """Run static_guard and scene_linter on `source_code` without terminating."""
        # Non-terminal verify gives the coder actionable AST/signature repair hints.
        return _check_scene(source_code, visual_style, keys)

    def _submit(source_code: str) -> dict[str, Any]:
        """Re-verify `source_code` and submit only when all static checks pass."""
        # Gate submission on the same checks so skipping verify never accepts broken code.
        checked = _check_scene(source_code, visual_style, keys)
        if not checked.get("ok"):
            return checked
        return {
            "ok": True,
            "terminal": "submission",
            "source_code": source_code,
        }

    caught = (ValueError, StudioError)
    return (
        ToolSpec(
            name="verify_manim_scene",
            description="Validate Manim scene imports, kit signatures, Group animation, and keys.",
            handler=wrap_graceful_tool(_verify, catch=caught),
            is_terminal=False,
        ),
        ToolSpec(
            name="submit_scene_code",
            description="Submit verified clean-room Manim scene source code.",
            handler=wrap_graceful_tool(_submit, catch=caught),
            is_terminal=True,
        ),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_scene_coder_tools"]
