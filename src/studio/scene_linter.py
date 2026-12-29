"""Deterministic pre-Manim AST, scope, signature, and key verifier (`src.studio.scene_linter`).

Catches undefined names, hallucinated `Scene` `self.*` attributes, mismatched
`lucidia_manim_kit` call signatures, and unknown localization keys before Manim runs.
"""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

import lucidia_manim_kit
from src.studio import static_guard
from src.studio.exceptions import StaticGuardError
from src.studio.models import VisualStyle
from src.studio.remotion_linter import lint_remotion_source
from src.studio.scene_stage_lint import lint_stage_and_i18n


# Minimal safe builtins, Scene `self.*`, and runtime kit callable whitelists.
def _ws(raw: str) -> frozenset[str]:
    """Split whitespace-delimited identifier tokens concisely."""
    return frozenset(re.findall(r"\S+", raw))


_SAFE_BUILTINS = _ws(
    "True False None abs all any bool dict enumerate float int isinstance len list max min "
    "print range reversed round set slice sorted str sum tuple zip Exception RuntimeError "
    "TypeError ValueError"
)
_SCENE_SELF_ATTRS = _ws(
    "add play wait remove clear bring_to_front bring_to_back add_foreground_mobject "
    "remove_foreground_mobject add_foreground_mobjects remove_foreground_mobjects "
    "setup tear_down construct camera renderer mobjects foreground_mobjects time animations"
)
_KIT_CALLS = {
    n: v for n in lucidia_manim_kit.__all__ if callable(v := getattr(lucidia_manim_kit, n))
}
_KIT_SYMBOLS_V28 = _ws(
    "CameraStage EDITORIAL_LIGHT LucidiaPalette STUDIO_DARK callout_pointer "
    "SceneWorkspace framed_media_card load_workspace_media_assets lucide_icon "
    "markup_highlight media_backdrop_layer resolve_palette"
)
_ALLOWED_SCENE_BASES = frozenset({"Scene", "MovingCameraScene"})
_FORBIDDEN_MOTION_SYMBOLS = frozenset({"ThreeDScene", "MultiCamera", "always_redraw"})
_FORBIDDEN_MOTION_MSG = (
    "Raw ThreeDScene, MultiCamera, and freehand always_redraw lambdas are forbidden; "
    "use MovingCameraScene + CameraStage."
)
_GROUP_BUILDERS = _ws(
    "Group code_card architecture_dag dim_and_reveal_tex feature_cards "
    "attribution_footer callout_pointer barrier_split mini_bar_chart "
    "framed_media_card media_backdrop_layer"
)
_LAYOUT_ATTRS = _ws(
    "aspect_profile pixel_width pixel_height frame_width frame_height safe_margin "
    "for_aspect safe_width safe_height x_min_safe x_max_safe y_min_safe y_max_safe clamp_box"
)
_LIST_REJECTING_ANIMS: frozenset[str] = _ws(
    "FadeOut FadeIn Create Write Uncreate GrowFromCenter Indicate Transform ReplacementTransform"
)
# BeatStage/CameraStage methods that play directly and must never be wrapped in self.play().
_STAGE_DIRECT_METHODS: frozenset[str] = _ws(
    "present present_with_media hold hold_until clear_beat spotlight animate_flow "
    "highlight_code_lines spotlight_sequence step_reveal focus_zoom dock_and_zoom morph_beat"
)


# Frozen lint report with line-numbered repair formatting for SceneCoder retries.
@dataclass(frozen=True)
class SceneLintReport:
    """Result of deterministic pre-Manim scene linting."""

    passed: bool
    issues: tuple[str, ...]

    def format_feedback(self, source_code: str) -> str:
        """Format `[PREFLIGHT_LINT_FAILED]` issues alongside line-numbered source code.

        Args:
            source_code: Candidate Python scene source that failed preflight linting.

        Returns:
            Structured repair feedback block for `SceneCoder`.
        """
        # Pair 1-based line numbers with source so SceneCoder maps `[L<n>]` directly.
        numbered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(source_code.splitlines(), 1))
        return "[PREFLIGHT_LINT_FAILED]\n" + "\n".join(self.issues) + f"\nCode:\n{numbered}"


# Extract assigned target identifier names into `scope`.
def _bind_target(target: ast.AST, scope: set[str]) -> None:
    """Add all `Store`/`Del` identifier names from `target` into `scope`."""
    ok = (ast.Store, ast.Del)
    names = [n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ok)]
    scope.update(names)


