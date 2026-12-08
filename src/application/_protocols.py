"""Private structural `Protocol` ports decoupling `src.application` from `src.adapters`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from src.curation.content_models import SourceSpec
from src.ports.fetcher_port import FetchRequest


# Structural views avoid coupling application pipelines to concrete adapter dataclasses.
class _UrlEntry(Protocol):
    """Feed or sitemap link entry."""

    @property
    def url(self) -> str:
        """URL."""


# Feed results expose validators so callers can persist ETag/Last-Modified for 304s.
class _FeedResult(Protocol):
    """Conditional Tier 1 feed poll result."""

    @property
    def not_modified(self) -> bool:
        """304 flag."""

    @property
    def entries(self) -> Sequence[_UrlEntry]:
        """Discovered link entries."""

    @property
    def etag(self) -> str | None:
        """HTTP ETag."""

    @property
    def last_modified(self) -> str | None:
        """HTTP Last-Modified."""


# Tier 2 extractors yield NFC-sanitized Markdown ready for hashing and diffing.
class _DocItem(Protocol):
    """Extracted Tier 2 document."""

    @property
    def canonical_url(self) -> str:
        """Canonical URL."""

    @property
    def title(self) -> str:
        """Title."""

    @property
    def markdown_body(self) -> str:
        """Normalized Markdown body."""

    @property
    def source_locale(self) -> str:
        """Locale tag."""

    @property
    def not_modified(self) -> bool:
        """304 flag."""


# Tier 3 SPA extractors emit structured cards prior to optional detail page fetches.
class _CatItem(Protocol):
    """Tier 3 catalog card."""

    @property
    def url(self) -> str:
        """URL."""

    @property
    def title(self) -> str:
        """Title."""

    @property
    def summary(self) -> str:
        """Summary."""

    @property
    def source_locale(self) -> str:
        """Locale tag."""


# Registry port exposes seed allowlists, candidate feeds, and CC-BY attribution strings.
class _RegistryPort(Protocol):
    """Structural `SourceRegistry` interface."""

    def list_sources(self) -> tuple[SourceSpec, ...]:
        """List registered sources."""

    def get_feed_urls(self, source_id: str) -> tuple[str, ...]:
        """Get candidate feed URLs.

        Args:
            source_id: Registered seed source identifier.

        Returns:
            Ordered candidate feed/sitemap URLs.
        """

    def format_attribution(self, source_id: str, canonical_url: str) -> str:
        """Format license attribution string.

        Args:
            source_id: Registered seed source identifier.
            canonical_url: Canonical article URL being credited.

        Returns:
            Attribution line including license and URL.
        """


# Feed and document ports shield DiscoveryPipeline from concrete HTTPX/BeautifulSoup classes.
class _FeedPort(Protocol):
    """Structural `Tier1FeedAdapter` interface."""

    async def poll_feed(
        self,
        source: SourceSpec,
        feed_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> _FeedResult:
        """Poll conditional feed URL.

        Args:
            source: Owning `SourceSpec` defining allowlists.
            feed_url: Feed or sitemap URL to poll.
            etag: Cached `ETag` validator for conditional GET.
            last_modified: Cached `Last-Modified` validator.

        Returns:
            Parsed feed result with entries and validators.
        """


# Doc port covers batched fetches plus the BFS fallback used when all feeds fail.
class _DocPort(Protocol):
    """Structural `Tier2DocAdapter` interface."""

    async def fetch_documents(
        self, source: SourceSpec, requests: Sequence[FetchRequest]
    ) -> Sequence[_DocItem]:
        """Fetch and extract documents concurrently.

        Args:
            source: Owning `SourceSpec` defining allowlists.
            requests: Conditional fetch requests to issue.

        Returns:
            Extracted documents.
        """

    async def crawl_bounded_bfs(self, source: SourceSpec) -> Sequence[_DocItem]:
        """Crawl bounded-depth HTML pages.

        Args:
            source: Hub `SourceSpec` whose seed URL starts the crawl.

        Returns:
            Documents discovered within depth and page limits.
        """


# Budget guard port prevents CurationPipeline from exceeding USD 25/30 spend caps.
class _BudgetGuardPort(Protocol):
    """Structural `MonthlyBudgetGuard` interface."""

    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float:
        """Assert monthly spend ceiling before paid RPC calls.

        Args:
            billing_month: Ledger month formatted `YYYY-MM`.
            estimated_next_usd: Estimated cost of the upcoming call.
            allow_soft_override: Permit spend between soft stop and hard cap.

        Returns:
            Current cumulative spend in USD.
        """
