"""Pure deterministic Remotion TSX motion-quality checks (`motion_lint`).

Runs alongside `src.studio.remotion_linter` inside `check_remotion_source` to
catch trigonometric wobble, clustered literal `cueFrames`, and `<StageFrame>`
instances inside `<Sequence>` missing `beatDurationInFrames`, while leaving
`src/studio/remotion_linter.py` and `src/studio/static_guard.py` untouched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Detect forbidden trigonometric ambient wobble calls in TSX motion expressions.
_TRIG_WOBBLE_RE = re.compile(r"\bMath\.(sin|cos)\s*\(")
# Match target multi-item kit components checked for clustered literal cueFrames.
_CUE_COMPONENT_RE = re.compile(r"<(?P<tag>FlowDiagram|FeatureGrid)\b")
# Match numeric literals inside literal cueFrames arrays (int/float, optional sign).
_NUM_LITERAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")
# Match Sequence/StageFrame tags for beat-local duration prop enforcement.
_SEQ_OR_STAGE_RE = re.compile(r"</Sequence\s*>|<(?P<tag>Sequence|StageFrame)\b")
# Match JSX prop headers for cueFrames, nodes/cards, and beatDurationInFrames.
_CUE_PROP_RE = re.compile(r"\bcueFrames\s*=\s*\{")
_ITEMS_PROP_RE = re.compile(r"\b(?:nodes|cards)\s*=\s*\{")
_BEAT_DUR_PROP_RE = re.compile(r"\bbeatDurationInFrames\s*=")
# Maximum literal frame below which >= 3-item cueFrames are considered clustered.
_CLUSTERED_CUE_MAX_FRAME = 45.0


# Immutable result carrying line-numbered issues and deduplicated 1-line fix hints.
@dataclass(frozen=True)
class MotionLintResult:
    """Result of deterministic Remotion motion-quality linting."""

    issues: tuple[str, ...]
    fix_hints: tuple[str, ...]


# Convert a 0-based character offset to a 1-based line number.
def _line_no(text: str, pos: int) -> int:
    """Return 1-based line index for character offset `pos` in `text`.

    Args:
        text: Source text containing newline separators.
        pos: Zero-based character offset.

    Returns:
        One-based line number.
    """
    return text.count("\n", 0, pos) + 1


# Strip JS/TS comments outside strings while preserving newlines for exact line numbers.
def _strip_ts_comments(source: str) -> str:
    """Replace `//` and `/* ... */` comments outside string literals with spaces.

    Args:
        source: Raw TypeScript/TSX scene source code.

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
            # Keep escaped characters intact inside quoted or template literals.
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
            while idx < length and source[idx] != "\n":
                out.append(" ")
                idx += 1
            continue
        if ch == "/" and nxt == "*":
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


# Mark every byte index lying inside a quoted or template string literal.
def _string_mask(cleaned: str) -> bytearray:
    """Build a bytearray marking offsets inside quoted/template literals with `1`.

    Args:
        cleaned: Comment-stripped TSX source code.

    Returns:
        Bytearray of length `len(cleaned)` with `1` inside string literals.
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


# Find matching closing delimiter (`}` or `]`) outside string literals, or -1 if unmatched.
def _find_matching(text: str, open_idx: int, opener: str, closer: str) -> int:
    """Return index of `closer` matching `text[open_idx] == opener`, else `-1`.

    Args:
        text: Comment-stripped TSX source code.
        open_idx: Offset of opening delimiter.
        opener: Opening character (`'{'` or `'['`).
        closer: Matching closing character (`'}'` or `']'`).

    Returns:
        Index of the matching closer, or `-1` when unbalanced.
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
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return -1


# Scan from `<Tag` to its top-level closing `>` while respecting strings and `{...}` braces.
def _scan_jsx_open_tag(text: str, start: int) -> tuple[str, int]:
    """Extract a JSX opening (or self-closing) tag starting at `start`.

    Args:
        text: Comment-stripped TSX source code.
        start: Character offset of `'<'`.

    Returns:
        Tuple `(tag_slice, end_index)` where `end_index` points at closing `'>'`,
        or `("", -1)` if unterminated.
    """
    cursor, depth, quote = start, 0, None
    length = len(text)
    while cursor < length:
        ch = text[cursor]
        if quote is not None:
            if ch == "\\" and cursor + 1 < length:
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
            return text[start : cursor + 1], cursor
        cursor += 1
    return "", -1


