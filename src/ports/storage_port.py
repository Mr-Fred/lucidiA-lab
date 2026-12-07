"""Hexagonal storage protocol isolating SQLite WAL persistence and budget tracking.

Implementations in `src.adapters` must execute discovery upserts inside a
single atomic transaction (`executemany`, `O(1)` commits per run) and persist
monthly API spend for `MonthlyBudgetGuard` enforcement.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from src.curation.content_models import (
    BudgetUsageEntry,
    ContentItem,
    ContentRevision,
    ContentState,
    SourceSpec,
)
from src.curation.synthesis_brief import SynthesisBrief
from src.curation.triage_scoring import TriageEvaluation


# Runtime-checkable protocols allow structural verification in hermetic tests.
@runtime_checkable
class StoragePort(Protocol):
    """Structural protocol for repository persistence and monthly budget ledger."""

    # Implementations must commit batch writes in a single SQLite WAL transaction.
    def upsert_sources(self, sources: Sequence[SourceSpec]) -> int:
        """Upsert seed source configurations in a single transaction.

        Args:
            sources: Sequence of immutable `SourceSpec` definitions.

        Returns:
            Number of source rows inserted or updated.
        """
        ...

    def save_discovery_batch(
        self, items: Sequence[ContentItem], revisions: Sequence[ContentRevision]
    ) -> int:
        """Persist discovered items and revisions atomically (`O(1)` commit).

        Args:
            items: Sequence of canonical `ContentItem` records.
            revisions: Sequence of `ContentRevision` snapshots to upsert.

        Returns:
            Total number of rows persisted across both tables.
        """
        ...

    def save_triage_evaluations(self, evaluations: Sequence[TriageEvaluation]) -> int:
        """Persist Stage-1 `TriageEvaluation` records in a single transaction.

        Args:
            evaluations: Deterministically scored evaluation records.

        Returns:
            Number of evaluation rows written.
        """
        ...

    # Spend is read before each paid call so soft/hard budget caps are enforced.
    def get_monthly_spend_usd(self, billing_month: str) -> float:
        """Return cumulative recorded API spend (USD) for `YYYY-MM`.

        Args:
            billing_month: Billing period formatted as `YYYY-MM`.

        Returns:
            Sum of `estimated_usd` recorded for the billing month.
        """
        ...

    def record_budget_usage(self, entry: BudgetUsageEntry) -> None:
        """Append a single API spend entry to `API_BUDGET_LEDGER`.

        Args:
            entry: Immutable `BudgetUsageEntry` containing token/char counts and USD cost.
        """
        ...

    # Brief metadata links the approved item to its immutable JSON artifact.
    def save_synthesis_brief(self, item_id: str, brief: SynthesisBrief, json_path: str) -> None:
        """Persist metadata for an approved `SynthesisBrief` v1 artifact.

        Args:
            item_id: Foreign key to the primary approved `ContentItem`.
            brief: Immutable `SynthesisBrief` v1 payload.
            json_path: Relative path where the JSON artifact was written.
        """
        ...

    # Read/query methods below are batched so pipelines avoid per-row SQL round trips.
    def get_items_by_canonical_urls(self, canonical_urls: Sequence[str]) -> dict[str, ContentItem]:
        """Batch-load existing items keyed by canonical URL (single query).

        Args:
            canonical_urls: Canonical URLs to look up.

        Returns:
            Mapping of canonical URL to stored `ContentItem`; unknown URLs are omitted.
        """
        ...

    # SimHash pairs feed near-duplicate clustering without loading full bodies.
    def list_recent_simhashes(self, *, limit: int = 500) -> list[tuple[str, str]]:
        """List recent `(item_id, simhash_64)` pairs for near-duplicate clustering.

        Args:
            limit: Maximum number of most-recently-updated rows to return.

        Returns:
            Pairs of item identifier and 16-char hex SimHash.
        """
        ...

    # State queries drive the HITL Gate 1 and Gate 2 review queues.
    def list_items_by_state(self, state: ContentState, *, limit: int = 100) -> list[ContentItem]:
        """List items currently in lifecycle `state` (e.g., Gate 1 queue).

        Args:
            state: Lifecycle state to filter on.
            limit: Maximum number of items to return.

        Returns:
            Matching `ContentItem` records, oldest update first.
        """
        ...

    # Callers validate the edge with the lifecycle FSM before calling this.
    def update_item_state(self, item_id: str, new_state: ContentState, *, updated_at: str) -> None:
        """Persist a lifecycle transition (e.g., HITL approval or rejection).

        Args:
            item_id: Identifier of the item to update.
            new_state: Target lifecycle state, pre-validated by the FSM.
            updated_at: ISO-8601 UTC timestamp recorded on the row.
        """
        ...
