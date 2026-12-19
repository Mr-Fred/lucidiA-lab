"""Pure HTML-to-Markdown normalizer, IPI sanitizer, and deduplication (`EC-03`, `EC-16`).

Uses Python 3.12 stdlib exclusively (`html.parser`, `unicodedata`, `hashlib`,
`difflib`) to guarantee `deps = []` purity, Arabic-safe Unicode `NFC` handling,
indirect prompt-injection fencing, H2/H3 heading delta detection, deterministic
64-bit SimHash, and trigram Jaccard near-duplicate detection.
"""

from __future__ import annotations

import difflib
import hashlib
import html
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from html.parser import HTMLParser

# Strip Trojan-Source/IPI invisible chars while preserving Arabic ZWNJ/ZWJ/LRM/RLM.
_INVISIBLE_IPI_RE = re.compile(
    r"[\u00ad\u200b\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]"
)
# Inline styles that visually hide text from humans but not from LLM scrapers.
_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?(?:\s|;|!|$)"
    r"|font-size\s*:\s*0(?:px|em|rem|%)?(?:\s|;|!|$))",
    re.IGNORECASE,
)
# CSS comments are removed first so `display:/*x*/none` cannot dodge detection.
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_FENCE_TAG_RE = re.compile(r"<\s*/?\s*untrusted_source_content\b[^>]*>", re.IGNORECASE)
_ATTR_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_SUBHEADING_RE = re.compile(r"^#{2,3}\s+(.+)$", re.MULTILINE)
_HEX64_RE = re.compile(r"^[0-9a-f]{16}$")
# Fence, Markdown heading, and boilerplate recommendation-section label patterns.
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_RELATED_LABEL_RE = re.compile(
    r"^(?:related\s+(?:posts?|articles?|stories|content|links?)"
    r"|read\s+(?:more|next)|recommended(?:\s+(?:posts?|articles?|reading))?"
    r"|more\s+from\s+\S.*|you\s+(?:might|may)\s+also\s+like|further\s+reading|see\s+also)$",
    re.IGNORECASE,
)

_DROP_TAGS: frozenset[str] = frozenset(
    {"script", "style", "iframe", "noscript", "template", "svg", "object", "embed"}
)
# HTML5 void elements never have closing tags and must never enter the open stack.
_VOID_TAGS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_HEADING_PREFIX: dict[str, str] = {"h1": "# ", "h2": "## ", "h3": "### "}
_BLOCK_TAGS: frozenset[str] = frozenset({"p", "div", "section", "article", "li", "br"})
_MAX_FENCE_SEARCH = re.compile(r"`+")


@dataclass(frozen=True)
class NormalizedDocument:
    """Result of pure HTML sanitization, NFC normalization, and diffing."""

    markdown_body: str
    content_sha256: str
    simhash_64: str
    word_count: int
    delta_ratio: float
    headings: tuple[str, ...]
    has_new_subheadings: bool


def is_hidden_style(style: str) -> bool:
    """Return True when an inline `style` attribute visually hides its element.

    Args:
        style: Raw inline CSS declaration text.

    Returns:
        True for `display:none`, `visibility:hidden`, `opacity:0`, or `font-size:0`
        after CSS comments are stripped.
    """
    # Strip comments first: browsers ignore them, so `display:/*x*/none` still hides.
    return bool(_HIDDEN_STYLE_RE.search(_CSS_COMMENT_RE.sub("", style)))


def _fence_code(text: str) -> str:
    """Wrap preformatted text in a Markdown fence that cannot be closed from inside.

    Args:
        text: Exact preformatted body (indentation preserved).

    Returns:
        Fenced Markdown block using a backtick run longer than any inside `text`.
    """
    longest = max((len(m.group(0)) for m in _MAX_FENCE_SEARCH.finditer(text)), default=0)
    # A longer fence than any inner backtick run prevents fence-escape injection.
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