# Count top-level elements in a JS array literal `[a, b, c]`, returning None if not an array.
def _count_array_items(expr: str) -> int | None:
    """Count top-level entries inside an inline JS/TS array literal expression.

    Args:
        expr: Trimmed expression string extracted from a JSX prop `{...}`.

    Returns:
        Number of non-empty top-level elements, or `None` when `expr` is not a
        bracketed array literal.
    """
    trimmed = expr.strip()
    if not (trimmed.startswith("[") and trimmed.endswith("]")):
        return None
    inner = trimmed[1:-1].strip()
    if not inner:
        return 0
    count = 0
    has_token = False
    depth = 0
    quote: str | None = None
    idx, length = 0, len(inner)
    while idx < length:
        ch = inner[idx]
        if quote is not None:
            has_token = True
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            has_token = True
        elif ch in "{([":
            depth += 1
            has_token = True
        elif ch in "})]":
            depth = max(0, depth - 1)
            has_token = True
        elif ch == "," and depth == 0:
            if has_token:
                count += 1
                has_token = False
        elif not ch.isspace():
            has_token = True
        idx += 1
    if has_token:
        count += 1
    return count


# Parse a pure numeric array literal `[0, 15, 30]`; return None if any element is dynamic.
def _parse_literal_number_array(expr: str) -> list[float] | None:
    """Parse an inline literal numeric array expression, or return `None`.

    Args:
        expr: Trimmed expression string from `cueFrames={...}`.

    Returns:
        List of float values when every element is a numeric literal, else `None`.
    """
    trimmed = expr.strip()
    if not (trimmed.startswith("[") and trimmed.endswith("]")):
        return None
    inner = trimmed[1:-1].strip()
    if not inner:
        return None
    nums: list[float] = []
    for raw in inner.split(","):
        tok = raw.strip()
        if not tok:
            continue
        if not _NUM_LITERAL_RE.fullmatch(tok):
            return None
        nums.append(float(tok))
    return nums if nums else None


# Check FlowDiagram / FeatureGrid tags for >= 3-item clustered literal cueFrames.
def _check_clustered_cues(
    cleaned: str,
    mask: bytearray,
    issues: list[str],
    fix_hints: list[str],
) -> None:
    """Flag literal numeric `cueFrames` with max < 45 on `>= 3`-item FlowDiagram/FeatureGrid.

    Args:
        cleaned: Comment-stripped TSX source code.
        mask: Bytearray mask marking offsets inside string literals.
        issues: Mutable list collecting `[L<n>]` diagnostic strings.
        fix_hints: Mutable list collecting deduplicated 1-line fix hints.
    """
    flagged = False
    for comp_match in _CUE_COMPONENT_RE.finditer(cleaned):
        if mask[comp_match.start()]:
            continue
        open_tag, _ = _scan_jsx_open_tag(cleaned, comp_match.start())
        if not open_tag:
            continue
        cue_match = _CUE_PROP_RE.search(open_tag)
        if cue_match is None:
            continue
        cue_open = cue_match.end() - 1
        cue_close = _find_matching(open_tag, cue_open, "{", "}")
        if cue_close == -1:
            continue
        nums = _parse_literal_number_array(open_tag[cue_open + 1 : cue_close])
        if nums is None or max(nums) >= _CLUSTERED_CUE_MAX_FRAME:
            continue
        # Count inline nodes/cards items when available; fall back to cueFrames array length.
        item_count: int | None = None
        items_match = _ITEMS_PROP_RE.search(open_tag)
        if items_match is not None:
            items_open = items_match.end() - 1
            items_close = _find_matching(open_tag, items_open, "{", "}")
            if items_close != -1:
                item_count = _count_array_items(open_tag[items_open + 1 : items_close])
        effective_count = item_count if item_count is not None else len(nums)
        if effective_count < 3:
            continue
        ln = _line_no(cleaned, comp_match.start() + cue_match.start())
        issues.append(
            f"[L{ln}] Clustered literal cueFrames; compute cues via "
            "clock.wordFrameInBeat(...) or omit cueFrames to auto-distribute across the beat."
        )
        flagged = True
    if flagged:
        fix_hints.append(
            "Compute cueFrames via clock.wordFrameInBeat(...) across the beat or omit "
            "cueFrames on FlowDiagram/FeatureGrid to auto-distribute across the beat."
        )


