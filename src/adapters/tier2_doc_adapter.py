"""Tier 2 static HTML, JSON-LD/SSR hydration, and bounded BFS adapter (`EC-04`, `EC-05`, `EC-07`).

Extracts content without brittle CSS selectors in priority order: (1) JSON-LD
and `__NEXT_DATA__` hydration JSON, (2) semantic HTML5 landmarks (`<article>`,
`<main>`, `<div role="main">`), and (3) `<body>` readability fallback, escalating
`< 200`-char JS shells concurrently to `BrowserFetcherPort`.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from urllib.parse import urljoin

from src.curation.content_models import SourceSpec
from src.curation.content_normalizer import (
    html_to_clean_markdown,
    is_hidden_style,
    normalize_unicode_nfc,
)
from src.curation.exceptions import FetchError, LocaleError, UrlPolicyError
from src.curation.locale_policy import validate_bcp47_locale
from src.curation.url_policy import validate_url
from src.ports.fetcher_port import (
    BrowserFetcherPort,
    FetcherPort,
    FetchRequest,
    FetchResponse,
    RobotsPolicyPort,
)

logger = logging.getLogger(__name__)

_DEFAULT_UA = "LucidiaLabBot/0.1 (+https://github.com/Mr-Fred/lucidiA-lab)"
# Match real HTML element tags/comments so plain-text generics like List<Tensor> stay intact.
_HTML_MARKUP_RE = re.compile(
    r"</?(?:p|div|br|h[1-6]|a|ul|ol|li|pre|code|span|strong|em|b|i"
    r"|article|section|main|header|footer|nav|aside|blockquote"
    r"|table|thead|tbody|tr|th|td|script|style|iframe|noscript|template|svg|object|embed)\b|<!--",
    re.IGNORECASE,
)
# HTML5 void elements never receive closing tags and must never enter `_stack`.
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img")) | frozenset(
    ("input", "link", "meta", "param", "source", "track", "wbr")
)
_DROP = frozenset(("script", "style", "iframe", "noscript", "template", "svg", "object", "embed"))
_BOILER = frozenset(("nav", "footer", "aside"))
# Match explicit boilerplate tokens on container class, id, or aria-label attributes.
_BOIL_ATTR_RE = re.compile(
    r"(?:^|[\s_-])(?:related[-_ ]?(?:posts?|articles?|stories|content)"
    r"|recommended[-_ ]?(?:posts?|articles?)|share[-_ ]?(?:bar|buttons?)"
    r"|newsletter[-_ ]?(?:signup|box)|cookie[-_ ]?(?:banner|consent))(?:$|[\s_-])",
    re.IGNORECASE,
)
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
        """Append `chunk` to active landmarks, omitting `<body>` boilerplate tags.

        Args:
            chunk: HTML text fragment emitted during landmark collection.
        """
        # Strip navigation, footer, aside, and related boilerplate across all landmarks.
        if any(m == "boil" for _, m in self._stack):
            return
        for key in {m for _, m in self._stack if m in self.bufs}:
            self.bufs[key].append(chunk)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Capture JSON scripts, visible `<a href>` links, `<html lang>`, and landmarks.

        Args:
            tag: HTML start tag name.
            attrs: Parsed `(name, value)` attribute tuples.
        """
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
        hid = low in _DROP or "hidden" in am or is_hidden_style(am.get("style", ""))
        boil_attr = low in ("section", "div") and bool(
            _BOIL_ATTR_RE.search(
                f"{am.get('class', '')} {am.get('id', '')} {am.get('aria-label', '')}"
            )
        )
        # Rank open-tag marker: hidden > boilerplate > semantic landmark.
        mark: str | None = "hid" if hid else ("boil" if low in _BOILER or boil_attr else None)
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
        """Unwind matching open elements and flush completed scripts and headings.

        Args:
            tag: HTML end tag name.
        """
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
        """Buffer structured script payloads and re-escaped visible HTML prose.

        Args:
            data: Decoded character data inside HTML elements.
        """
        if self._script in ("ld", "nx"):
            self._sbuf.append(data)
        elif not any(m == "hid" for _, m in self._stack):
            if self._cap is not None:
                self._cbuf.append(data)
            # Re-escape text entities before `html_to_clean_markdown` re-parses fragments.
            self._push(html.escape(data, quote=False))


