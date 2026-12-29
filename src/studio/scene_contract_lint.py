"""Pure AST contract checks for icons, DAG helpers, cue counts, arrows, and prose vars.

Keeps `scene_stage_lint.py` and `scene_richness_lint.py` concise and well under
the 700-LOC hard split threshold by grouping static contract checks in one module.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS
from src.studio.scene_richness_lint import check_scene_richness_and_motion

# Snake-case key identifiers, hex colors, URLs, and short tags are not UI prose.
_KEY_OR_ID_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_NON_PROSE_VAR_RE = re.compile(
    r"(?:attribution|footer|icon|palette|color|direction|aspect|locale|code|snippet|tex|path|url|id$)",
    re.IGNORECASE,
)
# Pictograph/emoji Unicode ranges dropped silently by Noto Sans.
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
_ARROW_CALLS = frozenset({"Arrow", "CurvedArrow", "DoubleArrow"})
_ARROW_KW_NAMES = frozenset({"start", "end", "start_point", "end_point"})
_STAGE_CLASSES = frozenset({"BeatStage", "CameraStage"})
_STAGE_ACTION_METHODS = frozenset(
    {
        "animate_flow",
        "dock_and_zoom",
        "focus_zoom",
        "highlight_code_lines",
        "hold",
        "hold_until",
        "morph_beat",
        "present",
        "present_with_media",
        "reveal_vdict_part",
        "spotlight",
        "spotlight_sequence",
        "step_reveal",
    }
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
_MOBJECT_BUILDERS = frozenset(
    {
        "Circle",
        "Group",
        "ImageMobject",
        "MarkupText",
        "MathTex",
        "Rectangle",
        "RoundedRectangle",
        "Text",
        "VDict",
        "VGroup",
        "architecture_dag",
        "attribution_footer",
        "barrier_split",
        "callout_pointer",
        "code_card",
        "dim_and_reveal_tex",
        "feature_cards",
        "framed_media_card",
        "lucide_icon",
        "markup_highlight",
        "media_backdrop_layer",
        "mini_bar_chart",
        "safe_text",
    }
)
type _FnNode = ast.FunctionDef | ast.AsyncFunctionDef


# Return identifier name for `Name` or `'self.<attr>'` for `self` attribute access.
def _target_key(node: ast.AST | None) -> str | None:
    """Return `'self.<attr>'` for `self` attribute access or identifier name for `Name`."""
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    ):
        return f"self.{node.attr}"
    return None


# Extract positional or keyword argument expression from an AST Call node.
def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    """Return positional argument `pos` or keyword argument `kw_name` if present."""
    if pos >= 0 and len(call.args) > pos:
        return call.args[pos]
    for kw in call.keywords:
        if kw.arg == kw_name:
            return kw.value
    return None


# Return canonical kit/Manim symbol name for a call expression when directly resolvable.
def _call_canon(call: ast.Call, aliases: dict[str, str]) -> str:
    """Return canonical imported kit symbol or bare callable name for `call`."""
    if isinstance(call.func, ast.Name):
        return aliases.get(call.func.id, call.func.id)
    return ""


# Check universal emoji-glyph and center-anchored arrow traps across all Manim scenes.
def _check_emoji_and_arrows(tree: ast.Module, issues: list[str]) -> None:
    """Flag emoji string literals and `Arrow`/`DoubleArrow` endpoints using `.get_center()`."""
    doc_ids = {
        id(e.value)
        for n in ast.walk(tree)
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and n.body
        and isinstance(e := n.body[0], ast.Expr)
        and isinstance(e.value, ast.Constant)
        and isinstance(e.value.value, str)
    }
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
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", "")) in _ARROW_CALLS
        ):
            eps = [*node.args[:2], *(k.value for k in node.keywords if k.arg in _ARROW_KW_NAMES)]
            if any(
                isinstance(ep, ast.Call) and getattr(ep.func, "attr", "") == "get_center"
                for ep in eps
            ):
                issues.append(
                    f"[L{node.lineno}] Do NOT connect Arrow/DoubleArrow to .get_center() "
                    "(clips label text); use architecture_dag(...) or edge anchors "
                    "(.get_right()/.get_left()/.get_top()/.get_bottom()) with buff=0.18."
                )


def _last_stage_action(
    stmts: Sequence[ast.stmt],
    methods: dict[str, _FnNode],
    stg_set: set[str],
    visited: frozenset[str],
    scoped_stg: Mapping[int, set[str]] | None,
) -> tuple[str, int] | None:
    """Return final `(attr, lineno)` stage action across `stmts` and `self._helper` calls."""
    last_act: tuple[str, int] | None = None
    for stmt in stmts:
        if isinstance(stmt, (*((ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)),)):
            continue
        if any(hasattr(stmt, f) for f in ("body", "orelse", "finalbody", "handlers")):
            subs = [getattr(stmt, f, ()) for f in ("body", "orelse", "finalbody")]
            subs.extend(h.body for h in getattr(stmt, "handlers", ()))
            for sub in subs:
                if sub and (act := _last_stage_action(sub, methods, stg_set, visited, scoped_stg)):
                    last_act = act
            continue
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call) or not isinstance(fn := node.func, ast.Attribute):
                continue
            rk, attr = _target_key(fn.value) or "", fn.attr
            # Follow `self.<helper>()` chronologically with a cycle guard.
            if rk == "self" and attr in methods and attr != "construct" and attr not in visited:
                hfn = methods[attr]
                ps = [a.arg for a in (*hfn.args.posonlyargs, *hfn.args.args) if a.arg != "self"]
                cstg = {k for k in stg_set if k.startswith("self.")} | set(
                    scoped_stg.get(id(hfn), ()) if scoped_stg else ()
                )
                kws = [(kw.arg, kw.value) for kw in node.keywords if kw.arg]
                cstg.update(
                    p
                    for p, a in [*zip(ps, node.args, strict=False), *kws]
                    if _target_key(a) in stg_set
                )
                if act := _last_stage_action(hfn.body, methods, cstg, visited | {attr}, scoped_stg):
                    last_act = act
            elif rk in stg_set and (attr == "clear_beat" or attr in _STAGE_ACTION_METHODS):
                last_act = (attr, node.lineno)
    return last_act


# Walk statements chronologically to reject trailing `stage.clear_beat()` in `construct()`.
def _check_trailing_clear_beat(
    tree: ast.Module,
    stage_vars: set[str],
    issues: list[str],
    *,
    scoped_stage_vars: Mapping[int, set[str]] | None = None,
) -> None:
    """Flag a `clear_beat()` appearing as the final stage action in `construct()`."""
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        methods: dict[str, _FnNode] = {
            f.name: f for f in cls.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if (cfn := methods.get("construct")) is None:
            continue
        cls_stage = set(
            scoped_stage_vars.get(id(cfn), stage_vars) if scoped_stage_vars else stage_vars
        )
        if not cls_stage:
            continue
        last_act = _last_stage_action(
            cfn.body, methods, cls_stage, frozenset({"construct"}), scoped_stage_vars
        )
        if last_act is not None and last_act[0] == "clear_beat":
            issues.append(
                f"[L{last_act[1]}] Do NOT call stage.clear_beat() at the end of "
                "construct(); hold the final beat with stage.hold_until(clock.total_duration)."
            )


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
    if (key := _target_key(expr)) is not None:
        return seq_lens.get(key)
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
    fn_node: _FnNode,
    stage_vars: set[str],
    issues: list[str],
) -> None:
    """Check banned DAG methods and static `step_reveal` item/cue length parity."""
    # Gather static list/tuple lengths bound inside this function scope.
    seq_lens: dict[str, int] = {}
    for stmt in ast.walk(fn_node):
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and (key := _target_key(stmt.targets[0])) is not None
        ):
            if isinstance(stmt.value, (ast.List, ast.Tuple)):
                seq_lens[key] = len(stmt.value.elts)
            else:
                seq_lens.pop(key, None)

    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        # Reject deprecated DAG helper methods and verify step_reveal item/cue parity.
        if attr in _BANNED_DAG_METHODS:
            issues.append(
                f"[L{node.lineno}] Do NOT call .{attr}() (not available on lucidia_manim_kit "
                "DAGs); use stage.animate_flow(dag, cue_times=...), stage.focus_zoom(dag), "
                "or callout_pointer(dag, ...)."
            )
            continue
        is_stg = (_target_key(node.func.value) or "") in stage_vars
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
    fn_node: _FnNode,
    aliases: dict[str, str],
    stage_vars: set[str],
    issues: list[str],
) -> None:
    """Detect local variables holding hardcoded prose literals passed to UI builders."""
    prose_vars: set[str] = set()
    # Walk statements in order so reassignment from strings.get(...) clears the taint.
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            if (key := _target_key(node.targets[0])) is None:
                continue
            if _NON_PROSE_VAR_RE.search(key.split(".")[-1]):
                continue
            if _expr_has_prose_literal(node.value):
                prose_vars.add(key)
            else:
                prose_vars.discard(key)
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
            and (_target_key(node.func.value) or "") in stage_vars
        ):
            if node.func.attr == "present":
                checks.append((_call_arg(node, 1, "header"), "stage.present(header=...)"))
            elif node.func.attr == "morph_beat":
                checks.append((_call_arg(node, 2, "header"), "stage.morph_beat(header=...)"))
        for arg, ctx in checks:
            if (arg_key := _target_key(arg)) is not None and arg_key in prose_vars:
                issues.append(
                    f"[L{node.lineno}] Hardcoded UI string via variable {arg_key!r} in {ctx}; "
                    "use strings.get('<key>') instead."
                )


# Collect string-table keys (`strings.get`/`strings[...]`) and literals for duplicate checks.
def _extract_text_tokens(
    expr: ast.AST | None, str_vars: dict[str, set[tuple[str, str]]]
) -> set[tuple[str, str]]:
    """Extract normalized `('key', k)` and `('lit', text)` tokens from `expr`."""
    tokens: set[tuple[str, str]] = set()
    if expr is None:
        return tokens
    for sub in ast.walk(expr):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "get"
            and sub.args
            and isinstance(sub.args[0], ast.Constant)
            and isinstance(sub.args[0].value, str)
            and (key := sub.args[0].value.strip())
        ) or (
            isinstance(sub, ast.Subscript)
            and isinstance(sub.slice, ast.Constant)
            and isinstance(sub.slice.value, str)
            and (key := sub.slice.value.strip())
        ):
            tokens.add(("key", key))
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            norm = " ".join(sub.value.split()).casefold()
            if len(norm) >= 2 and any(ch.isalnum() for ch in norm):
                tokens.add(("lit", norm))
        elif (tkey := _target_key(sub)) is not None and tkey in str_vars:
            tokens.update(str_vars[tkey])
    return tokens


# Reject barrier_split calls where a zone title repeats its own item or the opposite title.
def _check_barrier_side_duplicates(
    fn_node: _FnNode,
    aliases: dict[str, str],
    issues: list[str],
) -> None:
    """Detect duplicate keys or literals across `barrier_split` titles and side items."""
    str_vars: dict[str, set[tuple[str, str]]] = {}
    for stmt in ast.walk(fn_node):
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and (key := _target_key(stmt.targets[0])) is not None
        ):
            str_vars[key] = _extract_text_tokens(stmt.value, str_vars)
    # Inspect every barrier_split call in this function scope.
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call) or _call_canon(node, aliases) != "barrier_split":
            continue
        lt = _extract_text_tokens(_call_arg(node, 0, "left_title"), str_vars)
        li = _extract_text_tokens(_call_arg(node, 1, "left_items"), str_vars)
        rt = _extract_text_tokens(_call_arg(node, 2, "right_title"), str_vars)
        ri = _extract_text_tokens(_call_arg(node, 3, "right_items"), str_vars)
        checks = (
            (
                lt & li,
                "left_title and left_items repeat identical text/key",
                "assign distinct string_keys to each side's title and bullet items.",
            ),
            (
                rt & ri,
                "right_title and right_items repeat identical text/key",
                "assign distinct string_keys to each side's title and bullet items.",
            ),
            (
                lt & rt,
                "left_title and right_title repeat identical text/key",
                "give each side a distinct title.",
            ),
        )
        for overlap, desc, hint in checks:
            if overlap:
                dup_fmt = ", ".join(
                    f"strings.get({v!r})" if kind == "key" else repr(v)
                    for kind, v in sorted(overlap)
                )
                issues.append(f"[L{node.lineno}] barrier_split {desc} ({dup_fmt}); {hint}")


# Check whether an AST expression is a string literal, .get("key"), or ["key"] lookup.
def _is_str_expr(expr: ast.AST | None) -> bool:
    """Return True for a string literal or `.get("key")` / `["key"]` string-table lookup."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "get"
        and bool(expr.args)
        and isinstance(expr.args[0], ast.Constant)
        and isinstance(expr.args[0].value, str)
    ):
        return True
    return (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.slice, ast.Constant)
        and isinstance(expr.slice.value, str)
    )


