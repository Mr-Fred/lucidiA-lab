"""Pure deterministic TSX linter for `VisualStyle.REMOTION_MOTION`.

Validates allowlisted imports, `lucidia_remotion_kit` export names, component
exports, balanced delimiters, externalized `strings` keys, hardcoded UI prose,
Lucide icon names, motion presence, and R3 header-vs-body duplication without
invoking Node or importing external adapters.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS

# Exact runtime barrel exports synced with `lucidia_remotion_kit/src/kit/index.ts`.
REMOTION_KIT_EXPORTS: frozenset[str] = frozenset(
    {
        "ASPECT_DIMENSIONS",
        "CodeWindow",
        "ComparisonSplit",
        "EDITORIAL_LIGHT",
        "FeatureGrid",
        "FlowDiagram",
        "HeroCallout",
        "LucideGlyph",
        "MetricBars",
        "MockupFrame",
        "SAFE_ZONES",
        "STUDIO_DARK",
        "StageFrame",
        "createBeatClock",
        "createStringLookup",
        "resolvePalette",
    }
)

# Allowlisted bare package specifiers (plus `./kit` and `./kit/<subpath>`).
_ALLOWED_BARE_IMPORTS: frozenset[str] = frozenset({"react", "remotion"})
# Remotion media/iframe components forbidden so Stage B audio/media stays FFmpeg-muxed.
_FORBIDDEN_REMOTION_MEDIA: frozenset[str] = frozenset(
    {"Audio", "IFrame", "Img", "OffthreadVideo", "Video"}
)

# Motion/choreography symbols where at least one must appear in a valid scene.
_MOTION_TOKENS: frozenset[str] = frozenset(
    {
        "CodeWindow",
        "ComparisonSplit",
        "FeatureGrid",
        "FlowDiagram",
        "HeroCallout",
        "MetricBars",
        "MockupFrame",
        "Sequence",
        "StageFrame",
        "interpolate",
        "spring",
        "useCurrentFrame",
    }
)

# Compiled patterns for ESM imports/re-exports, keys, JSX/object prose, icons, and exports.
_IMPORT_FROM_RE = re.compile(
    r"""(?:^|[;{}])\s*(?P<kw>import)\s+(?P<type_kw>type\s+)?"""
    r"""(?P<clause>[^;]*?)\s+from\s+['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)
_SIDE_EFFECT_IMPORT_RE = re.compile(
    r"""(?:^|[;{}])\s*(?P<kw>import)\s+['"](?P<spec>[^'"]+)['"]""", re.MULTILINE
)
_EXPORT_FROM_RE = re.compile(
    r"""(?:^|[;{}])\s*(?P<kw>export)\s+(?P<type_kw>type\s+)?"""
    r"""[^;]*?\bfrom\s+['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)
_NAMED_BRACES_RE = re.compile(r"\{([^{}]*)\}")
_EXPORT_SCENE_RE = re.compile(
    r"\bexport\s+(?:const\s+GeneratedScene\b|function\s+GeneratedScene\b|default\b)"
)
_STRING_KEY_RE = re.compile(
    r"""(?:\b(?:props\.)?strings\s*\[\s*['"](?P<sub_k>[^'"]+)['"]\s*\]"""
    r"""|\b(?:props\.)?strings\.get\s*\(\s*['"](?P<get_k>[^'"]+)['"]\s*\)"""
    r"""|\bt\s*\(\s*['"](?P<t_k>[^'"]+)['"]\s*\))"""
)
_UI_ATTR_RE = re.compile(
    r"""\b(?P<attr>header|title|subtitle|label|body|caption|leftTitle|rightTitle|badge)"""
    r"""\s*=\s*(?:\{\s*)?['"](?P<val>[^'"]+)['"](?:\s*\})?"""
)
_OBJ_PROSE_RE = re.compile(
    r"""(?<!\w)(?P<prop>title|body|label|subtitle|caption|badge)\s*:\s*['"](?P<val>[^'"]+)['"]"""
)
_JSX_TEXT_RE = re.compile(r"<[A-Za-z][^>]*>([^<>{}]+)</[A-Za-z]")
_ICON_ATTR_RE = re.compile(
    r"""\b(?P<attr>icon|leftIcon|rightIcon)\s*=\s*(?:\{\s*)?['"](?P<val>[^'"]+)['"](?:\s*\})?"""
)
_ICON_OBJ_RE = re.compile(
    r"""(?<!\w)(?P<attr>icon|leftIcon|rightIcon)\s*:\s*['"](?P<val>[^'"]+)['"]"""
)
_ICON_JSX_EXPR_RE = re.compile(
    r"""\b(?P<attr>icon|leftIcon|rightIcon)\s*=\s*\{\s*(?:<|LucideGlyph\b|React\.createElement\b)"""
)
_ICON_OBJ_JSX_RE = re.compile(
    r"""(?<!\w)(?P<attr>icon|leftIcon|rightIcon)\s*:\s*(?:<|LucideGlyph\b|React\.createElement\b)"""
)
_GLYPH_NAME_RE = re.compile(
    r"""<LucideGlyph\b[^>]*\bname\s*=\s*(?:\{\s*)?['"](?P<val>[^'"]+)['"](?:\s*\})?"""
)
_STAGE_OPEN_RE = re.compile(r"<StageFrame\b")
_HEADER_ATTR_RE = re.compile(r"\bheader\s*=\s*\{")
_SEQ_TAG_RE = re.compile(r"<Sequence\b")
_CHILD_HEADER_PROP_RE = re.compile(
    r"<(?P<comp>HeroCallout|FlowDiagram|ComparisonSplit|FeatureGrid|CodeWindow|MetricBars|MockupFrame)\b"
    r"[^<>]*\bheader\s*="
)


# Convert 0-based character offset to 1-based line number.
def _line_no(text: str, pos: int) -> int:
    """Return 1-based line number for character offset `pos` in `text`.

    Args:
        text: Source text containing newline separators.
        pos: Zero-based character offset.

    Returns:
        One-based line index.
    """
    return text.count("\n", 0, pos) + 1


# Strip `//` and `/* ... */` comments outside strings while preserving newlines.
def _strip_ts_comments(source: str) -> str:
    """Replace JS/TS comments outside string/template literals with spaces.

    Preserves every newline character so `[L<n>]` diagnostic line numbers stay
    exact relative to the original TSX source.

    Args:
        source: Raw TypeScript/TSX scene source string.

    Returns:
        Comment-stripped source with identical line count.
    """
    out: list[str] = []
    idx, length = 0, len(source)
    quote: str | None = None
    while idx < length:
        ch = source[idx]
        nxt = source[idx + 1] if idx + 1 < length else ""
        if quote is not None:
            out.append(ch)
            # Preserve escaped characters inside quoted or template literals.
            if ch == "\\" and idx + 1 < length:
                out.append(nxt)
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            idx += 1
            continue
        if ch == "/" and nxt == "/":
            # Blank out single-line comment up to newline.
            while idx < length and source[idx] != "\n":
                out.append(" ")
                idx += 1
            continue
        if ch == "/" and nxt == "*":
            # Blank out block comment while retaining embedded newlines.
            out.append("  ")
            idx += 2
            while idx < length:
                if source[idx] == "*" and idx + 1 < length and source[idx + 1] == "/":
                    out.append("  ")
                    idx += 2
                    break
                out.append("\n" if source[idx] == "\n" else " ")
                idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


# Build a mask marking character indices inside string or template literals.
def _string_mask(cleaned: str) -> bytearray:
    """Return a bytearray where `1` marks offsets inside quoted/template literals.

    Args:
        cleaned: Comment-stripped TSX source code.

    Returns:
        Bytearray matching `len(cleaned)` with `1` inside string literals.
    """
    mask = bytearray(len(cleaned))
    quote: str | None = None
    idx, length = 0, len(cleaned)
    while idx < length:
        ch = cleaned[idx]
        if quote is not None:
            mask[idx] = 1
            if ch == "\\" and idx + 1 < length:
                mask[idx + 1] = 1
                idx += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
            mask[idx] = 1
        idx += 1
    return mask


# Return True when `spec` is an allowlisted bare package or traversal-free `./kit` path.
def _is_allowed_spec(spec: str) -> bool:
    """Validate an ESM module specifier against the Remotion allowlist.

    Args:
        spec: Trimmed module specifier string.

    Returns:
        True when `spec` is allowed (`react`, `remotion`, `./kit`, or safe `./kit/...`).
    """
    if spec in _ALLOWED_BARE_IMPORTS or spec == "./kit":
        return True
    return spec.startswith("./kit/") and ".." not in spec.split("/") and "\\" not in spec


# Validate ESM imports, re-exports, `./kit` names, and forbidden Remotion media tags.
def _check_imports(cleaned: str, mask: bytearray, issues: list[str]) -> None:
    """Flag disallowed imports/re-exports, bad `./kit` names, and remote media imports.

    Args:
        cleaned: Comment-stripped TSX source code.
        mask: Bytearray mask from `_string_mask` flagging offsets inside strings.
        issues: Mutable diagnostic list receiving `[L<n>]` error entries.
    """
    for match in _IMPORT_FROM_RE.finditer(cleaned):
        if mask[match.start("kw")]:
            continue
        spec = match.group("spec").strip()
        ln = _line_no(cleaned, match.start("kw"))
        if not _is_allowed_spec(spec):
            issues.append(
                f"[L{ln}] Disallowed import {spec!r}; use only 'react', 'remotion', or './kit'."
            )
            continue
        if match.group("type_kw"):
            continue
        # Block namespace imports from 'remotion' so `<R.Video />` cannot bypass media bans.
        if spec == "remotion" and re.search(r"\*\s+as\b", match.group("clause")):
            issues.append(
                f"[L{ln}] Namespace import from 'remotion' is forbidden; "
                "use explicit named imports so media components stay blocked."
            )
            continue
        brace_match = _NAMED_BRACES_RE.search(match.group("clause"))
        if brace_match is None:
            continue
        for raw_item in brace_match.group(1).split(","):
            item = raw_item.strip()
            if not item or item.startswith("type "):
                continue
            orig = item.split(" as ")[0].strip()
            if spec == "./kit" and orig and orig not in REMOTION_KIT_EXPORTS:
                issues.append(
                    f"[L{ln}] Unknown kit export {orig!r} from './kit'; "
                    f"valid={sorted(REMOTION_KIT_EXPORTS)}."
                )
            elif spec == "remotion" and orig in _FORBIDDEN_REMOTION_MEDIA:
                issues.append(
                    f"[L{ln}] Forbidden Remotion media import {orig!r}; "
                    "keep audio/media muxed via FFmpeg instead of Chromium."
                )
    # Reject bare side-effect imports and ESM re-exports outside the allowlist.
    for pattern, label in (
        (_SIDE_EFFECT_IMPORT_RE, "side-effect import"),
        (_EXPORT_FROM_RE, "re-export"),
    ):
        for match in pattern.finditer(cleaned):
            if mask[match.start("kw")]:
                continue
            spec = match.group("spec").strip()
            if not _is_allowed_spec(spec):
                ln = _line_no(cleaned, match.start("kw"))
                issues.append(
                    f"[L{ln}] Disallowed {label} {spec!r}; "
                    "use only 'react', 'remotion', or './kit'."
                )


# Verify balanced `{}`, `()`, and `[]` delimiters outside string literals.
def _check_balanced_delimiters(cleaned: str, issues: list[str]) -> None:
    """Append diagnostic when `{}`, `()`, or `[]` delimiters are unbalanced.

    Args:
        cleaned: Comment-stripped TSX source code.
        issues: Mutable diagnostic list receiving `[L<n>]` error entries.
    """
    pairs = {"}": "{", ")": "(", "]": "["}
    stack: list[tuple[str, int]] = []
    quote: str | None = None
    idx, length = 0, len(cleaned)
    while idx < length:
        ch = cleaned[idx]
        if quote is not None:
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch in "{([":
            stack.append((ch, _line_no(cleaned, idx)))
        elif ch in pairs:
            if not stack or stack[-1][0] != pairs[ch]:
                issues.append(f"[L{_line_no(cleaned, idx)}] Unmatched closing delimiter {ch!r}.")
                return
            stack.pop()
        idx += 1
    if stack:
        opener, ln = stack[-1]
        issues.append(f"[L{ln}] Unclosed delimiter {opener!r}.")


# Extract localized key literal from a `_STRING_KEY_RE` match object.
def _match_key(match: re.Match[str]) -> str:
    """Return the matched key string from any alternation group.

    Args:
        match: Regex match emitted by `_STRING_KEY_RE`.

    Returns:
        Matched raw string key.
    """
    return match.group("sub_k") or match.group("get_k") or match.group("t_k") or ""


# Return index of matching `}` for an opening `{` outside strings, or -1 if unmatched.
def _find_matching_brace(text: str, open_idx: int) -> int:
    """Find the closing `}` balancing `text[open_idx]`.

    Args:
        text: Comment-stripped source text.
        open_idx: Index pointing at `'{'`.

    Returns:
        Index of the matching `'}'`, or `-1` when unbalanced.
    """
    depth = 0
    quote: str | None = None
    idx, length = open_idx, len(text)
    while idx < length:
        ch = text[idx]
        if quote is not None:
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return -1


# Validate Lucide icon names and reject JSX elements in string-typed icon props.
def _check_icons(cleaned: str, mask: bytearray, issues: list[str]) -> None:
    """Flag unknown icon names and JSX elements passed to string-typed icon props.

    Args:
        cleaned: Comment-stripped TSX source code.
        mask: Bytearray mask from `_string_mask` flagging offsets inside strings.
        issues: Mutable diagnostic list receiving `[L<n>]` error entries.
    """
    valid_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    # Validate literal icon names on JSX attributes, LucideGlyph, and object literals.
    for pattern, use_mask in (
        (_ICON_ATTR_RE, False),
        (_GLYPH_NAME_RE, False),
        (_ICON_OBJ_RE, True),
    ):
        for match in pattern.finditer(cleaned):
            if use_mask and mask[match.start("attr")]:
                continue
            raw = match.group("val").strip()
            norm = raw.lower().replace("-", "_")
            if norm not in SUPPORTED_LUCIDE_ICONS:
                ln = _line_no(cleaned, match.start())
                issues.append(f"[L{ln}] Unknown Lucide icon {raw!r}; valid icons are: {valid_csv}.")
    # Reject JSX elements like `<LucideGlyph />` passed where a string name is required.
    for pattern in (_ICON_JSX_EXPR_RE, _ICON_OBJ_JSX_RE):
        for match in pattern.finditer(cleaned):
            if mask[match.start("attr")]:
                continue
            attr = match.group("attr")
            ln = _line_no(cleaned, match.start("attr"))
            issues.append(
                f"[L{ln}] Icon prop '{attr}' expects a plain LucideIconName string "
                f"(e.g. icon='cpu'), NOT a JSX element like <LucideGlyph ... />; "
                f"valid icons are: {valid_csv}."
            )


# Detect R3 header-vs-body string key duplication inside `<StageFrame>` blocks.
def _check_stage_frame_duplication(cleaned: str, issues: list[str]) -> None:
    """Flag localized keys repeated between `<StageFrame header={...}>` and its body.

    Args:
        cleaned: Comment-stripped TSX source code.
        issues: Mutable diagnostic list receiving `[L<n>]` error entries.
    """
    for open_match in _STAGE_OPEN_RE.finditer(cleaned):
        start = open_match.start()
        ln = _line_no(cleaned, start)
        tag_end = cleaned.find(">", start)
        if tag_end == -1:
            continue
        # Advance past `>` inside `{...}` expressions and quoted/template prop strings.
        cursor, depth, quote = start, 0, None
        while cursor < len(cleaned):
            ch = cleaned[cursor]
            if quote is not None:
                if ch == "\\" and cursor + 1 < len(cleaned):
                    cursor += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"', "`"):
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
            elif ch == ">" and depth == 0:
                tag_end = cursor
                break
            cursor += 1
        open_tag = cleaned[start : tag_end + 1]
        if open_tag.endswith("/>"):
            continue
        close_idx = cleaned.find("</StageFrame>", tag_end + 1)
        if close_idx == -1:
            continue
        body_slice = cleaned[tag_end + 1 : close_idx]
        # Catch inverted `<StageFrame><Sequence>` nesting that mounts all beats simultaneously.
        if _SEQ_TAG_RE.search(body_slice):
            issues.append(
                f"[L{ln}] Inverted nesting: wrap <StageFrame> INSIDE <Sequence from={{b.from}} "
                "durationInFrames={b.durationInFrames}> (never nest <Sequence> in <StageFrame>)."
            )
        hdr_match = _HEADER_ATTR_RE.search(open_tag)
        if hdr_match is None:
            continue
        brace_idx = hdr_match.end() - 1
        brace_end = _find_matching_brace(open_tag, brace_idx)
        if brace_end == -1:
            continue
        hdr_keys = {
            _match_key(m).strip() for m in _STRING_KEY_RE.finditer(open_tag[brace_idx:brace_end])
        }
        if not hdr_keys:
            continue
        body_keys = {_match_key(m).strip() for m in _STRING_KEY_RE.finditer(body_slice)}
        overlap = sorted((hdr_keys & body_keys) - {""})
        if overlap:
            formatted = ", ".join(f"strings[{k!r}]" for k in overlap)
            issues.append(
                f"[L{ln}] Duplicate header-vs-body text ({formatted}): "
                "header must NOT repeat a key already shown inside StageFrame body."
            )
    # Reject misplaced `header=` prop on child kit components (belongs on <StageFrame>).
    for child_hdr in _CHILD_HEADER_PROP_RE.finditer(cleaned):
        ch_ln = _line_no(cleaned, child_hdr.start())
        comp = child_hdr.group("comp")
        issues.append(
            f"[L{ch_ln}] <{comp}> does not accept a 'header' prop; "
            "move header={t('...')} onto the enclosing <StageFrame> instead."
        )


# Public deterministic entry point for Remotion TSX linting.
def lint_remotion_source(
    source_code: str,
    *,
    allowed_string_keys: Sequence[str] | None = None,
) -> list[str]:
    """Run deterministic pure-Python lint checks on a Remotion TSX scene script.

    Args:
        source_code: Candidate TypeScript/TSX scene source code.
        allowed_string_keys: Optional allowlist of valid localized string keys.

    Returns:
        List of `[L<n>]` diagnostic strings, empty when all checks pass.
    """
    issues: list[str] = []
    cleaned = _strip_ts_comments(source_code)
    mask = _string_mask(cleaned)
    _check_imports(cleaned, mask, issues)
    _check_balanced_delimiters(cleaned, issues)
    if _EXPORT_SCENE_RE.search(cleaned) is None:
        issues.append(
            "[L1] Scene must export `GeneratedScene` (`export const GeneratedScene` / "
            "`export function GeneratedScene` / `export default`)."
        )
    # Validate externalized string keys against LocalizedScriptPack manifest keys.
    if allowed_string_keys is not None:
        allowed_set = frozenset(allowed_string_keys)
        valid_sorted = sorted(allowed_set)
        for match in _STRING_KEY_RE.finditer(cleaned):
            key = _match_key(match)
            if key not in allowed_set:
                ln = _line_no(cleaned, match.start())
                issues.append(f"[L{ln}] Bad key {key!r}; valid={valid_sorted}.")
    # Reject hardcoded UI prose strings in JSX attributes and text nodes.
    for match in _UI_ATTR_RE.finditer(cleaned):
        val = match.group("val").strip()
        if len(val) >= 4 and any(ch.isalpha() for ch in val):
            ln = _line_no(cleaned, match.start())
            attr = match.group("attr")
            issues.append(
                f"[L{ln}] Hardcoded UI string {val!r} in {attr}=; "
                "use strings['<key>'] or t('<key>')."
            )
    # Catch hardcoded prose inside object literals (cards/nodes/bars) while keeping `id:`.
    for match in _OBJ_PROSE_RE.finditer(cleaned):
        if mask[match.start("prop")]:
            continue
        val = match.group("val").strip()
        if len(val) >= 4 and any(ch.isalpha() for ch in val):
            ln = _line_no(cleaned, match.start("prop"))
            prop = match.group("prop")
            issues.append(
                f"[L{ln}] Hardcoded UI string {val!r} in object property {prop}:; "
                "use strings['<key>'] or t('<key>')."
            )
    for match in _JSX_TEXT_RE.finditer(cleaned):
        val = match.group(1).strip()
        if any(tok in val for tok in ("=>", "&&", "||", ";")):
            continue
        if len(val) >= 4 and any(ch.isalpha() for ch in val):
            ln = _line_no(cleaned, match.start())
            issues.append(
                f"[L{ln}] Hardcoded JSX text {val!r}; use {{strings['<key>']}} or {{t('<key>')}}."
            )
    _check_icons(cleaned, mask, issues)
    # Require at least one Remotion motion or kit choreography token.
    if not any(re.search(rf"\b{tok}\b", cleaned) for tok in _MOTION_TOKENS):
        issues.append(
            "[L1] Static Remotion scene detected; use StageFrame, spring/interpolate, "
            "useCurrentFrame, or kit motion components."
        )
    _check_stage_frame_duplication(cleaned, issues)
    return issues


# Pure import/re-export/media allowlist validator reused by `static_guard`.
def validate_remotion_imports(source_code: str) -> list[str]:
    """Validate Remotion ESM imports, re-exports, `./kit` names, and media bans.

    Args:
        source_code: Candidate TypeScript/TSX scene source code.

    Returns:
        List of `[L<n>]` import violation strings, empty when all imports are allowed.
    """
    issues: list[str] = []
    cleaned = _strip_ts_comments(source_code)
    mask = _string_mask(cleaned)
    _check_imports(cleaned, mask, issues)
    return issues


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["REMOTION_KIT_EXPORTS", "lint_remotion_source", "validate_remotion_imports"]
