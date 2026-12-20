"""Pure AST stage-lifecycle and hardcoded-prose linter (`scene_stage_lint`).

Enforces deterministic `< 2ms` Manim `BeatStage` and localization checks on
workspace-backed scenes without executing untrusted code or importing adapters.
"""

from __future__ import annotations

import ast
import re

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS

# Pictograph/emoji Unicode ranges dropped silently by Noto Sans.
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
_ARROW_CALLS = frozenset({"Arrow", "CurvedArrow", "DoubleArrow"})
_ARROW_KW_NAMES = frozenset({"start", "end", "start_point", "end_point"})

_KIT_SYMBOLS = frozenset(
    {
        "BeatStage",
        "CameraStage",
        "EDITORIAL_LIGHT",
        "LucidiaPalette",
        "STUDIO_DARK",
        "architecture_dag",
        "attribution_footer",
        "callout_pointer",
        "feature_cards",
        "load_scene_workspace",
        "lucide_icon",
        "markup_highlight",
        "resolve_palette",
        "safe_text",
    }
)
_STAGE_CLASSES = frozenset({"BeatStage", "CameraStage"})
_STAGE_MOTION_METHODS = frozenset(
    {
        "dock_and_zoom",
        "focus_zoom",
        "reveal_vdict_part",
        "spotlight",
        "step_reveal",
    }
)
_MANIM_MOTION_CALLS = frozenset({"Create", "GrowArrow", "LaggedStart", "Write"})
_STAGE_ACTION_METHODS = frozenset(
    {
        "dock_and_zoom",
        "focus_zoom",
        "hold",
        "hold_until",
        "present",
        "reveal_vdict_part",
        "spotlight",
        "step_reveal",
    }
)
# Constructor/kit names that return Manim mobjects rather than plain strings.
_MOBJECT_CALLS = frozenset(
    {
        "Circle",
        "Group",
        "MarkupText",
        "Rectangle",
        "RoundedRectangle",
        "Text",
        "VDict",
        "VGroup",
        "architecture_dag",
        "attribution_footer",
        "callout_pointer",
        "code_card",
        "dim_and_reveal_tex",
        "feature_cards",
        "lucide_icon",
        "markup_highlight",
        "safe_text",
    }
)


# Return True when `expr` calls a Manim or kit constructor returning a mobject.
def _is_mobject_call(expr: ast.AST, aliases: dict[str, str]) -> bool:
    """Return True if `expr` constructs a Manim mobject instead of a plain string."""
    if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Name):
        return False
    canon = aliases.get(expr.func.id, expr.func.id)
    return canon in _MOBJECT_CALLS


# Return True when `node` is a hardcoded prose string literal (>=4 chars with letters).
def _is_hardcoded_prose(node: ast.AST | None) -> bool:
    """Return True if `node` is a literal UI prose string bypassing `strings.get(...)`."""
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    stripped = node.value.strip()
    return len(stripped) >= 4 and any(ch.isalpha() for ch in stripped)


# Extract positional or keyword argument expression from an AST Call node.
def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    """Return positional argument `pos` or keyword argument `kw_name` if present."""
    if len(call.args) > pos:
        return call.args[pos]
    for kw in call.keywords:
        if kw.arg == kw_name:
            return kw.value
    return None


# Collect imported `lucidia_manim_kit` local aliases mapped to canonical symbol names.
def _collect_kit_aliases(tree: ast.Module) -> dict[str, str]:
    """Return `{local_name: canonical_kit_symbol}` for relevant kit imports."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "lucidia_manim_kit" or mod.startswith("lucidia_manim_kit."):
                for alias in node.names:
                    if alias.name in _KIT_SYMBOLS:
                        aliases[alias.asname or alias.name] = alias.name
    return aliases


# Track local variable names bound to `strings` and `BeatStage` instances.
def _collect_bindings(tree: ast.Module, aliases: dict[str, str]) -> tuple[set[str], set[str]]:
    """Return `(string_table_vars, stage_vars)` from workspace and BeatStage assigns."""
    string_vars: set[str] = set()
    stage_vars: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if not isinstance(node.value.func, ast.Name):
            continue
        canon = aliases.get(node.value.func.id)
        if canon == "load_scene_workspace" and len(node.targets) == 1:
            tgt = node.targets[0]
            if (
                isinstance(tgt, (ast.Tuple, ast.List))
                and len(tgt.elts) >= 3
                and isinstance(tgt.elts[2], ast.Name)
            ):
                string_vars.add(tgt.elts[2].id)
        elif canon in _STAGE_CLASSES:
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    stage_vars.add(tgt.id)
    return string_vars, stage_vars


# Return True when `expr` is a raw string literal or `<strings>.get(...)` call.
def _is_raw_text_expr(expr: ast.AST | None, string_vars: set[str]) -> bool:
    """Return True if `expr` evaluates directly to text instead of a Manim mobject."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return True
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "get"
        and isinstance(expr.func.value, ast.Name)
        and expr.func.value.id in string_vars
    )