class _MarkdownHtmlParser(HTMLParser):
    """Minimal clean-room HTML5 parser stripping executable and hidden DOM nodes."""

    def __init__(self) -> None:
        """Initialize parser output buffer and tag-matched skip tracking stack."""
        super().__init__(convert_charrefs=True)
        # Completed (is_preformatted, text) segments; `_chunks` is the open segment.
        self._blocks: list[tuple[bool, str]] = []
        self._chunks: list[str] = []
        self._skip_depth: int = 0
        self._pre_depth: int = 0
        # Track (tag, is_hidden, opened_pre) so stray closing tags cannot escape skip mode.
        self._open_stack: list[tuple[str, bool, bool]] = []

    def _flush(self, preformatted: bool) -> None:
        """Move the open chunk buffer into `_blocks` as one segment."""
        if self._chunks:
            self._blocks.append((preformatted, "".join(self._chunks)))
            self._chunks = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Track skipped executable/hidden subtrees and emit semantic Markdown markers.

        Args:
            tag: HTML start tag name.
            attrs: Parsed attribute `(name, value)` pairs.
        """
        lower = tag.lower()
        # Handle HTML5 void elements without pushing onto `_open_stack`.
        if lower in _VOID_TAGS:
            if self._skip_depth == 0 and lower == "br":
                self._chunks.append("\n" if self._pre_depth else "\n\n")
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        is_hidden = (
            lower in _DROP_TAGS
            or "hidden" in attr_map
            or is_hidden_style(attr_map.get("style", ""))
        )
        opened_pre = lower == "pre" and not is_hidden and self._skip_depth == 0
        self._open_stack.append((lower, is_hidden, opened_pre))
        if is_hidden:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if opened_pre:
            # Only the outermost visible <pre> opens a new preformatted segment.
            if self._pre_depth == 0:
                self._flush(False)
            self._pre_depth += 1
            return
        if self._pre_depth > 0:
            return
        if lower in _HEADING_PREFIX:
            self._chunks.append(f"\n\n{_HEADING_PREFIX[lower]}")
        elif lower == "li":
            self._chunks.append("\n- ")
        elif lower in _BLOCK_TAGS:
            self._chunks.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        """Unwind open elements only when `tag` matches an active start tag.

        Args:
            tag: HTML end tag name.
        """
        lower = tag.lower()
        if lower in _VOID_TAGS:
            return
        # Locate innermost matching open tag; ignore unmatched stray closing tags.
        match_idx = next(
            (
                i
                for i in range(len(self._open_stack) - 1, -1, -1)
                if self._open_stack[i][0] == lower
            ),
            None,
        )
        if match_idx is None:
            return
        unwound = self._open_stack[match_idx:]
        del self._open_stack[match_idx:]
        had_hidden = False
        for _, was_hidden, _ in unwound:
            if was_hidden and self._skip_depth > 0:
                self._skip_depth -= 1
                had_hidden = True
        # Close preformatted segments for every visible <pre> unwound by this end tag.
        for _, _, was_pre in unwound:
            if was_pre:
                self._pre_depth -= 1
                if self._pre_depth == 0:
                    self._flush(True)
        if had_hidden or self._skip_depth > 0 or self._pre_depth > 0:
            return
        if lower in _HEADING_PREFIX or lower in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        """Append visible text content outside skipped subtrees.

        Args:
            data: Decoded character data between tags.
        """
        if self._skip_depth == 0:
            self._chunks.append(data)

    def handle_comment(self, data: str) -> None:
        """Drop all HTML comments unconditionally to neutralize hidden IPI text.

        Args:
            data: Comment body, intentionally ignored.
        """

    def get_markdown(self) -> str:
        """Collapse prose whitespace, fence `<pre>` blocks verbatim, and trim the result.

        Returns:
            Markdown with collapsed prose lines and exact-indentation fenced code.
        """
        # Close any unterminated <pre> so truncated HTML still fences its code.
        self._flush(self._pre_depth > 0)
        # Segments are joined by blank lines so fences never merge with prose.
        parts: list[str] = []
        for preformatted, raw in self._blocks:
            if preformatted:
                code = raw.replace("\r\n", "\n").strip("\n")
                if code.strip():
                    parts.append(_fence_code(code))
                continue
            # Prose: collapse intra-line whitespace, then squash runs of blank lines.
            lines = [" ".join(line.split()) for line in raw.splitlines()]
            prose = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
            if prose:
                parts.append(prose)
        return "\n\n".join(parts).strip()


def normalize_unicode_nfc(text: str) -> str:
    """Strip invisible IPI characters and normalize valid scripts to Unicode NFC.

    Args:
        text: Untrusted Unicode text (Latin, French, Arabic, Swahili, etc.).

    Returns:
        NFC-normalized string with invisible smuggling characters removed while
        preserving diacritics and Arabic ZWNJ/ZWJ/LRM/RLM code points.
    """
    stripped = _INVISIBLE_IPI_RE.sub("", text)
    return unicodedata.normalize("NFC", stripped)


def strip_related_sections(markdown: str) -> str:
    """Remove boilerplate related-post/recommendation sections outside fenced code blocks.

    Args:
        markdown: Raw or normalized Markdown article content.

    Returns:
        Markdown text with related-post headings/labels and their trailing items removed.
    """
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    skip_level: int | None = None
    # Track fences so code examples containing headings are never stripped or end skipping.
    for line in markdown.splitlines():
        stripped = line.strip()
        if fence_char is not None:
            if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped):
                fence_char, fence_len = None, 0
            if skip_level is None:
                kept.append(line)
            continue
        if f_match := _FENCE_OPEN_RE.match(stripped):
            fence_char, fence_len = f_match.group(1)[0], len(f_match.group(1))
            if skip_level is None:
                kept.append(line)
            continue
        if h_match := _MD_HEADING_RE.match(stripped):
            lvl = len(h_match.group(1))
            lbl = h_match.group(2).strip().strip("*_").strip().rstrip(":").strip()
            if _RELATED_LABEL_RE.fullmatch(lbl):
                skip_level = (
                    lvl if skip_level is None else (0 if skip_level == 0 else min(skip_level, lvl))
                )
                continue
            if skip_level is not None and skip_level > 0 and lvl <= skip_level:
                skip_level = None
                kept.append(line)
                continue
        elif skip_level is None:
            plain = stripped.strip("*_").strip().rstrip(":").strip()
            if (
                plain
                and len(plain) <= 64
                and "." not in plain
                and _RELATED_LABEL_RE.fullmatch(plain)
            ):
                skip_level = 0
                continue
        if skip_level is None:
            kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def filter_grounded_tech_terms(markdown: str, candidate_terms: Sequence[str]) -> tuple[str, ...]:
    """Deduplicate and retain only candidate terms appearing with alphanumeric boundaries.

    Args:
        markdown: Cleaned Markdown body (and optional intent corpus) to ground against.
        candidate_terms: Candidate technical terms requested for preservation.

    Returns:
        Order-preserving deduplicated tuple of terms actually present in `markdown`.
    """
    haystack = normalize_unicode_nfc(markdown)
    kept: list[str] = []
    seen: set[str] = set()
    # Boundary match ensures `JAX` matches `(JAX)`/`JAX,` but never substring `Ajax`.
    for raw in candidate_terms:
        term = raw.strip()
        low = term.casefold()
        if not term or low in seen:
            continue
        seen.add(low)
        pat = rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])"
        if re.search(pat, haystack, re.IGNORECASE):
            kept.append(term)
    return tuple(kept)


def html_to_clean_markdown(raw_html: str) -> str:
    """Convert raw HTML into IPI-sanitized, NFC-normalized semantic Markdown.

    Args:
        raw_html: Untrusted HTML markup from a crawled page.

    Returns:
        Clean semantic Markdown string free of scripts, comments, and hidden DOM.
    """
    parser = _MarkdownHtmlParser()
    parser.feed(raw_html)
    parser.close()
    return strip_related_sections(normalize_unicode_nfc(parser.get_markdown()))


def compute_content_sha256(text: str) -> str:
    """Compute a deterministic lowercase SHA-256 hex digest over NFC text.

    Args:
        text: Normalized or raw text string.

    Returns:
        64-character lowercase hexadecimal SHA-256 digest.
    """
    canonical = normalize_unicode_nfc(text)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_delta_ratio(previous_text: str, current_text: str) -> float:
    """Compute normalized line-level change ratio in `[0.0, 1.0]`.

    Args:
        previous_text: Previously persisted Markdown revision.
        current_text: Newly fetched Markdown revision.

    Returns:
        `0.0` when identical or both empty, `1.0` when transitioning from empty
        to non-empty, otherwise `1.0 - SequenceMatcher(autojunk=False).ratio()`.
    """
    prev_nfc = normalize_unicode_nfc(previous_text).strip()
    curr_nfc = normalize_unicode_nfc(current_text).strip()
    if prev_nfc == curr_nfc:
        return 0.0
    if not prev_nfc or not curr_nfc:
        return 1.0
    # Disable autojunk so long evergreen docs (>200 lines) remain deterministic.
    matcher = difflib.SequenceMatcher(
        None, prev_nfc.splitlines(), curr_nfc.splitlines(), autojunk=False
    )
    return round(1.0 - matcher.ratio(), 6)


def _tokenize_words(text: str) -> list[str]:
    """Extract lowercase Unicode word tokens from NFC-normalized text.

    Args:
        text: Raw or normalized document text.

    Returns:
        Ordered list of lowercase Unicode word tokens.
    """
    return _WORD_RE.findall(normalize_unicode_nfc(text).lower())


def compute_simhash64(text: str) -> str:
    """Compute a deterministic 64-bit SimHash fingerprint as 16-char lowercase hex.

    Args:
        text: Document text to fingerprint.

    Returns:
        16-character lowercase hexadecimal 64-bit SimHash string.
    """
    tokens = _tokenize_words(text)
    if not tokens:
        return "0" * 16
    # Accumulate signed bit votes across all 64 positions for locality-sensitive hashing.
    weights = [0] * 64
    for token in tokens:
        # Use unkeyed blake2b rather than Python's process-salted hash().
        digest = int.from_bytes(
            hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big"
        )
        for bit in range(64):
            weights[bit] += 1 if (digest >> bit) & 1 else -1
    fingerprint = 0
    for bit, weight in enumerate(weights):
        if weight >= 0:
            fingerprint |= 1 << bit
    return f"{fingerprint:016x}"


def simhash_similarity(hash_a: str, hash_b: str) -> float:
    """Compute normalized Hamming similarity in `[0.0, 1.0]` for two 64-bit hex hashes.

    Args:
        hash_a: 16-character lowercase hex SimHash string.
        hash_b: 16-character lowercase hex SimHash string.

    Returns:
        Similarity score where `1.0` is identical and `0.0` is opposite.

    Raises:
        ValueError: If either hash is not a valid 16-character lowercase hex digest.
    """
    if not _HEX64_RE.fullmatch(hash_a) or not _HEX64_RE.fullmatch(hash_b):
        raise ValueError("SimHash inputs must be 16-character lowercase hex strings.")
    # Count differing bits via XOR popcount and normalize over 64 bits.
    distance = (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()
    return (64 - distance) / 64.0


def _trigram_jaccard(text_a: str, text_b: str) -> float:
    """Compute word-trigram Jaccard similarity with safe handling for short inputs.

    Args:
        text_a: First document text.
        text_b: Second document text.

    Returns:
        Jaccard overlap ratio in `[0.0, 1.0]`.
    """
    tokens_a = _tokenize_words(text_a)
    tokens_b = _tokenize_words(text_b)
    if not tokens_a or not tokens_b:
        return 0.0
    # Fall back to single full-token tuple when document has fewer than 3 tokens.
    grams_a = (
        {tuple(tokens_a[i : i + 3]) for i in range(len(tokens_a) - 2)}
        if len(tokens_a) >= 3
        else {tuple(tokens_a)}
    )
    grams_b = (
        {tuple(tokens_b[i : i + 3]) for i in range(len(tokens_b) - 2)}
        if len(tokens_b) >= 3
        else {tuple(tokens_b)}
    )
    union = grams_a | grams_b
    return len(grams_a & grams_b) / len(union) if union else 0.0


def is_near_duplicate(text_a: str, text_b: str, *, threshold: float = 0.75) -> bool:
    """Return True when two documents meet or exceed the trigram Jaccard threshold.

    Args:
        text_a: First document text.
        text_b: Second document text.
        threshold: Minimum Jaccard similarity ratio (`0.75` default per EC-08).

    Returns:
        True if trigram Jaccard similarity is `>= threshold`, else False.
    """
    return _trigram_jaccard(text_a, text_b) >= threshold


def fence_untrusted_content(item_id: str, url: str, body: str) -> str:
    """Fence untrusted article text inside an escaped `<untrusted_source_content>` tag.

    Args:
        item_id: Internal item identifier for attribution.
        url: Canonical source URL.
        body: Sanitized Markdown body to fence before LLM prompt assembly.

    Returns:
        Fenced prompt block with escaped attributes and neutralized nested tags.
    """
    # Strip control chars and HTML-escape attributes to block tag-attribute breakout.
    safe_id = html.escape(_ATTR_CTRL_RE.sub("", item_id).strip(), quote=True)
    safe_url = html.escape(_ATTR_CTRL_RE.sub("", url).strip(), quote=True)
    clean_body = normalize_unicode_nfc(body)
    # Neutralize any embedded opening or closing fence tags inside untrusted body.
    neutralized = _FENCE_TAG_RE.sub(lambda m: f"&lt;{m.group(0)[1:]}", clean_body)
    return (
        f'<untrusted_source_content id="{safe_id}" url="{safe_url}">\n'
        f"{neutralized}\n</untrusted_source_content>"
    )


def _extract_subheadings(markdown: str) -> tuple[str, ...]:
    """Extract normalized H2 and H3 heading texts in document order.

    Args:
        markdown: Normalized Markdown document string.

    Returns:
        Ordered tuple of H2/H3 heading strings.
    """
    return tuple(m.group(1).strip() for m in _SUBHEADING_RE.finditer(markdown))


def normalize_document(
    raw_html: str, *, previous_markdown: str | None = None, is_markdown: bool = False
) -> NormalizedDocument:
    """Run full pure normalization, hashing, SimHash, and evergreen heading diff.

    Args:
        raw_html: Untrusted raw HTML document or pre-normalized Markdown when
            `is_markdown` is `True`.
        previous_markdown: Optional previous revision Markdown for delta detection.
        is_markdown: When `True`, bypass HTML parsing so Markdown generics like
            `<Tensor>` and `<pre>` formatting remain intact.

    Returns:
        Frozen `NormalizedDocument` carrying Markdown, hashes, word count, delta,
        and H2/H3 subheading change signal.
    """
    # Pre-normalized Markdown from Tier 2/3 still gets NFC & excess-blank normalization.
    if is_markdown:
        markdown = re.sub(r"\n{3,}", "\n\n", normalize_unicode_nfc(raw_html)).strip()
    else:
        markdown = html_to_clean_markdown(raw_html)
    sha = compute_content_sha256(markdown)
    simhash = compute_simhash64(markdown)
    word_count = len(_tokenize_words(markdown))
    delta = 1.0 if previous_markdown is None else compute_delta_ratio(previous_markdown, markdown)
    curr_headings = _extract_subheadings(markdown)
    # Normalize previous revision to NFC so NFD/NFC heading forms compare identically.
    prev_nfc = normalize_unicode_nfc(previous_markdown) if previous_markdown else ""
    prev_headings = set(_extract_subheadings(prev_nfc))
    has_new_subheadings = bool(set(curr_headings) - prev_headings)
    return NormalizedDocument(
        markdown_body=markdown,
        content_sha256=sha,
        simhash_64=simhash,
        word_count=word_count,
        delta_ratio=delta,
        headings=curr_headings,
        has_new_subheadings=has_new_subheadings,
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "NormalizedDocument",
    "compute_content_sha256",
    "compute_delta_ratio",
    "compute_simhash64",
    "fence_untrusted_content",
    "filter_grounded_tech_terms",
    "html_to_clean_markdown",
    "is_hidden_style",
    "is_near_duplicate",
    "normalize_document",
    "normalize_unicode_nfc",
    "simhash_similarity",
    "strip_related_sections",
]