# Extract `self.<attr>` name when `node` matches `ctx` (`ast.Load` or `ast.Store`).
def _self_attr(node: ast.AST, ctx: type[ast.expr_context]) -> str | None:
    """Return attribute name when `node` accesses `self.<attr>` in `ctx`."""
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ctx):
        v = node.value
        return node.attr if isinstance(v, ast.Name) and v.id == "self" else None
    return None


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


# Collect all parameter names from an `ast.arguments` node.
def _arg_names(args: ast.arguments) -> set[str]:
    """Return parameter identifier names from `args`."""
    ex = [a.arg for a in (args.vararg, args.kwarg) if a is not None]
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)} | set(ex)


# Return True when `node` is a static int/float literal `<= 0` (excluding booleans).
def _is_non_positive_num(node: ast.AST) -> bool:
    """Return True when an AST expression is a numeric constant `<= 0`."""
    neg = isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
    inner: ast.AST = node.operand if isinstance(node, ast.UnaryOp) and neg else node
    if not (isinstance(inner, ast.Constant) and isinstance(v := inner.value, (int, float))):
        return False
    return not isinstance(v, bool) and (-v if neg else v) <= 0


type _FnNode = ast.FunctionDef | ast.AsyncFunctionDef
type _RoleSnapshot = tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]


# Freeze a helper's 4 role sets (`table`, `clock`, `layout`, `group`) for change detection.
def _freeze_roles(roles: tuple[set[str], set[str], set[str], set[str]] | None) -> _RoleSnapshot:
    """Return immutable 4-tuple of frozensets from mutable helper role sets."""
    if roles is None:
        return (frozenset(), frozenset(), frozenset(), frozenset())
    return (frozenset(roles[0]), frozenset(roles[1]), frozenset(roles[2]), frozenset(roles[3]))


# Per-class scoped `self.*` bindings and transitive helper parameter role state.
@dataclass
class _ClassScopeState:
    """Class-isolated `self.*` role sets and helper parameter bindings."""

    methods: dict[str, _FnNode]
    method_order: list[str]
    cls_attrs: set[str]
    is_scene: bool
    self_table: set[str] = field(default_factory=set)
    self_clock: set[str] = field(default_factory=set)
    self_layout: set[str] = field(default_factory=set)
    self_group: set[str] = field(default_factory=set)
    helper_roles: dict[str, tuple[set[str], set[str], set[str], set[str]]] = field(
        default_factory=dict
    )


type _FnTask = tuple[_FnNode, set[str], _ClassScopeState | None]


# Extract positional `idx` argument or named keyword argument from an `ast.Call`.
def _call_arg(call: ast.Call, idx: int, name: str) -> ast.AST | None:
    """Return positional argument `idx` or keyword `name` from `call`, else None."""
    k = next((kw.value for kw in call.keywords if kw.arg == name), None)
    return call.args[idx] if len(call.args) > idx else k


