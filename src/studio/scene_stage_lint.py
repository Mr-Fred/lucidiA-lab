"""Pure AST stage-lifecycle and hardcoded-prose linter (`scene_stage_lint`).

Enforces deterministic `< 2ms` Manim `BeatStage` and localization checks on
workspace-backed scenes without executing untrusted code or importing adapters.
"""

from __future__ import annotations

import ast
import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS
from src.studio.scene_contract_lint import lint_scene_contracts, propagate_helper_bindings


# Split whitespace-separated identifier tokens into a frozenset concisely.
def _ws(raw: str) -> frozenset[str]:
    """Return frozenset of non-whitespace tokens in `raw`."""
    return frozenset(re.findall(r"\S+", raw))


# Pango XML tag stripper used solely for `MarkupText` and `markup_highlight`.
_PANGO_TAG_RE = re.compile(r"<[^>]+>")
_OUTER_PUNCT = ".,:;!?-\u2013\u2014\"'()[]"

# Public kit symbols recognized when collecting `from lucidia_manim_kit import ...`.
_KIT_SYMBOLS = _ws(
    "BeatStage CameraStage EDITORIAL_LIGHT LucidiaPalette STUDIO_DARK animate_flow "
    "architecture_dag attribution_footer barrier_split callout_pointer feature_cards "
    "highlight_code_lines load_scene_workspace lucide_icon markup_highlight "
    "SceneWorkspace framed_media_card load_workspace_media_assets media_backdrop_layer "
    "mini_bar_chart morph_beat resolve_cue_times resolve_palette safe_text spotlight_sequence"
)
_STAGE_CLASSES = _ws("BeatStage CameraStage")
_STAGE_MOTION_METHODS = _ws(
    "animate_flow dock_and_zoom focus_zoom highlight_code_lines morph_beat "
    "present_with_media reveal_vdict_part spotlight spotlight_sequence step_reveal"
)
_STANDALONE_MOTION_CALLS = _ws("animate_flow highlight_code_lines morph_beat spotlight_sequence")
_MANIM_MOTION_CALLS = _ws("Create GrowArrow LaggedStart Write")
# Constructor/kit names that return Manim mobjects rather than plain strings.
_MOBJECT_CALLS = _ws(
    "Circle Group ImageMobject MarkupText Rectangle RoundedRectangle Text VDict VGroup "
    "architecture_dag attribution_footer barrier_split callout_pointer code_card "
    "dim_and_reveal_tex feature_cards framed_media_card lucide_icon markup_highlight "
    "media_backdrop_layer mini_bar_chart safe_text"
)
# UI text positions: `canon -> (pos, kw_name, strip_markup)`.
_UI_TEXT_POS: dict[str, tuple[int, str, bool]] = {
    "MarkupText": (0, "text", True),
    "Text": (0, "text", False),
    "callout_pointer": (1, "label", False),
    "markup_highlight": (0, "markup_text", True),
    "safe_text": (0, "text", False),
}
# Pair-sequence builders: `canon -> (kw_name, text_indices)`.
_PAIR_TEXT_POS: dict[str, tuple[str, tuple[int, ...]]] = {
    "architecture_dag": ("nodes", (1,)),
    "feature_cards": ("cards", (0, 1)),
    "mini_bar_chart": ("bars", (0,)),
}
# Kit calls whose string args never count as beat UI text copy.
_SKIP_TEXT_CALLS = _ws(
    "animate_flow attribution_footer highlight_code_lines lucide_icon "
    "framed_media_card load_workspace_media_assets media_backdrop_layer "
    "resolve_cue_times resolve_palette spotlight_sequence"
)
_PLAY_ADD_ANIMS = _ws("Create FadeIn Write")
_FN_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
type _FnNode = ast.FunctionDef | ast.AsyncFunctionDef
type _TextRef = tuple[Literal["key", "lit"], str]


# Return identifier name for `Name` or `'self.<attr>'` for `self` attribute access.
def _target_key(node: ast.AST | None) -> str | None:
    """Return `'self.<attr>'` for `self` attribute access or identifier name for `Name`."""
    if isinstance(node, ast.Name):
        return node.id
    is_self = isinstance(node, ast.Attribute) and getattr(node.value, "id", None) == "self"
    return f"self.{node.attr}" if is_self and isinstance(node, ast.Attribute) else None


# Return True when `expr` calls a Manim or kit constructor returning a mobject.
def _is_mobject_call(expr: ast.AST, aliases: dict[str, str]) -> bool:
    """Return True if `expr` constructs a Manim mobject instead of a plain string."""
    fn = expr.func if isinstance(expr, ast.Call) else None
    return isinstance(fn, ast.Name) and aliases.get(fn.id, fn.id) in _MOBJECT_CALLS