# Check that every <StageFrame> nested inside <Sequence> passes beatDurationInFrames.
def _check_stage_frame_beat_duration(
    cleaned: str,
    mask: bytearray,
    issues: list[str],
    fix_hints: list[str],
) -> None:
    """Flag `<StageFrame>` rendered inside `<Sequence>` without `beatDurationInFrames`.

    Args:
        cleaned: Comment-stripped TSX source code.
        mask: Bytearray mask marking offsets inside string literals.
        issues: Mutable list collecting `[L<n>]` diagnostic strings.
        fix_hints: Mutable list collecting deduplicated 1-line fix hints.
    """
    seq_depth = 0
    flagged = False
    for match in _SEQ_OR_STAGE_RE.finditer(cleaned):
        if mask[match.start()]:
            continue
        raw = match.group(0)
        if raw.startswith("</Sequence"):
            seq_depth = max(0, seq_depth - 1)
            continue
        tag = match.group("tag")
        open_tag, _ = _scan_jsx_open_tag(cleaned, match.start())
        if not open_tag:
            continue
        if tag == "Sequence":
            if not open_tag.endswith("/>"):
                seq_depth += 1
            continue
        # Only require beatDurationInFrames when StageFrame is nested inside a <Sequence>.
        if tag == "StageFrame" and seq_depth > 0 and _BEAT_DUR_PROP_RE.search(open_tag) is None:
            ln = _line_no(cleaned, match.start())
            issues.append(
                f"[L{ln}] <StageFrame> inside <Sequence> is missing beatDurationInFrames."
            )
            flagged = True
    if flagged:
        fix_hints.append(
            "Pass beatDurationInFrames={...} matching the enclosing <Sequence durationInFrames> "
            "to <StageFrame> so media/crossfades and auto-stagger stay beat-local."
        )


# Public entry point invoked inside `remotion_coder/tools.py:check_remotion_source`.
def lint_remotion_motion(source_code: str) -> MotionLintResult:
    """Run high-precision motion-quality checks on candidate Remotion TSX source.

    Args:
        source_code: Candidate Remotion TSX scene source code.

    Returns:
        `MotionLintResult` containing `[L<n>]` issues and actionable 1-line `fix_hints`.
    """
    issues: list[str] = []
    fix_hints: list[str] = []
    cleaned = _strip_ts_comments(source_code)
    mask = _string_mask(cleaned)

    # 1. Ban trigonometric wobble (`Math.sin(` / `Math.cos(`) outside comments and strings.
    wobble_found = False
    for match in _TRIG_WOBBLE_RE.finditer(cleaned):
        if mask[match.start()]:
            continue
        ln = _line_no(cleaned, match.start())
        fn = f"Math.{match.group(1)}("
        issues.append(
            f"[L{ln}] Trigonometric wobble {fn} is forbidden; "
            "use spring() or interpolate() instead."
        )
        wobble_found = True
    if wobble_found:
        fix_hints.append(
            "Replace Math.sin()/Math.cos() wobble with crisp spring() or interpolate() motion."
        )

    # 2. Flag >= 3-item FlowDiagram/FeatureGrid components using clustered literal cueFrames.
    _check_clustered_cues(cleaned, mask, issues, fix_hints)

    # 3. Require beatDurationInFrames on every <StageFrame> inside <Sequence>.
    _check_stage_frame_beat_duration(cleaned, mask, issues, fix_hints)

    return MotionLintResult(
        issues=tuple(dict.fromkeys(issues)),
        fix_hints=tuple(dict.fromkeys(fix_hints)),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["MotionLintResult", "lint_remotion_motion"]
