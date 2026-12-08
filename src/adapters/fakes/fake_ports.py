"""Stateful in-memory fakes satisfying all 5 `src.ports` protocols without I/O.

Provides deterministic test doubles (`FakeStorage`, `FakeRobotsPolicy`,
`FakeFetcher`, `FakeBrowserFetcher`, `FakeBatchTriageLlm`) tracking batch,
commit, concurrency, render, and LLM RPC metrics for hermetic tests.
"""

from __future__ import annotations

import asyncio
import html
import json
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
from src.curation.locale_policy import AudienceProfile
from src.curation.synthesis_brief import SynthesisBrief
from src.curation.triage_scoring import (
    LlmTriageItem,
    TriageEvaluation,
    TriageScores,
    parse_llm_triage_batch,
)
from src.curation.url_policy import canonicalize_url, validate_url
from src.ports.fetcher_port import FetchRequest, FetchResponse, RobotsPolicyPort

logger = logging.getLogger(__name__)
_DEFAULT_UA = "LucidiaLabBot/0.1"
# Match outer <untrusted_source_content id="..."> fence spanning multiline bodies.
_FENCED_RE = re.compile(
    r'^<untrusted_source_content\s+id="(?P<item_id>[^"]+)"(?:\s+[^>]*)?>.*</untrusted_source_content>$',
    re.DOTALL,
)
_FENCE_TAG_RE = re.compile(r"<\s*/?\s*untrusted_source_content\b[^>]*>", re.IGNORECASE)
# Fallback 5-axis rubric scores used when FakeBatchTriageLlm has no item override.
_DEFAULT_SCORES = TriageScores(
    conceptual_depth=80,
    visual_explainability=75,
    learner_relevance=85,
    language_gap=80,
    hook_strength=75,
)


