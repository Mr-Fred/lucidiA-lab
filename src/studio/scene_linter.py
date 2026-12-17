"""Deterministic pre-Manim AST, scope, signature, and key verifier (`src.studio.scene_linter`).

Catches undefined names, hallucinated `Scene` `self.*` attributes, mismatched
`lucidia_manim_kit` call signatures, and unknown localization keys before Manim runs.
"""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Sequence
from dataclasses import dataclass

import lucidia_manim_kit
from src.studio import static_guard
from src.studio.exceptions import StaticGuardError
from src.studio.models import VisualStyle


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
_KIT_CALLS: dict[str, object] = {
    n: getattr(lucidia_manim_kit, n)
    for n in _ws(
        "load_scene_workspace safe_text code_card architecture_dag dim_and_reveal_tex "
        "attribution_footer wrap_localized_text srt_from_alignment"
    )
}
_GROUP_BUILDERS: frozenset[str] = _ws("Group code_card architecture_dag dim_and_reveal_tex")
_LIST_REJECTING_ANIMS: frozenset[str] = _ws(
    "FadeOut FadeIn Create Write Uncreate GrowFromCenter Indicate Transform ReplacementTransform"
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
    scope.update(
        n.id
        for n in ast.walk(target)
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
    )


# Extract `self.<attr>` name when `node` matches `ctx` (`ast.Load` or `ast.Store`).
def _self_attr(node: ast.AST, ctx: type[ast.expr_context]) -> str | None:
    """Return attribute name when `node` accesses `self.<attr>` in `ctx`."""
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ctx):
        v = node.value
        return node.attr if isinstance(v, ast.Name) and v.id == "self" else None
    return None


# Collect all parameter names from an `ast.arguments` node.
def _arg_names(args: ast.arguments) -> set[str]:
    """Return parameter identifier names from `args`."""
    ex = [a.arg for a in (args.vararg, args.kwarg) if a is not None]
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)} | set(ex)


# Return True when `node` is a static int/float literal `<= 0` (excluding booleans).
def _is_non_positive_num(node: ast.AST) -> bool:
    """Return True when an AST expression is a numeric constant `<= 0`.

    Args:
        node: Parsed AST expression for a wait duration argument.

    Returns:
        True if `node` statically evaluates to a numeric constant `<= 0`.
    """
    if isinstance(node, ast.Constant) and isinstance(v := node.value, (int, float)):
        return not isinstance(v, bool) and v <= 0
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        op = node.operand
        if isinstance(op, ast.Constant) and isinstance(v := op.value, (int, float)):
            return not isinstance(v, bool) and v >= 0
    return False