def _resolve_locale(raw: str | None, fallback: str) -> str:
    """Validate a BCP-47 locale tag or return `fallback` on invalid values.

    Args:
        raw: Optional raw language tag extracted from HTML or JSON metadata.
        fallback: Validated fallback BCP-47 locale string.

    Returns:
        Canonical BCP-47 locale string.
    """
    if not raw or not raw.strip():
        return fallback
    try:
        return validate_bcp47_locale(raw)
    except LocaleError:
        return fallback


def _normalize_json_body(chunks: Sequence[str]) -> str:
    """Sanitize HTML-bearing JSON text while keeping plain-text CS generics verbatim.

    Args:
        chunks: Ordered text/HTML strings collected from structured JSON nodes.

    Returns:
        Normalized Markdown or plain NFC-normalized text.
    """
    if not chunks:
        return ""
    joined = "\n\n".join(chunks)
    # Only run HTML parsing when real tags/comments exist so `List<Tensor>` stays intact.
    if _HTML_MARKUP_RE.search(joined):
        return html_to_clean_markdown(joined)
    return normalize_unicode_nfc(joined).strip()


def _extract_json(
    blobs: Sequence[str], url: str, unwrap_next: bool
) -> tuple[str, str, str, str | None, tuple[str, ...]]:
    """Extract `(title, primary_md, fallback_md, locale, raw_links)` from JSON blobs.

    Args:
        blobs: Raw JSON-LD or `__NEXT_DATA__` text blobs.
        url: Page canonical URL used for warning logs on malformed JSON.
        unwrap_next: When True, descend into `props.pageProps` if present.

    Returns:
        Tuple `(title, primary_md, fallback_md, locale, raw_links)`.
    """
    b: dict[str, list[str]] = {k: [] for k in ("title", "pri", "fb", "loc", "link")}

    def _walk(node: object, depth: int) -> None:
        """Recursively collect JSON content fields up to bounded depth 12.

        Args:
            node: Decoded JSON value (`dict`, `list`, or scalar).
            depth: Current recursion depth (`0..12`).
        """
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
    pri_md, fb_md = _normalize_json_body(b["pri"]), _normalize_json_body(b["fb"])
    return title, pri_md, fb_md, b["loc"][0] if b["loc"] else None, tuple(b["link"])


def _filter_links(hrefs: Sequence[str], base_url: str, source: SourceSpec) -> tuple[str, ...]:
    """Resolve `hrefs` via `urljoin` and retain unique allowlisted/prefix-valid URLs.

    Args:
        hrefs: Raw candidate href links collected from HTML or JSON.
        base_url: Base page URL for relative resolution.
        source: Source config supplying `allowed_hosts` and `path_prefixes`.

    Returns:
        Deduplicated tuple of validated HTTPS URLs.
    """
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


