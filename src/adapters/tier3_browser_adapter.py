"""Tier 3 Playwright browser adapter with XHR-first extraction (`EC-05`, `EC-06`).

Provides SSRF-safe browser rendering with media route blocking, nested
`try/finally` cleanup, `<= 2 MB` XHR JSON capture, and HTML5 landmark parsing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

from playwright.async_api import async_playwright

from src.adapters.robots_adapter import DnsResolver, _validate_with_dns
from src.curation.content_models import SourceSpec
from src.curation.content_normalizer import (
    html_to_clean_markdown,
    is_hidden_style,
    normalize_unicode_nfc,
)
from src.curation.exceptions import FetchError, LocaleError, UrlPolicyError
from src.curation.locale_policy import validate_bcp47_locale
from src.curation.url_policy import validate_url
from src.ports.fetcher_port import FetchResponse

_logger = logging.getLogger(__name__)
# Hard browser timeout (15s) and XHR JSON capture limit (2 MB) per §3.
_MAX_TIMEOUT_S, _MAX_XHR_BYTES = 15.0, 2 * 1024 * 1024
_BLOCKED_TYPES = frozenset({"image", "media", "font"})
_SKIP_TAGS = frozenset({"script", "style", "iframe", "noscript", "template", "svg", "object"})
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta"})
_ROLE_MAP = {"main": "m", "article": "a", "nav": "n", "footer": "n", "aside": "n"}
_CONTAINERS = ("items", "solutions", "results", "entries", "articles", "data", "records")
_URL_K, _TITLE_K = ("url", "href", "path", "link", "permalink"), ("title", "name", "headline")
_SUM_K, _LOC_K = ("summary", "description", "excerpt"), ("source_locale", "locale", "lang")


@dataclass(frozen=True)
class CatalogEntry:
    """Structured catalog entry extracted from XHR JSON or HTML5 landmarks."""

    url: str
    title: str
    summary: str = ""
    source_locale: str = "en-US"


def _pick(rec: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    """Return first non-empty stripped string matching `keys`.

    Args:
        rec: JSON object mapping field names to values.
        keys: Ordered candidate field names to inspect.

    Returns:
        First non-empty stripped string, or None when absent.
    """
    return next((v.strip() for k in keys if isinstance(v := rec.get(k), str) and v.strip()), None)


def _collect_records(node: Any, out: list[dict[str, Any]]) -> None:
    """Collect JSON dicts carrying both a URL/path key and a title key.

    Args:
        node: Decoded JSON subtree (`list`, `dict`, or scalar).
        out: Accumulator list receiving matched entry dicts.
    """
    # Collect structured dicts that expose both a URL/path and title key.
    if isinstance(node, list):
        for el in node:
            _collect_records(el, out)
    elif isinstance(node, dict):
        before = len(out)
        # Traverse known container keys first so wrapper pages yield inner items.
        for key in _CONTAINERS:
            if key in node:
                _collect_records(node[key], out)
        is_entry = _pick(node, _URL_K) is not None and _pick(node, _TITLE_K) is not None
        # Do not descend into sub-dicts (e.g. author metadata) of a matched entry.
        if not is_entry:
            for k, v in node.items():
                if k not in _CONTAINERS and isinstance(v, (list, dict)):
                    _collect_records(v, out)
        if len(out) == before and is_entry:
            out.append(node)


def _build_entries(
    rows: list[tuple[str, str, str, str]], base: str, src: SourceSpec
) -> tuple[CatalogEntry, ...]:
    """Resolve URLs, enforce allowlists, deduplicate, and cap at `max_items_per_run`.

    Args:
        rows: Tuples `(raw_url, title, summary, raw_locale)`.
        base: Base page URL for relative URL resolution.
        src: Source spec defining host/prefix allowlists and item limit.

    Returns:
        Deduplicated tuple of validated `CatalogEntry` objects.
    """
    entries, seen = list[CatalogEntry](), set[str]()
    # Validate every candidate URL and BCP-47 locale before building CatalogEntry.
    for raw_url, title, summary, raw_loc in rows:
        if not title:
            continue
        try:
            canon = validate_url(
                urljoin(base, raw_url), src.allowed_hosts, allowed_prefixes=src.path_prefixes
            )
        except UrlPolicyError as err:
            # Drop off-host or off-prefix entries while preserving valid catalog rows.
            _logger.debug("Skipping disallowed catalog URL %s: %s", raw_url, err)
            continue
        if canon in seen:
            continue
        seen.add(canon)
        try:
            # Fall back to source locale when catalog JSON emits non-BCP47 tags.
            loc = validate_bcp47_locale(raw_loc) if raw_loc else src.source_locale
        except LocaleError:
            loc = src.source_locale
        entries.append(CatalogEntry(canon, title, summary, loc))
        # Respect per-source crawl cap per docs/ARCHITECTURE.md §3.
        if len(entries) >= src.max_items_per_run:
            break
    return tuple(entries)


def extract_items_from_xhr_json(
    raw_json: str, base_url: str, source: SourceSpec
) -> tuple[CatalogEntry, ...]:
    """Extract validated `CatalogEntry` items from intercepted XHR JSON (`EC-06`).

    Args:
        raw_json: Raw JSON text captured from XHR responses.
        base_url: Base page URL used to resolve relative URLs.
        source: Target `SourceSpec` defining allowlists, locale, and item limit.

    Returns:
        Deduplicated tuple of validated `CatalogEntry` records.

    Raises:
        FetchError: If `raw_json` fails JSON decoding.
    """
    # Fail explicitly with FetchError when intercepted XHR JSON is malformed.
    try:
        decoded = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError, ValueError) as err:
        raise FetchError(f"Invalid XHR JSON payload for {base_url}: {err}") from err
    recs: list[dict[str, Any]] = []
    _collect_records(decoded, recs)
    rows: list[tuple[str, str, str, str]] = []
    # Sanitize HTML-bearing titles and summaries through pure IPI normalizer.
    for rec in recs:
        if (ru := _pick(rec, _URL_K)) and (rt := _pick(rec, _TITLE_K)):
            rs = _pick(rec, _SUM_K) or ""
            rows.append(
                (
                    ru,
                    " ".join(html_to_clean_markdown(rt).split()),
                    html_to_clean_markdown(rs).strip() if rs else "",
                    _pick(rec, _LOC_K) or "",
                )
            )
    return _build_entries(rows, base_url, source)


class _LandmarkParser(HTMLParser):
    """Stdlib HTML5 landmark parser extracting links without CSS class selectors."""

    def __init__(self) -> None:
        """Initialize landmark depth counters and anchor buffers."""
        super().__init__(convert_charrefs=True)
        self.locale, self.records = "", list[tuple[str, str, int]]()
        self._c, self._stack, self._buf = (
            {"s": 0, "m": 0, "a": 0, "n": 0},
            list[tuple[str, str]](),
            list[str](),
        )
        self._anchor: tuple[str, str, int] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Track `<main>`/`<article>` landmarks, hidden DOM, and `<a href>` anchors.

        Args:
            tag: HTML start tag name.
            attrs: Parsed `(name, value)` attribute tuples.
        """
        lo, am = tag.lower(), {k.lower(): (v or "") for k, v in attrs}
        self.locale = self.locale or (am.get("lang", "").strip() if lo == "html" else "")
        if lo in _VOID_TAGS:
            return
        # Map HTML5 elements into skip, main, article, or chrome buckets without CSS.
        hid = lo in _SKIP_TAGS or "hidden" in am or is_hidden_style(am.get("style", ""))
        flag = (
            "s"
            if hid
            else (
                "m"
                if lo == "div" and am.get("role", "").lower() == "main"
                else _ROLE_MAP.get(lo, "")
            )
        )
        self._stack.append((lo, flag))
        if flag:
            self._c[flag] += 1
        # Ignore links inside skipped/hidden nodes and keep ARIA label fallback.
        href = am.get("href", "").strip()
        if self._c["s"] == 0 and lo == "a" and self._anchor is None and href:
            lbl = (am.get("aria-label") or am.get("title") or "").strip()
            prio = 0 if self._c["n"] else (3 if self._c["m"] else (2 if self._c["a"] else 1))
            self._anchor, self._buf = (href, lbl, prio), []

    def handle_endtag(self, tag: str) -> None:
        """Unwind open landmark scopes and flush completed `<a>` elements.

        Args:
            tag: HTML end tag name.
        """
        lo = tag.lower()
        idx = next(
            (i for i in range(len(self._stack) - 1, -1, -1) if self._stack[i][0] == lo), None
        )
        if lo in _VOID_TAGS or idx is None:
            return
        # Unwind tag-matched scope so stray closing tags cannot exit hidden skip mode.
        was_skip = self._c["s"] > 0
        for _, flag in self._stack[idx:]:
            if flag and self._c[flag] > 0:
                self._c[flag] -= 1
        del self._stack[idx:]
        if not was_skip and self._c["s"] == 0 and lo == "a" and self._anchor is not None:
            href, lbl, prio = self._anchor
            self.records.append(
                (href, " ".join("".join(self._buf).split()) or " ".join(lbl.split()), prio)
            )
            self._anchor = None

    def handle_data(self, data: str) -> None:
        """Collect visible text inside active `<a>` elements.

        Args:
            data: Decoded character data inside an open anchor.
        """
        if self._c["s"] == 0 and self._anchor is not None:
            self._buf.append(data)


