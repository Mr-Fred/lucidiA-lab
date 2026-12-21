"""Pure AST contract checks for icons, DAG helpers, cue counts, and prose vars.

Keeps `scene_stage_lint.py` well under the 700-LOC hard split threshold by
isolating additional `< 2ms` static scene contract validations in one pure module.
"""

from __future__ import annotations

import ast
import re

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS

# Snake-case key identifiers, hex colors, URLs, and short tags are not UI prose.
_KEY_OR_ID_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_NON_PROSE_VAR_RE = re.compile(
    r"(?:attribution|footer|icon|palette|color|direction|aspect|locale|code|snippet|tex|path|url|id$)",
    re.IGNORECASE,
)
_BANNED_DAG_METHODS = frozenset({"get_node", "get_edge_center"})
_BARRIER_ICON_KWS = ("left_icon", "right_icon")
_BARRIER_TEXT_ARGS: tuple[tuple[int, str], ...] = (
    (0, "left_title"),
    (1, "left_body"),
    (2, "right_title"),
    (3, "right_body"),
)
_DIRECT_TEXT_ARG_MAP: dict[str, tuple[tuple[int, str], ...]] = {
    "safe_text": ((0, "text"),),
    "markup_highlight": ((0, "markup_text"),),
    "callout_pointer": ((1, "label"),),
    "barrier_split": _BARRIER_TEXT_ARGS,
    "feature_cards": ((0, "cards"),),
    "architecture_dag": ((0, "nodes"),),
    "mini_bar_chart": ((0, "items"), (0, "bars")),
}


# Extract positional or keyword argument expression from an AST Call node.
def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    """Return positional argument `pos` or keyword argument `kw_name` if present."""
    if pos >= 0 and len(call.args) > pos:
        return call.args[pos]
    for kw in call.keywords:
        if kw.arg == kw_name:
            return kw.value
    return None


# Decide whether a string constant looks like hardcoded UI prose instead of a key/token.
def _looks_like_prose(value: str) -> bool:
    """Return True when `value` resembles human UI text bypassing `strings.get(...)`."""
    stripped = value.strip()
    if len(stripped) < 4 or not any(ch.isalpha() for ch in stripped):
        return False
    if _HEX_COLOR_RE.fullmatch(stripped) or stripped.startswith(("http://", "https://")):
        return False
    if "CC-BY" in stripped.upper():
        return False
    # Single lowercase snake_case/dotted identifier tokens are keys or icon names, not prose.
    return not (" " not in stripped and _KEY_OR_ID_RE.fullmatch(stripped))