def _extract_escalated(
    resp: FetchResponse, orig: ExtractedDocument, source: SourceSpec
) -> ExtractedDocument:
    """Build an escalated `ExtractedDocument` from XHR JSON or rendered Tier 3 HTML.

    Args:
        resp: Rendered `FetchResponse` from `BrowserFetcherPort`.
        orig: Original Tier 2 `ExtractedDocument` carrying cache validators.
        source: Source config governing allowlists and fallback locale.

    Returns:
        Updated `ExtractedDocument` marked `escalated_to_browser=True`.

    Raises:
        FetchError: If non-empty `resp.intercepted_json` contains malformed JSON.
    """
    base_url = orig.canonical_url
    hdoc = extract_semantic_document(resp.body, base_url, source)
    if resp.intercepted_json and resp.intercepted_json.strip():
        # Prefer structured XHR JSON payload when intercepted alongside rendered DOM.
        try:
            json.loads(resp.intercepted_json)
        except json.JSONDecodeError as err:
            raise FetchError(f"Invalid intercepted XHR JSON for {base_url}: {err}") from err
        jt, j_pri, j_fb, j_loc, j_links = _extract_json([resp.intercepted_json], base_url, False)
        j_md = j_pri or j_fb
        merged = tuple(
            dict.fromkeys((*_filter_links(j_links, base_url, source), *hdoc.discovered_links))
        )
        if j_md or jt:
            loc = _resolve_locale(j_loc, hdoc.source_locale)
            t, md = jt or hdoc.title, j_md or hdoc.markdown_body
            et, lm = orig.etag, orig.last_modified
            return ExtractedDocument(hdoc.canonical_url, t, md, loc, merged, True, False, et, lm)
    return replace(
        hdoc, escalated_to_browser=True, etag=orig.etag, last_modified=orig.last_modified
    )