# Two-pass AST walker verifying sequential lexical scope, Scene attributes, and kit APIs.
class _SceneAstChecker:
    """Stateful AST checker validating scene scope, `self.*`, kit calls, and keys."""

    def __init__(self, *, allowed_keys: frozenset[str] | None) -> None:
        """Initialize the AST checker with an optional localization key whitelist.

        Args:
            allowed_keys: Optional set of valid `strings.get(...)` localization keys.
        """
        # Initialize scope tracking, deferred callables, and Scene attribute state.
        self.issues: list[str] = []
        self.kit_aliases: dict[str, str] = {}
        self.allowed_keys = allowed_keys
        self.future_ann = self.has_construct = self._in_scene = self._in_if = False
        self.table_vars: set[str] = {"strings"}
        self.clock_vars: set[str] = {"clock"}
        self.layout_vars: set[str] = {"layout"}
        self.deferred: list[_FnTask] = []
        self._cls_attrs: set[str] = set()
        self._cls_state: _ClassScopeState | None = None
        self._checked_roles: dict[str, _RoleSnapshot] = {}
        self._bfs_queue: list[str] = []
        self.group_vars: set[str] = set()

    def check_module(self, tree: ast.Module) -> None:
        """Run Pass 1 (module scope) and Pass 2 (callable bodies) on `tree`.

        Args:
            tree: Parsed Python AST module for the candidate scene source.
        """
        # Pass 1 walks module statements; Pass 2 inspects callables in call-graph order.
        self._stmts(tree.body, set(_SAFE_BUILTINS), defer=True)
        seen_classes: set[int] = set()
        for fn, base_scope, cls_state in self.deferred:
            if cls_state is None:
                self._check_fn(fn, base_scope, None)
                continue
            if id(cls_state) in seen_classes:
                continue
            seen_classes.add(id(cls_state))
            self._check_class_methods(base_scope, cls_state)
        if not self.has_construct:
            self._err(1, "Missing Scene subclass with `def construct(self) -> None:`.")

    def _check_class_methods(self, base_scope: set[str], cls_state: _ClassScopeState) -> None:
        """Inspect class methods in monotonic fixed-point BFS order from `setup`/`construct`."""
        self._checked_roles = {}
        self._bfs_queue = [name for name in ("setup", "construct") if name in cls_state.methods]
        while self._bfs_queue:
            mname = self._bfs_queue.pop(0)
            cur_roles = _freeze_roles(cls_state.helper_roles.get(mname))
            if self._checked_roles.get(mname) == cur_roles:
                continue
            self._checked_roles[mname] = cur_roles
            self._check_fn(cls_state.methods[mname], base_scope, cls_state)
        # Inspect any remaining helper methods not reachable from construct().
        for mname in cls_state.method_order:
            if mname not in self._checked_roles:
                self._checked_roles[mname] = _freeze_roles(cls_state.helper_roles.get(mname))
                self._check_fn(cls_state.methods[mname], base_scope, cls_state)

    def _err(self, line: int, msg: str) -> None:
        """Record a `[L<line>]` lint diagnostic message."""
        self.issues.append(f"[L{line}] {msg}")

    def _propagate_var_roles(self, targets: Sequence[ast.stmt | ast.expr], rk: str) -> None:
        """Propagate workspace role tags on simple assignment aliases (`self.s = s`)."""
        role_pairs = [
            (self.table_vars, self._cls_state.self_table if self._cls_state else None),
            (self.clock_vars, self._cls_state.self_clock if self._cls_state else None),
            (self.layout_vars, self._cls_state.self_layout if self._cls_state else None),
        ]
        for t in targets:
            if (key := _target_key(t)) is None:
                continue
            if key.startswith("self.") and not self._in_scene:
                continue
            for local_bkt, self_bkt in role_pairs:
                if rk in local_bkt:
                    local_bkt.add(key)
                    if key.startswith("self.") and self_bkt is not None:
                        self_bkt.add(key)

    def _stmts(self, stmts: Sequence[ast.stmt], scope: set[str], *, defer: bool) -> None:
        """Walk statements sequentially so RHS reads see only previously bound names."""
        for s in stmts:
            if isinstance(s, ast.Import):
                scope.update(a.asname or a.name.split(".", 1)[0] for a in s.names)
            elif isinstance(s, ast.ImportFrom):
                self._import_from(s, scope)
            elif isinstance(s, ast.Assign):
                # Evaluate RHS before binding LHS so `typing = typing` is flagged immediately.
                self._expr(s.value, scope)
                vfn = s.value.func if isinstance(s.value, ast.Call) else None
                if (
                    isinstance(vfn, ast.Name)
                    and self.kit_aliases.get(vfn.id) == "load_scene_workspace"
                ):
                    buckets = (self.layout_vars, self.clock_vars, self.table_vars)
                    cls_bkts = (
                        (
                            self._cls_state.self_layout,
                            self._cls_state.self_clock,
                            self._cls_state.self_table,
                        )
                        if self._cls_state is not None
                        else (None, None, None)
                    )
                    for t in s.targets:
                        elts = t.elts if isinstance(t, (ast.Tuple, ast.List)) else ()
                        for bkt, cbkt, el in zip(buckets, cls_bkts, elts, strict=False):
                            if (key := _target_key(el)) is not None:
                                if key.startswith("self.") and not self._in_scene:
                                    continue
                                bkt.add(key)
                                if key.startswith("self.") and cbkt is not None:
                                    cbkt.add(key)
                elif (rk := _target_key(s.value)) is not None:
                    self._propagate_var_roles(s.targets, rk)
                is_grp = self._is_group_expr(s.value)
                for t in s.targets:
                    self._check_lhs(t, scope, is_grp)
            elif isinstance(s, ast.AnnAssign):
                if s.value is not None:
                    self._expr(s.value, scope)
                    if (rk := _target_key(s.value)) is not None:
                        self._propagate_var_roles([s.target], rk)
                if not self.future_ann:
                    self._expr(s.annotation, scope)
                grp_val = self._is_group_expr(s.value) if s.value is not None else None
                self._check_lhs(s.target, scope, grp_val)
            elif isinstance(s, ast.AugAssign):
                self._expr(s.target, scope)
                if isinstance(s.target, ast.Attribute):
                    self._check_attr_write(s.target)
                self._expr(s.value, scope)
            elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if self._cls_state is None and s.name in _KIT_CALLS:
                    self._err(
                        s.lineno,
                        f"Do NOT redefine kit helper {s.name!r} locally; "
                        "import it directly from lucidia_manim_kit.",
                    )
                scope.add(s.name)
                if defer:
                    self.deferred.append((s, scope, self._cls_state))
                else:
                    self._check_fn(s, set(scope), self._cls_state)
            elif isinstance(s, ast.ClassDef):
                self._handle_class(s, scope)
            elif isinstance(s, (ast.Return, ast.Expr, ast.Assert, ast.Raise, ast.Delete)):
                for ch in (n for n in ast.iter_child_nodes(s) if isinstance(n, ast.expr)):
                    self._expr(ch, scope)
            else:
                self._compound(s, scope)

    def _compound(self, s: ast.stmt, scope: set[str]) -> None:
        """Handle loops, context managers, conditionals, and try/except headers and bodies."""
        if isinstance(s, (ast.For, ast.AsyncFor)):
            self._expr(s.iter, scope)
            _bind_target(s.target, scope)
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                self._expr(item.context_expr, scope)
                if item.optional_vars is not None:
                    _bind_target(item.optional_vars, scope)
        elif isinstance(s, ast.If):
            self._expr(s.test, scope)
            prev_if, self._in_if = self._in_if, True
            try:
                self._stmts(s.body, scope, defer=False)
            finally:
                self._in_if = prev_if
        elif isinstance(s, ast.While):
            self._expr(s.test, scope)
        elif isinstance(s, (ast.Try, ast.TryStar)):
            # Walk try body first, then except handlers, then orelse and finalbody.
            self._stmts(s.body, scope, defer=False)
            for h in s.handlers:
                if h.type is not None:
                    self._expr(h.type, scope)
                if h.name:
                    scope.add(h.name)
                self._stmts(h.body, scope, defer=False)
        skip_body = isinstance(s, (ast.If, ast.Try, ast.TryStar))
        for fld in ("body", "orelse", "finalbody"):
            if not (skip_body and fld == "body") and (sub := getattr(s, fld, None)):
                self._stmts(sub, scope, defer=False)

    def _check_lhs(self, target: ast.AST, scope: set[str], is_grp: bool | None) -> None:
        """Validate subscript/attribute targets, update Group vars, and bind target names."""
        if isinstance(target, ast.Subscript):
            self._expr(target.value, scope)
            self._expr(target.slice, scope)
        elif isinstance(target, ast.Attribute):
            self._expr(target.value, scope)
            self._check_attr_write(target)
        # Track `Group` container bindings for `Name` and `Scene` `self.<attr>` targets.
        if (
            is_grp is not None
            and (key := _target_key(target)) is not None
            and not (key.startswith("self.") and not self._in_scene)
        ):
            self.group_vars.add(key) if is_grp else self.group_vars.discard(key)
            if key.startswith("self.") and self._cls_state is not None:
                bkt = self._cls_state.self_group
                bkt.add(key) if is_grp else bkt.discard(key)
        _bind_target(target, scope)

    def _import_from(self, node: ast.ImportFrom, scope: set[str]) -> None:
        """Bind `ImportFrom` names cleanly and validate `lucidia_manim_kit` exports."""
        mod = node.module or ""
        is_kit = mod == "lucidia_manim_kit" or mod.startswith("lucidia_manim_kit.")
        is_manim = mod == "manim" or mod.startswith("manim.")
        valid_kit = set(lucidia_manim_kit.__all__) | _KIT_SYMBOLS_V28
        for a in node.names:
            if a.name == "*":
                self._err(node.lineno, "Wildcard import '*' is forbidden.")
                continue
            local = a.asname or a.name
            scope.add(local)
            # Importing `annotations` defers type-hint resolution without binding `__future__`.
            self.future_ann = self.future_ann or (mod == "__future__" and a.name == "annotations")
            if is_manim and a.name in _FORBIDDEN_MOTION_SYMBOLS:
                self._err(node.lineno, _FORBIDDEN_MOTION_MSG)
            if is_kit and a.name not in valid_kit:
                self._err(node.lineno, f"Unknown kit export {a.name!r}; valid={sorted(valid_kit)}")
            elif is_kit:
                self.kit_aliases[local] = a.name

    def _handle_class(self, cls: ast.ClassDef, scope: set[str]) -> None:
        """Inspect class inheritance, method names, and `self.<attr>` assignments."""
        for b in cls.bases:
            self._expr(b, scope)
            base_name = getattr(b, "id", getattr(b, "attr", None))
            if base_name in _FORBIDDEN_MOTION_SYMBOLS:
                self._err(cls.lineno, _FORBIDDEN_MOTION_MSG)
        scope.add(cls.name)
        is_scene = any(
            getattr(b, "id", getattr(b, "attr", None)) in _ALLOWED_SCENE_BASES for b in cls.bases
        )
        methods = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        cls_attrs = {m.name for m in methods}
        self.has_construct = self.has_construct or (is_scene and "construct" in cls_attrs)
        # Collect `self.<attr> = ...` writes so user helper attributes on Scene stay allowed.
        for n in ast.walk(cls):
            if attr := _self_attr(n, ast.Store):
                cls_attrs.add(attr)
        # Order `construct` first before helper methods inside one isolated class scope.
        ordered = [m for m in methods if m.name == "construct"]
        ordered.extend(m for m in methods if m.name != "construct")
        cls_state = _ClassScopeState(
            methods={m.name: m for m in methods},
            method_order=[m.name for m in ordered],
            cls_attrs=cls_attrs,
            is_scene=is_scene,
        )
        for m in ordered:
            self.deferred.append((m, scope, cls_state))

    def _check_attr_write(self, target: ast.Attribute) -> None:
        """Reject writes to read-only `BeatClock.total_duration`."""
        val_key = _target_key(target.value)
        is_clk = (val_key in self.clock_vars) or (
            self._in_scene and _self_attr(target.value, ast.Load) == "clock"
        )
        if is_clk and target.attr == "total_duration":
            self._err(target.lineno, "BeatClock.total_duration is read-only; do NOT assign to it.")

    def _is_group_expr(self, node: ast.AST) -> bool:
        """Return True when `node` constructs or references a non-VMobject Group container."""
        cur: ast.AST = node
        # Unwrap chained mobject transform calls like Group(...).arrange(DOWN).move_to(ORIGIN).
        while isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute):
            cur = cur.func.value
        if (key := _target_key(cur)) is not None:
            return key in self.group_vars
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name):
            return self.kit_aliases.get(cur.func.id, cur.func.id) in _GROUP_BUILDERS
        return False

    def _check_fn(self, fn: _FnNode, base: set[str], cls_state: _ClassScopeState | None) -> None:
        """Verify default args and sequential body scope for a single function/method."""
        prev = (
            self._in_scene,
            self._cls_attrs,
            self._cls_state,
            self.table_vars,
            self.clock_vars,
            self.layout_vars,
            self.group_vars,
        )
        params = _arg_names(fn.args)
        in_sc = cls_state.is_scene if cls_state is not None else False
        attrs = cls_state.cls_attrs if cls_state is not None else set()
        # Scope bare locals per function while keeping `self.*` and transitive helper bindings.
        nxt_table = {k for k in prev[3] if not k.startswith("self.") and k not in params}
        nxt_clock = {k for k in prev[4] if not k.startswith("self.") and k not in params}
        nxt_layout = {k for k in prev[5] if not k.startswith("self.") and k not in params}
        nxt_group: set[str] = set()
        if cls_state is not None:
            nxt_table.update(cls_state.self_table)
            nxt_clock.update(cls_state.self_clock)
            nxt_layout.update(cls_state.self_layout)
            nxt_group.update(cls_state.self_group)
            if fn.name in cls_state.helper_roles:
                ht, hc, hl, hg = cls_state.helper_roles[fn.name]
                nxt_table.update(ht)
                nxt_clock.update(hc)
                nxt_layout.update(hl)
                nxt_group.update(hg)
        self._in_scene, self._cls_attrs, self._cls_state = in_sc, attrs, cls_state
        self.table_vars, self.clock_vars, self.layout_vars, self.group_vars = (
            nxt_table,
            nxt_clock,
            nxt_layout,
            nxt_group,
        )
        try:
            for d in (*fn.args.defaults, *(x for x in fn.args.kw_defaults if x is not None)):
                self._expr(d, base)
            # Seed local scope with enclosing scope plus all declared parameter names.
            self._stmts(fn.body, set(base) | params, defer=False)
        finally:
            (
                self._in_scene,
                self._cls_attrs,
                self._cls_state,
                self.table_vars,
                self.clock_vars,
                self.layout_vars,
                self.group_vars,
            ) = prev

    def _expr(self, expr: ast.AST, scope: set[str]) -> None:
        """Verify identifiers, `self.*` attributes, calls, lambdas, and comprehensions."""
        if isinstance(expr, ast.Name):
            if isinstance(expr.ctx, ast.Load):
                if expr.id in _FORBIDDEN_MOTION_SYMBOLS:
                    self._err(expr.lineno, _FORBIDDEN_MOTION_MSG)
                elif expr.id not in scope:
                    self._err(expr.lineno, f"Undefined name '{expr.id}' (import/define first).")
        elif isinstance(expr, ast.Attribute):
            self._expr(expr.value, scope)
            if expr.attr in _FORBIDDEN_MOTION_SYMBOLS:
                self._err(expr.lineno, _FORBIDDEN_MOTION_MSG)
            # Reject hallucinated Scene/CanvasLayout attrs like self.mobject or layout.center.
            attr = _self_attr(expr, ast.Load) if self._in_scene else None
            val_key = _target_key(expr.value) or ""
            if attr and attr not in (_SCENE_SELF_ATTRS | self._cls_attrs):
                msg = f"Invalid Scene attribute 'self.{attr}'; use add/play/wait/remove."
                self._err(expr.lineno, msg)
            elif val_key in self.layout_vars and expr.attr not in _LAYOUT_ATTRS:
                self._err(
                    expr.lineno, f"Invalid layout attr '.{expr.attr}'; use ORIGIN/safe_width."
                )
        elif isinstance(expr, ast.Subscript):
            self._expr(expr.value, scope)
            self._expr(expr.slice, scope)
            sub_key = _target_key(expr.value)
            # Validate literal `strings['key']` / `self.strings['key']` subscript lookups.
            if (
                sub_key in self.table_vars
                and isinstance(expr.ctx, ast.Load)
                and isinstance(expr.slice, ast.Constant)
                and isinstance(expr.slice.value, str)
                and self.allowed_keys is not None
                and expr.slice.value not in self.allowed_keys
            ):
                self._err(
                    expr.lineno, f"Bad key {expr.slice.value!r}; valid={sorted(self.allowed_keys)}"
                )
        elif isinstance(expr, ast.Call):
            self._call(expr, scope)
        elif isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            cscope = set(scope)
            # Evaluate comprehension generators before checking element/key/value expressions.
            for gen in expr.generators:
                self._expr(gen.iter, cscope)
                _bind_target(gen.target, cscope)
                for cond in gen.ifs:
                    self._expr(cond, cscope)
            for v in (expr.key, expr.value) if isinstance(expr, ast.DictComp) else (expr.elt,):
                self._expr(v, cscope)
        elif isinstance(expr, ast.Lambda):
            self._expr(expr.body, set(scope) | _arg_names(expr.args))
        elif isinstance(expr, ast.NamedExpr):
            self._expr(expr.value, scope)
            scope.add(expr.target.id)
        else:
            for ch in ast.iter_child_nodes(expr):
                self._expr(ch, scope)

    def _call(self, call: ast.Call, scope: set[str]) -> None:
        """Validate call arguments, live kit signatures, raw `Text`, and `strings.get`."""
        self._expr(call.func, scope)
        for node in (*call.args, *(kw.value for kw in call.keywords)):
            self._expr(node, scope)
        fn_node = call.func
        if isinstance(fn_node, ast.Name):
            fn = fn_node.id
            orig = self.kit_aliases.get(fn)
            has_star = any(isinstance(a, ast.Starred) for a in call.args)
            starred = has_star or any(k.arg is None for k in call.keywords)
            # Bind positional/keyword args statically against live kit callable signatures.
            if orig in _KIT_CALLS and not starred:
                sig = inspect.signature(_KIT_CALLS[orig])
                try:
                    kw = {k.arg: None for k in call.keywords if k.arg is not None}
                    sig.bind(*([None] * len(call.args)), **kw)
                except TypeError as err:
                    self._err(call.lineno, f"Invalid call to {orig}{sig}: {err}")
            if fn == "Text" and "load_scene_workspace" in self.kit_aliases.values():
                self._err(call.lineno, "Forbidden raw Text(...) with load_scene_workspace.")
            # Require BeatStage/CameraStage initialization inside construct(self) with `self`.
            if orig in {"BeatStage", "CameraStage"}:
                sc_arg = _call_arg(call, 0, "scene")
                if not self._in_scene or isinstance(sc_arg, ast.Call):
                    self._err(
                        call.lineno,
                        f"Initialize {orig}(self, ...) inside construct(self) with `self`, "
                        "never at module top level or with Scene().",
                    )
            # Reject direct-to-Group Create/Write and unguarded list splats on animations.
            if fn in {"Create", "Write"} and call.args and self._is_group_expr(call.args[0]):
                self._err(call.lineno, f"{fn}(...) only works on VMobjects; use FadeIn(...).")
            if fn in _LIST_REJECTING_ANIMS and any(
                _self_attr(a, ast.Load) in {"mobjects", "foreground_mobjects"} for a in call.args
            ):
                self._err(call.lineno, f"{fn}(self.mobjects) is invalid (list, not Mobject).")
        elif isinstance(fn_node, ast.Attribute):
            self._attr_call(fn_node, call)

    def _record_helper_call(self, helper_name: str, call: ast.Call) -> None:
        """Bind `self.<helper>(...)` argument roles transitively and enqueue helper checks."""
        if self._cls_state is None or helper_name not in self._cls_state.methods:
            return
        hfn = self._cls_state.methods[helper_name]
        params = [a.arg for a in (*hfn.args.posonlyargs, *hfn.args.args) if a.arg != "self"]
        roles = self._cls_state.helper_roles.setdefault(helper_name, (set(), set(), set(), set()))
        # Propagate table, clock, layout, and Group roles across helper call boundaries.
        kw_pairs = [(kw.arg, kw.value) for kw in call.keywords if kw.arg]
        for pname, arg in [*zip(params, call.args, strict=False), *kw_pairs]:
            akey = _target_key(arg)
            if akey in self.table_vars:
                roles[0].add(pname)
            if akey in self.clock_vars:
                roles[1].add(pname)
            if akey in self.layout_vars:
                roles[2].add(pname)
            if self._is_group_expr(arg):
                roles[3].add(pname)
        # Re-enqueue callee whenever new parameter roles expand beyond last-checked roles.
        cur = _freeze_roles(roles)
        prev = self._checked_roles.get(helper_name)
        grew = prev is None or any(not (c <= p) for c, p in zip(cur, prev, strict=True))
        if grew and helper_name not in self._bfs_queue:
            self._bfs_queue.append(helper_name)

    def _attr_call(self, fn_node: ast.Attribute, call: ast.Call) -> None:
        """Validate `Scene.play`/`wait`, `BeatClock.spend`/`at`, and `strings.get` calls."""
        s_attr = _self_attr(fn_node, ast.Load) if self._in_scene else None
        if s_attr is not None and self._cls_state is not None and s_attr in self._cls_state.methods:
            self._record_helper_call(s_attr, call)
        val_key = _target_key(fn_node.value) or ""
        if s_attr == "play":
            self._check_scene_play(call)
        elif s_attr == "wait":
            dur = _call_arg(call, 0, "duration")
            if dur is not None and _is_non_positive_num(dur):
                self._err(call.lineno, "self.wait(duration) requires duration > 0.")
        elif val_key in self.clock_vars:
            # Enforce float timestamps on `spend` and string tokens on `at`.
            a0 = _call_arg(call, 0, "target_time" if fn_node.attr == "spend" else "word")
            if isinstance(a0, ast.Constant):
                is_num = not isinstance(a0.value, bool) and isinstance(a0.value, (int, float))
                if fn_node.attr == "spend" and not is_num:
                    self._err(call.lineno, "BeatClock.spend(t) needs float; use clock.at('word').")
                elif fn_node.attr == "at" and not isinstance(a0.value, str):
                    self._err(call.lineno, "BeatClock.at(word) requires a spoken word string.")
                elif (
                    fn_node.attr == "at"
                    and isinstance(a0.value, str)
                    and re.fullmatch(r"b\d+_[a-z0-9_]+", a0.value)
                ):
                    self._err(
                        call.lineno,
                        f"BeatClock.at({a0.value!r}) expects a spoken word, not a beat_id; "
                        "use clock.beat_start('<beat_id>') or "
                        "end_time=clock.beat_end('<beat_id>').",
                    )
        elif val_key in self.table_vars and fn_node.attr == "get":
            # Require single literal/variable key lookup matching manifest keys.
            if len(call.args) != 1 or call.keywords:
                self._err(
                    call.lineno, "LocaleStringTable.get(key) takes strictly 1 positional arg."
                )
            arg0 = call.args[0] if call.args else None
            k = arg0.value if isinstance(arg0, ast.Constant) else None
            if self.allowed_keys is not None and isinstance(k, str) and k not in self.allowed_keys:
                self._err(call.lineno, f"Bad key {k!r}; valid={sorted(self.allowed_keys)}")

    def _check_scene_play(self, call: ast.Call) -> None:
        """Validate `self.play(...)` receives non-empty Manim `Animation` expressions.

        Args:
            call: AST `Call` node targeting `self.play(...)`.
        """
        if not call.args:
            self._err(call.lineno, "self.play(...) requires >=1 Animation; use self.wait(dt).")
            return
        for arg in call.args:
            if isinstance(arg, ast.Constant):
                self._err(call.lineno, "self.play(...) needs Animations, not literals/Ellipsis.")
            elif isinstance(arg, ast.Starred):
                v = arg.value
                if isinstance(v, (ast.List, ast.Tuple, ast.Set)) and not v.elts:
                    self._err(call.lineno, "self.play(*[]) passes no animations.")
                elif not self._in_if and any(
                    _self_attr(n, ast.Load) in {"mobjects", "foreground_mobjects"}
                    for n in ast.walk(v)
                ):
                    self._err(
                        call.lineno, "Unguarded self.play(*[...self.mobjects]) fails if empty."
                    )
            elif (
                isinstance(arg, ast.Call)
                and isinstance(arg.func, ast.Attribute)
                and arg.func.attr in _STAGE_DIRECT_METHODS
            ):
                self._err(
                    call.lineno,
                    f"Do NOT wrap stage.{arg.func.attr}(...) inside self.play(...); "
                    "call stage methods directly as standalone statements.",
                )


