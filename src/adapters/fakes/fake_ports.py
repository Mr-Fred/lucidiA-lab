"""Stateful in-memory fakes satisfying all 5 `src.ports` protocols without I/O.

Provides deterministic test doubles (`FakeStorage`, `FakeRobotsPolicy`,
`FakeFetcher`, `FakeBrowserFetcher`, `FakeBatchTriageLlm`) tracking batch,
commit, concurrency, render, and LLM RPC metrics for hermetic tests.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from urllib.parse import urlsplit

from src.curation import exceptions as _exc
from src.curation import lifecycle_fsm as _fsm
from src.curation.content_models import (
    BudgetUsageEntry,
    ContentItem,
    ContentRevision,
    ContentState,
    SourceSpec,
)
from src.curation.synthesis_brief import SynthesisBrief
from src.curation.triage_scoring import TriageEvaluation
from src.curation.url_policy import validate_url
from src.ports.fetcher_port import FetchRequest, FetchResponse, RobotsPolicyPort

logger = logging.getLogger(__name__)
_DEFAULT_UA = "LucidiaLabBot/0.1"


def _lower_host_map[V](mapping: Mapping[str, V] | None) -> dict[str, V]:
    """Copy a host-keyed mapping with stripped lowercase keys."""
    return {k.strip().lower(): v for k, v in mapping.items()} if mapping is not None else {}


class FakeStorage:
    """In-memory `StoragePort` tracking `O(1)` batch commits and FSM transitions."""

    def __init__(self) -> None:
        """Initialize empty in-memory stores and commit telemetry."""
        # Keep separate entity maps so queries mirror SQLite WAL tables directly.
        self.sources: dict[str, SourceSpec] = {}
        self.items_by_id: dict[str, ContentItem] = {}
        self.items_by_url: dict[str, ContentItem] = {}
        self.revisions_by_item: dict[str, list[ContentRevision]] = {}
        self.evaluations: dict[str, TriageEvaluation] = {}
        self.briefs: dict[str, tuple[SynthesisBrief, str]] = {}
        self.budget_entries: list[BudgetUsageEntry] = []
        self.db_commit_calls: int = 0

    def upsert_sources(self, sources: Sequence[SourceSpec]) -> int:
        """Upsert source definitions in one simulated transaction.

        Args:
            sources: Sequence of immutable `SourceSpec` entries.
        Returns:
            Number of sources upserted.
        """
        # Skip empty sequences without charging a commit, matching SqliteRepository.
        if not sources:
            return 0
        for src in sources:
            self.sources[src.source_id] = src
        # Count one commit per batch write (EC-09 O(1) invariant).
        self.db_commit_calls += 1
        return len(sources)

    def save_discovery_batch(
        self, items: Sequence[ContentItem], revisions: Sequence[ContentRevision]
    ) -> int:
        """Persist items and revisions atomically with one commit count.

        Args:
            items: Canonical `ContentItem` records to upsert.
            revisions: `ContentRevision` snapshots to upsert.
        Returns:
            Total rows persisted across both collections.
        """
        # Empty discovery batches perform zero writes and zero commits.
        if not items and not revisions:
            return 0
        for item in items:
            # Remove stale canonical_url index entry if an item's URL changed.
            prev = self.items_by_id.get(item.item_id)
            if prev is not None and prev.canonical_url != item.canonical_url:
                self.items_by_url.pop(prev.canonical_url, None)
            self.items_by_id[item.item_id] = self.items_by_url[item.canonical_url] = item
        for rev in revisions:
            # Replace matching revision_id so repeated upserts stay idempotent.
            bucket = self.revisions_by_item.get(rev.item_id, [])
            self.revisions_by_item[rev.item_id] = [
                r for r in bucket if r.revision_id != rev.revision_id
            ] + [rev]
        # One commit covers the entire discovery batch (EC-09).
        self.db_commit_calls += 1
        return len(items) + len(revisions)

    def save_triage_evaluations(self, evaluations: Sequence[TriageEvaluation]) -> int:
        """Persist Stage-1 `TriageEvaluation` records in one commit.

        Args:
            evaluations: Deterministically scored evaluation records.
        Returns:
            Number of evaluations saved.
        """
        if not evaluations:
            return 0
        for ev in evaluations:
            self.evaluations[ev.eval_id] = ev
        # Count one commit per evaluation batch.
        self.db_commit_calls += 1
        return len(evaluations)

    def get_monthly_spend_usd(self, billing_month: str) -> float:
        """Return cumulative recorded spend (USD) for `YYYY-MM`.

        Args:
            billing_month: Billing month formatted as `YYYY-MM`.
        Returns:
            Total `estimated_usd` for `billing_month`.
        """
        # Filter ledger rows matching the exact YYYY-MM billing window.
        return sum(e.estimated_usd for e in self.budget_entries if e.billing_month == billing_month)

    def record_budget_usage(self, entry: BudgetUsageEntry) -> None:
        """Append one API spend record and count one commit.

        Args:
            entry: Immutable `BudgetUsageEntry` to record.
        """
        # Append-only ledger mirrors API_BUDGET_LEDGER table semantics.
        self.budget_entries.append(entry)
        self.db_commit_calls += 1

    def save_synthesis_brief(self, item_id: str, brief: SynthesisBrief, json_path: str) -> None:
        """Store `SynthesisBrief` metadata and count one commit.

        Args:
            item_id: Approved `ContentItem` identifier.
            brief: Immutable `SynthesisBrief` v1 payload.
            json_path: Relative JSON artifact path.
        """
        # Index stored briefs by immutable brief_id alongside output JSON path.
        self.briefs[brief.brief_id] = (brief, json_path)
        self.db_commit_calls += 1

    def get_items_by_canonical_urls(self, canonical_urls: Sequence[str]) -> dict[str, ContentItem]:
        """Batch-load stored items keyed by canonical URL, omitting misses.

        Args:
            canonical_urls: Canonical URLs to look up.
        Returns:
            Mapping from found canonical URL to `ContentItem`.
        """
        # Omit unknown URLs so callers receive only persisted matches.
        return {u: self.items_by_url[u] for u in canonical_urls if u in self.items_by_url}

    def list_recent_simhashes(self, *, limit: int = 500) -> list[tuple[str, str]]:
        """List recent `(item_id, simhash_64)` pairs ordered newest update first.

        Args:
            limit: Maximum number of pairs to return.
        Returns:
            List of `(item_id, simhash_64)` tuples.
        """
        if limit <= 0:
            return []
        # Break timestamp ties deterministically using item_id descending.
        ordered = sorted(
            self.items_by_id.values(), key=lambda x: (x.updated_at, x.item_id), reverse=True
        )
        return [(x.item_id, x.simhash_64) for x in ordered[:limit]]

    def list_items_by_state(self, state: ContentState, *, limit: int = 100) -> list[ContentItem]:
        """List items in `state` ordered oldest update first.

        Args:
            state: Target `ContentState` filter.
            limit: Maximum number of items to return.
        Returns:
            Matching `ContentItem` records ordered by `(updated_at, item_id)`.
        """
        if limit <= 0:
            return []
        # Sort oldest first to mirror FIFO Gate 1/Gate 2 human review queues.
        matched = [x for x in self.items_by_id.values() if x.lifecycle_state is state]
        matched.sort(key=lambda x: (x.updated_at, x.item_id))
        return matched[:limit]

    def update_item_state(self, item_id: str, new_state: ContentState, *, updated_at: str) -> None:
        """Validate FSM transition and update stored item state.

        Args:
            item_id: Item identifier to transition.
            new_state: Target `ContentState`.
            updated_at: ISO-8601 UTC timestamp for the row.
        Raises:
            StorageError: If `item_id` does not exist.
            ContentStateError: If the FSM transition edge is illegal.
        """
        existing = self.items_by_id.get(item_id)
        if existing is None:
            raise _exc.StorageError(f"Cannot update missing ContentItem {item_id!r}.")
        # Validate FSM edge before mutating or incrementing db_commit_calls.
        validated = _fsm.validate_transition(existing.lifecycle_state, new_state)
        updated = replace(existing, lifecycle_state=validated, updated_at=updated_at)
        self.items_by_id[item_id] = self.items_by_url[updated.canonical_url] = updated
        self.db_commit_calls += 1


class FakeRobotsPolicy:
    """In-memory `RobotsPolicyPort` configured by host prefixes and crawl delays."""

    def __init__(
        self,
        disallowed_prefixes_by_host: Mapping[str, tuple[str, ...]] | None = None,
        crawl_delays_by_host: Mapping[str, float] | None = None,
    ) -> None:
        """Initialize configurable robots rules without network access.

        Args:
            disallowed_prefixes_by_host: Host map of disallowed path prefixes.
            crawl_delays_by_host: Host map of declared `Crawl-delay` seconds.
        """
        # Normalize host keys to lowercase for case-insensitive robots lookups.
        self.disallowed_prefixes_by_host = _lower_host_map(disallowed_prefixes_by_host)
        self.crawl_delays_by_host = _lower_host_map(crawl_delays_by_host)
        self.check_calls: int = 0

    async def is_allowed(self, url: str, *, user_agent: str = _DEFAULT_UA) -> bool:
        """Check whether `url` avoids configured host disallow prefixes.

        Args:
            url: Target HTTPS URL to evaluate.
            user_agent: Crawler user-agent token.
        Returns:
            True if permitted, False when matched by a disallow prefix.
        """
        # Increment check telemetry on every robots evaluation.
        self.check_calls += 1
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        # Collapse repeated slashes and preserve trailing slash so `/private/` matches.
        raw_path = re.sub(r"/+", "/", parsed.path or "/")
        norm_path = "/" + posixpath.normpath(raw_path).lstrip("/")
        if raw_path.endswith("/") and norm_path != "/":
            norm_path += "/"
        prefixes = self.disallowed_prefixes_by_host.get(host, ())
        return not any(p and norm_path.startswith(p) for p in prefixes)

    async def get_crawl_delay_seconds(
        self, host: str, *, user_agent: str = _DEFAULT_UA
    ) -> float | None:
        """Return configured crawl delay in seconds for `host`, if set.

        Args:
            host: Target hostname.
            user_agent: Crawler user-agent token.
        Returns:
            Delay in seconds, or None when unset.
        """
        # Normalize hostname casing when resolving configured crawl delay.
        return self.crawl_delays_by_host.get(host.strip().lower())


class FakeFetcher:
    """In-memory `FetcherPort` enforcing SSRF, redirects, robots, semaphore, and byte caps."""

    def __init__(
        self,
        *,
        routes: Mapping[str, FetchResponse | Exception] | None = None,
        redirect_chains: Mapping[str, tuple[str, ...]] | None = None,
        allowed_hosts: AbstractSet[str] = frozenset(),
        allowed_prefixes: tuple[str, ...] = (),
        resolved_ips_by_host: Mapping[str, tuple[str, ...]] | None = None,
        robots_policy: RobotsPolicyPort | None = None,
        max_concurrency: int = 4,
    ) -> None:
        """Configure deterministic routes, redirects, SSRF bounds, and concurrency.

        Args:
            routes: Map from URL to `FetchResponse` or `Exception` to raise.
            redirect_chains: Map from initial URL to redirect target URLs.
            allowed_hosts: Allowlisted hostnames enforced by `validate_url`.
            allowed_prefixes: Optional path prefix bounds for bounded crawls.
            resolved_ips_by_host: Optional DNS IP tuples validated per hop.
            robots_policy: Optional `RobotsPolicyPort` checked before fetching.
            max_concurrency: Concurrency bound enforced via `asyncio.Semaphore`.
        Raises:
            ValueError: If `max_concurrency < 1`.
        """
        if max_concurrency < 1:
            raise ValueError("FakeFetcher.max_concurrency must be >= 1.")
        self.routes: dict[str, FetchResponse | Exception] = dict(routes) if routes else {}
        self.redirect_chains = dict(redirect_chains) if redirect_chains else {}
        # Normalize allowlisted hosts and DNS overrides before hop checks run.
        self.allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        self.allowed_prefixes: tuple[str, ...] = allowed_prefixes
        self.resolved_ips_by_host = _lower_host_map(resolved_ips_by_host)
        self.robots_policy: RobotsPolicyPort | None = robots_policy
        self.max_concurrency: int = max_concurrency
        # Telemetry counters verify Semaphore(4), robots skips, and batch counts.
        self.batch_fetch_calls = self.fetch_calls = self.max_observed_concurrency = self._active = 0
        self.requested_urls: list[str] = []

    def _validate_hop(self, url: str, hop: int) -> str:
        """Validate one initial or redirect hop via `validate_url`."""
        ips = self.resolved_ips_by_host.get((urlsplit(url).hostname or "").lower(), ())
        return validate_url(
            url,
            self.allowed_hosts,
            allowed_prefixes=self.allowed_prefixes,
            resolved_ips=ips,
            redirect_hop=hop,
        )

    async def _fetch_one(
        self, req: FetchRequest, semaphore: asyncio.Semaphore, max_bytes: int
    ) -> FetchResponse:
        """Validate initial/redirect hops, check robots, and serve one route."""
        current_url = self._validate_hop(req.url, 0)
        chain = self.redirect_chains.get(current_url) or self.redirect_chains.get(req.url, ())
        # Validate every hop and robots rule before incrementing fetch_calls (EC-02/EC-04).
        for hop_idx, candidate in enumerate((current_url, *chain)):
            if hop_idx > 0:
                current_url = self._validate_hop(candidate, hop_idx)
            if self.robots_policy and not await self.robots_policy.is_allowed(
                current_url, user_agent=_DEFAULT_UA
            ):
                return FetchResponse(current_url, 403, "", "text/plain")
        async with semaphore:
            self._active += 1
            self.max_observed_concurrency = max(self.max_observed_concurrency, self._active)
            try:
                # Yield once so concurrent gather tasks overlap inside Semaphore(max_concurrency).
                await asyncio.sleep(0)
                self.fetch_calls += 1
                self.requested_urls.append(current_url)
                outcome = self.routes.get(current_url)
                if outcome is None and not chain and current_url != req.url:
                    outcome = self.routes.get(req.url)
                # Return synthetic 404 when no route or exception is configured.
                if outcome is None:
                    return FetchResponse(current_url, 404, "", "text/plain")
                if isinstance(outcome, Exception):
                    raise outcome
                # Enforce 5 MB (or custom max_bytes) UTF-8 payload ceiling (EC-04).
                if len(outcome.body.encode("utf-8")) > max_bytes:
                    raise _exc.PayloadTooLargeError(
                        f"Payload for {current_url!r} > {max_bytes} bytes."
                    )
                return outcome
            finally:
                self._active -= 1

    async def fetch_batch(
        self, requests: Sequence[FetchRequest], *, max_bytes: int = 5_242_880
    ) -> list[FetchResponse]:
        """Fetch all requests concurrently under `asyncio.Semaphore(max_concurrency)`.

        Args:
            requests: Sequence of `FetchRequest` items to serve.
            max_bytes: Maximum UTF-8 byte length permitted per response.
        Returns:
            Ordered list of `FetchResponse` objects matching `requests`.
        """
        self.batch_fetch_calls += 1
        if not requests:
            return []
        # Create semaphore per batch call so separate asyncio.run() tests stay isolated.
        semaphore = asyncio.Semaphore(self.max_concurrency)
        return list(
            await asyncio.gather(*(self._fetch_one(r, semaphore, max_bytes) for r in requests))
        )
