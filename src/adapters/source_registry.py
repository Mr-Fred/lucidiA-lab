"""Seed source registry and attribution formatter for Context A scraping.

Maintains the 6 allowlisted v1 developer documentation sources, their read-only
Tier 1 feed/sitemap URLs, host allowlist aggregation, and CC-BY-4.0 / canonical
attribution formatting verified against `src.curation.url_policy`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from types import MappingProxyType

from src.curation.content_models import SourceSpec, SourceTier
from src.curation.exceptions import UrlPolicyError
from src.curation.url_policy import validate_url

logger = logging.getLogger(__name__)

_T1, _T2, _T3 = SourceTier.TIER1_FEED, SourceTier.TIER2_HTML, SourceTier.TIER3_BROWSER
_CC = "CC-BY-4.0"
_GDB_LIC = "Google Developers Blog Attribution"
_AND_PFX = ("/ai-in-android", "/ai", "/ml")
_GSC_HP = "developers.google.com/solutions/catalog"
_CA = "Canonical Attribution"

# Compact seed table for the 6 docs/ARCHITECTURE.md §3 sources (en-US origin).
_SEED_TABLE: tuple[tuple[str, str, SourceTier, tuple[str, ...], str, int, int], ...] = (
    # Tier 1 RSS/Atom sources with conditional ETag/If-Modified-Since polling.
    ("chrome_blog", "developer.chrome.com/blog", _T1, ("/blog",), _CC, 30, 1),
    ("google_developers_blog", "developers.googleblog.com", _T1, ("/",), _GDB_LIC, 30, 1),
    # Tier 2 static HTML changelog and bounded evergreen BFS hub (max_depth=2).
    ("chrome_new", "developer.chrome.com/new", _T2, ("/new", "/blog", "/docs"), _CC, 25, 1),
    ("android_ai", "developer.android.com/ai-in-android", _T2, _AND_PFX, _CC, 40, 2),
    ("antigravity_blog", "antigravity.google/blog", _T1, ("/blog",), _CA, 25, 1),
    # Tier 3 Playwright XHR-first catalog capped at 20 pages per run.
    ("google_solutions_catalog", _GSC_HP, _T3, ("/solutions",), _CC, 20, 1),
)

# Locked 6 seed sources materialized as frozen SourceSpec value objects.
DEFAULT_SEED_SOURCES: tuple[SourceSpec, ...] = tuple(
    SourceSpec(
        sid, f"https://{hp}", "en-US", tier, frozenset({hp.split("/", 1)[0]}), pfx, lic, cap, dep
    )
    for sid, hp, tier, pfx, lic, cap, dep in _SEED_TABLE
)

# Read-only Tier 1 feed/sitemap endpoints locked to allowlisted source hosts.
SOURCE_FEED_URLS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "chrome_blog": ("https://developer.chrome.com/blog/feed.xml",),
        "google_developers_blog": (
            # /rss/ answers 200 in one hop (verified live); the others redirect via "/".
            "https://developers.googleblog.com/rss/",
            "https://developers.googleblog.com/feeds/posts/default",
            "https://developers.googleblog.com/sitemap.xml",
        ),
        "antigravity_blog": (
            "https://antigravity.google/blog/rss.xml",
            "https://antigravity.google/blog/sitemap.xml",
            "https://antigravity.google/blog/feed.xml",
        ),
    }
)
# Read-only per-source attribution labels and crawl page caps from docs/ARCHITECTURE.md §3.
SOURCE_ATTRIBUTION_TEXT: Mapping[str, str] = MappingProxyType(
    {spec.source_id: f"{spec.source_id} ({spec.license_type})" for spec in DEFAULT_SEED_SOURCES}
)
SOURCE_MAX_PAGES_PER_RUN: Mapping[str, int] = MappingProxyType(
    {spec.source_id: spec.max_items_per_run for spec in DEFAULT_SEED_SOURCES}
)


class SourceRegistry:
    """Validated registry of allowlisted content sources and attribution rules."""

    def __init__(self, sources: Sequence[SourceSpec] = DEFAULT_SEED_SOURCES) -> None:
        """Validate source uniqueness, bounds, seed URLs, and configured Tier 1 feed URLs.

        Args:
            sources: Sequence of `SourceSpec` records to register.

        Raises:
            UrlPolicyError: If any `source_id` is empty/duplicated, crawl limits exceed
                safety bounds (`max_depth > 2` or `max_items_per_run > 40`), or URL checks fail.
        """
        by_id: dict[str, SourceSpec] = {}
        ordered: list[SourceSpec] = []
        # Fail closed at startup if any configured seed, bound, or feed URL escapes policy.
        for spec in sources:
            if not spec.source_id.strip():
                raise UrlPolicyError("SourceSpec.source_id must be non-empty.")
            if spec.source_id in by_id:
                raise UrlPolicyError(f"Duplicate source_id in registry: {spec.source_id!r}")
            if spec.max_depth > 2 or spec.max_items_per_run > 40:
                raise UrlPolicyError(
                    f"Source {spec.source_id!r} exceeds bounds "
                    f"(max_depth={spec.max_depth}, max_items_per_run={spec.max_items_per_run})."
                )
            validate_url(spec.seed_url, spec.allowed_hosts, allowed_prefixes=spec.path_prefixes)
            for feed_url in SOURCE_FEED_URLS.get(spec.source_id, ()):
                validate_url(feed_url, spec.allowed_hosts)
            by_id[spec.source_id] = spec
            ordered.append(spec)
        # Preserve registration order alongside O(1) lookup by source_id.
        self._sources_by_id: dict[str, SourceSpec] = by_id
        self._ordered_sources: tuple[SourceSpec, ...] = tuple(ordered)
        logger.debug("Registered %d allowlisted sources", len(self._ordered_sources))

    def list_sources(self) -> tuple[SourceSpec, ...]:
        """Return all registered `SourceSpec` entries in deterministic order.

        Returns:
            Tuple of immutable `SourceSpec` entries.
        """
        return self._ordered_sources

    def get_source(self, source_id: str) -> SourceSpec:
        """Look up a registered `SourceSpec` by its identifier.

        Args:
            source_id: Unique source identifier (e.g., `"chrome_blog"`).

        Returns:
            Matching immutable `SourceSpec`.

        Raises:
            UrlPolicyError: If `source_id` is not registered.
        """
        spec = self._sources_by_id.get(source_id)
        if spec is None:
            # Log lookup misses with lazy %s formatting before raising.
            logger.warning("Requested unknown source_id: %s", source_id)
            raise UrlPolicyError(f"Unknown source_id: {source_id!r}")
        return spec

    def get_feed_urls(self, source_id: str) -> tuple[str, ...]:
        """Return configured HTTPS feed or sitemap URLs for a registered source.

        Args:
            source_id: Registered source identifier.

        Returns:
            Tuple of validated HTTPS feed/sitemap URLs (empty for Tier 2/3 sources).

        Raises:
            UrlPolicyError: If `source_id` is unknown.
        """
        # Validate source existence via get_source before querying feed map.
        spec = self.get_source(source_id)
        return SOURCE_FEED_URLS.get(spec.source_id, ())

    def all_allowed_hosts(self) -> frozenset[str]:
        """Return the union of lowercased allowlisted hostnames across all sources.

        Returns:
            Frozen set of permitted hostnames.
        """
        # Normalize host casing so HTTP adapters match allowlists consistently.
        return frozenset(
            h.strip().lower() for s in self._ordered_sources for h in s.allowed_hosts if h.strip()
        )

    def format_attribution(self, source_id: str, canonical_url: str) -> str:
        """Validate `canonical_url` against its source and format attribution text.

        Args:
            source_id: Registered source identifier owning the content.
            canonical_url: Candidate article URL to canonicalize and attribute.

        Returns:
            Formatted attribution string `"{attribution_prefix} — {canonical}"`.

        Raises:
            UrlPolicyError: If `source_id` is unknown or URL validation fails.
        """
        spec = self.get_source(source_id)
        # Re-validate URL against source bounds so forged attributions cannot pass.
        canonical = validate_url(
            canonical_url, spec.allowed_hosts, allowed_prefixes=spec.path_prefixes
        )
        prefix = SOURCE_ATTRIBUTION_TEXT.get(
            spec.source_id, f"{spec.source_id} ({spec.license_type})"
        )
        return f"{prefix} \u2014 {canonical}"
