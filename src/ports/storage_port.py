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

    def save_synthesis_brief(self, item_id: str, brief: SynthesisBrief, json_path: str) -> None:
        """Persist metadata for an approved `SynthesisBrief` v1 artifact.

        Args:
            item_id: Foreign key to the primary approved `ContentItem`.
            brief: Immutable `SynthesisBrief` v1 payload.
            json_path: Relative path where the JSON artifact was written.
        """
        ...
