"""Private structural `Protocol` ports decoupling `src.application` from `src.adapters`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from src.curation.content_models import SourceSpec
from src.ports.fetcher_port import FetchRequest, FetchResponse


# Structural views avoid coupling application pipelines to concrete adapter dataclasses.
class _UrlEntry(Protocol):
    """Feed or sitemap link entry."""

    @property
    def url(self) -> str:
        """URL."""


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
        """Get candidate feed URLs."""

    def format_attribution(self, source_id: str, canonical_url: str) -> str:
        """Format license attribution string."""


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
        """Poll conditional feed URL."""


class _DocPort(Protocol):
    """Structural `Tier2DocAdapter` interface."""

    async def fetch_documents(
        self, source: SourceSpec, requests: Sequence[FetchRequest]
    ) -> Sequence[_DocItem]:
        """Fetch and extract documents concurrently."""

    async def crawl_bounded_bfs(self, source: SourceSpec) -> Sequence[_DocItem]:
        """Crawl bounded-depth HTML pages."""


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
        """Assert monthly spend ceiling before paid RPC calls."""


# Touch FetchResponse so runtime type usage stays clean under F401/mypy.
_BROWSER_RESPONSE_TYPE = FetchResponse