# Public entry point combining `static_guard` and deterministic AST/signature scene lint.
def lint_scene_candidate(
    source_code: str, visual_style: VisualStyle, *, allowed_string_keys: Sequence[str] | None = None
) -> SceneLintReport:
    """Validate candidate scene source with security guards and deterministic static checks.

    Args:
        source_code: Candidate Python (Manim) or JS/TS scene source string.
        visual_style: Target `VisualStyle` engine selecting Manim vs JS checks.
        allowed_string_keys: Optional whitelist of valid `strings.get(...)` keys.

    Returns:
        `SceneLintReport` with `passed` status and deduplicated `[L<n>]` issues.
    """
    try:
        static_guard.validate_scene_source(source_code, visual_style)
    except StaticGuardError as err:
        return SceneLintReport(passed=False, issues=(str(err),))
    if visual_style == VisualStyle.REMOTION_MOTION:
        # Dispatch Remotion TSX scenes through the pure deterministic TSX linter.
        remotion_issues = lint_remotion_source(source_code, allowed_string_keys=allowed_string_keys)
        deduped_rm = tuple(dict.fromkeys(remotion_issues))
        return SceneLintReport(passed=len(deduped_rm) == 0, issues=deduped_rm)
    if visual_style != VisualStyle.MANIM_TECHNICAL:
        return SceneLintReport(passed=True, issues=())
    keys = frozenset(allowed_string_keys) if allowed_string_keys is not None else None
    checker = _SceneAstChecker(allowed_keys=keys)
    tree = ast.parse(source_code)
    checker.check_module(tree)
    checker.issues.extend(lint_stage_and_i18n(tree))
    deduped = tuple(dict.fromkeys(checker.issues))
    return SceneLintReport(passed=len(deduped) == 0, issues=deduped)


# Sorted package exports required by Ruff RUF022.
__all__ = ["SceneLintReport", "lint_scene_candidate"]
