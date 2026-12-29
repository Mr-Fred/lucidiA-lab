"""Harness static_guard, scene_linter, and fenced-code extractors for Scene Coder."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from typing import Any

import lucidia_manim_kit
from src.adapters.agent_runtime import graceful_tool_error
from src.studio import models as sm
from src.studio.exceptions import StaticGuardError
from src.studio.scene_linter import lint_scene_candidate
from src.studio.static_guard import validate_scene_source

# Extract fenced ```python / ```py / ``` blocks (including unclosed EOF fences).
_FENCE_RE = re.compile(r"```(?:python|py)?[ \t]*\r?\n(.*?)(?:```|$)", re.DOTALL | re.IGNORECASE)
_UNDEFINED_NAME_RE = re.compile(r"Undefined name '([^']+)'")
_KIT_EXPORTS = frozenset(lucidia_manim_kit.__all__)
# Standard Manim CE exports recognized when generating missing-import fix hints.
_COMMON_MANIM_SYMBOLS = frozenset(
    re.findall(
        r"\S+",
        "AddTextLetterByLetter AnimationGroup Arrow Axes BLACK BLUE BLUE_A BLUE_B BLUE_C BLUE_D "
        "BLUE_E BackgroundRectangle BarChart Brace Circle Circumscribe Create CurvedArrow "
        "DARK_BLUE DARK_GRAY DARK_GREY DL DOWN DR DashedLine DecimalNumber Dot DoubleArrow "
        "FadeIn FadeOut Flash GOLD GOLD_A GOLD_B GOLD_C GOLD_D GOLD_E GRAY GREEN GREEN_A GREEN_B "
        "GREEN_C GREEN_D GREEN_E GREY Group GrowArrow GrowFromCenter IN Indicate Integer "
        "LARGE_BUFF LEFT LIGHT_GRAY LIGHT_GREY LaggedStart Line MED_LARGE_BUFF MED_SMALL_BUFF "
        "MarkupText MathTex Matrix MovingCameraScene NumberLine NumberPlane ORANGE ORIGIN OUT PI "
        "PURE_BLUE PURE_GREEN PURE_RED PURPLE Polygon RED RED_A RED_B RED_C RED_D RED_E RIGHT "
        "Rectangle ReplacementTransform Restore Rotate RoundedRectangle SMALL_BUFF Scene "
        "ShowPassingFlash Square Succession SurroundingRectangle TAU TEAL TEAL_A TEAL_B TEAL_C "
        "TEAL_D TEAL_E Table Tex Text Transform Triangle UL UP UR Uncreate VDict "
        "ValueTracker WHITE Wait Wiggle Write YELLOW",
    )
)


# Extract a Python Scene draft from Markdown fences, preferring complete Scene blocks.
def extract_python_block(text: str) -> str | None:
    """Extract Python source code from Markdown code fences or a raw import block.

    When multiple fenced blocks are present (e.g., a brief import snippet followed by
    the full scene), prefer the longest block containing `class ` and `def construct(`,
    then the longest containing `def construct(`, then the longest non-empty fence.

    Args:
        text: Raw model response text emitted by `manim_coder`.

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


# Validate that load_scene_workspace(...) matches the blueprint's target aspect profile.
_ASPECT_ALIASES = {"16:9": "LANDSCAPE_16X9", "9:16": "PORTRAIT_9X16"}