def extract_catalog_entries(
    response: FetchResponse, source: SourceSpec
) -> tuple[CatalogEntry, ...]:
    """Extract catalog entries XHR-first (`EC-06`), falling back to HTML5 landmarks.

    Args:
        response: Rendered `FetchResponse` carrying optional `intercepted_json` and HTML.
        source: Target `SourceSpec` defining allowlists, locale, and item cap.

    Returns:
        Tuple of validated, deduplicated `CatalogEntry` records.

    Raises:
        FetchError: If non-empty `intercepted_json` fails JSON decoding.
    """
    # XHR-first: return structured JSON entries immediately when non-empty.
    raw_xhr = (response.intercepted_json or "").strip()
    if raw_xhr and (xhr := extract_items_from_xhr_json(raw_xhr, response.url, source)):
        return xhr
    # Fall back to semantic HTML5 landmark links when no XHR JSON items match.
    p = _LandmarkParser()
    p.feed(response.body)
    p.close()
    # Select highest-priority landmark bucket (<main> > <article> > body > chrome).
    top = max((r[2] for r in p.records), default=0)
    chosen = [r for r in p.records if r[2] == top] if top else p.records
    rows = [(h, normalize_unicode_nfc(t).strip(), "", p.locale) for h, t, _ in chosen]
    return _build_entries(rows, response.url, source)


