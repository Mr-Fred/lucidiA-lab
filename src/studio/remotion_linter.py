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

# Motion/choreography symbols where at least one must appear in a valid scene.
_MOTION_TOKENS: frozenset[str] = frozenset(
    {
        "CodeWindow",
        "ComparisonSplit",
        "FeatureGrid",
        "FlowDiagram",
        "HeroCallout",
        "MetricBars",
        "Sequence",
        "StageFrame",
        "interpolate",
        "spring",
        "useCurrentFrame",
    }
)

# Compiled patterns for ESM imports, string keys, JSX prose, icons, and exports.
_IMPORT_FROM_RE = re.compile(
    r"""^\s*import\s+(?P<type_kw>type\s+)?(?P<clause>[\s\S]*?)\s+from\s+['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)
_SIDE_EFFECT_IMPORT_RE = re.compile(r"""^\s*import\s+['"](?P<spec>[^'"]+)['"]""", re.MULTILINE)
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
_JSX_TEXT_RE = re.compile(r"<[A-Za-z][^>]*>([^<>{}]+)</[A-Za-z]")
_ICON_ATTR_RE = re.compile(
    r"""\b(?P<attr>icon|leftIcon|rightIcon)\s*=\s*(?:\{\s*)?['"](?P<val>[^'"]+)['"](?:\s*\})?"""
)
_GLYPH_NAME_RE = re.compile(
    r"""<LucideGlyph\b[^>]*\bname\s*=\s*(?:\{\s*)?['"](?P<val>[^'"]+)['"](?:\s*\})?"""
)
_STAGE_OPEN_RE = re.compile(r"<StageFrame\b")
_HEADER_ATTR_RE = re.compile(r"\bheader\s*=\s*\{")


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


# Validate ESM import specifiers and named `./kit` exports.
def _check_imports(cleaned: str, issues: list[str]) -> None:
    """Flag disallowed module imports and hallucinated `./kit` symbols.

    Args:
        cleaned: Comment-stripped TSX source code.
        issues: Mutable diagnostic list receiving `[L<n>]` error entries.
    """
    for match in _IMPORT_FROM_RE.finditer(cleaned):
        spec = match.group("spec").strip()
        ln = _line_no(cleaned, match.start())
        is_kit_root = spec == "./kit"
        is_kit_sub = spec.startswith("./kit/") and ".." not in spec.split("/")
        if spec not in _ALLOWED_BARE_IMPORTS and not is_kit_root and not is_kit_sub:
            issues.append(
                f"[L{ln}] Disallowed import {spec!r}; use only 'react', 'remotion', or './kit'."
            )
            continue
        # Validate named value imports against the canonical kit barrel export set.
        if is_kit_root and not match.group("type_kw"):
            brace_match = _NAMED_BRACES_RE.search(match.group("clause"))
            if brace_match is not None:
                for raw_item in brace_match.group(1).split(","):
                    item = raw_item.strip()
                    if not item or item.startswith("type "):
                        continue
                    orig = item.split(" as ")[0].strip()
                    if orig and orig not in REMOTION_KIT_EXPORTS:
                        issues.append(
                            f"[L{ln}] Unknown kit export {orig!r} from './kit'; "
                            f"valid={sorted(REMOTION_KIT_EXPORTS)}."
                        )
    # Reject bare side-effect imports outside allowlist (e.g. `import "fs"` or `import "./x"`).
    for match in _SIDE_EFFECT_IMPORT_RE.finditer(cleaned):
        spec = match.group("spec").strip()
        ln = _line_no(cleaned, match.start())
        is_kit_ok = spec == "./kit" or (spec.startswith("./kit/") and ".." not in spec.split("/"))
        if spec not in _ALLOWED_BARE_IMPORTS and not is_kit_ok:
            issues.append(
                f"[L{ln}] Disallowed side-effect import {spec!r}; "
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


# Validate Lucide icon names against `SUPPORTED_LUCIDE_ICONS`.
def _check_icons(cleaned: str, issues: list[str]) -> None:
    """Flag unknown icon names passed to `icon`/`leftIcon`/`rightIcon`/`LucideGlyph`.

    Args:
        cleaned: Comment-stripped TSX source code.
        issues: Mutable diagnostic list receiving `[L<n>]` error entries.
    """
    valid_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
    for pattern in (_ICON_ATTR_RE, _GLYPH_NAME_RE):
        for match in pattern.finditer(cleaned):
            raw = match.group("val").strip()
            norm = raw.lower().replace("-", "_")
            if norm not in SUPPORTED_LUCIDE_ICONS:
                ln = _line_no(cleaned, match.start())
                issues.append(f"[L{ln}] Unknown Lucide icon {raw!r}; valid icons are: {valid_csv}.")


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
        # Advance past `>` inside `{...}` attribute expressions.
        cursor, depth = start, 0
        while cursor < len(cleaned):
            ch = cleaned[cursor]
            if ch == "{":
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
        close_idx = cleaned.find("</StageFrame>", tag_end + 1)
        if close_idx == -1 or not hdr_keys:
            continue
        body_slice = cleaned[tag_end + 1 : close_idx]
        body_keys = {_match_key(m).strip() for m in _STRING_KEY_RE.finditer(body_slice)}
        overlap = sorted((hdr_keys & body_keys) - {""})
        if overlap:
            formatted = ", ".join(f"strings[{k!r}]" for k in overlap)
            issues.append(
                f"[L{ln}] Duplicate header-vs-body text ({formatted}): "
                "header must NOT repeat a key already shown inside StageFrame body."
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
    _check_imports(cleaned, issues)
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
    for match in _JSX_TEXT_RE.finditer(cleaned):
        val = match.group(1).strip()
        if any(tok in val for tok in ("=>", "&&", "||", ";")):
            continue
        if len(val) >= 4 and any(ch.isalpha() for ch in val):
            ln = _line_no(cleaned, match.start())
            issues.append(
                f"[L{ln}] Hardcoded JSX text {val!r}; use {{strings['<key>']}} or {{t('<key>')}}."
            )
    _check_icons(cleaned, issues)
    # Require at least one Remotion motion or kit choreography token.
    if not any(re.search(rf"\b{tok}\b", cleaned) for tok in _MOTION_TOKENS):
        issues.append(
            "[L1] Static Remotion scene detected; use StageFrame, spring/interpolate, "
            "useCurrentFrame, or kit motion components."
        )
    _check_stage_frame_duplication(cleaned, issues)
    return issues


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["REMOTION_KIT_EXPORTS", "lint_remotion_source"]