def _check_workspace_aspect(source_code: str, expected_aspect: sm.AspectProfile) -> list[str]:
    """Return lint issues when `load_scene_workspace` aspect mismatches `expected_aspect`."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != "load_scene_workspace":
            continue
        # Extract literal aspect keyword arg or 2nd positional arg; default is LANDSCAPE_16X9.
        raw_arg: ast.expr | None = None
        for kw in node.keywords:
            if kw.arg == "aspect":
                raw_arg = kw.value
                break
        if raw_arg is None and len(node.args) >= 2:
            raw_arg = node.args[1]
        if raw_arg is None:
            effective = "LANDSCAPE_16X9"
        elif isinstance(raw_arg, ast.Constant) and isinstance(raw_arg.value, str):
            norm = raw_arg.value.strip().upper()
            effective = _ASPECT_ALIASES.get(norm, norm)
        else:
            continue
        if effective != expected_aspect.value:
            issues.append(
                f"[L{node.lineno}] load_scene_workspace aspect={effective!r} does not match "
                f"blueprint aspect {expected_aspect.value!r}."
            )
    return issues


# Build targeted import hints for missing kit, Manim, math, and numpy symbols.
def _missing_symbol_hints(issues: Sequence[str]) -> list[str]:
    """Parse `Undefined name '<sym>'` diagnostics and emit exact import hints."""
    missing = {sym for issue in issues for sym in _UNDEFINED_NAME_RE.findall(issue)}
    if not missing:
        return []
    hints: list[str] = []
    # Partition undefined identifiers by source module for exact copy-paste imports.
    kit_syms = sorted(sym for sym in missing if sym in _KIT_EXPORTS)
    manim_syms = sorted(sym for sym in missing if sym in _COMMON_MANIM_SYMBOLS)
    if kit_syms:
        joined = ", ".join(kit_syms)
        hints.append(f"Import missing kit symbol(s): `from lucidia_manim_kit import {joined}`.")
    if manim_syms:
        joined = ", ".join(manim_syms)
        hints.append(f"Import missing Manim symbol(s): `from manim import {joined}`.")
    if "math" in missing:
        hints.append("Add `import math` at the top of the scene.")
    if "np" in missing:
        hints.append("Add `import numpy as np` at the top of the scene.")
    hints.append(
        "Import every missing Manim symbol at the top: `from manim import Arrow, Circle, "
        "Create, DOWN, FadeIn, FadeOut, Group, LEFT, Line, MovingCameraScene, ORIGIN, "
        "Rectangle, RIGHT, RoundedRectangle, Scene, UP, VDict, Write`."
    )
    return hints


# Check adapter-scoped Manim rules (`VGroup` ban and required `stage.hold_until`).
def _check_manim_harness_rules(
    source_code: str,
    visual_style: sm.VisualStyle,
) -> list[str]:
    """Return `[L<n>]` issues for `VGroup` usage and missing `stage.hold_until(...)`.

    Args:
        source_code: Candidate Python Manim scene source code.
        visual_style: Target `VisualStyle` for the scene.

    Returns:
        List of line-numbered diagnostic strings (empty when non-Manim or clean).
    """
    if visual_style != sm.VisualStyle.MANIM_TECHNICAL:
        return []
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []
    issues: list[str] = []
    has_workspace = False
    stage_lineno: int | None = None
    has_hold_until = False
    # Walk AST once to detect VGroup usage and BeatStage/CameraStage hold_until sync.
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "manim" or mod.startswith("manim."):
                for alias in node.names:
                    if alias.name == "VGroup":
                        issues.append(
                            f"[L{node.lineno}] Forbidden VGroup import; use Group(...) instead."
                        )
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id == "VGroup":
                    issues.append(
                        f"[L{node.lineno}] Forbidden VGroup(...); use Group(...) for mixed "
                        "VMobject/SVGMobject/ImageMobject containers."
                    )
                elif func.id == "load_scene_workspace":
                    has_workspace = True
                elif func.id in {"BeatStage", "CameraStage"} and stage_lineno is None:
                    stage_lineno = node.lineno
            elif isinstance(func, ast.Attribute):
                if func.attr == "VGroup":
                    issues.append(
                        f"[L{node.lineno}] Forbidden VGroup(...); use Group(...) instead."
                    )
                elif func.attr == "hold_until":
                    has_hold_until = True
    if has_workspace and stage_lineno is not None and not has_hold_until:
        issues.append(
            f"[L{stage_lineno}] Missing stage.hold_until(...) beat timing sync; "
            "synchronize beats with stage.hold_until(clock.beat_end('<beat_id>')) "
            "and stage.hold_until(clock.total_duration)."
        )
    # Catch architecture_dag unknown edge IDs and blank node/card labels before Manim runs.
    issues.extend(_check_manim_dag_and_card_args(tree))
    return issues


# Inspect architecture_dag and feature_cards AST calls for runtime-crashing edge/label errors.
def _check_manim_dag_and_card_args(tree: ast.AST) -> list[str]:
    """Flag unknown `architecture_dag` edge node IDs and blank node/card string literals."""
    issues: list[str] = []
    # Scan all kit calls for static DAG edge mismatches and blank node/card text literals.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        callee = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if callee == "architecture_dag":
            # Extract positional or keyword nodes/edges arguments for static validation.
            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            nodes_arg = node.args[0] if len(node.args) >= 1 else kw_map.get("nodes")
            edges_arg = node.args[1] if len(node.args) >= 2 else kw_map.get("edges")
            if isinstance(nodes_arg, (ast.List, ast.Tuple)):
                if not nodes_arg.elts:
                    issues.append(
                        f"[L{node.lineno}] architecture_dag requires at least one "
                        "(node_id, label) tuple."
                    )
                # Collect literal node_id keys and reject blank node labels before Manim runs.
                literal_ids: set[str] = set()
                for elem in nodes_arg.elts:
                    if not isinstance(elem, (ast.Tuple, ast.List)) or len(elem.elts) != 2:
                        continue
                    id_expr, lbl_expr = elem.elts
                    if isinstance(id_expr, ast.Constant) and isinstance(id_expr.value, str):
                        literal_ids.add(id_expr.value)
                    if (
                        isinstance(lbl_expr, ast.Constant)
                        and isinstance(lbl_expr.value, str)
                        and not lbl_expr.value.strip()
                    ):
                        issues.append(
                            f"[L{lbl_expr.lineno}] architecture_dag node label must not be blank "
                            "(safe_text requires non-blank text); pass strings.get('<key>')."
                        )
                # Verify every literal edge endpoint references a declared literal node_id.
                if isinstance(edges_arg, (ast.List, ast.Tuple)):
                    for edge in edges_arg.elts:
                        if not isinstance(edge, (ast.Tuple, ast.List)) or len(edge.elts) != 2:
                            continue
                        for ep in edge.elts:
                            if (
                                isinstance(ep, ast.Constant)
                                and isinstance(ep.value, str)
                                and ep.value not in literal_ids
                            ):
                                issues.append(
                                    f"[L{ep.lineno}] architecture_dag edge references unknown "
                                    f"node {ep.value!r}; edge endpoints must match exact literal "
                                    "node_id keys declared in nodes."
                                )
        elif callee == "feature_cards":
            # Reject blank literal card titles or bodies that crash safe_text at runtime.
            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            cards_arg = node.args[0] if len(node.args) >= 1 else kw_map.get("cards")
            if isinstance(cards_arg, (ast.List, ast.Tuple)):
                for elem in cards_arg.elts:
                    if not isinstance(elem, (ast.Tuple, ast.List)) or len(elem.elts) != 2:
                        continue
                    for idx_part, part_name in ((0, "title"), (1, "body")):
                        part = elem.elts[idx_part]
                        if (
                            isinstance(part, ast.Constant)
                            and isinstance(part.value, str)
                            and not part.value.strip()
                        ):
                            issues.append(
                                f"[L{part.lineno}] feature_cards {part_name} must not be blank "
                                "(safe_text requires non-blank text)."
                            )
    return issues


# Collect workspace aspect mismatch issues only for Manim technical scenes.
def _collect_aspect_issues(
    source_code: str,
    visual_style: sm.VisualStyle,
    expected_aspect: sm.AspectProfile | None,
) -> list[str]:
    """Return aspect mismatch diagnostics when `expected_aspect` applies to `visual_style`.

    Args:
        source_code: Candidate Python Manim scene source code.
        visual_style: Target `VisualStyle` for the scene.
        expected_aspect: Optional blueprint `AspectProfile` to enforce.

    Returns:
        List of aspect mismatch issue strings (empty when skipped or matching).
    """
    if expected_aspect is not None and visual_style == sm.VisualStyle.MANIM_TECHNICAL:
        return _check_workspace_aspect(source_code, expected_aspect)
    return []


# Assemble actionable repair hints for lint and aspect violations.
def _build_scene_lint_hints(
    source_code: str,
    rpt_issues: Sequence[str],
    all_issues: Sequence[str],
    aspect_issues: Sequence[str],
    expected_aspect: sm.AspectProfile | None,
) -> list[str]:
    """Build compact, targeted repair hints for `check_scene_source` lint failures.

    Args:
        source_code: Candidate Python Manim scene source code.
        rpt_issues: Diagnostics returned by `lint_scene_candidate`.
        all_issues: Combined lint and aspect diagnostics.
        aspect_issues: Workspace aspect mismatch diagnostics.
        expected_aspect: Optional blueprint `AspectProfile` being enforced.

    Returns:
        List of human- and LLM-readable repair instructions.
    """
    # Keep error payload compact by slicing only referenced offending lines.
    src_lines = source_code.splitlines()
    line_nums = sorted({int(m) for issue in all_issues for m in re.findall(r"\[L(\d+)\]", issue)})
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
    if any(name in issue for issue in rpt_issues for name in kit_names):
        hints.append(
            "Pass BOTH layout=layout and font_profile=font as keyword arguments to "
            "safe_text, code_card, architecture_dag, feature_cards, barrier_split, "
            "mini_bar_chart, callout_pointer, markup_highlight, and attribution_footer."
        )
    if any("Bad key 'attribution" in issue for issue in rpt_issues):
        hints.append(
            "Do NOT call strings.get('attribution_footer'): pass the literal attribution_footer "
            "string from the prompt directly to CameraStage(..., attribution_text=...) or "
            "attribution_footer(...)."
        )
    if any("Bad key " in issue for issue in rpt_issues):
        hints.append(
            "Every strings.get('<key>') call (including header=strings.get('<key>')) "
            "MUST use an exact key from string_keys (each beat's string_keys list), "
            "NEVER a beat_id (only for clock.beat_end('<beat_id>')) and NEVER an "
            "invented sub-label key from visual_intent prose."
        )
    if any("Duplicate header-vs-body" in issue or "Recycled text" in issue for issue in rpt_issues):
        hints.append(
            "Use distinct string_keys for each beat's header and body: on Beats 2+, REMOVE the "
            "duplicated header key from the beat's body mobject/Group and keep it ONLY in "
            "header=strings.get('<key>') (or OMIT the optional header= argument on Beat 1; "
            "never reuse Beat 1 keys in later beats)."
        )
    hints.extend(_missing_symbol_hints(rpt_issues))
    if any("card title and body repeat" in issue for issue in all_issues):
        hints.append(
            "Never pass (strings.get('k'), strings.get('k')) to feature_cards(...): pair two "
            "distinct keys [(strings.get('k2'), strings.get('k3'))] alongside a distinct "
            "header=strings.get('k1'), or use barrier_split(...) with unique side keys."
        )
    # Emit targeted motion, cue-parity, and Beat 2+ richness repair suggestions.
    if any("Dead static hold" in issue or "static present()" in issue for issue in all_issues):
        hints.append(
            "Add cue-paced motion to every beat (animate_flow, spotlight_sequence, "
            "highlight_code_lines, step_reveal, focus_zoom, dock_and_zoom, or cue_times=...) "
            "instead of static present() + hold() slides."
        )
    if any("step_reveal items count" in issue for issue in all_issues):
        hints.append(
            "Ensure step_reveal(items, cue_times) passes equal-length lists "
            "(one cue timestamp per item, e.g. resolve_cue_times(len(items), ...))."
        )
    if any("renders bare unstyled text" in issue for issue in all_issues):
        hints.append(
            "Wrap Beat 2+ text in a framed kit builder (barrier_split, feature_cards, "
            "architecture_dag, code_card, mini_bar_chart, dim_and_reveal_tex) or "
            "RoundedRectangle/SurroundingRectangle."
        )
    # Emit targeted 1-line hints covering every deterministic rule removed from prompt.md.
    joined_all = "\n".join(all_issues)
    if any(tok in joined_all for tok in ("ThreeDScene", "MultiCamera", "always_redraw")):
        hints.append(
            "Subclass Scene or MovingCameraScene only and animate via CameraStage "
            "(never ThreeDScene, MultiCamera, or always_redraw)."
        )
    if "VGroup" in joined_all:
        hints.append(
            "Replace VGroup(...) with Group(...) so mixed VMobject/SVGMobject/ImageMobject "
            "containers never crash."
        )
    if "Forbidden raw Text" in joined_all:
        hints.append(
            "Replace raw Text(...) with safe_text(strings.get('<key>'), "
            "layout=layout, font_profile=font)."
        )
    if "self.mobjects" in joined_all or "foreground_mobjects" in joined_all:
        hints.append(
            "Never pass self.mobjects into FadeOut(...) or unguarded self.play(*[...]); "
            "let stage.present(...) or stage.morph_beat(...) transition beats automatically."
        )
    if "self.play(" in joined_all and (
        "requires >=1 Animation" in joined_all or "passes no animations" in joined_all
    ):
        hints.append(
            "Pass at least one Manim Animation to self.play(...), or use self.wait(dt) / "
            "stage.hold_until(...)."
        )
    if "Hardcoded UI string" in joined_all:
        hints.append(
            "Remove hardcoded UI prose literals and fetch all visible text via "
            "strings.get('<key>')."
        )
        if "markup_highlight" in joined_all:
            hints.append(
                "Render LaTeX equations with dim_and_reveal_tex([r'...'], layout=layout, "
                "palette=...) or MathTex(r'...') instead of markup_highlight(...)."
            )
    if "callout_pointer duplicates" in joined_all:
        hints.append(
            "DELETE callout_pointer(...) from Beat 1 completely and use stage.focus_zoom(...) "
            "instead — never repeat Beat 1 keys or borrow a key from Beat 2."
        )
    if "barrier_split" in joined_all and "plain str" in joined_all:
        hints.append(
            "Pass plain strings.get('<key>') strings directly to barrier_split("
            "left_title, [strings.get(...)], right_title, [strings.get(...)]) — "
            "never wrap titles or items in markup_highlight or safe_text."
        )
    if "Missing stage.hold_until" in joined_all:
        hints.append(
            "Synchronize Beats 1..N-1 with stage.hold_until(clock.beat_end('<beat_id>')) "
            "and finish the final beat with stage.hold_until(clock.total_duration)."
        )
    if "architecture_dag edge references unknown" in joined_all:
        hints.append(
            "In architecture_dag([(node_id, label), ...], [(src_id, dst_id), ...]), pair short "
            "literal node_id keys like ('pool_w', strings.get('pool_w_title')) with non-blank "
            "labels and reference those exact same literal node_id strings in edges."
        )
    if "Wildcard import" in joined_all:
        hints.append(
            "Replace wildcard imports (`from manim import *`, `from lucidia_manim_kit import *`) "
            "with explicit named imports for every symbol you reference."
        )
    if "omits header=" in joined_all:
        hints.append(
            "Call stage.present(...) ONCE per beat (group multi-part visuals like "
            "Group(dag, math_tex) into a single present() call) and pass "
            "header=strings.get('<header_key>') on Beat 2+."
        )
    if "must not be blank" in joined_all:
        hints.append(
            "Every node/card label passed to architecture_dag or feature_cards must be a "
            "non-blank localized string via strings.get('<key>') (never '')."
        )
    if aspect_issues and expected_aspect is not None:
        hints.append(
            f'Pass aspect="{expected_aspect.value}" to load_scene_workspace(...) so '
            "CanvasLayout matches the target render resolution."
        )
    return hints


# Validate SceneCoder Python source against hard security guards and deterministic AST lint.
def check_scene_source(
    source_code: str,
    visual_style: sm.VisualStyle,
    allowed_string_keys: Sequence[str],
    *,
    expected_aspect: sm.AspectProfile | None = None,
) -> dict[str, Any]:
    """Run `validate_scene_source` and `lint_scene_candidate` without raising on violations.

    Args:
        source_code: Extracted candidate Python scene source code.
        visual_style: Target `VisualStyle` selecting static security/lint checks.
        allowed_string_keys: Permitted `strings.get(...)` keys from `LocalizedScriptPack`.
        expected_aspect: Optional blueprint `AspectProfile` checked against `load_scene_workspace`.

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
    aspect_issues = _collect_aspect_issues(source_code, visual_style, expected_aspect)
    harness_issues = _check_manim_harness_rules(source_code, visual_style)
    all_issues = list(dict.fromkeys((*rpt.issues, *aspect_issues, *harness_issues)))
    if all_issues:
        hints = _build_scene_lint_hints(
            source_code, rpt.issues, all_issues, aspect_issues, expected_aspect
        )
        return graceful_tool_error("LINT_FAILED", all_issues, hints)
    return {"ok": True}


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["check_scene_source", "extract_python_block"]