class PlaywrightBrowserAdapter:
    """Tier 3 Playwright renderer enforcing route allowlists, XHR capture, and cleanup."""

    def __init__(
        self,
        allowed_hosts: AbstractSet[str],
        allowed_prefixes: tuple[str, ...] = (),
        playwright_factory: Callable[[], Any] | None = None,
        dns_resolver: DnsResolver | None = None,
    ) -> None:
        """Configure SSRF allowlists and optional injectable Playwright/DNS hooks.

        Args:
            allowed_hosts: Non-empty set of permitted hostnames.
            allowed_prefixes: Optional path prefix restrictions for rendered pages.
            playwright_factory: Injectable factory defaulting to `async_playwright`.
            dns_resolver: Optional async DNS resolver override for pre-launch SSRF checks.

        Raises:
            ValueError: If `allowed_hosts` is empty.
        """
        hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        if not hosts:
            raise ValueError("allowed_hosts must contain at least one hostname.")
        self._hosts, self._prefixes, self._pw_factory = hosts, allowed_prefixes, playwright_factory
        self._dns_resolver = dns_resolver

    async def fetch_rendered(self, url: str, *, timeout_seconds: float = 15.0) -> FetchResponse:
        """Render `url` in headless Chromium with media blocking and `try/finally` cleanup.

        Args:
            url: Target HTTPS URL validated prior to browser launch.
            timeout_seconds: Hard navigation timeout in `(0, 15.0]` seconds.

        Returns:
            `FetchResponse` containing captured XHR JSON (<= 2 MB) and HTML.

        Raises:
            ValueError: If `timeout_seconds` is outside `(0, 15.0]`.
            UrlPolicyError: If target URL or document redirect fails SSRF rules.
            FetchError: If Playwright execution or navigation fails.
        """
        # Enforce hard navigation timeout cap (<= 15s) per docs/ARCHITECTURE.md §3.
        if not math.isfinite(timeout_seconds) or not (0.0 < timeout_seconds <= _MAX_TIMEOUT_S):
            raise ValueError(
                f"timeout_seconds must be in (0, {_MAX_TIMEOUT_S}], got {timeout_seconds}"
            )
        # Validate target URL and resolved DNS IPs before spawning any headless browser.
        if self._dns_resolver is not None or self._pw_factory is None:
            canon, _ = await _validate_with_dns(
                url, self._hosts, prefixes=self._prefixes, resolver=self._dns_resolver
            )
        else:
            canon = validate_url(url, self._hosts, allowed_prefixes=self._prefixes)
        factory = self._pw_factory if self._pw_factory is not None else async_playwright
        try:
            return await self._run_browser(factory, canon, timeout_seconds)
        except UrlPolicyError:
            raise
        except Exception as err:
            _logger.warning("Playwright render failed for %s: %s", canon, err)
            raise FetchError(f"Playwright render failed for {canon}: {err}") from err

    async def _run_browser(
        self, factory: Callable[[], Any], url: str, timeout_s: float
    ) -> FetchResponse:
        """Launch Playwright and guarantee nested close of page, context, browser, and runtime.

        Args:
            factory: Playwright async context/manager factory.
            url: Validated canonical HTTPS URL to render.
            timeout_s: Bounded navigation timeout in seconds.

        Returns:
            Rendered `FetchResponse` with optional intercepted XHR JSON.
        """
        mgr = factory()
        has_start, use_exit = (
            hasattr(mgr, "start") and callable(mgr.start),
            hasattr(mgr, "__aenter__"),
        )
        pw: Any = await mgr.start() if has_start else (await mgr.__aenter__() if use_exit else mgr)
        # Nested try/finally guarantees every handle closes even if goto raises (EC-05).
        try:
            browser = await pw.chromium.launch(headless=True)
            try:
                ctx = await browser.new_context()
                try:
                    page = await ctx.new_page()
                    try:
                        return await self._drive_page(page, url, timeout_s)
                    finally:
                        await page.close()
                finally:
                    await ctx.close()
            finally:
                await browser.close()
        finally:
            await (pw.stop() if (has_start or not use_exit) else mgr.__aexit__(None, None, None))

    async def _drive_page(self, page: Any, url: str, timeout_s: float) -> FetchResponse:
        """Attach route blocking + XHR capture hooks, navigate `page`, and build `FetchResponse`.

        Args:
            page: Playwright `Page` object (real or test double).
            url: Validated canonical HTTPS URL to navigate.
            timeout_s: Bounded navigation timeout in seconds.

        Returns:
            `FetchResponse` containing rendered DOM and captured XHR JSON.

        Raises:
            UrlPolicyError: If any top-level navigation or redirect leaves allowlists.
        """
        policy_err: list[UrlPolicyError | None] = [None]
        payloads, cap, tasks = list[str](), [0], set[asyncio.Task[Any]]()

        async def _route(route: Any, _req: Any = None) -> None:
            """Abort blocked media/font/image or off-allowlist requests.

            Args:
                route: Playwright `Route` handle.
                _req: Optional explicit request argument from older Playwright bindings.
            """
            # Drop media/image/font assets and block off-allowlist HTTP/XHR targets.
            req = _req if _req is not None else route.request
            rt, ru = (
                str(getattr(req, "resource_type", "") or "").lower(),
                str(getattr(req, "url", "") or ""),
            )
            if rt in _BLOCKED_TYPES:
                await route.abort()
                return
            if ru.startswith("about:"):
                await route.continue_()
                return
            # Enforce path prefixes on top-level documents and host allowlist on XHR/assets.
            try:
                validate_url(
                    ru, self._hosts, allowed_prefixes=self._prefixes if rt == "document" else ()
                )
                await route.continue_()
            except UrlPolicyError as err:
                _logger.warning("Blocked off-allowlist route (%s): %s", rt, ru)
                policy_err[0] = err if rt == "document" and policy_err[0] is None else policy_err[0]
                await route.abort()

        async def _on_resp(resp: Any) -> None:
            """Buffer allowlisted 2xx `application/json` XHR payloads up to 2 MB.

            Args:
                resp: Playwright `Response` emitted during page load.
            """
            t = asyncio.current_task()
            if t is not None:
                tasks.add(t)
            try:
                await _buffer_xhr(resp, self._hosts, payloads, cap)
            finally:
                if t is not None:
                    tasks.discard(t)

        # Register Playwright hooks before navigation so initial redirects and XHRs are captured.
        await page.route("**/*", _route)
        page.on("response", _on_resp)
        nav = await page.goto(url, wait_until="networkidle", timeout=int(timeout_s * 1000))
        # Drain in-flight response callbacks before inspecting captured payloads.
        if pending := [t for t in tasks if t is not asyncio.current_task()]:
            await asyncio.gather(*pending, return_exceptions=True)
        if policy_err[0] is not None:
            raise policy_err[0]
        # Re-validate final URL even if a minimal fake bypassed page.route callbacks.
        final = validate_url(
            str(getattr(page, "url", "") or url), self._hosts, allowed_prefixes=self._prefixes
        )
        hdrs, body = _hdrs(nav), str(await page.content())
        # Keep single XHR payload unwrapped and wrap multi-XHR captures in a JSON array.
        xhr_json = (
            payloads[0]
            if len(payloads) == 1
            else ("[" + ",".join(payloads) + "]" if payloads else None)
        )
        ct = hdrs.get("content-type", "text/html").split(";", 1)[0].strip() or "text/html"
        st_code = int(getattr(nav, "status", 200) or 200) if nav is not None else 200
        return FetchResponse(
            final, st_code, body, ct, hdrs.get("etag"), hdrs.get("last-modified"), xhr_json
        )


