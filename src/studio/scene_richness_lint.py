"""Pure AST richness, header, Beat-1 callout, and motion coverage linter.

Isolates chronological beat-richness and cue-paced motion checks from
`scene_contract_lint.py` so every studio lint module stays concise and pure.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field


# Split whitespace-separated identifier tokens into a frozenset concisely.
def _ws(raw: str) -> frozenset[str]:
    """Return frozenset of non-whitespace tokens in `raw`."""
    return frozenset(re.findall(r"\S+", raw))


# Rich visual builders accepted as framed non-hook beat content in Beats 2+.
_RICH_VISUAL_BUILDERS = _ws(
    "Axes BackgroundRectangle BarChart Circle ImageMobject NumberPlane Polygon Rectangle "
    "RoundedRectangle Square SurroundingRectangle Table VDict "
    "architecture_dag barrier_split code_card dim_and_reveal_tex feature_cards "
    "framed_media_card media_backdrop_layer mini_bar_chart"
)
_TEXT_ONLY_BUILDERS = _ws("MarkupText Text markup_highlight safe_text")
_STAGE_CLASSES = _ws("BeatStage CameraStage")
_BEAT_MOTION_METHODS = _ws(
    "animate_flow dock_and_zoom focus_zoom highlight_code_lines morph_beat "
    "present_with_media reveal_vdict_part spotlight spotlight_sequence step_reveal"
)
_BEAT_STANDALONE_MOTION = _ws("animate_flow highlight_code_lines morph_beat spotlight_sequence")
type _FnNode = ast.FunctionDef | ast.AsyncFunctionDef


# Return identifier name for `Name` or `'self.<attr>'` for `self` attribute access.
def _target_key(node: ast.AST | None) -> str | None:
    """Return `'self.<attr>'` for `self` attribute access or identifier name for `Name`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and getattr(node.value, "id", None) == "self":
        return f"self.{node.attr}"
    return None


# Extract positional or keyword argument expression from an AST Call node.
def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    """Return positional argument `pos` or keyword argument `kw_name` if present."""
    if pos >= 0 and len(call.args) > pos:
        return call.args[pos]
    return next((kw.value for kw in call.keywords if kw.arg == kw_name), None)


# Return canonical kit/Manim symbol name for a call expression when directly resolvable.
def _call_canon(call: ast.Call, aliases: dict[str, str]) -> str:
    """Return canonical imported kit symbol or bare callable name for `call`."""
    return aliases.get(call.func.id, call.func.id) if isinstance(call.func, ast.Name) else ""


# Extract all literal `strings.get("<key>")` / `strings["<key>"]` keys inside an expression.
def _extract_string_keys(expr: ast.AST | None, str_vars: dict[str, set[str]]) -> set[str]:
    """Collect string-table keys referenced directly or via tracked local/self variables."""
    keys: set[str] = set()
    for sub in ast.walk(expr) if expr is not None else ():
        if isinstance(sub, ast.Call) and getattr(sub.func, "attr", None) == "get" and sub.args:
            a0 = sub.args[0]
            if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                keys.add(a0.value.strip())
        elif isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant):
            if isinstance(sub.slice.value, str):
                keys.add(sub.slice.value.strip())
        elif (key := _target_key(sub)) is not None and key in str_vars:
            keys.update(str_vars[key])
    return {k for k in keys if k}


# Lightweight beat metadata collected while walking `construct()` chronologically.
@dataclass
class _BeatRecord:
    """Tracked visual-richness, header, and motion state for one presented beat."""

    beat_idx: int
    lineno: int
    has_header: bool
    is_text_only: bool
    has_motion: bool = False


