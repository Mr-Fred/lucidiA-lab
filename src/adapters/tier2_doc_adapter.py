"""Tier 2 static HTML, JSON-LD/SSR hydration, and bounded BFS adapter (`EC-04`, `EC-05`, `EC-07`).

Extracts content without brittle CSS selectors in priority order: (1) JSON-LD
and `__NEXT_DATA__` hydration JSON, (2) semantic HTML5 landmarks (`<article>`,
`<main>`, `<div role="main">`), and (3) `<body>` readability fallback, escalating
`< 200`-char JS shells concurrently to `BrowserFetcherPort`.
"""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

from src.curation.content_models import SourceSpec
from src.curation.content_normalizer import html_to_clean_markdown, normalize_unicode_nfc
from src.curation.exceptions import LocaleError, UrlPolicyError
from src.curation.locale_policy import validate_bcp47_locale
from src.curation.url_policy import validate_url

logger = logging.getLogger(__name__)

# HTML5 void elements never receive closing tags and must never enter `_stack`.
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img")) | frozenset(
    ("input", "link", "meta", "param", "source", "track", "wbr")
)
_DROP = frozenset(("script", "style", "iframe", "noscript", "template", "svg", "object", "embed"))
_BOILER = frozenset(("nav", "footer", "aside"))
_JSON_SKIP = frozenset(("@context", "menu", "nav", "navigation", "footer"))
_JSON_MAP = {
    **dict.fromkeys(("headline", "title", "name"), "title"),
    **dict.fromkeys(
        ("articlebody", "markdown", "markdown_body", "body", "content", "html", "text"), "pri"
    ),
    **dict.fromkeys(("description", "summary", "excerpt"), "fb"),
    **dict.fromkeys(("inlanguage", "locale", "lang", "language"), "loc"),
    **dict.fromkeys(("url", "href", "path", "link", "permalink"), "link"),
}


@dataclass(frozen=True)
class ExtractedDocument:
    """Normalized document and allowlisted links extracted from a Tier 2/3 page."""

    canonical_url: str
    title: str
    markdown_body: str
    source_locale: str
    discovered_links: tuple[str, ...]
    escalated_to_browser: bool = False
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None


