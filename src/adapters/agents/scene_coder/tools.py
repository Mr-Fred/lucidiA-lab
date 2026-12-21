"""Harness static_guard, scene_linter, and fenced-code extractors for Scene Coder."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from src.adapters.agent_runtime import graceful_tool_error
from src.studio import models as sm
from src.studio.exceptions import StaticGuardError
from src.studio.scene_linter import lint_scene_candidate
from src.studio.static_guard import validate_scene_source

# Extract fenced ```python / ```py / ``` blocks (including unclosed EOF fences).
_FENCE_RE = re.compile(r"```(?:python|py)?[ \t]*\r?\n(.*?)(?:```|$)", re.DOTALL | re.IGNORECASE)


# Extract a Python Scene draft from Markdown fences, preferring complete Scene blocks.
def extract_python_block(text: str) -> str | None:
    """Extract Python source code from Markdown code fences or a raw import block.

    When multiple fenced blocks are present (e.g., a brief import snippet followed by
    the full scene), prefer the longest block containing `class ` and `def construct(`,
    then the longest containing `def construct(`, then the longest non-empty fence.

    Args:
        text: Raw model response text emitted by `scene_coder`.

    Returns:
        Stripped Python source string when extractable and non-empty, else `None`.
    """
    candidates = [m.group(1).strip() for m in _FENCE_RE.finditer(text) if m.group(1).strip()]
    if candidates:
        # Rank complete Scene blocks ahead of stray 1-line import snippets.
        def _rank(block: str) -> tuple[int, int]:
            """Rank fenced code blocks by completeness tier and character length."""
            has_construct = "def construct(" in block
            has_class = "class " in block
            tier = 2 if (has_class and has_construct) else (1 if has_construct else 0)
            return (tier, len(block))

        return max(candidates, key=_rank)
    stripped = text.strip()
    # Accept raw un-fenced Python only when the reply opens directly with imports.
    if stripped.startswith(("from ", "import ")):
        return stripped
    return None


# Validate SceneCoder Python source against hard security guards and deterministic AST lint.
def check_scene_source(
    source_code: str,
    visual_style: sm.VisualStyle,
    allowed_string_keys: Sequence[str],
) -> dict[str, Any]:
    """Run `validate_scene_source` and `lint_scene_candidate` without raising on violations.

    Args:
        source_code: Extracted candidate Python scene source code.
        visual_style: Target `VisualStyle` selecting static security/lint checks.
        allowed_string_keys: Permitted `strings.get(...)` keys from `LocalizedScriptPack`.

    Returns:
        `{"ok": True}` when all static checks pass, else Graceful Tool Failure JSON
        carrying `error_type`, `issues`, and actionable `fix_hints`.
    """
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
    # Catch compile-only syntax errors (e.g. misplaced `from __future__`) before Manim render.
    try:
        compile(source_code, "<scene>", "exec")
    except SyntaxError as err:
        return graceful_tool_error(
            "LINT_FAILED",
            [f"[L{err.lineno or 1}] SyntaxError: {err.msg}"],
            [
                "Fix the Python syntax error (put `from __future__ import annotations` on line 1 "
                "or omit it completely)."
            ],
        )
    rpt = lint_scene_candidate(
        source_code, visual_style, allowed_string_keys=tuple(allowed_string_keys)
    )
    if not rpt.passed:
        # Keep error payload compact by slicing only referenced offending lines.
        src_lines = source_code.splitlines()
        line_nums = sorted(
            {int(m) for issue in rpt.issues for m in re.findall(r"\[L(\d+)\]", issue)}
        )
        snippets = [
            f"L{n}: {src_lines[n - 1].strip()}" for n in line_nums[:12] if 1 <= n <= len(src_lines)
        ]
        hints = [
            "Offending lines: " + " | ".join(snippets)
            if snippets
            else "Fix every listed lint issue in your source_code and return the full script."
        ]
        kit_names = (
            "safe_text",
            "code_card",
            "architecture_dag",
            "feature_cards",
            "barrier_split",
            "mini_bar_chart",
            "callout_pointer",
            "markup_highlight",
            "attribution_footer",
        )
        if any(name in issue for issue in rpt.issues for name in kit_names):
            hints.append(
                "Pass BOTH layout=layout and font_profile=font as keyword arguments to "
                "safe_text, code_card, architecture_dag, feature_cards, barrier_split, "
                "mini_bar_chart, callout_pointer, markup_highlight, and attribution_footer."
            )
        if any("Bad key " in issue for issue in rpt.issues):
            hints.append(
                "Every strings.get('<key>') call (including header=strings.get('<key>')) "
                "MUST use an exact key from string_keys (each beat's string_keys list), "
                "NEVER a beat_id (only for clock.beat_end('<beat_id>')) and NEVER an "
                "invented sub-label key from visual_intent prose."
            )
        if any(
            "Duplicate header-vs-body" in issue or "Recycled text" in issue for issue in rpt.issues
        ):
            hints.append(
                "Use distinct string_keys for each beat's header and body (never reuse "
                "Beat 1 keys in later beats or repeat the beat header inside card/DAG labels)."
            )
        if any("Undefined name " in issue for issue in rpt.issues):
            hints.append(
                "Import every missing Manim symbol at the top: `from manim import Arrow, Circle, "
                "Create, DOWN, FadeIn, FadeOut, Group, LEFT, Line, MovingCameraScene, ORIGIN, "
                "Rectangle, RIGHT, RoundedRectangle, Scene, UP, VDict, Write`."
            )
        if any("card title and body repeat" in issue for issue in rpt.issues):
            hints.append(
                "Never pass (strings.get('k'), strings.get('k')) to feature_cards(...): pair two "
                "distinct keys [(strings.get('k2'), strings.get('k3'))] alongside a distinct "
                "header=strings.get('k1'), or use barrier_split(...) with unique side keys."
            )
        return graceful_tool_error("LINT_FAILED", list(rpt.issues), hints)
    return {"ok": True}


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["check_scene_source", "extract_python_block"]