def _hdrs(obj: Any) -> dict[str, str]:
    """Return lowercased HTTP header mapping from a Playwright response.

    Args:
        obj: Playwright response-like object exposing a `headers` mapping.

    Returns:
        Dictionary of lowercased header names to string values.
    """
    return {str(k).lower(): str(v) for k, v in (getattr(obj, "headers", None) or {}).items()}


async def _buffer_xhr(resp: Any, hosts: frozenset[str], out: list[str], cap: list[int]) -> None:
    """Validate XHR status/content-type/URL/JSON and buffer up to 2 MB.

    Args:
        resp: Playwright response object emitted during navigation.
        hosts: Allowlisted hostnames permitted for captured XHR payloads.
        out: Accumulator list receiving validated JSON strings.
        cap: Single-element mutable byte counter enforcing `_MAX_XHR_BYTES`.
    """
    hdrs, st = _hdrs(resp), int(getattr(resp, "status", 0) or 0)
    # Ignore non-2xx, non-JSON, off-allowlist, malformed, or >2 MB XHR payloads.
    if not (200 <= st < 300 and "application/json" in hdrs.get("content-type", "").lower()):
        return
    try:
        validate_url(str(getattr(resp, "url", "") or ""), hosts)
        raw_cl = hdrs.get("content-length", "").strip()
        if raw_cl:
            # Skip reading oversized or malformed Content-Length payloads into memory.
            if not raw_cl.isdigit():
                return
            cl = int(raw_cl)
            if cl > _MAX_XHR_BYTES or cap[0] + cl > _MAX_XHR_BYTES:
                return
        raw = await resp.text()
        sz = len(raw.encode("utf-8")) if isinstance(raw, str) else 0
        if isinstance(raw, str) and raw.strip() and cap[0] + sz <= _MAX_XHR_BYTES:
            json.loads(raw)
            out.append(raw.strip())
            cap[0] += sz
    except (UrlPolicyError, json.JSONDecodeError, ValueError):
        return