def _lower_host_map[V](mapping: Mapping[str, V] | None) -> dict[str, V]:
    """Copy a host-keyed mapping with stripped lowercase keys.

    Args:
        mapping: Optional hostname-keyed mapping.

    Returns:
        New dictionary keyed by stripped lowercase hostnames.
    """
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
        self.poll_metadata: dict[str, tuple[str | None, str | None]] = {}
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

    def update_source_poll_metadata(
        self,
        source_id: str,
        *,
        etag: str | None,
        last_modified: str | None,
        last_polled_at: str,
    ) -> None:
        """Persist HTTP validator headers for an in-memory `SourceSpec`.

        Args:
            source_id: Source identifier.
            etag: Optional `ETag` validator.
            last_modified: Optional `Last-Modified` timestamp string.
            last_polled_at: Poll timestamp string.
        Raises:
            StorageError: If `source_id` has not been upserted yet.
        """
        if source_id not in self.sources:
            raise _exc.StorageError(f"Source not found: {source_id!r}")
        self.poll_metadata[source_id] = (etag, last_modified)
        self.db_commit_calls += 1

    def get_source_poll_metadata(self, source_id: str) -> tuple[str | None, str | None]:
        """Return cached `(etag, last_modified)` pair for a source.

        Args:
            source_id: Source identifier.
        Returns:
            Stored validator pair or `(None, None)`.
        """
        return self.poll_metadata.get(source_id, (None, None))

    def get_latest_revisions_by_item_ids(
        self, item_ids: Sequence[str]
    ) -> dict[str, ContentRevision]:
        """Return newest revision per requested `item_id`.

        Args:
            item_ids: Item identifiers to look up.
        Returns:
            Mapping from `item_id` to newest `ContentRevision`.
        """
        out: dict[str, ContentRevision] = {}
        for iid in dict.fromkeys(item_ids):
            revs = self.revisions_by_item.get(iid)
            if revs:
                out[iid] = max(revs, key=lambda r: (r.revision_number, r.retrieved_at))
        return out

    def get_latest_evaluations_by_item_ids(
        self, item_ids: Sequence[str]
    ) -> dict[str, TriageEvaluation]:
        """Return newest `TriageEvaluation` per requested `item_id`.

        Args:
            item_ids: Item identifiers to look up.
        Returns:
            Mapping from `item_id` to newest `TriageEvaluation`.
        """
        target = set(item_ids)
        rev_nums = {
            r.revision_id: r.revision_number
            for iid in target
            for r in self.revisions_by_item.get(iid, ())
        }
        best: dict[str, TriageEvaluation] = {}
        for ev in self.evaluations.values():
            if ev.item_id not in target:
                continue
            prev = best.get(ev.item_id)
            if prev is None or (ev.evaluated_at, rev_nums.get(ev.revision_id, 0)) > (
                prev.evaluated_at,
                rev_nums.get(prev.revision_id, 0),
            ):
                best[ev.item_id] = ev
        return best

    def list_clustered_children(self, parent_item_id: str) -> list[ContentItem]:
        """Return ordered child `ContentItem` records for `parent_item_id`.

        Args:
            parent_item_id: Canonical primary `ContentItem` identifier.
        Returns:
            Sorted list of child items sharing `cluster_parent_id`.
        """
        kids = [it for it in self.items_by_id.values() if it.cluster_parent_id == parent_item_id]
        kids.sort(key=lambda it: (it.discovered_at, it.item_id))
        return kids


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
        self.robots_check_calls: int = 0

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
        self.robots_check_calls += 1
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
        """Validate one initial or redirect hop via `validate_url`.

        Args:
            url: Candidate URL for the current hop.
            hop: Zero-based redirect hop index (`0..3`).

        Returns:
            Canonical validated HTTPS URL.

        Raises:
            UrlPolicyError: If the URL or resolved IP fails SSRF policy.
        """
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
        """Validate initial/redirect hops, check robots, and serve one route.

        Args:
            req: Conditional HTTP request descriptor.
            semaphore: Shared concurrency limiter for the batch.
            max_bytes: Maximum permitted response body size in bytes.

        Returns:
            Resolved `FetchResponse` from configured routes or synthetic 403/404.

        Raises:
            UrlPolicyError: If initial or redirect hops violate SSRF policy.
            PayloadTooLargeError: If the configured body exceeds `max_bytes`.
        """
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


class FakeBrowserFetcher:
    """In-memory `BrowserFetcherPort` guaranteeing `closed = True` in `try/finally`."""

    def __init__(self, routes: Mapping[str, FetchResponse | Exception] | None = None) -> None:
        """Initialize configurable render routes and lifecycle state.

        Args:
            routes: Map from URL to rendered `FetchResponse` or exception to raise.
        """
        self.routes: dict[str, FetchResponse | Exception] = dict(routes) if routes else {}
        self.render_calls: int = 0
        self.browser_open_calls: int = 0
        self.browser_closed_calls: int = 0
        self.rendered_urls: list[str] = []
        # Start closed so tests observe True -> False -> True lifecycle transitions.
        self.closed: bool = True

    async def fetch_rendered(self, url: str, *, timeout_seconds: float = 15.0) -> FetchResponse:
        """Simulate browser rendering with guaranteed `closed = True` cleanup (`EC-05`).

        Args:
            url: Validated HTTPS target URL.
            timeout_seconds: Render timeout cap (`0 < timeout_seconds <= 15.0`).
        Returns:
            Configured `FetchResponse` for `url`.
        Raises:
            FetchError: If timeout is invalid or route is missing/errors.
            UrlPolicyError: If `url` fails HTTPS canonicalization.
            Exception: Any configured exception in `self.routes`.
        """
        # Enforce the 15s hard render ceiling from docs/ARCHITECTURE.md §3.
        if timeout_seconds <= 0.0 or timeout_seconds > 15.0:
            raise _exc.FetchError(f"timeout_seconds must be in (0, 15.0], got {timeout_seconds}.")
        canonical = canonicalize_url(url)
        # Toggle closed flag and increment lifecycle counters around try/finally (EC-05).
        self.closed = False
        self.browser_open_calls += 1
        try:
            self.render_calls += 1
            self.rendered_urls.append(canonical)
            outcome = self.routes.get(url) or self.routes.get(canonical)
            if outcome is None:
                raise _exc.FetchError(f"No fake browser route configured for {canonical!r}.")
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        finally:
            self.closed = True
            self.browser_closed_calls += 1