# Flag hardcoded UI prose string literals (>=4 chars with letters) bypassing `strings.get(...)`.
def _flag_prose(node: ast.AST | None, lineno: int, ctx: str, issues: list[str]) -> None:
    """Append hardcoded-UI-string issue if `node` is a prose string constant."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        s = node.value.strip()
        if len(s) >= 4 and any(ch.isalpha() for ch in s):
            msg = f"Hardcoded UI string {node.value!r} in {ctx}; use strings.get('<key>')."
            issues.append(f"[L{lineno}] {msg}")


# Extract positional or keyword argument expression from an AST Call node.
def _call_arg(call: ast.Call, pos: int, kw_name: str) -> ast.AST | None:
    """Return positional argument `pos` or keyword argument `kw_name` if present."""
    if len(call.args) > pos:
        return call.args[pos]
    return next((kw.value for kw in call.keywords if kw.arg == kw_name), None)


# Collect imported `lucidia_manim_kit` local aliases mapped to canonical symbol names.
def _collect_kit_aliases(tree: ast.Module) -> dict[str, str]:
    """Return `{local_name: canonical_kit_symbol}` for relevant kit imports."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (
            (m := node.module or "") == "lucidia_manim_kit" or m.startswith("lucidia_manim_kit.")
        ):
            aliases.update(
                {a.asname or a.name: a.name for a in node.names if a.name in _KIT_SYMBOLS}
            )
    return aliases


# Scan statements in one scope (without crossing nested defs) for strings/stage bindings.
def _scan_direct_bindings(
    stmts: Sequence[ast.stmt],
    aliases: dict[str, str],
    s_v: set[str],
    g_v: set[str],
    *,
    allow_self: bool,
) -> None:
    """Record direct `load_scene_workspace`, stage, and alias assignments from `stmts`."""
    for st in stmts:
        if isinstance(st, (*_FN_TYPES, ast.ClassDef)):
            continue
        if isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None:
            tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
            val = st.value
            fn = val.func if isinstance(val, ast.Call) else None
            canon = aliases.get(fn.id, "") if isinstance(fn, ast.Name) else ""
            t0 = tgts[0] if len(tgts) == 1 else None
            if (
                canon == "load_scene_workspace"
                and isinstance(t0, (ast.Tuple, ast.List))
                and len(t0.elts) >= 3
            ):
                if (sk := _target_key(t0.elts[2])) and (allow_self or not sk.startswith("self.")):
                    s_v.add(sk)
                continue
            rk = _target_key(val)
            for t in tgts:
                if (tk := _target_key(t)) and (allow_self or not tk.startswith("self.")):
                    if canon in _STAGE_CLASSES or rk in g_v:
                        g_v.add(tk)
                    if rk in s_v:
                        s_v.add(tk)
        else:
            # Recurse into compound statement blocks without crossing nested defs.
            subs = [getattr(st, f, ()) for f in ("body", "orelse", "finalbody")]
            subs.extend(h.body for h in getattr(st, "handlers", ()))
            for sub in subs:
                if sub:
                    _scan_direct_bindings(sub, aliases, s_v, g_v, allow_self=allow_self)


# Collect per-function and per-class scoped `strings` and `BeatStage` bindings.
def _collect_bindings(
    tree: ast.Module, aliases: dict[str, str]
) -> tuple[set[str], set[str], dict[int, tuple[set[str], set[str]]]]:
    """Return `(mod_str, mod_stg, fn_bindings)` scoped per function and class."""
    mod_s: set[str] = set()
    mod_g: set[str] = set()
    fn_b: dict[int, tuple[set[str], set[str]]] = {}
    _scan_direct_bindings(tree.body, aliases, mod_s, mod_g, allow_self=False)

    def _reg(fn: _FnNode, os: set[str], og: set[str], *, allow_self: bool) -> None:
        """Register scoped string and stage bindings for one function node.

        Args:
            fn: Function AST node whose body is scanned for bindings.
            os: Outer string-table variable/attribute bindings visible to `fn`.
            og: Outer stage variable/attribute bindings visible to `fn`.
            allow_self: Whether `self.*` assignments should be recorded.
        """
        a = fn.args
        ps = {p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)}
        ps.update(x.arg for x in (a.vararg, a.kwarg) if x)
        fs, fg = {k for k in os if k not in ps}, {k for k in og if k not in ps}
        _scan_direct_bindings(fn.body, aliases, fs, fg, allow_self=allow_self)
        fn_b[id(fn)] = (fs, fg)

    for stmt in tree.body:
        if isinstance(stmt, _FN_TYPES):
            _reg(stmt, mod_s, mod_g, allow_self=False)
        elif isinstance(stmt, ast.ClassDef):
            fns = [f for f in stmt.body if isinstance(f, _FN_TYPES)]
            cs: set[str] = set()
            cg: set[str] = set()
            # Scan class methods first so `self.*` bindings apply across the Scene class.
            for m in fns:
                ts, tg = set(mod_s), set(mod_g)
                _scan_direct_bindings(m.body, aliases, ts, tg, allow_self=True)
                cs.update(k for k in ts if k.startswith("self."))
                cg.update(k for k in tg if k.startswith("self."))
            for m in fns:
                _reg(m, mod_s | cs, mod_g | cg, allow_self=True)
            propagate_helper_bindings({f.name: f for f in fns}, aliases, fn_b)
        if isinstance(stmt, (*_FN_TYPES, ast.ClassDef)):
            for sub in ast.walk(stmt):
                if isinstance(sub, _FN_TYPES) and id(sub) not in fn_b:
                    _reg(sub, mod_s, mod_g, allow_self=isinstance(stmt, ast.ClassDef))
    return mod_s, mod_g, fn_b


