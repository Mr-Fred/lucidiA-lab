"""Pure AST stage-lifecycle and hardcoded-prose linter (`scene_stage_lint`).

Enforces deterministic `< 2ms` Manim `BeatStage` and localization checks on
workspace-backed scenes without executing untrusted code or importing adapters.
"""

from __future__ import annotations

import ast

_KIT_SYMBOLS = frozenset(
    {
        "BeatStage",
        "architecture_dag",
        "attribution_footer",
        "feature_cards",
        "load_scene_workspace",
        "safe_text",
    }
)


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
        elif canon == "BeatStage":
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


# Check hardcoded literal prose inside `feature_cards` or `architecture_dag` sequences.
def _check_pair_sequence(
    seq_node: ast.AST | None, canon: str, lineno: int, issues: list[str]
) -> None:
    """Flag hardcoded prose in `(title, body)` cards or `(node_id, label)` DAG nodes."""
    if not isinstance(seq_node, (ast.List, ast.Tuple)):
        return
    # For architecture_dag, inspect ONLY label index 1 so ASCII node_id stays allowed.
    indices = (0, 1) if canon == "feature_cards" else (1,)
    for elt in seq_node.elts:
        if not isinstance(elt, (ast.List, ast.Tuple)) or len(elt.elts) < 2:
            continue
        for idx in indices:
            if _is_hardcoded_prose(elt.elts[idx]):
                val = elt.elts[idx]
                assert isinstance(val, ast.Constant)
                issues.append(
                    f"[L{lineno}] Hardcoded UI string {val.value!r} in {canon}(...); "
                    "use strings.get('<key>')."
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
                    elif attr in {"present", "hold", "spotlight"} and (
                        last_action is None or node.lineno >= last_action[1]
                    ):
                        last_action = (attr, node.lineno)
            if last_action is not None and last_action[0] == "clear_beat":
                issues.append(
                    f"[L{last_action[1]}] Do NOT call stage.clear_beat() at the end of "
                    "construct(); hold the final beat through clock.spend_remaining()."
                )


# Public entry point invoked by `src.studio.scene_linter.lint_scene_candidate`.
def lint_stage_and_i18n(tree: ast.Module) -> list[str]:
    """Run deterministic BeatStage lifecycle and hardcoded-UI-prose AST checks.

    Args:
        tree: Parsed `ast.Module` of candidate Manim scene source code.

    Returns:
        List of `[L<n>]` diagnostic strings, empty when all checks pass.
    """
    aliases = _collect_kit_aliases(tree)
    if "load_scene_workspace" not in aliases.values():
        return []
    string_vars, stage_vars = _collect_bindings(tree, aliases)
    issues: list[str] = []
    # Check whether BeatStage is instantiated anywhere to guard duplicate footers.
    uses_beat_stage = bool(stage_vars) or any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and aliases.get(n.func.id) == "BeatStage"
        for n in ast.walk(tree)
    )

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
            elif isinstance(node.func, ast.Name):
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
                elif canon in {"feature_cards", "architecture_dag"}:
                    kw = "cards" if canon == "feature_cards" else "nodes"
                    _check_pair_sequence(_call_arg(node, 0, kw), canon, node.lineno, issues)

    _check_trailing_clear_beat(tree, stage_vars, issues)
    return issues


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["lint_stage_and_i18n"]
