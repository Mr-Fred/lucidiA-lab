"""Tier 1 XML feed and sitemap adapter (`EC-04`).

Parses RSS 2.0, Atom 1.0 (namespaced or un-namespaced), and Sitemap XML feeds
after rejecting DTD/entity declarations and validating candidate links.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from src.curation.content_models import SourceSpec
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.exceptions import FetchError, LocaleError, UrlPolicyError
from src.curation.locale_policy import validate_bcp47_locale
from src.curation.url_policy import validate_url
from src.ports.fetcher_port import FetcherPort, FetchRequest, RobotsPolicyPort

logger = logging.getLogger(__name__)

# Reject XML DTD/ENTITY declarations upfront to block XXE and billion-laughs DoS.
_FORBIDDEN_XML_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_UA = "LucidiaLabBot/0.1 (+https://github.com/Mr-Fred/lucidiA-lab)"
# Strip XML namespace prefixes when serializing Atom `type="xhtml"` summary elements.
_NS_TAG_RE = re.compile(r"<(/?)[\w-]+:")
_NS_ATTR_RE = re.compile(r'\s+xmlns(?::[\w-]+)?="[^"]*"')
_ROOT_KINDS = {"urlset": ("url",), "sitemapindex": ("sitemap",), "feed": ("entry",)}


@dataclass(frozen=True)
class DiscoveredEntry:
    """Single validated entry discovered from an RSS, Atom, or Sitemap feed."""

    url: str
    title: str
    published_at: str | None = None
    summary_html: str = ""
    source_locale: str = "en-US"


@dataclass(frozen=True)
class FeedPollResult:
    """Result of polling a single conditional RSS, Atom, or Sitemap endpoint."""

    source_id: str
    not_modified: bool
    entries: tuple[DiscoveredEntry, ...]
    etag: str | None = None
    last_modified: str | None = None


def _tag_name(tag: str) -> str:
    """Return lowercased local XML element name without namespace URI.

    Args:
        tag: Qualified or unqualified XML tag name.

    Returns:
        Lowercased local element name.
    """
    return tag.rsplit("}", 1)[-1].lower()


def _resolve_locale(raw: str | None, fallback: str) -> str:
    """Canonicalize a BCP-47 locale tag or return `fallback` on invalid values.

    Args:
        raw: Optional raw XML language tag string.
        fallback: Validated fallback BCP-47 locale string.

    Returns:
        Canonical BCP-47 locale string.
    """
    if not raw or not raw.strip():
        return fallback
    try:
        return validate_bcp47_locale(raw)
    except LocaleError:
        # Preserve entries when external XML carries non-BCP47 language labels.
        return fallback


def _child_text(parent: ET.Element, names: tuple[str, ...], *, html_mode: bool = False) -> str:
    """Return stripped text of the first non-empty direct child matching `names`.

    Args:
        parent: Parent XML element whose direct children are inspected.
        names: Ordered candidate local tag names to match.
        html_mode: Preserve serialized child markup for HTML/XHTML summaries.

    Returns:
        Stripped element text or empty string if none match.
    """
    for target in names:
        for child in parent:
            if _tag_name(child.tag) != target:
                continue
            # Preserve clean HTML tags inside Atom `<summary type="xhtml">` blocks.
            if html_mode and len(child) > 0:
                sub = "".join(ET.tostring(s, "unicode") for s in child)
                raw = _NS_TAG_RE.sub(r"<\1", _NS_ATTR_RE.sub("", (child.text or "") + sub))
            else:
                raw = "".join(child.itertext())
            if cleaned := raw.strip():
                return cleaned
    return ""


def _entry_link(node: ET.Element, kind: str) -> str:
    """Extract candidate URL from an RSS `<item>`, Atom `<entry>`, or Sitemap `<url>`/`<sitemap>`.

    Args:
        node: Feed or sitemap entry element.
        kind: Element tag kind (`"item"`, `"entry"`, `"url"`, or `"sitemap"`).

    Returns:
        Candidate URL string or empty string if absent.
    """
    if kind in ("url", "sitemap"):
        return _child_text(node, ("loc",))
    # Prefer Atom `rel="alternate"` (or default omitted `rel`) over `self`/enclosures.
    fallback = ""
    for child in node:
        ctag = _tag_name(child.tag)
        if ctag == "link":
            href = (child.attrib.get("href") or "").strip() or "".join(child.itertext()).strip()
            rel = (child.attrib.get("rel") or "").strip().lower()
            if href and rel in ("", "alternate"):
                return href
            fallback = fallback or href
        elif kind == "item" and ctag == "guid":
            perma = child.attrib.get("isPermaLink", "true").strip().lower() != "false"
            if perma and (guid := "".join(child.itertext()).strip()):
                fallback = fallback or guid
    return fallback


def parse_feed_or_sitemap_xml(xml_text: str, source: SourceSpec) -> tuple[DiscoveredEntry, ...]:
    """Parse RSS 2.0, Atom 1.0, or Sitemap XML into allowlisted `DiscoveredEntry` items.

    Args:
        xml_text: Raw XML response body from a Tier 1 feed or sitemap.
        source: Seed source specification governing host, prefix, and item caps.
    Returns:
        Deduplicated tuple of validated entries capped at `source.max_items_per_run`.
    Raises:
        FetchError: If DTD/entity declarations appear or XML parsing fails.
    """
    if _FORBIDDEN_XML_RE.search(xml_text):
        raise FetchError("XML DTD/entity declarations are forbidden")
    # Strip leading BOM/whitespace so XML prolog `<?xml` starts at offset 0.
    try:
        root = ET.fromstring(xml_text.lstrip("\ufeff").strip())
    except ET.ParseError as err:
        raise FetchError(f"Malformed feed XML for {source.source_id}: {err}") from err

    # Resolve feed-level locale from Atom `xml:lang` or RSS `<channel><language>`.
    base_loc = _resolve_locale(source.source_locale, "en-US")
    rss_lang = next((e.text for e in root.iter() if _tag_name(e.tag) == "language"), None)
    raw_fl = root.attrib.get(_XML_LANG) or root.attrib.get("lang") or rss_lang
    feed_loc = _resolve_locale(raw_fl, base_loc)
    # Dispatch entry tags by root document kind so RSS `<image><url>` is ignored.
    rtag = _tag_name(root.tag)
    fb = ("item",) if rtag in ("rss", "rdf", "channel") else ("item", "entry", "url", "sitemap")
    kinds = _ROOT_KINDS.get(rtag, fb)

    entries: list[DiscoveredEntry] = []
    seen: set[str] = set()
    hosts, pfx = source.allowed_hosts, source.path_prefixes
    for node in root.iter():
        if (kind := _tag_name(node.tag)) not in kinds:
            continue
        raw_link = _entry_link(node, kind)
        try:
            # Sub-sitemap XML URLs may sit outside article prefixes while sharing allowed_hosts.
            eff_pfx = () if kind == "sitemap" else pfx
            url = validate_url(raw_link, hosts, allowed_prefixes=eff_pfx)
        except UrlPolicyError as err:
            # Skip invalid or off-host/off-prefix links without failing valid entries.
            logger.debug("Skipped feed link %r for %s: %s", raw_link, source.source_id, err)
            continue
        if url in seen:
            continue
        seen.add(url)
        loc = _resolve_locale(node.attrib.get(_XML_LANG) or node.attrib.get("lang"), feed_loc)
        title = normalize_unicode_nfc(" ".join(_child_text(node, ("title",)).split()))
        pub = _child_text(node, ("published", "pubdate", "updated", "lastmod", "date")) or None
        body = _child_text(node, ("summary", "description", "content", "encoded"), html_mode=True)
        entries.append(DiscoveredEntry(url, title, pub, body, loc))
        # Enforce per-source cap before processing surplus feed entries.
        if len(entries) >= source.max_items_per_run:
            break
    return tuple(entries)


class Tier1FeedAdapter:
    """Conditional HTTP feed and sitemap poller backed by `FetcherPort`."""

    def __init__(
        self,
        fetcher: FetcherPort,
        *,
        robots_guard: RobotsPolicyPort | None = None,
        user_agent: str = _UA,
    ) -> None:
        """Initialize Tier 1 feed adapter.

        Args:
            fetcher: Pooled async HTTP fetcher implementing `FetcherPort`.
            robots_guard: Optional `RobotsPolicyPort` checked before polling feeds.
            user_agent: Crawler User-Agent token supplied to `robots_guard`.
        """
        self._fetcher, self._robots_guard, self._user_agent = fetcher, robots_guard, user_agent

    async def poll_feed(
        self,
        source: SourceSpec,
        feed_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FeedPollResult:
        """Conditionally poll a feed or sitemap URL and return allowlisted entries.

        Args:
            source: Source spec defining host/prefix allowlists and item limits.
            feed_url: Candidate feed or sitemap HTTPS URL.
            etag: Optional prior HTTP `ETag` validator.
            last_modified: Optional prior `Last-Modified` validator.
        Returns:
            `FeedPollResult` indicating 304 cache hit or parsed `DiscoveredEntry` items.
        Raises:
            UrlPolicyError: If `feed_url` violates HTTPS or `source.allowed_hosts`.
            FetchError: If HTTP status fails (`>= 400`) or XML parsing/DTD check fails.
        """
        # Validate feed URL against host allowlist (sitemaps may sit outside article prefixes).
        url, rg, ua = (
            validate_url(feed_url, source.allowed_hosts),
            self._robots_guard,
            self._user_agent,
        )
        if rg is not None and not await rg.is_allowed(url, user_agent=ua):
            # Enforce EC-04: zero fetcher calls when robots.txt disallows the feed.
            logger.info("Robots policy blocked feed poll for %s", url)
            return FeedPollResult(source.source_id, False, ())

        # Dispatch single conditional GET through pooled batch fetcher.
        responses = await self._fetcher.fetch_batch([FetchRequest(url, etag, last_modified)])
        if not responses:
            raise FetchError(f"Empty batch response for feed {url}")
        resp = responses[0]
        if resp.status_code == 304:
            et = resp.etag if resp.etag is not None else etag
            lm = resp.last_modified if resp.last_modified is not None else last_modified
            return FeedPollResult(source.source_id, True, (), et, lm)
        if resp.status_code >= 400 or not (200 <= resp.status_code < 300):
            raise FetchError(f"Feed poll failed with HTTP {resp.status_code} for {url}")
        # Parse RSS/Atom/Sitemap XML entries and preserve returned cache validators.
        entries = parse_feed_or_sitemap_xml(resp.body, source)
        return FeedPollResult(source.source_id, False, entries, resp.etag, resp.last_modified)
