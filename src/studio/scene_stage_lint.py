"""Pure AST stage-lifecycle and hardcoded-prose linter (`scene_stage_lint`).

Enforces deterministic `< 2ms` Manim `BeatStage` and localization checks on
workspace-backed scenes without executing untrusted code or importing adapters.
"""

from __future__ import annotations

import ast
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS
from src.studio.scene_contract_lint import lint_scene_contracts


# Split whitespace-separated identifier tokens into a frozenset concisely.
def _ws(raw: str) -> frozenset[str]:
    """Return frozenset of non-whitespace tokens in `raw`."""
    return frozenset(re.findall(r"\S+", raw))


# Pictograph/emoji Unicode ranges dropped silently by Noto Sans.
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
# Pango XML tag stripper used solely for `MarkupText` and `markup_highlight`.
_PANGO_TAG_RE = re.compile(r"<[^>]+>")
_OUTER_PUNCT = ".,:;!?-\u2013\u2014\"'()[]"
_ARROW_CALLS = _ws("Arrow CurvedArrow DoubleArrow")
_ARROW_KW_NAMES = _ws("start end start_point end_point")

# Public kit symbols recognized when collecting `from lucidia_manim_kit import ...`.
_KIT_SYMBOLS = _ws(
    "BeatStage CameraStage EDITORIAL_LIGHT LucidiaPalette STUDIO_DARK animate_flow "
    "architecture_dag attribution_footer barrier_split callout_pointer feature_cards "
    "highlight_code_lines load_scene_workspace lucide_icon markup_highlight "
    "mini_bar_chart morph_beat resolve_cue_times resolve_palette safe_text spotlight_sequence"
)
_STAGE_CLASSES = _ws("BeatStage CameraStage")
_STAGE_MOTION_METHODS = _ws(
    "animate_flow dock_and_zoom focus_zoom highlight_code_lines morph_beat "
    "reveal_vdict_part spotlight spotlight_sequence step_reveal"
)
_STANDALONE_MOTION_CALLS = _ws("animate_flow highlight_code_lines morph_beat spotlight_sequence")
_MANIM_MOTION_CALLS = _ws("Create GrowArrow LaggedStart Write")
_STAGE_ACTION_METHODS = _ws(
    "animate_flow dock_and_zoom focus_zoom highlight_code_lines hold hold_until "
    "morph_beat present reveal_vdict_part spotlight spotlight_sequence step_reveal"
)
# Constructor/kit names that return Manim mobjects rather than plain strings.
_MOBJECT_CALLS = _ws(
    "Circle Group MarkupText Rectangle RoundedRectangle Text VDict VGroup "
    "architecture_dag attribution_footer barrier_split callout_pointer code_card "
    "dim_and_reveal_tex feature_cards lucide_icon markup_highlight mini_bar_chart safe_text"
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
    "resolve_cue_times resolve_palette spotlight_sequence"
)
_PLAY_ADD_ANIMS = _ws("Create FadeIn Write")
type _FnNode = ast.FunctionDef | ast.AsyncFunctionDef
type _TextRef = tuple[Literal["key", "lit"], str]


# Return True when `expr` calls a Manim or kit constructor returning a mobject.
def _is_mobject_call(expr: ast.AST, aliases: dict[str, str]) -> bool:
    """Return True if `expr` constructs a Manim mobject instead of a plain string."""
    if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Name):
        return False
    return aliases.get(expr.func.id, expr.func.id) in _MOBJECT_CALLS