# Check shape, types, duplicates, and hardcoded prose in `feature_cards` or `architecture_dag`.
def _check_pair_sequence(
    seq_node: ast.AST | None,
    canon: str,
    lineno: int,
    aliases: dict[str, str],
    issues: list[str],
) -> None:
    """Flag malformed items, mobject/non-str values, duplicates, and hardcoded prose."""
    if not isinstance(seq_node, (ast.List, ast.Tuple)):
        return
    # For architecture_dag, inspect ONLY label index 1 for prose so ASCII node_id stays allowed.
    prose_indices = (0, 1) if canon == "feature_cards" else (1,)
    for elt in seq_node.elts:
        if not isinstance(elt, (ast.List, ast.Tuple)) or len(elt.elts) != 2:
            issues.append(
                f"[L{lineno}] {canon}(...) items must be 2-tuples of strings "
                "(never raw strings or 3-tuples)."
            )
            continue
        for idx in (0, 1):
            item = elt.elts[idx]
            if _is_mobject_call(item, aliases):
                issues.append(
                    f"[L{lineno}] {canon}(...) expects plain str values "
                    "(e.g. strings.get('<key>')), not Manim mobjects."
                )
            elif isinstance(item, ast.Constant) and not isinstance(item.value, str):
                issues.append(
                    f"[L{lineno}] {canon}(...) items must be strings, "
                    f"not {type(item.value).__name__}."
                )
        for idx in prose_indices:
            if _is_hardcoded_prose(elt.elts[idx]):
                val = elt.elts[idx]
                assert isinstance(val, ast.Constant)
                issues.append(
                    f"[L{lineno}] Hardcoded UI string {val.value!r} in {canon}(...); "
                    "use strings.get('<key>')."
                )
        if canon == "feature_cards" and ast.dump(elt.elts[0]) == ast.dump(elt.elts[1]):
            issues.append(
                f"[L{lineno}] feature_cards(...) card title and body repeat the same value; "
                "use distinct keys/strings."
            )


# Validate `architecture_dag(..., edges=...)` entries are 2-tuples of node_id strings.
def _check_dag_edges(
    edges_node: ast.AST | None, lineno: int, aliases: dict[str, str], issues: list[str]
) -> None:
    """Flag non-2-tuple or non-string endpoints passed to `architecture_dag(..., edges=...)`."""
    if not isinstance(edges_node, (ast.List, ast.Tuple)):
        return
    for elt in edges_node.elts:
        if not isinstance(elt, (ast.List, ast.Tuple)) or len(elt.elts) != 2:
            issues.append(
                f"[L{lineno}] architecture_dag(..., edges=...) items must be 2-tuples of "
                "node_id strings."
            )
            continue
        for endpoint in elt.elts:
            if _is_mobject_call(endpoint, aliases) or (
                isinstance(endpoint, ast.Constant) and not isinstance(endpoint.value, str)
            ):
                issues.append(
                    f"[L{lineno}] architecture_dag(..., edges=...) endpoints must be "
                    "node_id strings."
                )


# Walk statements chronologically to reject trailing `stage.clear_beat()` in `construct()`.
def _check_trailing_clear_beat(tree: ast.Module, stage_vars: set[str], issues: list[str]) -> None:
    """Flag a `clear_beat()` appearing after the final `present`/`hold`/`spotlight` call."""
    if not stage_vars:
        return
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        for fn in cls.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if fn.name != "construct":
                continue
            last_action: tuple[str, int] | None = None
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in stage_vars
                ):
                    attr = node.func.attr
                    if attr == "clear_beat":
                        if last_action is None or node.lineno >= last_action[1]:
                            last_action = ("clear_beat", node.lineno)
                    elif attr in _STAGE_ACTION_METHODS and (
                        last_action is None or node.lineno >= last_action[1]
                    ):
                        last_action = (attr, node.lineno)
            if last_action is not None and last_action[0] == "clear_beat":
                issues.append(
                    f"[L{last_action[1]}] Do NOT call stage.clear_beat() at the end of "
                    "construct(); hold the final beat with stage.hold_until(clock.total_duration)."
                )