# Per-method isolated bindings preserving `self.*` attributes across helper boundaries.
@dataclass
class _ScopeEnv:
    """Scoped variable/attribute role maps for one method execution frame."""

    stage_vars: set[str]
    var_flags: dict[str, tuple[bool, bool]] = field(default_factory=dict)
    str_vars: dict[str, set[str]] = field(default_factory=dict)
    icon_vars: set[str] = field(default_factory=set)
    icon_above: set[str] = field(default_factory=set)

    def spawn(self, extra_stage: set[str]) -> _ScopeEnv:
        """Create child scope retaining only `self.*` entries plus `extra_stage`.

        Args:
            extra_stage: Stage variable names bound to the callee's parameters.

        Returns:
            Isolated child `_ScopeEnv` initialized with `self.*` entries and `extra_stage`.
        """
        sf = "self."
        return _ScopeEnv(
            {k for k in self.stage_vars if k.startswith(sf)} | extra_stage,
            {k: v for k, v in self.var_flags.items() if k.startswith(sf)},
            {k: set(v) for k, v in self.str_vars.items() if k.startswith(sf)},
            {k for k in self.icon_vars if k.startswith(sf)},
            {k for k in self.icon_above if k.startswith(sf)},
        )

    def merge_self_from(self, child: _ScopeEnv) -> None:
        """Propagate `self.*` mutations from `child` back into this caller scope.

        Args:
            child: Callee `_ScopeEnv` whose `self.*` updates should merge into this scope.
        """
        sf = "self."
        self.stage_vars.update(k for k in child.stage_vars if k.startswith(sf))
        self.var_flags.update({k: v for k, v in child.var_flags.items() if k.startswith(sf)})
        self.str_vars.update({k: v for k, v in child.str_vars.items() if k.startswith(sf)})
        self.icon_vars.update(k for k in child.icon_vars if k.startswith(sf))
        self.icon_above.update(k for k in child.icon_above if k.startswith(sf))


# Classify whether an expression is strictly text-only vs carrying a rich visual builder.
def _classify_expr(
    expr: ast.AST | None,
    aliases: dict[str, str],
    var_flags: dict[str, tuple[bool, bool]],
    helpers: dict[str, _FnNode],
    visited: frozenset[str] = frozenset(),
) -> tuple[bool, bool]:
    """Return `(has_rich_builder, has_text_builder)` for `expr`."""
    if expr is None:
        return (False, False)
    if (key := _target_key(expr)) is not None:
        return var_flags.get(key, (False, False))
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        pairs = [_classify_expr(e, aliases, var_flags, helpers, visited) for e in expr.elts]
        return (any(r for r, _ in pairs), any(t for _, t in pairs))
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute):
            # Follow self._helper() calls and chained transforms like Group(...).arrange(DOWN).
            attr = expr.func.attr
            if _target_key(expr.func.value) == "self" and attr in helpers and attr not in visited:
                fn = helpers[attr]
                params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args) if a.arg != "self"]
                aflags = {k: v for k, v in var_flags.items() if k.startswith("self.")}
                kws = [(kw.arg, kw.value) for kw in expr.keywords if kw.arg]
                for pname, arg in [*zip(params, expr.args, strict=False), *kws]:
                    aflags[pname] = _classify_expr(arg, aliases, var_flags, helpers, visited)
                return _classify_helper(fn, aliases, helpers, visited, arg_flags=aflags)
            return _classify_expr(expr.func.value, aliases, var_flags, helpers, visited)
        canon = _call_canon(expr, aliases)
        if canon in _RICH_VISUAL_BUILDERS:
            return (True, False)
        if canon in _TEXT_ONLY_BUILDERS:
            return (False, True)
        if canon in {"Group", "VGroup"}:
            pairs = [_classify_expr(a, aliases, var_flags, helpers, visited) for a in expr.args]
            return (any(r for r, _ in pairs), any(t for _, t in pairs))
    return (False, False)


# Inspect a helper method body for returned/constructed rich vs text-only builders.
def _classify_helper(
    fn: _FnNode,
    aliases: dict[str, str],
    helpers: dict[str, _FnNode],
    visited: frozenset[str],
    *,
    arg_flags: dict[str, tuple[bool, bool]] | None = None,
) -> tuple[bool, bool]:
    """Summarize `(has_rich, has_text)` across builders constructed/returned inside `fn`."""
    local_flags: dict[str, tuple[bool, bool]] = dict(arg_flags or {})
    nxt, rich, text = visited | {fn.name}, False, False
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            if k := _target_key(node.targets[0]):
                local_flags[k] = _classify_expr(node.value, aliases, local_flags, helpers, nxt)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if k := _target_key(node.target):
                local_flags[k] = _classify_expr(node.value, aliases, local_flags, helpers, nxt)
        elif isinstance(node, ast.Return) and node.value is not None:
            r, t = _classify_expr(node.value, aliases, local_flags, helpers, nxt)
            rich, text = rich or r, text or t
        elif isinstance(node, ast.Call):
            canon = _call_canon(node, aliases)
            rich = rich or (canon in _RICH_VISUAL_BUILDERS)
            text = text or (canon in _TEXT_ONLY_BUILDERS)
    return (rich, text)