# Reject mobjects passed where kit builders require plain strings or numeric bar values.
def _check_kit_arg_types(
    fn_node: _FnNode,
    aliases: dict[str, str],
    issues: list[str],
) -> None:
    """Catch recurring mobject/string type mismatches in kit builder calls."""
    # Track local variables directly bound to mobject constructors or kit builders.
    mob_vars: set[str] = set()
    for stmt in ast.walk(fn_node):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            if (key := _target_key(stmt.targets[0])) is None:
                continue
            val = stmt.value
            canon = _call_canon(val, aliases) if isinstance(val, ast.Call) else ""
            if canon in _MOBJECT_BUILDERS:
                mob_vars.add(key)
            else:
                mob_vars.discard(key)

    def _is_mob(expr: ast.AST | None) -> bool:
        """Return True when `expr` references a known mobject variable or builder call."""
        if (ekey := _target_key(expr)) is not None:
            return ekey in mob_vars
        if isinstance(expr, ast.Call):
            return _call_canon(expr, aliases) in _MOBJECT_BUILDERS
        return False

    # Inspect callout_pointer, barrier_split, and mini_bar_chart argument types statically.
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call):
            continue
        canon = _call_canon(node, aliases)
        # 1. callout_pointer expects a plain str label, never a Text/Group mobject.
        if canon == "callout_pointer":
            if _is_mob(_call_arg(node, 1, "label")):
                issues.append(
                    f"[L{node.lineno}] callout_pointer(..., label=...) requires a plain str "
                    "(e.g. strings.get('<key>')), not a mobject/Text/Group."
                )
        # 2. barrier_split titles and item lists expect plain strings, never mobjects.
        elif canon == "barrier_split":
            if _is_mob(_call_arg(node, 0, "left_title")) or _is_mob(
                _call_arg(node, 2, "right_title")
            ):
                issues.append(
                    f"[L{node.lineno}] barrier_split titles must be plain str "
                    "(strings.get('<key>')), not mobjects."
                )
            for pos, kw in ((1, "left_items"), (3, "right_items")):
                arg = _call_arg(node, pos, kw)
                bad_seq = isinstance(arg, (ast.List, ast.Tuple)) and any(
                    _is_mob(elt) for elt in arg.elts
                )
                if _is_mob(arg) or bad_seq:
                    issues.append(
                        f"[L{node.lineno}] barrier_split left_items/right_items must be "
                        "sequences of plain str ([strings.get('<key>')]), not mobjects."
                    )
                    break
        # 2b. feature_cards/architecture_dag expect plain strings, never mobject variables.
        elif canon in {"feature_cards", "architecture_dag"}:
            seq_arg = _call_arg(node, 0, "cards" if canon == "feature_cards" else "nodes")
            if isinstance(seq_arg, (ast.List, ast.Tuple)):
                has_mob = any(
                    _is_mob(part)
                    for elt in seq_arg.elts
                    for part in (elt.elts if isinstance(elt, (ast.List, ast.Tuple)) else (elt,))
                )
                if has_mob:
                    issues.append(
                        f"[L{node.lineno}] {canon}(...) expects plain str values "
                        "(strings.get('<key>')), not mobject variables."
                    )
        # 3. mini_bar_chart bar values must be numeric, never strings or mobjects.
        elif canon == "mini_bar_chart":
            bars_arg = _call_arg(node, 0, "bars")
            if isinstance(bars_arg, (ast.List, ast.Tuple)):
                for elt in bars_arg.elts:
                    if (
                        isinstance(elt, (ast.List, ast.Tuple))
                        and len(elt.elts) >= 2
                        and (_is_str_expr(elt.elts[1]) or _is_mob(elt.elts[1]))
                    ):
                        issues.append(
                            f"[L{node.lineno}] mini_bar_chart(bars=...) requires numeric "
                            "(label, float) pairs (e.g. (strings.get('k'), 4.5)), "
                            "not string/mobject values."
                        )
                        break


