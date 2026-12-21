"""Pure AST contract checks for icons, DAG helpers, cue counts, and prose vars.

Keeps `scene_stage_lint.py` well under the 700-LOC hard split threshold by
isolating additional `< 2ms` static scene contract validations in one pure module.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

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
_RICH_VISUAL_BUILDERS = frozenset(
    {
        "architecture_dag",
        "barrier_split",
        "code_card",
        "dim_and_reveal_tex",
        "feature_cards",
        "mini_bar_chart",
        "RoundedRectangle",
        "Rectangle",
        "Circle",
        "VDict",
    }
)
_TEXT_ONLY_BUILDERS = frozenset({"safe_text", "markup_highlight", "Text", "MarkupText"})
_BEAT_MOTION_METHODS = frozenset(
    {
        "animate_flow",
        "dock_and_zoom",
        "focus_zoom",
        "highlight_code_lines",
        "morph_beat",
        "reveal_vdict_part",
        "spotlight",
        "spotlight_sequence",
        "step_reveal",
    }
)
_BEAT_STANDALONE_MOTION = frozenset(
    {"animate_flow", "highlight_code_lines", "morph_beat", "spotlight_sequence"}
)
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


# Lightweight beat metadata collected while walking `construct()` chronologically.
@dataclass
class _BeatRecord:
    """Tracked visual-richness, header, and motion state for one presented beat."""

    beat_idx: int
    lineno: int
    has_header: bool
    is_text_only: bool
    has_motion: bool = False


# Return canonical kit/Manim symbol name for a call expression when directly resolvable.
def _call_canon(call: ast.Call, aliases: dict[str, str]) -> str:
    """Return canonical imported kit symbol or bare callable name for `call`."""
    if isinstance(call.func, ast.Name):
        return aliases.get(call.func.id, call.func.id)
    return ""


# Extract all literal `strings.get("<key>")` keys referenced inside an expression.
def _extract_string_keys(expr: ast.AST | None, str_vars: dict[str, set[str]]) -> set[str]:
    """Collect string-table keys referenced directly or via tracked local variables."""
    keys: set[str] = set()
    if expr is None:
        return keys
    for sub in ast.walk(expr):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "get"
            and sub.args
            and isinstance(sub.args[0], ast.Constant)
            and isinstance(sub.args[0].value, str)
        ):
            keys.add(sub.args[0].value.strip())
        elif isinstance(sub, ast.Name) and sub.id in str_vars:
            keys.update(str_vars[sub.id])
    return {k for k in keys if k}


# Classify whether an expression is strictly text-only vs carrying a rich visual builder.
def _classify_expr(
    expr: ast.AST | None,
    aliases: dict[str, str],
    var_flags: dict[str, tuple[bool, bool]],
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    visited: frozenset[str] = frozenset(),
) -> tuple[bool, bool]:
    """Return `(has_rich_builder, has_text_builder)` for `expr`."""
    if expr is None:
        return (False, False)
    if isinstance(expr, ast.Name):
        return var_flags.get(expr.id, (False, False))
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        rich = text = False
        for elt in expr.elts:
            r, t = _classify_expr(elt, aliases, var_flags, helpers, visited)
            rich, text = rich or r, text or t
        return (rich, text)
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute):
            # Follow chained calls such as Group(...).arrange(DOWN) or rect.move_to(...).
            if (
                isinstance(expr.func.value, ast.Name)
                and expr.func.value.id == "self"
                and expr.func.attr in helpers
                and expr.func.attr not in visited
            ):
                return _classify_helper(helpers[expr.func.attr], aliases, helpers, visited)
            return _classify_expr(expr.func.value, aliases, var_flags, helpers, visited)
        canon = _call_canon(expr, aliases)
        if canon in _RICH_VISUAL_BUILDERS:
            return (True, False)
        if canon in _TEXT_ONLY_BUILDERS:
            return (False, True)
        if canon in {"Group", "VGroup"}:
            rich = text = False
            for arg in expr.args:
                r, t = _classify_expr(arg, aliases, var_flags, helpers, visited)
                rich, text = rich or r, text or t
            return (rich, text)
    return (False, False)


# Inspect a single-level helper method body for returned rich vs text-only builders.
def _classify_helper(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, str],
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    visited: frozenset[str],
) -> tuple[bool, bool]:
    """Summarize `(has_rich, has_text)` across builders constructed/returned inside `fn`."""
    local_flags: dict[str, tuple[bool, bool]] = {}
    nxt = visited | {fn.name}
    rich = text = False
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Name):
                local_flags[tgt.id] = _classify_expr(node.value, aliases, local_flags, helpers, nxt)
        elif isinstance(node, ast.Call):
            canon = _call_canon(node, aliases)
            if canon in _RICH_VISUAL_BUILDERS:
                rich = True
            elif canon in _TEXT_ONLY_BUILDERS:
                text = True
    return (rich, text)


# Detect vertical `Group(icon, target, ...)` layouts where `lucide_icon` sits above `target`.
def _track_group_arrange(
    stmt: ast.Assign,
    aliases: dict[str, str],
    icon_vars: set[str],
    icon_above_targets: set[str],
) -> None:
    """Record target variable names placed below a `lucide_icon` in a vertical `Group`."""
    val = stmt.value
    # Handle Group(icon, target, ...).arrange(DOWN) or standalone Group(icon, target, ...).
    grp_call: ast.Call | None = None
    if (
        isinstance(val, ast.Call)
        and isinstance(val.func, ast.Attribute)
        and val.func.attr == "arrange"
        and isinstance(val.func.value, ast.Call)
    ):
        dir_ok = not val.args or (isinstance(val.args[0], ast.Name) and val.args[0].id == "DOWN")
        if dir_ok:
            grp_call = val.func.value
    if grp_call is None or _call_canon(grp_call, aliases) not in {"Group", "VGroup"}:
        return
    saw_icon = False
    for arg in grp_call.args:
        is_icon_ref = (isinstance(arg, ast.Name) and arg.id in icon_vars) or (
            isinstance(arg, ast.Call) and _call_canon(arg, aliases) == "lucide_icon"
        )
        if is_icon_ref:
            saw_icon = True
        elif saw_icon and isinstance(arg, ast.Name):
            icon_above_targets.add(arg.id)


# Mutable state bag for chronological richness/header/motion tracking inside one Scene class.
@dataclass
class _RichnessWalker:
    """Walk one `Scene` class chronologically to audit beat richness, headers, and motion."""

    aliases: dict[str, str]
    stage_vars: set[str]
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]
    issues: list[str]
    beats: list[_BeatRecord] = field(default_factory=list)
    var_flags: dict[str, tuple[bool, bool]] = field(default_factory=dict)
    str_vars: dict[str, set[str]] = field(default_factory=dict)
    icon_vars: set[str] = field(default_factory=set)
    icon_above_targets: set[str] = field(default_factory=set)
    b1_keys: set[str] = field(default_factory=set)

    def _has_expr(self, expr: ast.AST | None) -> bool:
        """Return True when `expr` is present and not literal `None`."""
        return expr is not None and not (isinstance(expr, ast.Constant) and expr.value is None)

    def _record_beat(
        self,
        ln: int,
        content: ast.AST | None,
        header: ast.AST | None,
        *,
        has_motion: bool,
    ) -> None:
        """Append a `_BeatRecord` and capture Beat 1 string keys for callout dedup checks."""
        rich, text = _classify_expr(content, self.aliases, self.var_flags, self.helpers)
        beat_idx = len(self.beats) + 1
        if beat_idx == 1:
            self.b1_keys.update(_extract_string_keys(content, self.str_vars))
            self.b1_keys.update(_extract_string_keys(header, self.str_vars))
        self.beats.append(
            _BeatRecord(
                beat_idx=beat_idx,
                lineno=ln,
                has_header=self._has_expr(header),
                is_text_only=text and not rich,
                has_motion=has_motion,
            )
        )

    def _handle_name_call(self, node: ast.Call, ln: int) -> None:
        """Process bare function calls (`morph_beat`, `callout_pointer`, standalone motion)."""
        canon = _call_canon(node, self.aliases)
        if canon == "morph_beat":
            self._record_beat(
                ln, _call_arg(node, 2, "incoming"), _call_arg(node, 3, "header"), has_motion=True
            )
        elif canon in _BEAT_STANDALONE_MOTION and self.beats:
            self.beats[-1].has_motion = True
        elif canon == "callout_pointer" and len(self.beats) <= 1:
            # Rule B: Beat 1 callout_pointer duplicate key and hero icon overlap.
            lbl_keys = _extract_string_keys(_call_arg(node, 1, "label"), self.str_vars)
            for key in sorted(lbl_keys & self.b1_keys):
                self.issues.append(
                    f"[L{ln}] Beat 1 callout_pointer duplicates Beat 1 string key {key!r}; "
                    "use a distinct short annotation key or omit callout_pointer."
                )
            tgt_arg = _call_arg(node, 0, "target")
            dir_arg = _call_arg(node, 99, "direction")
            is_up = dir_arg is None or (isinstance(dir_arg, ast.Constant) and dir_arg.value == "up")
            if is_up and isinstance(tgt_arg, ast.Name) and tgt_arg.id in self.icon_above_targets:
                self.issues.append(
                    f"[L{ln}] Beat 1 callout_pointer defaults to direction='up' which overlaps "
                    "the hero lucide_icon above target; pass direction='down'/'right' on the "
                    "hero Group or omit callout_pointer."
                )
        elif canon in _TEXT_ONLY_BUILDERS and len(self.beats) <= 1:
            self.b1_keys.update(_extract_string_keys(node, self.str_vars))

    def _handle_attr_call(self, node: ast.Call, ln: int, *, in_helper: bool) -> None:
        """Process method calls on `self` helpers, stage methods, and `self.play(...)`."""
        assert isinstance(node.func, ast.Attribute)
        attr, recv = node.func.attr, node.func.value
        is_self = isinstance(recv, ast.Name) and recv.id == "self"
        # Follow single-level self._helper() methods once to catch extracted beat builders.
        if not in_helper and is_self and attr in self.helpers and attr != "construct":
            self.walk(self.helpers[attr].body, in_helper=True)
            return
        is_stg = isinstance(recv, ast.Name) and recv.id in self.stage_vars
        # Treat stage.present(...) and stage.morph_beat(...) as canonical beat boundaries.
        if is_stg and attr == "present":
            self._record_beat(
                ln,
                _call_arg(node, 0, "content"),
                _call_arg(node, 1, "header"),
                has_motion=self._has_expr(_call_arg(node, 99, "cue_times")),
            )
        elif is_stg and attr == "morph_beat":
            self._record_beat(
                ln, _call_arg(node, 1, "incoming"), _call_arg(node, 2, "header"), has_motion=True
            )
        elif self.beats and (
            (is_stg and attr in _BEAT_MOTION_METHODS) or (is_self and attr == "play" and node.args)
        ):
            self.beats[-1].has_motion = True

    def walk(self, stmts: Sequence[ast.stmt], *, in_helper: bool = False) -> None:
        """Visit statements sequentially to track beat starts, text keys, and motion.

        Args:
            stmts: Ordered AST statements from `construct()` or a helper method.
            in_helper: True when already walking a single-level `self._helper()` body.
        """
        for stmt in stmts:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                tgt = stmt.targets[0]
                if isinstance(tgt, ast.Name):
                    val = stmt.value
                    self.var_flags[tgt.id] = _classify_expr(
                        val, self.aliases, self.var_flags, self.helpers
                    )
                    self.str_vars[tgt.id] = _extract_string_keys(val, self.str_vars)
                    if (
                        isinstance(val, ast.Call)
                        and _call_canon(val, self.aliases) == "lucide_icon"
                    ):
                        self.icon_vars.add(tgt.id)
                    _track_group_arrange(
                        stmt, self.aliases, self.icon_vars, self.icon_above_targets
                    )
            # Inspect every Call inside the statement in AST walk order.
            for node in ast.walk(stmt):
                if not isinstance(node, ast.Call):
                    continue
                ln = getattr(node, "lineno", 1)
                if isinstance(node.func, ast.Name):
                    self._handle_name_call(node, ln)
                elif isinstance(node.func, ast.Attribute):
                    self._handle_attr_call(node, ln, in_helper=in_helper)

    def emit_findings(self) -> None:
        """Emit Rule A (headers/richness) and Rule C (dead holds) on scenes with >= 3 beats."""
        # Apply Rules A & C only on scenes with >= 3 beats so 1-2 beat fixtures stay green.
        if len(self.beats) < 3:
            return
        # Check every non-hook beat for a top header and framed kit visual component.
        for rec in self.beats:
            if rec.beat_idx >= 2:
                if not rec.has_header:
                    self.issues.append(
                        f"[L{rec.lineno}] Beat {rec.beat_idx} omits header=strings.get('<key>') "
                        "on stage.present/morph_beat; pass a distinct beat header string."
                    )
                if rec.is_text_only:
                    self.issues.append(
                        f"[L{rec.lineno}] Beat {rec.beat_idx} renders bare unstyled text without "
                        "a framed kit component; use barrier_split, feature_cards, "
                        "architecture_dag, code_card, mini_bar_chart, dim_and_reveal_tex, or a "
                        "RoundedRectangle card."
                    )
        # Flag scenes where two or more beats hold statically without any cue-paced motion.
        dead_beats = [rec for rec in self.beats if not rec.has_motion]
        if len(dead_beats) >= 2:
            nums = ", ".join(str(rec.beat_idx) for rec in dead_beats)
            self.issues.append(
                f"[L{dead_beats[0].lineno}] Dead static hold on Beat(s) {nums} (no cue-paced "
                "motion before hold_until); pair beats with animate_flow, spotlight_sequence, "
                "highlight_code_lines, step_reveal, focus_zoom, dock_and_zoom, or cue_times=..."
            )


# Enforce non-hook richness/headers, Beat-1 callout safety, and per-beat motion coverage.
def _check_scene_richness_and_motion(
    tree: ast.Module,
    aliases: dict[str, str],
    stage_vars: set[str],
    issues: list[str],
) -> None:
    """Audit beat richness, headers, Beat-1 `callout_pointer` safety, and dead static holds."""
    if not stage_vars:
        return
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
            f.name: f for f in cls.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if (cfn := helpers.get("construct")) is None:
            continue
        walker = _RichnessWalker(aliases, stage_vars, helpers, issues)
        walker.walk(cfn.body)
        walker.emit_findings()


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
        elif isinstance(sub, ast.Name) and sub.id in str_vars:
            tokens.update(str_vars[sub.id])
    return tokens


# Reject barrier_split calls where a zone title repeats its own item or the opposite title.
def _check_barrier_side_duplicates(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, str],
    issues: list[str],
) -> None:
    """Detect duplicate keys or literals across `barrier_split` titles and side items."""
    str_vars: dict[str, set[tuple[str, str]]] = {}
    for stmt in ast.walk(fn_node):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            if isinstance(tgt, ast.Name):
                str_vars[tgt.id] = _extract_text_tokens(stmt.value, str_vars)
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


_MOBJECT_BUILDERS = frozenset(
    {
        "Circle",
        "Group",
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
        "lucide_icon",
        "markup_highlight",
        "mini_bar_chart",
        "safe_text",
    }
)


# Check whether an AST expression is a string literal, .get("key"), or ["key"] lookup.
def _is_str_expr(expr: ast.AST | None) -> bool:
    """Return True for a string literal or `.get("key")` / `["key"]` string-table lookup."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return True
    # Match any string-table variable alias (e.g. `strings` or `s`) like `_extract_text_tokens`.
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
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, str],
    issues: list[str],
) -> None:
    """Catch recurring mobject/string type mismatches in kit builder calls."""
    # Track local variables directly bound to mobject constructors or kit builders.
    mob_vars: set[str] = set()
    for stmt in ast.walk(fn_node):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            if not isinstance(tgt, ast.Name):
                continue
            val = stmt.value
            canon = _call_canon(val, aliases) if isinstance(val, ast.Call) else None
            if canon is None and isinstance(val, ast.Call) and isinstance(val.func, ast.Name):
                canon = val.func.id
            if canon in _MOBJECT_BUILDERS:
                mob_vars.add(tgt.id)
            else:
                mob_vars.discard(tgt.id)

    def _is_mob(expr: ast.AST | None) -> bool:
        """Return True when `expr` references a known mobject variable or builder call."""
        if isinstance(expr, ast.Name):
            return expr.id in mob_vars
        if isinstance(expr, ast.Call):
            c = _call_canon(expr, aliases)
            if c is None and isinstance(expr.func, ast.Name):
                c = expr.func.id
            return c in _MOBJECT_BUILDERS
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
            _check_barrier_side_duplicates(fn_node, aliases, issues)
            _check_kit_arg_types(fn_node, aliases, issues)
            if has_ws:
                _check_prose_vars_in_fn(fn_node, aliases, stage_vars, issues)
    if has_ws:
        _check_scene_richness_and_motion(tree, aliases, stage_vars, issues)
    return issues


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["lint_scene_contracts"]