# Flag hardcoded UI prose string literals (>=4 chars with letters) bypassing `strings.get(...)`.
def _flag_prose(node: ast.AST | None, lineno: int, ctx: str, issues: list[str]) -> None:
    """Append hardcoded-UI-string issue if `node` is a prose string constant."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        stripped = node.value.strip()
        if len(stripped) >= 4 and any(ch.isalpha() for ch in stripped):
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


# Track local variable names bound to `strings` and `BeatStage` instances.
def _collect_bindings(tree: ast.Module, aliases: dict[str, str]) -> tuple[set[str], set[str]]:
    """Return `(string_table_vars, stage_vars)` from workspace and BeatStage assigns."""
    string_vars: set[str] = set()
    stage_vars: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if not isinstance(fn := node.value.func, ast.Name):
            continue
        canon = aliases.get(fn.id)
        if canon == "load_scene_workspace" and len(node.targets) == 1:
            tgt = node.targets[0]
            if (
                isinstance(tgt, (ast.Tuple, ast.List))
                and len(tgt.elts) >= 3
                and isinstance(tgt.elts[2], ast.Name)
            ):
                string_vars.add(tgt.elts[2].id)
        elif canon in _STAGE_CLASSES:
            stage_vars.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return string_vars, stage_vars


# Return True when `expr` is a raw string literal or `<strings>.get(...)` call.
def _is_raw_text_expr(expr: ast.AST | None, string_vars: set[str]) -> bool:
    """Return True if `expr` evaluates directly to text instead of a Manim mobject."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return True
    fn = expr.func if isinstance(expr, ast.Call) else None
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "get"
        and getattr(fn.value, "id", "") in string_vars
    )


# Check shape, types, duplicates, and hardcoded prose in `feature_cards` or `architecture_dag`.
def _check_pair_sequence(
    seq_node: ast.AST | None, canon: str, lineno: int, aliases: dict[str, str], issues: list[str]
) -> None:
    """Flag malformed items, mobject/non-str values, duplicates, and hardcoded prose."""
    if not isinstance(seq_node, (ast.List, ast.Tuple)):
        return
    # For architecture_dag, inspect ONLY label index 1 for prose so ASCII node_id stays allowed.
    prose_indices = (0, 1) if canon == "feature_cards" else (1,)
    for elt in seq_node.elts:
        if not isinstance(elt, (ast.List, ast.Tuple)) or len(elt.elts) != 2:
            msg = f"{canon}(...) items must be 2-tuples of strings (never raw strings or 3-tuples)."
            issues.append(f"[L{lineno}] {msg}")
            continue
        for item in elt.elts:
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
            _flag_prose(elt.elts[idx], lineno, f"{canon}(...)", issues)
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
        # Reject mobject calls or non-string constants passed as DAG edge endpoints.
        if any(
            _is_mobject_call(ep, aliases)
            or (isinstance(ep, ast.Constant) and not isinstance(ep.value, str))
            for ep in elt.elts
        ):
            issues.append(
                f"[L{lineno}] architecture_dag(..., edges=...) endpoints must be node_id strings."
            )