# Propagate `string_vars` and `stage_vars` transitively across `self.<helper>` call chains.
def propagate_helper_bindings(
    methods: dict[str, _FnNode], aliases: dict[str, str], fn_b: dict[int, tuple[set[str], set[str]]]
) -> None:
    """Propagate string/stage bindings from callers to `self.<helper>` parameters transitively.

    Args:
        methods: Mapping of scene method names to parsed function AST nodes.
        aliases: Mapping of local imported names to canonical `lucidia_manim_kit` symbols.
        fn_b: Per-function `id(fn) -> (string_vars, stage_vars)` binding map updated in place.
    """
    q: list[str] = [n for n in ("setup", "construct") if n in methods]
    q.extend(n for n in methods if n not in q)
    while q:
        m_str, m_stg = fn_b[id(mfn := methods[q.pop(0)])]
        for node in ast.walk(mfn):
            if not isinstance(node, ast.Call) or not isinstance(fn := node.func, ast.Attribute):
                continue
            if _target_key(fn.value) != "self" or (hlp := fn.attr) not in methods:
                continue
            hfn = methods[hlp]
            h_str, h_stg = fn_b[id(hfn)]
            ps = [a.arg for a in (*hfn.args.posonlyargs, *hfn.args.args) if a.arg != "self"]
            changed = False
            for pname, arg in [
                *zip(ps, node.args, strict=False),
                *((k.arg, k.value) for k in node.keywords if k.arg),
            ]:
                ak = _target_key(arg)
                af = arg.func if isinstance(arg, ast.Call) else None
                is_sc = isinstance(af, ast.Name) and aliases.get(af.id) in _STAGE_CLASSES
                if ak in m_str and pname not in h_str:
                    h_str.add(pname)
                    changed = True
                if (ak in m_stg or is_sc) and pname not in h_stg:
                    h_stg.add(pname)
                    changed = True
            if changed and hlp not in q:
                q.append(hlp)