class FakeBatchTriageLlm:
    """In-memory `BatchTriageLlmPort` verifying IPI fencing and `extra='forbid'` schemas."""

    def __init__(
        self,
        scores_by_item_id: Mapping[str, TriageScores] | None = None,
        default_scores: TriageScores | None = None,
        max_batch_size: int = 10,
    ) -> None:
        """Configure per-item or fallback rubric scores and RPC chunk size.

        Args:
            scores_by_item_id: Optional map from `item_id` to `TriageScores`.
            default_scores: Fallback `TriageScores` when an item ID is absent.
            max_batch_size: Items per simulated LLM RPC (`1..10`).
        Raises:
            ValueError: If `max_batch_size` is outside `1..10`.
        """
        if max_batch_size < 1 or max_batch_size > 10:
            raise ValueError("FakeBatchTriageLlm.max_batch_size must be between 1 and 10.")
        self.scores_by_item_id: dict[str, TriageScores] = (
            dict(scores_by_item_id) if scores_by_item_id else {}
        )
        self.default_scores = default_scores if default_scores is not None else _DEFAULT_SCORES
        self.max_batch_size: int = max_batch_size
        # Track RPC batch sizes and item IDs for EC-10 verification.
        self.llm_rpc_calls: int = 0
        self.batch_sizes: list[int] = []
        self.evaluated_item_ids: list[str] = []

    async def evaluate_batch(
        self, fenced_items: Sequence[str], profile: AudienceProfile
    ) -> list[LlmTriageItem]:
        """Validate `<untrusted_source_content>` fences and round-trip strict JSON.

        Args:
            fenced_items: Sequence of IPI-fenced article prompt blocks.
            profile: Target `AudienceProfile` whose default locales receive angles.
        Returns:
            List of strictly validated `LlmTriageItem` DTOs.
        Raises:
            SchemaValidationError: If any block lacks `<untrusted_source_content>` fencing.
        """
        if not fenced_items:
            return []
        # Verify all fences fail-closed before incrementing any RPC counter.
        item_ids: list[str] = []
        for raw_block in fenced_items:
            stripped = raw_block.strip()
            match = _FENCED_RE.fullmatch(stripped)
            if match is None or len(_FENCE_TAG_RE.findall(stripped)) != 2:
                logger.warning("Rejected unfenced triage item in FakeBatchTriageLlm")
                raise _exc.SchemaValidationError(
                    "Items must use <untrusted_source_content id='...'> fencing."
                )
            item_ids.append(html.unescape(match.group("item_id")))

        results: list[LlmTriageItem] = []
        # Chunk fenced items into <= 10-item RPC batches (EC-10).
        for idx in range(0, len(item_ids), self.max_batch_size):
            chunk = item_ids[idx : idx + self.max_batch_size]
            # Build raw JSON payload and round-trip through ConfigDict(extra="forbid") parser.
            raw_items = [
                {
                    "item_id": iid,
                    "scores": self.scores_by_item_id.get(iid, self.default_scores).model_dump(),
                    "learner_angles_by_locale": {
                        loc: f"Angle for {iid} ({loc})" for loc in profile.default_target_locales
                    },
                    "rationale": f"Simulated triage rationale for {iid}.",
                }
                for iid in chunk
            ]
            parsed = parse_llm_triage_batch(json.dumps({"items": raw_items}))
            # Record RPC metrics only after strict schema validation succeeds.
            self.llm_rpc_calls += 1
            self.batch_sizes.append(len(chunk))
            self.evaluated_item_ids.extend(chunk)
            results.extend(parsed.items)
        return results