# Return True when an AST expression is a prose string or sequence containing one.
def _expr_has_prose_literal(expr: ast.AST) -> bool:
    """Return True for a prose literal or a list/tuple containing prose literals."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return _looks_like_prose(expr.value)
    if isinstance(expr, (ast.List, ast.Tuple)):
        return any(_expr_has_prose_literal(elt) for elt in expr.elts)
    return False


# Resolve literal list/tuple length directly or via same-function variable binding.
def _static_seq_len(expr: ast.AST | None, seq_lens: dict[str, int]) -> int | None:
    """Return concrete element count for a list/tuple literal or bound variable."""
    if expr is None:
        return None
    if isinstance(expr, (ast.List, ast.Tuple)):
        return len(expr.elts)
    if isinstance(expr, ast.Name):
        return seq_lens.get(expr.id)
    return None


# Validate `barrier_split(left_icon=..., right_icon=...)` against valid Lucide names.
def _check_barrier_icons(
    node: ast.Call, aliases: dict[str, str], valid_csv: str, issues: list[str]
) -> None:
    """Reject unknown Lucide icon string literals passed to `barrier_split(...)`."""
    if not isinstance(node.func, ast.Name) or aliases.get(node.func.id) != "barrier_split":
        return
    for kw in node.keywords:
        if kw.arg not in _BARRIER_ICON_KWS:
            continue
        if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            icon_key = kw.value.value.strip().lower().replace("-", "_")
            if icon_key not in SUPPORTED_LUCIDE_ICONS:
                issues.append(
                    f"[L{node.lineno}] Unknown Lucide icon {kw.value.value!r} in "
                    f"barrier_split({kw.arg}=...); valid icons are: {valid_csv}."
                )


# Reject nonexistent DAG helper method calls and mismatched step_reveal literal lengths.
def _check_dag_methods_and_step_lengths(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    stage_vars: set[str],
    issues: list[str],
) -> None:
    """Check banned DAG methods and static `step_reveal` item/cue length parity."""
    # Gather static list/tuple lengths bound inside this function scope.
    seq_lens: dict[str, int] = {}
    for stmt in ast.walk(fn_node):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            if isinstance(tgt, ast.Name):
                if isinstance(stmt.value, (ast.List, ast.Tuple)):
                    seq_lens[tgt.id] = len(stmt.value.elts)
                else:
                    seq_lens.pop(tgt.id, None)

    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        if attr in _BANNED_DAG_METHODS:
            issues.append(
                f"[L{node.lineno}] Do NOT call .{attr}() (not available on lucidia_manim_kit "
                "DAGs); use stage.animate_flow(dag, cue_times=...), stage.focus_zoom(dag), "
                "or callout_pointer(dag, ...)."
            )
            continue
        is_stg = isinstance(node.func.value, ast.Name) and node.func.value.id in stage_vars
        if is_stg and attr == "step_reveal":
            items_len = _static_seq_len(_call_arg(node, 0, "items"), seq_lens)
            cues_len = _static_seq_len(_call_arg(node, 1, "cue_times"), seq_lens)
            if items_len is not None and cues_len is not None and items_len != cues_len:
                issues.append(
                    f"[L{node.lineno}] step_reveal items count ({items_len}) does not match "
                    f"cue_times count ({cues_len}); pass exactly one cue timestamp per item."
                )


# Flag local prose-literal variables passed into UI builders or stage headers.
def _check_prose_vars_in_fn(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, str],
    stage_vars: set[str],
    issues: list[str],
) -> None:
    """Detect local variables holding hardcoded prose literals passed to UI builders."""
    prose_vars: set[str] = set()
    # Walk statements in order so reassignment from strings.get(...) clears the taint.
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if not isinstance(tgt, ast.Name) or _NON_PROSE_VAR_RE.search(tgt.id):
                continue
            if _expr_has_prose_literal(node.value):
                prose_vars.add(tgt.id)
            else:
                prose_vars.discard(tgt.id)
    if not prose_vars:
        return

    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call):
            continue
        checks: list[tuple[ast.AST | None, str]] = []
        if isinstance(node.func, ast.Name):
            canon = aliases.get(node.func.id)
            if canon in _DIRECT_TEXT_ARG_MAP:
                for pos, kw_name in _DIRECT_TEXT_ARG_MAP[canon]:
                    checks.append((_call_arg(node, pos, kw_name), f"{canon}({kw_name}=...)"))
        elif (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in stage_vars
        ):
            if node.func.attr == "present":
                checks.append((_call_arg(node, 1, "header"), "stage.present(header=...)"))
            elif node.func.attr == "morph_beat":
                checks.append((_call_arg(node, 2, "header"), "stage.morph_beat(header=...)"))
        for arg, ctx in checks:
            if isinstance(arg, ast.Name) and arg.id in prose_vars:
                issues.append(
                    f"[L{node.lineno}] Hardcoded UI string via variable {arg.id!r} in {ctx}; "
                    "use strings.get('<key>') instead."
                )


# Public entry point invoked by `src.studio.scene_stage_lint.lint_stage_and_i18n`.
def lint_scene_contracts(
    tree: ast.Module,
    aliases: dict[str, str],
    stage_vars: set[str],
    *,
    has_ws: bool,
) -> list[str]:
    """Run extended static contract lints for icons, DAG methods, cue parity, and prose vars.

    Args:
        tree: Parsed `ast.Module` of candidate Manim scene source code.
        aliases: Mapping of local imported names to canonical `lucidia_manim_kit` symbols.
        stage_vars: Set of local variable names bound to `BeatStage`/`CameraStage`.
        has_ws: Whether `load_scene_workspace` is imported by the scene.

    Returns:
        List of `[L<n>]` diagnostic strings, empty when all checks pass.
    """
    issues: list[str] = []
    valid_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    # Run barrier_split icon validation universally even without load_scene_workspace.
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            _check_barrier_icons(node, aliases, valid_csv, issues)

    for fn_node in ast.walk(tree):
        if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _check_dag_methods_and_step_lengths(fn_node, stage_vars, issues)
            if has_ws:
                _check_prose_vars_in_fn(fn_node, aliases, stage_vars, issues)
    return issues


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["lint_scene_contracts"]