# Public entry point invoked by `src.studio.scene_stage_lint.lint_stage_and_i18n`.
def lint_scene_contracts(
    tree: ast.Module,
    aliases: dict[str, str],
    stage_vars: set[str],
    *,
    has_ws: bool,
    scoped_stage_vars: Mapping[int, set[str]] | None = None,
) -> list[str]:
    """Run extended static contract lints for icons, DAG methods, cue parity, and richness.

    Args:
        tree: Parsed `ast.Module` of candidate Manim scene source code.
        aliases: Mapping of local imported names to canonical `lucidia_manim_kit` symbols.
        stage_vars: Fallback set of variable/attr names bound to `BeatStage`/`CameraStage`.
        has_ws: Whether `load_scene_workspace` is imported by the scene.
        scoped_stage_vars: Optional per-function `id(fn) -> set[str]` stage variable bindings.

    Returns:
        List of `[L<n>]` diagnostic strings, empty when all checks pass.
    """
    issues: list[str] = []
    # Run universal emoji, arrow-anchor, and barrier_split icon validation unconditionally.
    _check_emoji_and_arrows(tree, issues)
    valid_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            _check_barrier_icons(node, aliases, valid_csv, issues)

    for fn_node in ast.walk(tree):
        if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_stage = (
                scoped_stage_vars.get(id(fn_node), stage_vars)
                if scoped_stage_vars is not None
                else stage_vars
            )
            _check_dag_methods_and_step_lengths(fn_node, fn_stage, issues)
            _check_barrier_side_duplicates(fn_node, aliases, issues)
            _check_kit_arg_types(fn_node, aliases, issues)
            if has_ws:
                _check_prose_vars_in_fn(fn_node, aliases, fn_stage, issues)
    if has_ws:
        check_scene_richness_and_motion(
            tree, aliases, stage_vars, issues, scoped_stage_vars=scoped_stage_vars
        )
        _check_trailing_clear_beat(tree, stage_vars, issues, scoped_stage_vars=scoped_stage_vars)
    return issues


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["lint_scene_contracts", "propagate_helper_bindings"]
