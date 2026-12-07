"""Stateful in-memory fakes satisfying all 5 `src.ports` protocols without I/O.

Provides deterministic test doubles (`FakeStorage`, `FakeRobotsPolicy`,
`FakeFetcher`, `FakeBrowserFetcher`, `FakeBatchTriageLlm`) tracking batch,
commit, concurrency, render, and LLM RPC metrics for hermetic tests.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace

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

logger = logging.getLogger(__name__)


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