# Collect AST node ids of module/class/function docstrings so emoji lint ignores them.
def _collect_docstring_ids(tree: ast.Module) -> set[int]:
    """Return `id()` values of leading docstring literal nodes in `tree`."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            ids.add(id(node.body[0].value))
    return ids


# Check universal emoji-glyph and center-anchored arrow traps across all Manim scenes.
def _check_emoji_and_arrows(tree: ast.Module, issues: list[str]) -> None:
    """Flag emoji string literals and `Arrow`/`DoubleArrow` endpoints using `.get_center()`."""
    doc_ids = _collect_docstring_ids(tree)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
            and _EMOJI_RE.search(node.value)
        ):
            issues.append(
                f"[L{node.lineno}] Unicode emoji/pictograph glyph in string literal "
                "(Noto Sans drops emojis); use plain text or vector shapes "
                "(Circle, Line, RoundedRectangle)."
            )
        elif isinstance(node, ast.Call):
            fn_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            )
            if fn_name not in _ARROW_CALLS:
                continue
            endpoints = [
                *node.args[:2],
                *(k.value for k in node.keywords if k.arg in _ARROW_KW_NAMES),
            ]
            if any(
                isinstance(ep, ast.Call)
                and isinstance(ep.func, ast.Attribute)
                and ep.func.attr == "get_center"
                for ep in endpoints
            ):
                issues.append(
                    f"[L{node.lineno}] Do NOT connect Arrow/DoubleArrow to .get_center() "
                    "(clips label text); use architecture_dag(...) or edge anchors "
                    "(.get_right()/.get_left()/.get_top()/.get_bottom()) with buff=0.18."
                )


# Public entry point invoked by `src.studio.scene_linter.lint_scene_candidate`.
def lint_stage_and_i18n(tree: ast.Module) -> list[str]:
    """Run deterministic BeatStage lifecycle and hardcoded-UI-prose AST checks.

    Args:
        tree: Parsed `ast.Module` of candidate Manim scene source code.

    Returns:
        List of `[L<n>]` diagnostic strings, empty when all checks pass.
    """
    issues: list[str] = []
    # Run universal emoji and arrow-anchor checks even without load_scene_workspace.
    _check_emoji_and_arrows(tree, issues)
    aliases = _collect_kit_aliases(tree)
    # Statically reject invented lucide_icon("...") names before Manim launches.
    valid_icons_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            canon = aliases.get(node.func.id)
            if canon == "lucide_icon":
                name_arg = _call_arg(node, 0, "name")
                if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
                    icon_key = name_arg.value.strip().lower().replace("-", "_")
                    if icon_key not in SUPPORTED_LUCIDE_ICONS:
                        issues.append(
                            f"[L{node.lineno}] Unknown Lucide icon {name_arg.value!r}; "
                            f"valid icons are: {valid_icons_csv}."
                        )
            elif canon in _STAGE_CLASSES:
                attr_arg = next(
                    (kw.value for kw in node.keywords if kw.arg == "attribution_text"), None
                )
                if (
                    isinstance(attr_arg, ast.Name)
                    and aliases.get(attr_arg.id) == "attribution_footer"
                ):
                    issues.append(
                        f"[L{node.lineno}] Do NOT pass the attribution_footer function object "
                        "to attribution_text=...; pass the exact string from the prompt JSON "
                        "'attribution_footer' field instead."
                    )
    if "load_scene_workspace" not in aliases.values():
        return issues
    string_vars, stage_vars = _collect_bindings(tree, aliases)
    # Check whether BeatStage/CameraStage is instantiated anywhere to guard duplicate footers.
    uses_beat_stage = bool(stage_vars) or any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and aliases.get(n.func.id) in _STAGE_CLASSES
        for n in ast.walk(tree)
    )

    present_count = 0
    last_present_line = 1
    motion_count = 0

    for node in ast.walk(tree):
        # Reject `with stage.present(...):` context-manager misuse.
        if isinstance(node, ast.With):
            for item in node.items:
                ctx = item.context_expr
                if (
                    isinstance(ctx, ast.Call)
                    and isinstance(ctx.func, ast.Attribute)
                    and ctx.func.attr == "present"
                    and isinstance(ctx.func.value, ast.Name)
                    and ctx.func.value.id in stage_vars
                ):
                    issues.append(
                        f"[L{node.lineno}] Do NOT use 'with stage.present(...)'; "
                        "call stage.present(mobject) directly."
                    )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                # Validate stage.present(content, header=...) argument types and i18n.
                if node.func.value.id in stage_vars and node.func.attr == "present":
                    present_count += 1
                    last_present_line = max(last_present_line, node.lineno)
                    # Count progressive word-timed CameraStage.present(..., cue_times=...) motion.
                    cue_kw = next((kw for kw in node.keywords if kw.arg == "cue_times"), None)
                    if cue_kw is not None and not (
                        isinstance(cue_kw.value, ast.Constant) and cue_kw.value.value is None
                    ):
                        motion_count += 1
                    content_arg = _call_arg(node, 0, "content")
                    if _is_raw_text_expr(content_arg, string_vars):
                        issues.append(
                            f"[L{node.lineno}] stage.present(content) requires a Manim mobject, "
                            "not a raw string or strings.get(...)."
                        )
                    hdr_arg = _call_arg(node, 1, "header")
                    if _is_hardcoded_prose(hdr_arg):
                        assert isinstance(hdr_arg, ast.Constant)
                        issues.append(
                            f"[L{node.lineno}] Hardcoded UI string {hdr_arg.value!r} in "
                            "stage.present(header=...); use strings.get('<key>')."
                        )
                elif (
                    node.func.value.id in stage_vars and node.func.attr in _STAGE_MOTION_METHODS
                ) or node.func.attr in _MANIM_MOTION_CALLS:
                    motion_count += 1
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr in _MANIM_MOTION_CALLS:
                    motion_count += 1
            elif isinstance(node.func, ast.Name):
                if node.func.id in _MANIM_MOTION_CALLS:
                    motion_count += 1
                canon = aliases.get(node.func.id)
                if canon == "attribution_footer" and uses_beat_stage:
                    issues.append(
                        f"[L{node.lineno}] Do NOT call attribution_footer(...) manually when "
                        "using BeatStage (BeatStage already pins the persistent footer)."
                    )
                elif canon == "safe_text":
                    txt_arg = _call_arg(node, 0, "text")
                    if _is_hardcoded_prose(txt_arg):
                        assert isinstance(txt_arg, ast.Constant)
                        issues.append(
                            f"[L{node.lineno}] Hardcoded UI string {txt_arg.value!r} in "
                            "safe_text(...); use strings.get('<key>')."
                        )
                elif canon == "markup_highlight":
                    txt_arg = _call_arg(node, 0, "markup_text")
                    if _is_hardcoded_prose(txt_arg):
                        assert isinstance(txt_arg, ast.Constant)
                        issues.append(
                            f"[L{node.lineno}] Hardcoded UI string {txt_arg.value!r} in "
                            "markup_highlight(...); use strings.get('<key>')."
                        )
                elif canon == "callout_pointer":
                    lbl_arg = _call_arg(node, 1, "label")
                    if _is_hardcoded_prose(lbl_arg):
                        assert isinstance(lbl_arg, ast.Constant)
                        issues.append(
                            f"[L{node.lineno}] Hardcoded UI string {lbl_arg.value!r} in "
                            "callout_pointer(...); use strings.get('<key>')."
                        )
                elif canon in {"feature_cards", "architecture_dag"}:
                    kw = "cards" if canon == "feature_cards" else "nodes"
                    _check_pair_sequence(
                        _call_arg(node, 0, kw), canon, node.lineno, aliases, issues
                    )
                    if canon == "architecture_dag":
                        _check_dag_edges(_call_arg(node, 1, "edges"), node.lineno, aliases, issues)

    # Reject multi-beat scenes that only present() and hold() without real motion.
    if uses_beat_stage and present_count >= 2 and motion_count == 0:
        issues.append(
            f"[L{last_present_line}] Multi-beat scene uses only static present() + "
            "hold/hold_until() slides; add real motion (step_reveal, focus_zoom, "
            "dock_and_zoom, spotlight, reveal_vdict_part, or Create/Write)."
        )

    _check_trailing_clear_beat(tree, stage_vars, issues)
    return issues


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["lint_stage_and_i18n"]