class Tier2DocAdapter:
    """Pooled static HTML extractor with concurrent Tier 3 escalation and bounded BFS."""

    def __init__(
        self,
        fetcher: FetcherPort,
        *,
        browser_fetcher: BrowserFetcherPort | None = None,
        robots_guard: RobotsPolicyPort | None = None,
        js_shell_min_chars: int = 200,
        max_browser_concurrency: int = 2,
        user_agent: str = _DEFAULT_UA,
    ) -> None:
        """Initialize Tier 2 document adapter.

        Args:
            fetcher: Pooled async HTTP fetcher implementing `FetcherPort`.
            browser_fetcher: Optional Tier 3 Playwright port for JS-shell escalation.
            robots_guard: Optional `RobotsPolicyPort` checked before fetching.
            js_shell_min_chars: Minimum Markdown chars before browser escalation.
            max_browser_concurrency: Concurrent `browser_fetcher` escalation cap (`>= 1`).
            user_agent: Crawler User-Agent token supplied to `robots_guard`.
        Raises:
            ValueError: If `js_shell_min_chars < 0` or `max_browser_concurrency < 1`.
        """
        if js_shell_min_chars < 0:
            raise ValueError("js_shell_min_chars must be >= 0.")
        if max_browser_concurrency < 1:
            raise ValueError("max_browser_concurrency must be >= 1.")
        self._fetcher, self._browser, self._robots = fetcher, browser_fetcher, robots_guard
        self._min_chars, self._user_agent = js_shell_min_chars, user_agent
        self._max_browser_concurrency = max_browser_concurrency

    async def fetch_documents(
        self, source: SourceSpec, requests: Sequence[FetchRequest]
    ) -> list[ExtractedDocument]:
        """Fetch, sanitize, and concurrently Tier-3-escalate a batch of document requests.

        Args:
            source: Source spec defining host/prefix allowlists.
            requests: Sequence of conditional `FetchRequest` items.
        Returns:
            List of `ExtractedDocument` instances in request order.
        Raises:
            UrlPolicyError: If any request URL fails host or prefix allowlists.
        """
        if not requests:
            return []
        hosts, pfx = source.allowed_hosts, source.path_prefixes
        # Validate every target URL against host and path-prefix rules before network I/O.
        urls = [validate_url(r.url, hosts, allowed_prefixes=pfx) for r in requests]
        reqs = [
            FetchRequest(u, r.etag, r.last_modified) for u, r in zip(urls, requests, strict=True)
        ]
        if (rg := self._robots) is not None:
            # Evaluate robots.txt concurrently across all validated candidate URLs.
            flags = await asyncio.gather(
                *(rg.is_allowed(r.url, user_agent=self._user_agent) for r in reqs)
            )
            allowed = [r for r, ok in zip(reqs, flags, strict=True) if ok]
        else:
            allowed = reqs
        # Enforce EC-04: zero fetcher calls when all candidate URLs are robots-disallowed.
        if not allowed:
            return []

        # Fetch all allowed URLs in a single pooled batch call (EC-09).
        responses = await self._fetcher.fetch_batch(allowed)
        results: list[ExtractedDocument] = []
        esc: list[tuple[int, ExtractedDocument]] = []
        matched = len(responses) == len(allowed)
        loc = _resolve_locale(source.source_locale, "en-US")
        for idx, resp in enumerate(responses):
            req = allowed[idx] if matched else FetchRequest(url=resp.url)
            if resp.status_code == 304:
                eff_url = validate_url(resp.url or req.url, hosts, allowed_prefixes=pfx)
                # Preserve cache validators on 304 without body extraction.
                et = resp.etag if resp.etag is not None else req.etag
                lm = resp.last_modified if resp.last_modified is not None else req.last_modified
                results.append(ExtractedDocument(eff_url, "", "", loc, (), False, True, et, lm))
            elif 200 <= resp.status_code < 300:
                # Re-validate post-redirect response URL so relative links resolve accurately.
                eff_url = validate_url(resp.url or req.url, hosts, allowed_prefixes=pfx)
                doc = replace(
                    extract_semantic_document(resp.body, eff_url, source),
                    etag=resp.etag,
                    last_modified=resp.last_modified,
                )
                # Queue JS-shell pages (< min_chars) for concurrent Tier 3 render.
                if self._browser is not None and len(doc.markdown_body.strip()) < self._min_chars:
                    esc.append((len(results), doc))
                results.append(doc)
            else:
                logger.warning("Skipping HTTP %d doc response for %s", resp.status_code, req.url)

        # Escalate JS shells via bounded Semaphore so SPAs cannot flood Chromium.
        if esc and (bf := self._browser) is not None:
            sem = asyncio.Semaphore(self._max_browser_concurrency)

            async def _render_bounded(target_url: str) -> FetchResponse:
                """Acquire browser concurrency slot before invoking `BrowserFetcherPort`.

                Args:
                    target_url: Validated canonical HTTPS URL requiring Tier 3 render.

                Returns:
                    Rendered `FetchResponse` from `browser_fetcher`.
                """
                async with sem:
                    return await bf.fetch_rendered(target_url)

            rendered = await asyncio.gather(*(_render_bounded(d.canonical_url) for _, d in esc))
            for (pos, orig), r_resp in zip(esc, rendered, strict=True):
                results[pos] = _extract_escalated(r_resp, orig, source)
        return results

    async def crawl_bounded_bfs(self, source: SourceSpec) -> list[ExtractedDocument]:
        """Run level-by-level batched BFS from `source.seed_url` within depth/page bounds.

        Args:
            source: Evergreen source spec enforcing `max_depth <= 2` and `max_items_per_run`.
        Returns:
            Collected `ExtractedDocument` instances across visited BFS depth levels.
        Raises:
            UrlPolicyError: If `source.seed_url` fails host or prefix allowlists.
        """
        seed = validate_url(
            source.seed_url, source.allowed_hosts, allowed_prefixes=source.path_prefixes
        )
        visited: set[str] = {seed}
        frontier: list[str] = [seed]
        collected: list[ExtractedDocument] = []
        # Run 1 batched `fetch_documents` call per BFS depth up to `max_depth`.
        for depth in range(source.max_depth + 1):
            rem = source.max_items_per_run - len(collected)
            if rem <= 0 or not frontier:
                break
            # Enforce max_items_per_run by slicing frontier prior to batch dispatch.
            docs = await self.fetch_documents(source, [FetchRequest(url=u) for u in frontier[:rem]])
            collected.extend(docs)
            if depth >= source.max_depth or len(collected) >= source.max_items_per_run:
                break
            frontier = []
            # Deduplicate allowlisted links before advancing to the next BFS depth level.
            for doc in docs:
                for link in doc.discovered_links:
                    if link not in visited:
                        visited.add(link)
                        frontier.append(link)
        return collected