# Yield `(node, string_vars, stage_vars)` for every AST node in `tree` under active scope.
def _iter_scoped_nodes(
    node: ast.AST, cs: set[str], cg: set[str], fn_b: dict[int, tuple[set[str], set[str]]]
) -> Iterator[tuple[ast.AST, set[str], set[str]]]:
    """Traverse `node` yielding each node paired with its lexical/class-scoped bindings."""
    yield (node, cs, cg)
    ns, ng = fn_b.get(id(node), (cs, cg)) if isinstance(node, _FN_TYPES) else (cs, cg)
    for ch in ast.iter_child_nodes(node):
        yield from _iter_scoped_nodes(ch, ns, ng, fn_b)


# Return True when `expr` is a raw string literal, `.get(...)`, or `strings["..."]` subscript.
def _is_raw_text_expr(expr: ast.AST | None, string_vars: set[str]) -> bool:
    """Return True if `expr` evaluates directly to text instead of a Manim mobject."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return True
    # Match `strings["key"]` subscripts matching `LocaleStringTable.__getitem__`.
    if (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.slice, ast.Constant)
        and isinstance(expr.slice.value, str)
        and (_target_key(expr.value) or "") in string_vars
    ):
        return True
    fn = expr.func if isinstance(expr, ast.Call) else None
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "get"
        and (_target_key(fn.value) or "") in string_vars
    )


# Check shape, types, duplicates, and hardcoded prose in `feature_cards` or `architecture_dag`.
def _check_pair_sequence(
    seq_node: ast.AST | None, canon: str, ln: int, aliases: dict[str, str], issues: list[str]
) -> None:
    """Flag malformed items, mobject/non-str values, duplicates, and hardcoded prose."""
    if not isinstance(seq_node, (ast.List, ast.Tuple)):
        return
    # For architecture_dag, inspect ONLY label index 1 for prose so ASCII node_id stays allowed.
    prose_idx = (0, 1) if canon == "feature_cards" else (1,)
    for elt in seq_node.elts:
        if not isinstance(elt, (ast.List, ast.Tuple)):
            # architecture_dag accepts plain string labels in addition to (node_id, label) pairs.
            if canon == "architecture_dag":
                if _is_mobject_call(elt, aliases):
                    issues.append(
                        f"[L{ln}] {canon}(...) expects plain str values "
                        "(e.g. strings.get('<key>')), not Manim mobjects."
                    )
                elif isinstance(elt, ast.Constant) and not isinstance(elt.value, str):
                    issues.append(
                        f"[L{ln}] {canon}(...) items must be strings, "
                        f"not {type(elt.value).__name__}."
                    )
                else:
                    _flag_prose(elt, ln, f"{canon}(...)", issues)
                continue
            issues.append(
                f"[L{ln}] {canon}(...) items must be 2-tuples of strings "
                "(never raw strings or 3-tuples)."
            )
            continue
        if len(elt.elts) != 2:
            issues.append(
                f"[L{ln}] {canon}(...) items must be 2-tuples of strings "
                "(never raw strings or 3-tuples)."
            )
            continue
        for item in elt.elts:
            if _is_mobject_call(item, aliases):
                issues.append(
                    f"[L{ln}] {canon}(...) expects plain str values "
                    "(e.g. strings.get('<key>')), not Manim mobjects."
                )
            elif isinstance(item, ast.Constant) and not isinstance(item.value, str):
                issues.append(
                    f"[L{ln}] {canon}(...) items must be strings, not {type(item.value).__name__}."
                )
        for idx in prose_idx:
            _flag_prose(elt.elts[idx], ln, f"{canon}(...)", issues)
        if canon == "feature_cards" and ast.dump(elt.elts[0]) == ast.dump(elt.elts[1]):
            issues.append(
                f"[L{ln}] feature_cards(...) card title and body repeat the same value; "
                "use distinct keys/strings."
            )


# Validate `architecture_dag(..., edges=...)` entries are 2-tuples of node_id strings.
def _check_dag_edges(
    edges_node: ast.AST | None, ln: int, aliases: dict[str, str], issues: list[str]
) -> None:
    """Flag non-2-tuple or non-string endpoints passed to `architecture_dag(..., edges=...)`."""
    if not isinstance(edges_node, (ast.List, ast.Tuple)):
        return
    for elt in edges_node.elts:
        if not isinstance(elt, (ast.List, ast.Tuple)) or len(elt.elts) != 2:
            issues.append(
                f"[L{ln}] architecture_dag(..., edges=...) items must be "
                "2-tuples of node_id strings."
            )
            continue
        # Reject mobject calls or non-(str|int) constants passed as DAG edge endpoints.
        if any(
            _is_mobject_call(ep, aliases)
            or (
                isinstance(ep, ast.Constant)
                and (isinstance(ep.value, bool) or not isinstance(ep.value, (str, int)))
            )
            for ep in elt.elts
        ):
            issues.append(
                f"[L{ln}] architecture_dag(..., edges=...) endpoints must be node_id strings "
                "or integer node indices."
            )


# Normalize a UI literal to NFC, collapsed whitespace, and casefolded alphanumeric core.
def _normalize_lit(raw: str, *, strip_markup: bool = False) -> str | None:
    """Normalize UI text literal for comparison, ignoring blank or punctuation-only text."""
    txt = unicodedata.normalize("NFC", raw)
    txt = _PANGO_TAG_RE.sub("", txt) if strip_markup else txt
    collapsed = " ".join(txt.split()).casefold()
    stripped = collapsed.strip(_OUTER_PUNCT).strip()
    core = stripped if any(ch.isalnum() for ch in stripped) else collapsed
    return core if any(ch.isalnum() for ch in core) else None


# Snapshot of beat progress, seen text refs, and local/self variable bindings.
@dataclass
class _WalkState:
    """Chronological beat state, seen refs, variable bindings, and role tags."""

    beat: int = 0
    hdr: set[_TextRef] = field(default_factory=set)
    body: set[_TextRef] = field(default_factory=set)
    seen: dict[_TextRef, int] = field(default_factory=dict)
    refs: dict[str, set[_TextRef]] = field(default_factory=dict)
    asts: dict[str, tuple[ast.AST, ...]] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=lambda: {"strings": "str", "clock": "clk"})

    def clone(self, *, only_self: bool = False) -> _WalkState:
        """Return an isolated snapshot (preserving only `self.*`/globals when `only_self`)."""
        st, sf, keep = (
            _WalkState(self.beat, set(self.hdr), set(self.body), dict(self.seen)),
            "self.",
            {"strings", "clock"},
        )
        st.refs = {k: set(v) for k, v in self.refs.items() if not only_self or k.startswith(sf)}
        st.asts = {k: v for k, v in self.asts.items() if not only_self or k.startswith(sf)}
        st.roles = {
            k: v for k, v in self.roles.items() if not only_self or k in keep or k.startswith(sf)
        }
        return st


# Chronological AST walker enforcing R3 duplicate-label and string-recycling rules.
class _DupTracker:
    """Walk `construct()` chronologically to catch header/body duplication and recycling."""

    def __init__(self, aliases: dict[str, str], methods: dict[str, _FnNode]) -> None:
        """Initialize the duplicate-label tracker for a scene AST.

        Args:
            aliases: Mapping from local imported names to canonical kit symbols.
            methods: Mapping from scene method names to parsed AST function nodes.
        """
        self.aliases, self.methods = aliases, methods
        self.issues: list[str] = []
        self.st = _WalkState()
        self.stack: frozenset[str] = frozenset({"construct"})

    def _skey(self, expr: ast.AST) -> str | None:
        """Return stripped key when `expr` is `<str_var>.get('<k>')` or `<str_var>['<k>']`."""
        # Support `LocaleStringTable.__getitem__` subscript syntax alongside `.get(...)`.
        if (
            isinstance(expr, ast.Subscript)
            and self.st.roles.get(_target_key(expr.value) or "") == "str"
            and isinstance(expr.slice, ast.Constant)
            and isinstance(expr.slice.value, str)
        ):
            return expr.slice.value.strip() or None
        if not isinstance(expr, ast.Call) or not expr.args:
            return None
        fn, a0 = expr.func, expr.args[0]
        role_ok = (
            isinstance(fn, ast.Attribute)
            and fn.attr == "get"
            and self.st.roles.get(_target_key(fn.value) or "") == "str"
        )
        if role_ok and isinstance(a0, ast.Constant) and isinstance(a0.value, str):
            return a0.value.strip() or None
        return None

    def _keys_only(self, expr: ast.AST | None, vis: frozenset[str] = frozenset()) -> set[_TextRef]:
        """Extract only explicit `strings.get(...)` refs inside code/math expressions."""
        refs: set[_TextRef] = set()
        for sub in ast.walk(expr) if expr is not None else ():
            if key := self._skey(sub):
                refs.add(("key", key))
            elif (k := _target_key(sub)) and k not in vis:
                refs.update(self.st.refs.get(k, ()))
        return refs

    def _seq_elts(self, expr: ast.AST | None, vis: frozenset[str] = frozenset()) -> list[ast.AST]:
        """Unwrap list/tuple literals or aliased sequence variables into element ASTs."""
        if isinstance(expr, (ast.List, ast.Tuple)):
            return list(expr.elts)
        if expr is not None and (k := _target_key(expr)) and k not in vis:
            return [e for b in self.st.asts.get(k, ()) for e in self._seq_elts(b, vis | {k})]
        return []

    def _extract(
        self,
        expr: ast.AST | None,
        *,
        ui: bool = False,
        mk: bool = False,
        vis: frozenset[str] = frozenset(),
    ) -> set[_TextRef]:
        """Extract `TextRef`s from a UI text argument (`ui=True`) or mobject expression."""
        ex, st, tk = self._extract, self.st, _target_key
        if expr is None:
            return set()
        if key := self._skey(expr):
            return {("key", key)}
        if ui and isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {("lit", n)} if (n := _normalize_lit(expr.value, strip_markup=mk)) else set()
        if (k := tk(expr)) and k not in vis:
            out = set(st.refs.get(k, ()))
            if ui:
                for b in st.asts.get(k, ()):
                    if not isinstance(b, ast.Call) or self._skey(b):
                        out.update(ex(b, ui=True, mk=mk, vis=vis | {k}))
            return out
        # Ignore VDict/sequence subscript key literals; resolve only the container.
        if isinstance(expr, (ast.Subscript, ast.Starred)):
            return ex(expr.value, vis=vis)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return {r for e in expr.elts for r in ex(e, ui=ui, mk=mk, vis=vis)}
        if isinstance(expr, ast.IfExp):
            return ex(expr.body, ui=ui, mk=mk, vis=vis) | ex(expr.orelse, ui=ui, mk=mk, vis=vis)
        if not isinstance(expr, ast.Call):
            return self._keys_only(expr, vis) if ui else set()
        if tk(expr.func) in {f"self.{m}" for m in self.methods if m not in self.stack}:
            return self._trace_helper(expr)
        if isinstance(expr.func, ast.Attribute):
            # Exclude BeatClock calls and propagate refs across chained `.move_to(...)` calls.
            role = st.roles.get(tk(expr.func.value) or "")
            return set() if role in {"clk", "stg", "str"} else ex(expr.func.value, vis=vis)
        if not isinstance(expr.func, ast.Name):
            return self._keys_only(expr, vis) if ui else set()
        canon = self.aliases.get(expr.func.id, expr.func.id)
        if canon in _SKIP_TEXT_CALLS or canon in _STAGE_CLASSES:
            return set()
        if spec := _UI_TEXT_POS.get(canon):
            return ex(_call_arg(expr, spec[0], spec[1]), ui=True, mk=spec[2])
        if canon == "Title":
            return {r for a in expr.args for r in ex(a, ui=True)}
        if pair := _PAIR_TEXT_POS.get(canon):
            # Exclude DAG `node_id`/edges & chart numeric values via configured indices.
            seq = _call_arg(expr, 0, pair[0])
            elts = [e for e in self._seq_elts(seq) if isinstance(e, (ast.List, ast.Tuple))]
            refs = {
                r for e in elts for i in pair[1] if i < len(e.elts) for r in ex(e.elts[i], ui=True)
            }
            return refs | set(st.refs.get(tk(seq) or "", ()))
        if canon == "barrier_split":
            args = [_call_arg(expr, 0, "left_title"), _call_arg(expr, 2, "right_title")]
            for p, kw in ((1, "left_items"), (3, "right_items")):
                args.extend(self._seq_elts(a := _call_arg(expr, p, kw)) or [a])
            return {r for a in args for r in ex(a, ui=True)}
        if canon in {"code_card", "dim_and_reveal_tex"}:
            return self._keys_only(expr)
        if canon == "VDict":
            a0 = _call_arg(expr, 0, "mapping_or_pairs")
            velts: Sequence[ast.expr] = (
                a0.values
                if isinstance(a0, ast.Dict)
                else [
                    e.elts[1]
                    for e in self._seq_elts(a0)
                    if isinstance(e, (ast.List, ast.Tuple)) and len(e.elts) > 1
                ]
            )
            return {r for v in velts for r in ex(v)}
        return self._keys_only(expr, vis) if ui else {r for a in expr.args for r in ex(a)}

    def _record(
        self, ln: int, hdr: set[_TextRef], body: set[_TextRef], new_beat: bool = False
    ) -> None:
        """Record a new beat or mid-beat addition and emit Check A / Check B diagnostics."""
        st = self.st
        if not new_beat and (st.beat < 1 or not body):
            return
        st.beat += int(new_beat)
        st.hdr, st.body = (set(hdr), set(body)) if new_beat else (st.hdr, st.body | body)
        cmp_hdr, cset = (hdr, hdr | body) if new_beat else (st.hdr, body)
        if dup := cmp_hdr & body:
            fmt = ", ".join(
                f"strings.get({v!r})" if k == "key" else repr(v) for k, v in sorted(dup)
            )
            self.issues.append(
                f"[L{ln}] Duplicate header-vs-body text ({fmt}): header=... must NOT repeat "
                "a label/key already shown in the beat body; use a distinct *_title key for header."
            )
        if st.beat >= 2:
            for k, v in sorted(cset):
                if (pb := st.seen.get((k, v))) is not None and pb < st.beat:
                    tok = f"strings.get({v!r})" if k == "key" else repr(v)
                    self.issues.append(
                        f"[L{ln}] Recycled text ({tok}) in Beat {st.beat} was already used "
                        f"in Beat {pb}; each beat must use its own dedicated string_keys "
                        "instead of recycling Beat 1/earlier strings."
                    )
        for r in cset:
            st.seen.setdefault(r, st.beat)

    def _trace_helper(self, call: ast.Call) -> set[_TextRef]:
        """Inline-trace a `self._helper(...)` call with bound args at its call site."""
        assert isinstance(call.func, ast.Attribute)
        fn = self.methods[call.func.attr]
        params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args) if a.arg != "self"]
        prev, prev_stack = self.st, self.stack
        child = prev.clone(only_self=True)
        for pname in params:
            child.roles.pop(pname, None)
        kws = [(kw.arg, kw.value) for kw in call.keywords if kw.arg]
        for pname, arg in [*zip(params, call.args, strict=False), *kws]:
            child.refs[pname] = self._extract(arg)
            if (k := _target_key(arg)) and k in prev.roles:
                child.roles[pname] = prev.roles[k]
            child.asts[pname] = prev.asts.get(k, (arg,)) if k else (arg,)
        self.st, self.stack = child, prev_stack | {fn.name}
        try:
            ret = self._walk_stmts(fn.body)
        finally:
            self.st, self.stack = prev, prev_stack
        prev.beat, prev.seen, prev.hdr, prev.body = child.beat, child.seen, child.hdr, child.body
        for fld in ("refs", "asts", "roles"):
            getattr(prev, fld).update(
                {k: v for k, v in getattr(child, fld).items() if k.startswith("self.")}
            )
        return ret

    def _handle_call(self, call: ast.Call) -> set[_TextRef] | None:
        """Process beat boundaries, mid-beat additions, and helper calls, returning mobject refs."""
        ex, ca, ln = self._extract, _call_arg, call.lineno
        if _target_key(call.func) in {f"self.{m}" for m in self.methods if m not in self.stack}:
            return self._trace_helper(call)
        if isinstance(call.func, ast.Name):
            if self.aliases.get(call.func.id, call.func.id) == "morph_beat":
                # Standalone morph_beat(stage, outgoing, incoming, *, header=...) starts a beat.
                body = ex(ca(call, 2, "incoming"))
                self._record(ln, ex(ca(call, 3, "header"), ui=True), body, True)
                return body
            return None
        if not isinstance(call.func, ast.Attribute):
            return None
        recv, attr = _target_key(call.func.value) or "", call.func.attr
        if self.st.roles.get(recv) == "stg":
            if attr in {"present", "present_with_media", "morph_beat"}:
                if attr == "present":
                    hp, (bp, bkw) = (1, (0, "content"))
                elif attr == "present_with_media":
                    hp, (bp, bkw) = (99, (0, "primary_mobject"))
                else:
                    hp, (bp, bkw) = (2, (1, "incoming"))
                body = ex(ca(call, bp, bkw))
                self._record(ln, ex(ca(call, hp, "header"), ui=True), body, True)
                return body
            if attr in {"dock_and_zoom", "step_reveal"}:
                arg = ca(call, 1, "detail") if attr == "dock_and_zoom" else ca(call, 0, "items")
                added = ex(arg)
                self._record(ln, set(), added)
                return added
            return set()
        if recv == "self" and attr in {"add", "play"}:
            mobs = list(call.args) if attr == "add" else []
            for a in () if attr == "add" else call.args:
                if isinstance(a, ast.Call):
                    subs = a.args if getattr(a.func, "id", "") == "LaggedStart" else (a,)
                    mobs.extend(
                        s.args[0]
                        for s in subs
                        if isinstance(s, ast.Call)
                        and getattr(s.func, "id", "") in _PLAY_ADD_ANIMS
                        and s.args
                    )
            self._record(ln, set(), {r for m in mobs for r in ex(m)})
            return set()
        return None

    def _bind(self, tgt: ast.AST, val: ast.AST) -> None:
        """Bind `load_scene_workspace`, stage variables, and mobject/text aliases."""
        fn = val.func if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) else None
        canon = self.aliases.get(fn.id, fn.id) if fn is not None else ""
        if canon == "load_scene_workspace" and isinstance(tgt, (ast.Tuple, ast.List)):
            for role, el in zip((None, "clk", "str", None), tgt.elts, strict=False):
                if role is not None and (k := _target_key(el)):
                    self.st.roles[k] = role
            return
        # Route assigned stage/morph/helper calls through `_handle_call` so Check A/B still fire.
        handled = self._handle_call(val) if isinstance(val, ast.Call) else None
        if isinstance(tgt, (ast.Tuple, ast.List)):
            rhs = handled if handled is not None else self._extract(val)
            self.st.refs.update({k: set(rhs) for el in tgt.elts if (k := _target_key(el))})
        elif k := _target_key(tgt):
            if canon in _STAGE_CLASSES:
                self.st.roles[k] = "stg"
            elif (vk := _target_key(val)) is not None and vk in self.st.roles:
                self.st.roles[k] = self.st.roles[vk]
            else:
                self.st.refs[k] = handled if handled is not None else self._extract(val)
                self.st.asts[k] = (val,)

    def _walk_if(self, node: ast.If) -> set[_TextRef]:
        """Evaluate sibling `if`/`elif`/`else` branches from same snapshot and merge."""
        branches, cur = [node.body], node.orelse
        while len(cur) == 1 and isinstance(cur[0], ast.If):
            branches.append(cur[0].body)
            cur = cur[0].orelse
        if cur:
            branches.append(cur)
        base, states, ret = self.st, [], set()
        for body in branches:
            self.st = base.clone()
            ret.update(self._walk_stmts(body))
            states.append(self.st)
        # Merge seen_by_ref, beat_idx, and branch-modified bindings cleanly.
        ch_refs: dict[str, set[_TextRef]] = {}
        ch_asts: dict[str, list[ast.AST]] = {}
        for s in states:
            for ref, pb in s.seen.items():
                base.seen[ref] = min(pb, base.seen.get(ref, pb))
            base.roles.update(s.roles)
            for k, v in s.refs.items():
                if v != base.refs.get(k, set()):
                    ch_refs.setdefault(k, set()).update(v)
            for k, a in s.asts.items():
                if a != base.asts.get(k, ()):
                    ch_asts.setdefault(k, []).extend(a)
        mb = max((s.beat for s in states), default=base.beat)
        base.beat = mb
        base.hdr = {r for s in states if s.beat == mb for r in s.hdr}
        base.body = {r for s in states if s.beat == mb for r in s.body}
        base.refs.update(ch_refs)
        base.asts.update({k: tuple(lst) for k, lst in ch_asts.items()})
        self.st = base
        return ret

    def _walk_stmts(self, stmts: Sequence[ast.stmt]) -> set[_TextRef]:
        """Walk statements chronologically and return any `return` mobject refs."""
        ret: set[_TextRef] = set()
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    self._bind(tgt, stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                self._bind(stmt.target, stmt.value)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                self._handle_call(stmt.value)
            elif isinstance(stmt, ast.Return) and stmt.value is not None:
                h = self._handle_call(stmt.value) if isinstance(stmt.value, ast.Call) else None
                ret.update(h if h is not None else self._extract(stmt.value))
            elif isinstance(stmt, ast.If):
                ret.update(self._walk_if(stmt))
            elif isinstance(
                stmt,
                (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar),
            ):
                subs = [
                    stmt.body,
                    *(h.body for h in getattr(stmt, "handlers", ())),
                    *(getattr(stmt, f, ()) for f in ("orelse", "finalbody")),
                ]
                for sub in subs:
                    if sub:
                        ret.update(self._walk_stmts(sub))
        return ret


# Run R3 header-vs-body duplication and cross-beat string recycling checks.
def _check_beat_duplication(tree: ast.Module, aliases: dict[str, str], issues: list[str]) -> None:
    """Enforce zero header/body duplication and zero cross-beat string recycling."""
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        methods: dict[str, _FnNode] = {
            f.name: f for f in cls.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if (cfn := methods.get("construct")) is not None:
            tr = _DupTracker(aliases, methods)
            # Walk `setup()` first so `self.*` roles/refs persist into `construct()` cleanly.
            if (sfn := methods.get("setup")) is not None:
                tr.stack = frozenset({"setup", "construct"})
                tr._walk_stmts(sfn.body)
                tr.st = tr.st.clone(only_self=True)
                tr.st.roles = {
                    "strings": "str",
                    "clock": "clk",
                    **{k: v for k, v in tr.st.roles.items() if k.startswith("self.")},
                }
                tr.stack = frozenset({"construct"})
            tr._walk_stmts(cfn.body)
            issues.extend(tr.issues)


# Public entry point invoked by `src.studio.scene_linter.lint_scene_candidate`.
def lint_stage_and_i18n(tree: ast.Module) -> list[str]:
    """Run deterministic BeatStage lifecycle and hardcoded-UI-prose AST checks.

    Args:
        tree: Parsed `ast.Module` of candidate Manim scene source code.

    Returns:
        List of `[L<n>]` diagnostic strings, empty when all checks pass.
    """
    issues: list[str] = []
    aliases = _collect_kit_aliases(tree)
    _check_beat_duplication(tree, aliases, issues)
    has_ws = "load_scene_workspace" in aliases.values()
    mod_str, mod_stg, fn_bindings = (
        _collect_bindings(tree, aliases) if has_ws else (set(), set(), {})
    )
    scoped_stage_vars = {fn_id: stg for fn_id, (_, stg) in fn_bindings.items()}
    valid_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    uses_beat_stage = bool(mod_stg) or any(bool(s) for s in scoped_stage_vars.values())
    present_count, last_present_line, motion_count = 0, 1, 0

    ca = _call_arg
    for node, string_vars, stage_vars in _iter_scoped_nodes(tree, mod_str, mod_stg, fn_bindings):
        ln = getattr(node, "lineno", 1)
        # Reject `with stage.present(...):` context-manager misuse using `_target_key`.
        if has_ws and isinstance(node, ast.With):
            for it in node.items:
                fc = it.context_expr.func if isinstance(it.context_expr, ast.Call) else None
                if (
                    isinstance(fc, ast.Attribute)
                    and fc.attr == "present"
                    and (_target_key(fc.value) or "") in stage_vars
                ):
                    issues.append(
                        f"[L{ln}] Do NOT use 'with stage.present(...)'; "
                        "call stage.present(mobject) directly."
                    )
                    break
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            canon = aliases.get(node.func.id)
            if (
                canon == "lucide_icon"
                and isinstance(arg := ca(node, 0, "name"), ast.Constant)
                and isinstance(arg.value, str)
            ):
                if arg.value.strip().lower().replace("-", "_") not in SUPPORTED_LUCIDE_ICONS:
                    issues.append(
                        f"[L{ln}] Unknown Lucide icon {arg.value!r}; valid icons are: {valid_csv}."
                    )
            elif canon in _STAGE_CLASSES:
                uses_beat_stage = True
                # Guard against passing the `attribution_footer` function object directly.
                aa = ca(node, 99, "attribution_text")
                if isinstance(aa, ast.Name) and aliases.get(aa.id) == "attribution_footer":
                    issues.append(
                        f"[L{ln}] Do NOT pass the attribution_footer function object "
                        "to attribution_text=...; pass the exact string from the prompt JSON "
                        "'attribution_footer' field instead."
                    )
            if not has_ws:
                continue
            if node.func.id in _MANIM_MOTION_CALLS or canon in _STANDALONE_MOTION_CALLS:
                motion_count += 1
            if canon == "morph_beat":
                _flag_prose(ca(node, 3, "header"), ln, "morph_beat(header=...)", issues)
            elif canon == "attribution_footer" and uses_beat_stage:
                issues.append(
                    f"[L{ln}] Do NOT call attribution_footer(...) manually when "
                    "using BeatStage (BeatStage already pins the persistent footer)."
                )
            elif canon in _UI_TEXT_POS:
                pos, kw_name, _ = _UI_TEXT_POS[canon]
                _flag_prose(ca(node, pos, kw_name), ln, f"{canon}(...)", issues)
            elif canon in {"feature_cards", "architecture_dag"}:
                kw = "cards" if canon == "feature_cards" else "nodes"
                _check_pair_sequence(ca(node, 0, kw), canon, ln, aliases, issues)
                if canon == "architecture_dag":
                    _check_dag_edges(ca(node, 1, "edges"), ln, aliases, issues)
        elif has_ws and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            is_stg, attr = (_target_key(node.func.value) or "") in stage_vars, node.func.attr
            # Validate stage.present(content, header=...) argument types and i18n.
            if is_stg and attr in {"present", "present_with_media"}:
                present_count += 1
                last_present_line = max(last_present_line, ln)
                cv = ca(node, 99, "cue_times")
                if cv is not None and not (isinstance(cv, ast.Constant) and cv.value is None):
                    motion_count += 1
                if _is_raw_text_expr(ca(node, 0, "content"), string_vars):
                    issues.append(
                        f"[L{ln}] stage.present(content) requires a Manim mobject, "
                        "not a raw string or strings.get(...)."
                    )
                hdr_pos = 1 if attr == "present" else 99
                if attr == "present_with_media":
                    motion_count += 1
                _flag_prose(ca(node, hdr_pos, "header"), ln, f"stage.{attr}(header=...)", issues)
            elif is_stg and attr == "morph_beat":
                motion_count += 1
                _flag_prose(ca(node, 2, "header"), ln, "stage.morph_beat(header=...)", issues)
            elif (is_stg and attr in _STAGE_MOTION_METHODS) or attr in _MANIM_MOTION_CALLS:
                motion_count += 1

    issues.extend(
        lint_scene_contracts(
            tree, aliases, mod_stg, has_ws=has_ws, scoped_stage_vars=scoped_stage_vars
        )
    )
    # Reject multi-beat scenes that only present() and hold() without real motion.
    if has_ws and uses_beat_stage and present_count >= 2 and motion_count == 0:
        issues.append(
            f"[L{last_present_line}] Multi-beat scene uses only static present() + "
            "hold/hold_until() slides; add real motion (step_reveal, focus_zoom, "
            "dock_and_zoom, spotlight, reveal_vdict_part, or Create/Write)."
        )
    return issues


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["lint_stage_and_i18n"]