# Walk statements chronologically to reject trailing `stage.clear_beat()` in `construct()`.
def _check_trailing_clear_beat(tree: ast.Module, stage_vars: set[str], issues: list[str]) -> None:
    """Flag a `clear_beat()` appearing after the final `present`/`hold`/`spotlight` call."""
    if not stage_vars:
        return
    # Inspect construct() methods across top-level Scene classes chronologically.
    constructs = [
        fn
        for cls in tree.body
        if isinstance(cls, ast.ClassDef)
        for fn in cls.body
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name == "construct"
    ]
    for fn in constructs:
        last_act: tuple[str, int] | None = None
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(fn_n := node.func, ast.Attribute)
                and getattr(fn_n.value, "id", "") in stage_vars
                and (fn_n.attr == "clear_beat" or fn_n.attr in _STAGE_ACTION_METHODS)
                and (last_act is None or node.lineno >= last_act[1])
            ):
                last_act = (fn_n.attr, node.lineno)
        if last_act is not None and last_act[0] == "clear_beat":
            issues.append(
                f"[L{last_act[1]}] Do NOT call stage.clear_beat() at the end of "
                "construct(); hold the final beat with stage.hold_until(clock.total_duration)."
            )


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
        st = _WalkState(self.beat, set(self.hdr), set(self.body), dict(self.seen))
        keep = {"strings", "clock"}
        st.refs = {
            k: set(v) for k, v in self.refs.items() if not only_self or k.startswith("self.")
        }
        st.asts = {k: v for k, v in self.asts.items() if not only_self or k.startswith("self.")}
        st.roles = {
            k: v
            for k, v in self.roles.items()
            if not only_self or k in keep or k.startswith("self.")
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

    @staticmethod
    def _tkey(node: ast.AST | None) -> str | None:
        """Return variable key for `Name` or `self.<attr>` expressions."""
        if isinstance(node, ast.Name):
            return node.id
        is_self = isinstance(node, ast.Attribute) and getattr(node.value, "id", "") == "self"
        return f"self.{node.attr}" if is_self and isinstance(node, ast.Attribute) else None

    def _skey(self, expr: ast.AST) -> str | None:
        """Return stripped localization key when `expr` is `<string_var>.get('<key>')`."""
        if not isinstance(expr, ast.Call) or not expr.args:
            return None
        fn, a0 = expr.func, expr.args[0]
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr == "get"
            and self.st.roles.get(self._tkey(fn.value) or "") == "str"
            and isinstance(a0, ast.Constant)
            and isinstance(a0.value, str)
        ):
            return a0.value.strip() or None
        return None

    def _keys_only(self, expr: ast.AST | None, vis: frozenset[str] = frozenset()) -> set[_TextRef]:
        """Extract only explicit `strings.get(...)` refs inside code/math expressions."""
        refs: set[_TextRef] = set()
        for sub in ast.walk(expr) if expr is not None else ():
            if key := self._skey(sub):
                refs.add(("key", key))
            elif (k := self._tkey(sub)) and k not in vis:
                refs.update(self.st.refs.get(k, ()))
        return refs

    def _seq_elts(self, expr: ast.AST | None, vis: frozenset[str] = frozenset()) -> list[ast.AST]:
        """Unwrap list/tuple literals or aliased sequence variables into element ASTs."""
        if isinstance(expr, (ast.List, ast.Tuple)):
            return list(expr.elts)
        if expr is not None and (k := self._tkey(expr)) and k not in vis:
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
        ex, st = self._extract, self.st
        if expr is None:
            return set()
        if key := self._skey(expr):
            return {("key", key)}
        if ui and isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            norm = _normalize_lit(expr.value, strip_markup=mk)
            return {("lit", norm)} if norm else set()
        if (k := self._tkey(expr)) and k not in vis:
            out = set(st.refs.get(k, ()))
            if ui:
                # Follow non-call aliases and `strings.get` bindings for UI text arguments.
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
        if self._tkey(expr.func) in {f"self.{m}" for m in self.methods if m not in self.stack}:
            return self._trace_helper(expr)
        if isinstance(expr.func, ast.Attribute):
            # Exclude BeatClock calls and propagate refs across chained `.move_to(...)` calls.
            role = st.roles.get(self._tkey(expr.func.value) or "")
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
            return refs | set(st.refs.get(self._tkey(seq) or "", ()))
        if canon == "barrier_split":
            args = [_call_arg(expr, 0, "left_title"), _call_arg(expr, 2, "right_title")]
            for p, kw in ((1, "left_items"), (3, "right_items")):
                args.extend(self._seq_elts(a := _call_arg(expr, p, kw)) or [a])
            return {r for a in args for r in ex(a, ui=True)}
        if canon in {"code_card", "dim_and_reveal_tex"}:
            return self._keys_only(expr)
        if canon == "VDict":
            # Exclude VDict keys; inspect only child mobjects.
            a0 = _call_arg(expr, 0, "mapping_or_pairs")
            if isinstance(a0, ast.Dict):
                return {r for v in a0.values for r in ex(v)}
            return {
                r
                for e in self._seq_elts(a0)
                if isinstance(e, (ast.List, ast.Tuple)) and len(e.elts) > 1
                for r in ex(e.elts[1])
            }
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
        params = [a.arg for a in fn.args.args if a.arg != "self"]
        prev, prev_stack = self.st, self.stack
        child = prev.clone(only_self=True)
        kws = [(kw.arg, kw.value) for kw in call.keywords if kw.arg]
        for pname, arg in [*zip(params, call.args, strict=False), *kws]:
            child.refs[pname] = self._extract(arg)
            if (k := self._tkey(arg)) and k in prev.roles:
                child.roles[pname] = prev.roles[k]
            child.asts[pname] = prev.asts.get(k, (arg,)) if k else (arg,)
        self.st, self.stack = child, prev_stack | {fn.name}
        try:
            ret = self._walk_stmts(fn.body)
        finally:
            self.st, self.stack = prev, prev_stack
        # Propagate beat progress and `self.*` mutations back to caller.
        prev.beat, prev.seen, prev.hdr, prev.body = child.beat, child.seen, child.hdr, child.body
        prev.refs.update({k: v for k, v in child.refs.items() if k.startswith("self.")})
        prev.asts.update({k: v for k, v in child.asts.items() if k.startswith("self.")})
        prev.roles.update({k: v for k, v in child.roles.items() if k.startswith("self.")})
        return ret

    def _handle_call(self, call: ast.Call) -> set[_TextRef] | None:
        """Process beat boundaries, mid-beat additions, and helper calls, returning mobject refs."""
        ex, ca, ln = self._extract, _call_arg, call.lineno
        if self._tkey(call.func) in {f"self.{m}" for m in self.methods if m not in self.stack}:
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
        recv, attr = self._tkey(call.func.value) or "", call.func.attr
        if self.st.roles.get(recv) == "stg":
            if attr in {"present", "morph_beat"}:
                # For morph_beat, exclude `outgoing`; only `incoming` and `header` enter Beat `b`.
                hp, (bp, bkw) = (1, (0, "content")) if attr == "present" else (2, (1, "incoming"))
                body = ex(ca(call, bp, bkw))
                self._record(ln, ex(ca(call, hp, "header"), ui=True), body, True)
                return body
            if attr in {"dock_and_zoom", "step_reveal"}:
                # Exclude `dock_and_zoom` `primary`; track only `detail` or `step_reveal` `items`.
                arg = ca(call, 1, "detail") if attr == "dock_and_zoom" else ca(call, 0, "items")
                added = ex(arg)
                self._record(ln, set(), added)
                return added
            return set()
        if recv == "self" and attr in {"add", "play"}:
            # Attribute newly revealed items from self.add(...) or self.play(FadeIn/Create/Write).
            mobs = list(call.args) if attr == "add" else []
            for a in () if attr == "add" else call.args:
                if isinstance(a, ast.Call):
                    subs = a.args if getattr(a.func, "id", "") == "LaggedStart" else (a,)
                    for s in subs:
                        if (
                            isinstance(s, ast.Call)
                            and getattr(s.func, "id", "") in _PLAY_ADD_ANIMS
                            and s.args
                        ):
                            mobs.append(s.args[0])
            self._record(ln, set(), {r for m in mobs for r in ex(m)})
            return set()
        return None

    def _bind(self, tgt: ast.AST, val: ast.AST) -> None:
        """Bind `load_scene_workspace`, stage variables, and mobject/text aliases."""
        fn = val.func if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) else None
        canon = self.aliases.get(fn.id, fn.id) if fn is not None else ""
        if canon == "load_scene_workspace" and isinstance(tgt, (ast.Tuple, ast.List)):
            for role, el in zip((None, "clk", "str", None), tgt.elts, strict=False):
                if role is not None and (k := self._tkey(el)):
                    self.st.roles[k] = role
            return
        # Route assigned stage/morph/helper calls through `_handle_call` so Check A/B still fire.
        handled = self._handle_call(val) if isinstance(val, ast.Call) else None
        if isinstance(tgt, (ast.Tuple, ast.List)):
            rhs = handled if handled is not None else self._extract(val)
            for el in tgt.elts:
                if k := self._tkey(el):
                    self.st.refs[k] = set(rhs)
        elif k := self._tkey(tgt):
            if canon in _STAGE_CLASSES:
                self.st.roles[k] = "stg"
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
                if ref not in base.seen or pb < base.seen[ref]:
                    base.seen[ref] = pb
            base.roles.update(s.roles)
            for k, v in s.refs.items():
                if v != base.refs.get(k, set()):
                    ch_refs.setdefault(k, set()).update(v)
            for k, a in s.asts.items():
                if a != base.asts.get(k, ()):
                    ch_asts.setdefault(k, []).extend(a)
        base.beat = (max_b := max((s.beat for s in states), default=base.beat))
        base.hdr = {r for s in states if s.beat == max_b for r in s.hdr}
        base.body = {r for s in states if s.beat == max_b for r in s.body}
        base.refs.update(ch_refs)
        base.asts.update({k: tuple(lst) for k, lst in ch_asts.items()})
        self.st = base
        return ret

    def _walk_stmts(self, stmts: Sequence[ast.stmt]) -> set[_TextRef]:
        """Walk statements chronologically and return any `return` mobject refs."""
        ret: set[_TextRef] = set()
        # Dispatch assignments, calls, returns, conditionals, loops, and try blocks.
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    self._bind(tgt, stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                self._bind(stmt.target, stmt.value)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                self._handle_call(stmt.value)
            elif isinstance(stmt, ast.Return) and stmt.value is not None:
                handled = (
                    self._handle_call(stmt.value) if isinstance(stmt.value, ast.Call) else None
                )
                ret.update(handled if handled is not None else self._extract(stmt.value))
            elif isinstance(stmt, ast.If):
                ret.update(self._walk_if(stmt))
            elif isinstance(
                stmt,
                (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar),
            ):
                # Walk loop/with/try bodies once in order without unrolling loops.
                subs = [stmt.body, *(h.body for h in getattr(stmt, "handlers", ()))]
                for fld in ("orelse", "finalbody"):
                    if sub := getattr(stmt, fld, ()):
                        subs.append(sub)
                for sub in subs:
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
    # Run universal emoji, arrow-anchor, and R3 duplication/recycling checks.
    _check_emoji_and_arrows(tree, issues)
    aliases = _collect_kit_aliases(tree)
    _check_beat_duplication(tree, aliases, issues)
    has_ws = "load_scene_workspace" in aliases.values()
    string_vars, stage_vars = _collect_bindings(tree, aliases) if has_ws else (set(), set())
    valid_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    uses_beat_stage, present_count, last_present_line, motion_count = bool(stage_vars), 0, 1, 0

    ca = _call_arg
    for node in ast.walk(tree):
        ln = getattr(node, "lineno", 1)
        # Reject `with stage.present(...):` context-manager misuse.
        if (
            has_ws
            and isinstance(node, ast.With)
            and any(
                isinstance(it.context_expr, ast.Call)
                and isinstance(fc := it.context_expr.func, ast.Attribute)
                and fc.attr == "present"
                and getattr(fc.value, "id", "") in stage_vars
                for it in node.items
            )
        ):
            issues.append(
                f"[L{ln}] Do NOT use 'with stage.present(...)'; "
                "call stage.present(mobject) directly."
            )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                canon = aliases.get(node.func.id)
                if (
                    canon == "lucide_icon"
                    and isinstance(arg := ca(node, 0, "name"), ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.strip().lower().replace("-", "_") not in SUPPORTED_LUCIDE_ICONS
                ):
                    issues.append(
                        f"[L{ln}] Unknown Lucide icon {arg.value!r}; valid icons are: {valid_csv}."
                    )
                elif canon in _STAGE_CLASSES:
                    uses_beat_stage = True
                    # Guard against passing the `attribution_footer` function object directly.
                    if (
                        isinstance(attr_arg := ca(node, 99, "attribution_text"), ast.Name)
                        and aliases.get(attr_arg.id) == "attribution_footer"
                    ):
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
            elif has_ws and isinstance(node.func, ast.Attribute):
                is_stg = isinstance(node.func.value, ast.Name) and node.func.value.id in stage_vars
                attr = node.func.attr
                # Validate stage.present(content, header=...) argument types and i18n.
                if is_stg and attr == "present":
                    present_count += 1
                    last_present_line = max(last_present_line, ln)
                    if (cv := ca(node, 99, "cue_times")) is not None and not (
                        isinstance(cv, ast.Constant) and cv.value is None
                    ):
                        motion_count += 1
                    if _is_raw_text_expr(ca(node, 0, "content"), string_vars):
                        issues.append(
                            f"[L{ln}] stage.present(content) requires a Manim mobject, "
                            "not a raw string or strings.get(...)."
                        )
                    _flag_prose(ca(node, 1, "header"), ln, "stage.present(header=...)", issues)
                elif is_stg and attr == "morph_beat":
                    motion_count += 1
                    _flag_prose(ca(node, 2, "header"), ln, "stage.morph_beat(header=...)", issues)
                elif (is_stg and attr in _STAGE_MOTION_METHODS) or attr in _MANIM_MOTION_CALLS:
                    motion_count += 1

    if not has_ws:
        issues.extend(lint_scene_contracts(tree, aliases, stage_vars, has_ws=False))
        return issues
    issues.extend(lint_scene_contracts(tree, aliases, stage_vars, has_ws=True))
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