class _SemanticHtmlCollector(HTMLParser):
    """Single-pass HTML5 collector capturing JSON scripts, landmarks, headings, and links."""

    def __init__(self) -> None:
        """Initialize stack-based collector for landmarks, scripts, headings, and links."""
        super().__init__(convert_charrefs=True)
        self.lang: str | None = None
        self.head_title = self.h1_title = ""
        self.ld_blobs: list[str] = []
        self.nx_blobs: list[str] = []
        self.links: list[str] = []
        self.bufs: dict[str, list[str]] = {"article": [], "main": [], "role_main": [], "body": []}
        self._stack: list[tuple[str, str | None]] = []
        self._script: str | None = None
        self._sbuf: list[str] = []
        self._cap: str | None = None
        self._cbuf: list[str] = []

    def _push(self, chunk: str) -> None:
        """Append `chunk` to active landmarks, omitting `<body>` boilerplate tags."""
        active = {m for _, m in self._stack if m in self.bufs}
        # Strip navigation/footer boilerplate only during `<body>` fallback collection.
        if "body" in active and any(m == "boil" for _, m in self._stack):
            active.discard("body")
        for key in active:
            self.bufs[key].append(chunk)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Capture JSON scripts, visible `<a href>` links, `<html lang>`, and landmarks."""
        low = tag.lower()
        am = {k.lower(): (v or "") for k, v in attrs}
        # Capture the document root language tag once from the opening `<html>` element.
        if low == "html" and self.lang is None and (lg := am.get("lang", "").strip()):
            self.lang = lg
        if low in _VOID:
            if low == "br" and not any(m == "hid" for _, m in self._stack):
                self._push("<br>")
            return
        if low == "script":
            st = am.get("type", "").split(";", 1)[0].strip().lower()
            nx = am.get("id") == "__NEXT_DATA__"
            # Only collect structured JSON-LD and `__NEXT_DATA__`; drop executable JS.
            self._script = "ld" if st == "application/ld+json" else ("nx" if nx else "skip")
            self._sbuf = []
        css = am.get("style", "").replace(" ", "").lower()
        hid = low in _DROP or "hidden" in am or "display:none" in css or "visibility:hidden" in css
        # Rank open-tag marker: hidden > boilerplate > semantic landmark.
        mark: str | None = "hid" if hid else ("boil" if low in _BOILER else None)
        if mark is None and low in ("article", "main", "body"):
            mark = low
        elif mark is None and low == "div" and am.get("role", "").strip().lower() == "main":
            mark = "role_main"
        self._stack.append((low, mark))
        if hid or any(m == "hid" for _, m in self._stack):
            return
        # Collect visible non-fragment hyperlinks and first `<title>` / `<h1>` text.
        if low == "a" and (href := am.get("href", "").strip()) and not href.startswith("#"):
            self.links.append(href)
        if low == "title" and not self.head_title and self._cap is None:
            self._cap, self._cbuf = "title", []
        elif low == "h1" and not self.h1_title and self._cap is None:
            self._cap, self._cbuf = "h1", []
        # Preserve raw start tag attributes so downstream normalizer keeps code/hidden rules.
        self._push(self.get_starttag_text() or f"<{low}>")

    def handle_endtag(self, tag: str) -> None:
        """Unwind matching open elements and flush completed scripts and headings."""
        if (low := tag.lower()) in _VOID:
            return
        stack = self._stack
        # Unwind only when a matching opening tag exists so stray closing tags are ignored.
        idx = next((i for i in range(len(stack) - 1, -1, -1) if stack[i][0] == low), None)
        if idx is None:
            return
        for tn, _ in stack[idx:]:
            if tn == "script":
                if (blob := "".join(self._sbuf).strip()) and self._script in ("ld", "nx"):
                    (self.ld_blobs if self._script == "ld" else self.nx_blobs).append(blob)
                self._script, self._sbuf = None, []
            elif tn == self._cap:
                txt = " ".join("".join(self._cbuf).split())
                self.head_title, self.h1_title = (
                    (txt, self.h1_title) if tn == "title" else (self.head_title, txt)
                )
                self._cap = None
        if not any(m == "hid" for _, m in stack):
            self._push(f"</{low}>")
        del stack[idx:]

    def handle_data(self, data: str) -> None:
        """Buffer structured script payloads and re-escaped visible HTML prose."""
        if self._script in ("ld", "nx"):
            self._sbuf.append(data)
        elif not any(m == "hid" for _, m in self._stack):
            if self._cap is not None:
                self._cbuf.append(data)
            # Re-escape text entities before `html_to_clean_markdown` re-parses fragments.
            self._push(html.escape(data, quote=False))


def _resolve_locale(raw: str | None, fallback: str) -> str:
    """Validate a BCP-47 locale tag or return `fallback` on invalid values."""
    if not raw or not raw.strip():
        return fallback
    try:
        return validate_bcp47_locale(raw)
    except LocaleError:
        return fallback


def _extract_json(
    blobs: Sequence[str], url: str, unwrap_next: bool
) -> tuple[str, str, str, str | None, tuple[str, ...]]:
    """Extract `(title, primary_md, fallback_md, locale, raw_links)` from JSON blobs."""
    b: dict[str, list[str]] = {k: [] for k in ("title", "pri", "fb", "loc", "link")}

    def _walk(node: object, depth: int) -> None:
        """Recursively collect JSON content fields up to bounded depth 12."""
        if depth > 12:
            return
        if isinstance(node, list):
            for item in node:
                _walk(item, depth + 1)
        elif isinstance(node, dict):
            for k, v in node.items():
                if (lk := str(k).lower()) in _JSON_SKIP:
                    continue
                if isinstance(v, str) and (t := v.strip()):
                    if bucket := _JSON_MAP.get(lk):
                        b[bucket].append(t)
                elif isinstance(v, (dict, list)):
                    _walk(v, depth + 1)

    for raw in blobs:
        try:
            dec: object = json.loads(raw)
        except json.JSONDecodeError as err:
            # Tolerate broken JSON-LD tags in wild HTML so landmarks still extract.
            logger.debug("Ignoring malformed JSON on %s: %s", url, err)
            continue
        is_nx = unwrap_next and isinstance(dec, dict) and isinstance(dec.get("props"), dict)
        # Descend directly into Next.js `props.pageProps` when present.
        _walk(dec["props"].get("pageProps", dec) if is_nx else dec, 0)  # type: ignore[index]

    title = normalize_unicode_nfc(" ".join(b["title"][0].split())) if b["title"] else ""
    pri_md = html_to_clean_markdown("\n\n".join(b["pri"])) if b["pri"] else ""
    fb_md = html_to_clean_markdown("\n\n".join(b["fb"])) if b["fb"] else ""
    return title, pri_md, fb_md, b["loc"][0] if b["loc"] else None, tuple(b["link"])


def _filter_links(hrefs: Sequence[str], base_url: str, source: SourceSpec) -> tuple[str, ...]:
    """Resolve `hrefs` via `urljoin` and retain unique allowlisted/prefix-valid URLs."""
    seen: set[str] = set()
    kept: list[str] = []
    hosts, pfx = source.allowed_hosts, source.path_prefixes
    for href in hrefs:
        resolved = urljoin(base_url, href.strip())
        try:
            url = validate_url(resolved, hosts, allowed_prefixes=pfx)
        except UrlPolicyError as err:
            # Drop off-host or off-prefix links silently for bounded crawl safety.
            logger.debug("Dropped disallowed link %r on %s: %s", resolved, base_url, err)
            continue
        if url not in seen:
            seen.add(url)
            kept.append(url)
    return tuple(kept)


def extract_semantic_document(
    raw_html: str, base_url: str, source: SourceSpec
) -> ExtractedDocument:
    """Extract title, clean Markdown, locale, and valid links from raw HTML.

    Args:
        raw_html: Untrusted HTML returned by Tier 2 or Tier 3 fetchers.
        base_url: Page URL used to canonicalize and resolve relative links.
        source: Source config governing host/prefix allowlists and fallback locale.
    Returns:
        Normalized `ExtractedDocument` with allowlisted `discovered_links`.
    Raises:
        UrlPolicyError: If `base_url` violates HTTPS or `source.allowed_hosts`.
    """
    canonical_url = validate_url(base_url, source.allowed_hosts)
    p = _SemanticHtmlCollector()
    p.feed(raw_html)
    p.close()

    # Priority 1: JSON-LD and `__NEXT_DATA__` SSR hydration JSON.
    ld_t, ld_pri, ld_fb, ld_loc, _ = _extract_json(p.ld_blobs, canonical_url, False)
    nx_t, nx_pri, nx_fb, nx_loc, _ = _extract_json(p.nx_blobs, canonical_url, True)
    # Priority 2: Semantic HTML5 landmarks (`<article>`, `<main>`, `<div role="main">`).
    lm_md = next(
        (
            md
            for k in ("article", "main", "role_main")
            if p.bufs[k] and (md := html_to_clean_markdown("".join(p.bufs[k])))
        ),
        "",
    )
    # Priority 3: `<body>` readability fallback excluding `<nav>`/`<footer>`/`<aside>`.
    body_md = html_to_clean_markdown("".join(p.bufs["body"]) if p.bufs["body"] else raw_html)
    # Prefer structured body -> Next hydration -> semantic landmarks -> body -> JSON-LD summary.
    md_body = ld_pri or nx_pri or nx_fb or lm_md or body_md or ld_fb
    raw_title = ld_t or nx_t or p.h1_title or p.head_title
    title = normalize_unicode_nfc(" ".join(raw_title.split()))
    base_loc = _resolve_locale(source.source_locale, "en-US")
    loc = _resolve_locale(p.lang or ld_loc or nx_loc, base_loc)
    return ExtractedDocument(
        canonical_url, title, md_body, loc, _filter_links(p.links, base_url, source)
    )