type _FnNode = ast.FunctionDef | ast.AsyncFunctionDef
type _FnTask = tuple[_FnNode, set[str], bool, set[str]]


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
        self.deferred: list[_FnTask] = []
        self._cls_attrs: set[str] = set()
        self.group_vars: set[str] = set()

    def check_module(self, tree: ast.Module) -> None:
        """Run Pass 1 (module scope) and Pass 2 (callable bodies) on `tree`.

        Args:
            tree: Parsed Python AST module for the candidate scene source.
        """
        # Pass 1 walks module statements top-to-bottom; Pass 2 inspects deferred callables.
        self._stmts(tree.body, set(_SAFE_BUILTINS), defer=True)
        for fn, base_scope, in_scene, cls_attrs in self.deferred:
            self._check_fn(fn, base_scope, in_scene, cls_attrs)
        if not self.has_construct:
            self._err(1, "Missing Scene subclass with `def construct(self) -> None:`.")

    def _err(self, line: int, msg: str) -> None:
        """Record a `[L<line>]` lint diagnostic message."""
        self.issues.append(f"[L{line}] {msg}")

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
                alias = self.kit_aliases.get(vfn.id) if isinstance(vfn, ast.Name) else None
                if alias == "load_scene_workspace":
                    for t in s.targets:
                        elts = t.elts if isinstance(t, ast.Tuple) else ()
                        if len(elts) >= 2 and isinstance(elts[1], ast.Name):
                            self.clock_vars.add(elts[1].id)
                        if len(elts) >= 3 and isinstance(elts[2], ast.Name):
                            self.table_vars.add(elts[2].id)
                is_grp = self._is_group_expr(s.value)
                for t in s.targets:
                    if isinstance(t, ast.Subscript):
                        self._expr(t.value, scope)
                        self._expr(t.slice, scope)
                    elif isinstance(t, ast.Attribute):
                        self._expr(t.value, scope)
                        self._check_attr_write(t)
                    if isinstance(t, ast.Name):
                        self.group_vars.add(t.id) if is_grp else self.group_vars.discard(t.id)
                    _bind_target(t, scope)
            elif isinstance(s, ast.AnnAssign):
                if s.value is not None:
                    self._expr(s.value, scope)
                    if isinstance(s.target, ast.Name):
                        nm = s.target.id
                        self.group_vars.add(nm) if self._is_group_expr(s.value) else (
                            self.group_vars.discard(nm)
                        )
                if not self.future_ann:
                    self._expr(s.annotation, scope)
                if isinstance(s.target, ast.Attribute):
                    self._expr(s.target.value, scope)
                    self._check_attr_write(s.target)
                _bind_target(s.target, scope)
            elif isinstance(s, ast.AugAssign):
                self._expr(s.target, scope)
                if isinstance(s.target, ast.Attribute):
                    self._check_attr_write(s.target)
                self._expr(s.value, scope)
            elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope.add(s.name)
                if defer:
                    self.deferred.append((s, scope, self._in_scene, self._cls_attrs))
                else:
                    self._check_fn(s, set(scope), self._in_scene, self._cls_attrs)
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
            prev_if = self._in_if
            self._in_if = True
            try:
                self._stmts(s.body, scope, defer=False)
            finally:
                self._in_if = prev_if
            if s.orelse:
                self._stmts(s.orelse, scope, defer=False)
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
        skip = {"body", "orelse"} if isinstance(s, ast.If) else set()
        if isinstance(s, (ast.Try, ast.TryStar)):
            skip = {"body"}
        for field in ("body", "orelse", "finalbody"):
            if field not in skip and (sub := getattr(s, field, None)):
                self._stmts(sub, scope, defer=False)

    def _import_from(self, node: ast.ImportFrom, scope: set[str]) -> None:
        """Bind `ImportFrom` names cleanly and validate `lucidia_manim_kit` exports."""
        mod = node.module or ""
        is_kit = mod == "lucidia_manim_kit" or mod.startswith("lucidia_manim_kit.")
        valid_kit = set(lucidia_manim_kit.__all__)
        for a in node.names:
            if a.name == "*":
                self._err(node.lineno, "Wildcard import '*' is forbidden.")
                continue
            local = a.asname or a.name
            scope.add(local)
            # Importing `annotations` defers type-hint resolution without binding `__future__`.
            self.future_ann = self.future_ann or (mod == "__future__" and a.name == "annotations")
            if is_kit and a.name not in valid_kit:
                self._err(node.lineno, f"Unknown kit export {a.name!r}; valid={sorted(valid_kit)}")
            elif is_kit:
                self.kit_aliases[local] = a.name

    def _handle_class(self, cls: ast.ClassDef, scope: set[str]) -> None:
        """Inspect class inheritance, method names, and `self.<attr>` assignments."""
        for b in cls.bases:
            self._expr(b, scope)
        scope.add(cls.name)
        is_scene = any(getattr(b, "id", getattr(b, "attr", None)) == "Scene" for b in cls.bases)
        methods = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        cls_attrs = {m.name for m in methods}
        self.has_construct = self.has_construct or (is_scene and "construct" in cls_attrs)
        # Collect `self.<attr> = ...` writes so user helper attributes on Scene stay allowed.
        for n in ast.walk(cls):
            if attr := _self_attr(n, ast.Store):
                cls_attrs.add(attr)
        for m in methods:
            self.deferred.append((m, scope, is_scene, cls_attrs))

    def _check_attr_write(self, target: ast.Attribute) -> None:
        """Reject writes to read-only `BeatClock.total_duration`."""
        val = target.value
        is_clk = (isinstance(val, ast.Name) and val.id in self.clock_vars) or (
            self._in_scene and _self_attr(val, ast.Load) == "clock"
        )
        if is_clk and target.attr == "total_duration":
            self._err(target.lineno, "BeatClock.total_duration is read-only; do NOT assign to it.")

    def _is_group_expr(self, node: ast.AST) -> bool:
        """Return True when `node` constructs or references a non-VMobject Group container."""
        if isinstance(node, ast.Name):
            return node.id in self.group_vars
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            return self.kit_aliases.get(node.func.id, node.func.id) in _GROUP_BUILDERS
        return False

    def _check_fn(self, fn: _FnNode, base: set[str], in_sc: bool, attrs: set[str]) -> None:
        """Verify default args and sequential body scope for a single function/method."""
        prev = (self._in_scene, self._cls_attrs, self.group_vars)
        self._in_scene, self._cls_attrs, self.group_vars = in_sc, attrs, set()
        try:
            for d in (*fn.args.defaults, *(x for x in fn.args.kw_defaults if x is not None)):
                self._expr(d, base)
            # Seed local scope with enclosing scope plus all declared parameter names.
            self._stmts(fn.body, set(base) | _arg_names(fn.args), defer=False)
        finally:
            self._in_scene, self._cls_attrs, self.group_vars = prev

    def _expr(self, expr: ast.AST, scope: set[str]) -> None:
        """Verify identifiers, `self.*` attributes, calls, lambdas, and comprehensions."""
        if isinstance(expr, ast.Name):
            if isinstance(expr.ctx, ast.Load) and expr.id not in scope:
                self._err(expr.lineno, f"Undefined name '{expr.id}' (import/define first).")
        elif isinstance(expr, ast.Attribute):
            self._expr(expr.value, scope)
            # Reject hallucinated Scene helpers like `self.mobject` or `self.rectangle`.
            attr = _self_attr(expr, ast.Load) if self._in_scene else None
            if attr and attr not in (_SCENE_SELF_ATTRS | self._cls_attrs):
                self._err(
                    expr.lineno,
                    f"Invalid Scene attribute 'self.{attr}'; self has only add/play/wait/remove.",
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
            orig = self.kit_aliases.get(fn_node.id)
            starred = any(isinstance(a, ast.Starred) for a in call.args) or any(
                k.arg is None for k in call.keywords
            )
            # Bind positional/keyword args statically against live kit callable signatures.
            if orig in _KIT_CALLS and not starred:
                sig = inspect.signature(_KIT_CALLS[orig])  # type: ignore[arg-type]
                try:
                    kw = {k.arg: None for k in call.keywords if k.arg is not None}
                    sig.bind(*([None] * len(call.args)), **kw)
                except TypeError as err:
                    self._err(call.lineno, f"Invalid call to {orig}{sig}: {err}")
            # Forbid mixing unscaled raw `Text(...)` into `load_scene_workspace` scenes.
            if fn_node.id == "Text" and "load_scene_workspace" in self.kit_aliases.values():
                self._err(call.lineno, "Forbidden raw Text(...) with load_scene_workspace.")
            # Forbid Create/Write on non-VMobject Group and kit container outputs.
            if (
                fn_node.id in {"Create", "Write"}
                and call.args
                and self._is_group_expr(call.args[0])
            ):
                msg = f"{fn_node.id}(...) only works on VMobjects; use FadeIn(...) instead."
                self._err(call.lineno, msg)
            # Forbid passing Python list `self.mobjects` directly to Animation classes.
            if fn_node.id in _LIST_REJECTING_ANIMS and any(
                _self_attr(a, ast.Load) in {"mobjects", "foreground_mobjects"} for a in call.args
            ):
                self._err(
                    call.lineno, f"{fn_node.id}(self.mobjects) is invalid (list, not Mobject)."
                )
        elif isinstance(fn_node, ast.Attribute):
            # Reject empty/literal Scene.play calls, unguarded *mobjects, and wait(<=0).
            s_attr = _self_attr(fn_node, ast.Load) if self._in_scene else None
            if s_attr == "play":
                self._check_scene_play(call)
            elif s_attr == "wait":
                kws = [k.value for k in call.keywords if k.arg == "duration"]
                dur = call.args[0] if call.args else (kws[0] if kws else None)
                if dur is not None and _is_non_positive_num(dur):
                    self._err(call.lineno, "self.wait(duration) requires duration > 0.")
            elif (
                fn_node.attr == "get"
                and isinstance(fn_node.value, ast.Name)
                and fn_node.value.id in self.table_vars
            ):
                if len(call.args) != 1 or call.keywords:
                    self._err(
                        call.lineno, "LocaleStringTable.get(key) takes strictly 1 positional arg."
                    )
                arg0 = call.args[0] if call.args else None
                if (
                    self.allowed_keys is not None
                    and isinstance(arg0, ast.Constant)
                    and isinstance(k := arg0.value, str)
                    and k not in self.allowed_keys
                ):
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
    if visual_style != VisualStyle.MANIM_TECHNICAL:
        return SceneLintReport(passed=True, issues=())
    keys = frozenset(allowed_string_keys) if allowed_string_keys is not None else None
    checker = _SceneAstChecker(allowed_keys=keys)
    checker.check_module(ast.parse(source_code))
    deduped = tuple(dict.fromkeys(checker.issues))
    return SceneLintReport(passed=len(deduped) == 0, issues=deduped)


# Sorted package exports required by Ruff RUF022.
__all__ = ["SceneLintReport", "lint_scene_candidate"]