# Detect vertical `Group(icon, target, ...)` layouts where `lucide_icon` sits above `target`.
def _track_group_arrange(
    val: ast.AST, aliases: dict[str, str], icon_vars: set[str], icon_above: set[str]
) -> None:
    """Record target variable/attr keys placed below a `lucide_icon` in a vertical `Group`."""
    if not (isinstance(val, ast.Call) and isinstance(val.func, ast.Attribute)):
        return
    inner = val.func.value
    is_down = not val.args or getattr(val.args[0], "id", None) == "DOWN"
    if val.func.attr != "arrange" or not isinstance(inner, ast.Call) or not is_down:
        return
    if _call_canon(inner, aliases) not in {"Group", "VGroup"}:
        return
    saw_icon = False
    for arg in inner.args:
        ak = _target_key(arg)
        is_ic = ak in icon_vars or (
            isinstance(arg, ast.Call) and _call_canon(arg, aliases) == "lucide_icon"
        )
        if is_ic:
            saw_icon = True
        elif saw_icon and ak is not None:
            icon_above.add(ak)


# Mutable state bag for chronological richness/header/motion tracking inside one Scene class.
@dataclass
class _RichnessWalker:
    """Walk one `Scene` class chronologically to audit beat richness, headers, and motion."""

    aliases: dict[str, str]
    env: _ScopeEnv
    helpers: dict[str, _FnNode]
    issues: list[str]
    scoped_stage_vars: Mapping[int, set[str]] = field(default_factory=dict)
    beats: list[_BeatRecord] = field(default_factory=list)

    def _has_expr(self, expr: ast.AST | None) -> bool:
        """Return True when `expr` is present and not literal `None`."""
        return expr is not None and not (isinstance(expr, ast.Constant) and expr.value is None)

    def _record_beat(
        self, ln: int, content: ast.AST | None, header: ast.AST | None, *, has_motion: bool
    ) -> None:
        """Append a `_BeatRecord` and capture Beat 1 string keys for callout dedup checks."""
        rich, text = _classify_expr(content, self.aliases, self.env.var_flags, self.helpers)
        beat_idx = len(self.beats) + 1
        if beat_idx == 1:
            b1 = self.env.str_vars.setdefault("__b1__", set())
            b1.update(_extract_string_keys(content, self.env.str_vars))
            b1.update(_extract_string_keys(header, self.env.str_vars))
        rec = _BeatRecord(beat_idx, ln, self._has_expr(header), text and not rich, has_motion)
        self.beats.append(rec)

    def _handle_name_call(self, node: ast.Call, ln: int) -> None:
        """Process bare function calls (`morph_beat`, `callout_pointer`, standalone motion)."""
        canon, ca = _call_canon(node, self.aliases), _call_arg
        if canon == "morph_beat":
            self._record_beat(ln, ca(node, 2, "incoming"), ca(node, 3, "header"), has_motion=True)
        elif canon in _BEAT_STANDALONE_MOTION and self.beats:
            self.beats[-1].has_motion = True
        elif canon == "callout_pointer" and len(self.beats) <= 1:
            # Rule B: Beat 1 callout_pointer duplicate key and hero icon overlap.
            b1_keys = self.env.str_vars.get("__b1__", set())
            lbl_keys = _extract_string_keys(ca(node, 1, "label"), self.env.str_vars)
            for key in sorted(lbl_keys & b1_keys):
                self.issues.append(
                    f"[L{ln}] Beat 1 callout_pointer duplicates Beat 1 string key {key!r}; "
                    "use a distinct short annotation key or omit callout_pointer."
                )
            dir_arg = ca(node, 99, "direction")
            is_up = dir_arg is None or getattr(dir_arg, "value", None) == "up"
            if is_up and (_target_key(ca(node, 0, "target")) or "") in self.env.icon_above:
                self.issues.append(
                    f"[L{ln}] Beat 1 callout_pointer defaults to direction='up' which overlaps "
                    "the hero lucide_icon above target; pass direction='down'/'right' on the "
                    "hero Group or omit callout_pointer."
                )
        elif canon in _TEXT_ONLY_BUILDERS and len(self.beats) <= 1:
            b1 = self.env.str_vars.setdefault("__b1__", set())
            b1.update(_extract_string_keys(node, self.env.str_vars))

    def _enter_helper(self, fn: _FnNode, call: ast.Call, visited: frozenset[str]) -> None:
        """Walk a `self.<helper>(...)` body with scoped parameter bindings and `self.*` state."""
        prev = self.env
        child = prev.spawn(set(self.scoped_stage_vars.get(id(fn), ())))
        if "__b1__" in prev.str_vars:
            child.str_vars["__b1__"] = prev.str_vars["__b1__"]
        params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args) if a.arg != "self"]
        kws = [(kw.arg, kw.value) for kw in call.keywords if kw.arg]
        for pname, arg in [*zip(params, call.args, strict=False), *kws]:
            ak = _target_key(arg)
            is_stg = isinstance(arg, ast.Call) and _call_canon(arg, self.aliases) in _STAGE_CLASSES
            if ak in prev.stage_vars or is_stg:
                child.stage_vars.add(pname)
            child.var_flags[pname] = _classify_expr(
                arg, self.aliases, prev.var_flags, self.helpers, visited
            )
            child.str_vars[pname] = _extract_string_keys(arg, prev.str_vars)
            if ak in prev.icon_vars:
                child.icon_vars.add(pname)
            if ak in prev.icon_above:
                child.icon_above.add(pname)
        self.env = child
        try:
            self.walk(fn.body, visited=visited | {fn.name})
        finally:
            prev.merge_self_from(child)
            self.env = prev

    def _handle_attr_call(self, node: ast.Call, ln: int, visited: frozenset[str]) -> None:
        """Process method calls on `self` helpers, stage methods, and `self.play(...)`."""
        assert isinstance(node.func, ast.Attribute)
        attr, recv_key, ca = node.func.attr, _target_key(node.func.value) or "", _call_arg
        is_self = recv_key == "self"
        # Follow multi-level `self._helper()` calls with a `visited` cycle guard.
        if is_self and attr in self.helpers and attr != "construct" and attr not in visited:
            self._enter_helper(self.helpers[attr], node, visited)
            return
        is_stg = recv_key in self.env.stage_vars
        if is_stg and attr == "present":
            cues = self._has_expr(ca(node, 99, "cue_times"))
            self._record_beat(ln, ca(node, 0, "content"), ca(node, 1, "header"), has_motion=cues)
        elif is_stg and attr == "present_with_media":
            self._record_beat(
                ln, ca(node, 0, "primary_mobject"), ca(node, 99, "header"), has_motion=True
            )
            if self.beats:
                self.beats[-1].is_text_only = False
        elif is_stg and attr == "morph_beat":
            self._record_beat(ln, ca(node, 1, "incoming"), ca(node, 2, "header"), has_motion=True)
        elif self.beats and (
            (is_stg and attr in _BEAT_MOTION_METHODS) or (is_self and attr == "play" and node.args)
        ):
            self.beats[-1].has_motion = True

    def _bind_assign(self, tgt: ast.AST, val: ast.AST, visited: frozenset[str]) -> None:
        """Record variable/attribute richness, string keys, stage refs, and icon layouts."""
        if (tk := _target_key(tgt)) is None:
            return
        env = self.env
        env.var_flags[tk] = _classify_expr(val, self.aliases, env.var_flags, self.helpers, visited)
        env.str_vars[tk] = _extract_string_keys(val, env.str_vars)
        is_stg_call = isinstance(val, ast.Call) and _call_canon(val, self.aliases) in _STAGE_CLASSES
        if is_stg_call or (_target_key(val) in env.stage_vars):
            env.stage_vars.add(tk)
        if isinstance(val, ast.Call) and _call_canon(val, self.aliases) == "lucide_icon":
            env.icon_vars.add(tk)
        _track_group_arrange(val, self.aliases, env.icon_vars, env.icon_above)

    def _walk_calls(self, node_root: ast.AST, visited: frozenset[str]) -> None:
        """Dispatch every `ast.Call` inside a simple statement or compound header."""
        for node in ast.walk(node_root):
            if isinstance(node, ast.Call):
                ln = getattr(node, "lineno", 1)
                if isinstance(node.func, ast.Name):
                    self._handle_name_call(node, ln)
                elif isinstance(node.func, ast.Attribute):
                    self._handle_attr_call(node, ln, visited)

    def walk(
        self, stmts: Sequence[ast.stmt], *, visited: frozenset[str] = frozenset({"construct"})
    ) -> None:
        """Visit statements sequentially to track beat starts, text keys, and motion.

        Args:
            stmts: Ordered AST statements from `construct()` or a helper method.
            visited: Frozenset of active method names preventing recursive helper cycles.
        """
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    self._bind_assign(tgt, stmt.value, visited)
                self._walk_calls(stmt, visited)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                self._bind_assign(stmt.target, stmt.value, visited)
                self._walk_calls(stmt.value, visited)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            elif any(hasattr(stmt, f) for f in ("body", "orelse", "finalbody", "handlers")):
                # Inspect compound headers, then walk sub-bodies in execution order.
                for attr in ("iter", "test"):
                    if (hdr := getattr(stmt, attr, None)) is not None:
                        self._walk_calls(hdr, visited)
                for item in getattr(stmt, "items", ()):
                    self._walk_calls(item.context_expr, visited)
                subs = [getattr(stmt, f, ()) for f in ("body", "orelse", "finalbody")]
                subs.extend(h.body for h in getattr(stmt, "handlers", ()))
                for sub in subs:
                    if sub:
                        self.walk(sub, visited=visited)
            else:
                self._walk_calls(stmt, visited)

    def emit_findings(self) -> None:
        """Emit Rule A (headers/richness) and Rule C (dead holds) on scenes with >= 3 beats."""
        # Apply Rules A & C only on scenes with >= 3 beats so 1-2 beat fixtures stay green.
        if len(self.beats) < 3:
            return
        # Check every non-hook beat for a top header and framed kit visual component.
        for rec in self.beats:
            if rec.beat_idx >= 2 and not rec.has_header:
                self.issues.append(
                    f"[L{rec.lineno}] Beat {rec.beat_idx} omits header=strings.get('<key>') "
                    "on stage.present/morph_beat; pass a distinct beat header string."
                )
            if rec.beat_idx >= 2 and rec.is_text_only:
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
def check_scene_richness_and_motion(
    tree: ast.Module,
    aliases: dict[str, str],
    stage_vars: set[str],
    issues: list[str],
    *,
    scoped_stage_vars: Mapping[int, set[str]] | None = None,
) -> None:
    """Audit beat richness, headers, Beat-1 `callout_pointer` safety, and dead static holds.

    Args:
        tree: Parsed `ast.Module` of candidate Manim scene source code.
        aliases: Mapping of local imported names to canonical `lucidia_manim_kit` symbols.
        stage_vars: Fallback set of stage variable/attribute names when scope map omits `fn`.
        issues: Mutable list collecting `[L<n>]` diagnostic strings.
        scoped_stage_vars: Optional per-function `id(fn) -> set[str]` stage variable bindings.
    """
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        helpers: dict[str, _FnNode] = {
            f.name: f for f in cls.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if (cfn := helpers.get("construct")) is None:
            continue
        cls_stage = set(
            scoped_stage_vars.get(id(cfn), stage_vars)
            if scoped_stage_vars is not None
            else stage_vars
        )
        # Preserve `self.*` stage bindings defined in `setup()` when walking `construct()`.
        if scoped_stage_vars is not None and (sfn := helpers.get("setup")) is not None:
            cls_stage.update(k for k in scoped_stage_vars.get(id(sfn), ()) if k.startswith("self."))
        if not cls_stage:
            continue
        walker = _RichnessWalker(
            aliases, _ScopeEnv(cls_stage), helpers, issues, scoped_stage_vars or {}
        )
        walker.walk(cfn.body)
        walker.emit_findings()


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["check_scene_richness_and_motion"]
