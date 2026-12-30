"""SQLite WAL repository (`O(1)` batch commits) and monthly API budget guard."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from src.adapters import sqlite_schema as _sql
from src.adapters.budget_guard import MonthlyBudgetGuard as MonthlyBudgetGuard
from src.curation.content_models import (
    BudgetUsageEntry,
    ContentArchetype,
    ContentItem,
    ContentRevision,
    ContentState,
    SourceSpec,
    VideoFormat,
    normalize_content_archetype,
)
from src.curation.exceptions import StorageError
from src.curation.lifecycle_fsm import validate_transition
from src.curation.synthesis_brief import SynthesisBrief
from src.curation.triage_scoring import TriageEvaluation, TriageScores

logger = logging.getLogger(__name__)
# Chunk canonical URL lookups safely beneath SQLite's bind-parameter ceiling.
_URL_CHUNK_SIZE = 500
_VALID_ARCHETYPES: frozenset[str] = frozenset(a.value for a in ContentArchetype)
_SqlRow = tuple[str | int | float | None, ...]


def _jdump(value: object) -> str:
    """Serialize JSON preserving non-ASCII Unicode characters.

    Args:
        value: JSON-serializable object.

    Returns:
        UTF-8-safe JSON string.
    """
    # ensure_ascii=False preserves French/Arabic scripts verbatim in SQLite JSON columns.
    return json.dumps(value, ensure_ascii=False)


def _row_to_item(r: sqlite3.Row) -> ContentItem:
    """Convert a `CONTENT_ITEMS` row into an immutable `ContentItem`.

    Args:
        r: SQLite row returned by `CONTENT_ITEMS` queries.

    Returns:
        Frozen `ContentItem` instance.
    """
    # Explicit scalar casts prevent `sqlite3.Row` Any leaks under mypy --strict.
    parent = r["cluster_parent_id"]
    return ContentItem(
        item_id=str(r["item_id"]),
        source_id=str(r["source_id"]),
        canonical_url=str(r["canonical_url"]),
        source_locale=str(r["source_locale"]),
        title=str(r["title"]),
        lifecycle_state=ContentState(str(r["lifecycle_state"])),
        latest_content_sha256=str(r["latest_content_sha256"]),
        simhash_64=str(r["simhash_64"]),
        attribution_text=str(r["attribution_text"]),
        discovered_at=str(r["discovered_at"]),
        updated_at=str(r["updated_at"]),
        cluster_parent_id=str(parent) if parent is not None else None,
        retry_count=int(r["retry_count"]),
    )


class SqliteRepository:
    """SQLite WAL repository structurally satisfying `StoragePort` (`EC-09`)."""

    def __init__(self, db_path: str | Path) -> None:
        """Open SQLite WAL connection, apply pragmas, and ensure all 7 schema tables exist.

        Args:
            db_path: Filesystem path, `:memory:`, or SQLite URI string.

        Raises:
            StorageError: If opening the database or initializing the schema fails.
        """
        raw_path = str(db_path)
        conn: sqlite3.Connection | None = None
        try:
            # Ensure parent directory exists for file-backed SQLite databases.
            if raw_path != ":memory:" and not raw_path.startswith("file:"):
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(raw_path, uri=raw_path.startswith("file:"))
            # Row factory enables named column access independent of SELECT order.
            conn.row_factory = sqlite3.Row
            # Enable WAL concurrency, FK checks, busy timeout, and normal sync.
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            # Initialize all 7 tables and indexes idempotently on connection startup.
            conn.executescript(_sql.SCHEMA_SQL)
            # Upgrade pre-PR-#53 TRIAGE_EVALUATIONS tables atomically before resetting EC-09 count.
            conn.execute("BEGIN IMMEDIATE")
            try:
                cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(TRIAGE_EVALUATIONS)")
                }
                if "recommended_archetype" not in cols:
                    conn.execute(_sql.ALTER_EVALS_ADD_ARCHETYPE_SQL)
                conn.commit()
            except sqlite3.OperationalError as mig_err:
                conn.rollback()
                if "duplicate column name" not in str(mig_err).lower():
                    raise
        except (sqlite3.Error, OSError) as err:
            if conn is not None:
                conn.close()
            logger.error("SQLite init failed at %s: %s", raw_path, err)
            raise StorageError(f"SQLite initialization failed for {raw_path}: {err}") from err
        self._conn, self._closed = conn, False
        # Initialized after DDL so EC-09 checks measure only pipeline write commits.
        self.commit_count: int = 0
        self.db_commit_calls: int = 0

    def __enter__(self) -> Self:
        """Enter context manager returning this repository.

        Returns:
            This `SqliteRepository` instance.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the SQLite connection on context exit.

        Args:
            exc_type: Exception class if raised (ignored).
            exc_val: Exception instance if raised (ignored).
            exc_tb: Traceback if raised (ignored).
        """
        self.close()

    def close(self) -> None:
        """Close the SQLite connection idempotently.

        Raises:
            StorageError: If closing the SQLite connection fails.
        """
        # Guard repeated close() calls across manual and context-manager cleanup.
        if self._closed:
            return
        try:
            self._conn.close()
            self._closed = True
        except sqlite3.Error as err:
            raise StorageError(f"Failed to close SQLite connection: {err}") from err

    def _tx_one(self, sql: str, params: _SqlRow, label: str) -> int:
        """Execute one write statement in a single transaction.

        Args:
            sql: Parameterized DML statement.
            params: Bind parameters.
            label: Action label for error context.
        Returns:
            Affected row count.
        Raises:
            StorageError: On any `sqlite3.Error`.
        """
        # Wrap single-statement transactions in StorageError for clean port boundaries.
        try:
            with self._conn:
                cur = self._conn.execute(sql, params)
        except sqlite3.Error as err:
            raise StorageError(f"Failed to {label}: {err}") from err
        # Increment only after successful context commit (never on rollback).
        self.commit_count += 1
        self.db_commit_calls += 1
        return cur.rowcount

    def _query_all(self, sql: str, params: _SqlRow, label: str) -> list[sqlite3.Row]:
        """Run a read-only SQL query and return fetched rows.

        Args:
            sql: Parameterized SELECT statement.
            params: Bind parameters.
            label: Action label for error context.

        Returns:
            List of matching `sqlite3.Row` rows.

        Raises:
            StorageError: On any `sqlite3.Error`.
        """
        # Centralize read error chaining so query methods stay concise.
        try:
            return self._conn.execute(sql, params).fetchall()
        except sqlite3.Error as err:
            raise StorageError(f"Failed to {label}: {err}") from err

    def upsert_sources(self, sources: Sequence[SourceSpec]) -> int:
        """Upsert seed source configs in one `executemany` commit.

        Args:
            sources: Immutable `SourceSpec` definitions.

        Returns:
            Number of rows upserted (`0` commits when empty).

        Raises:
            StorageError: If the batch upsert fails.
        """
        # Skip empty source sequences so zero redundant commits occur.
        if not sources:
            return 0
        # Sort allowed_hosts JSON so persisted source rows stay deterministic.
        rows: list[_SqlRow] = []
        for s in sources:
            h = (s.source_id, s.seed_url, s.source_locale, s.primary_tier.value)
            rows.append(
                (*h, _jdump(sorted(s.allowed_hosts)), _jdump(list(s.path_prefixes)), s.license_type)
            )
        try:
            # Execute entire source batch inside one WAL transaction (O(1) commit).
            with self._conn:
                self._conn.executemany(_sql.UPSERT_SOURCE_SQL, rows)
        except sqlite3.Error as err:
            raise StorageError(f"Failed to upsert sources: {err}") from err
        self.commit_count += 1
        self.db_commit_calls += 1
        return len(sources)

    def save_discovery_batch(
        self, items: Sequence[ContentItem], revisions: Sequence[ContentRevision]
    ) -> int:
        """Persist items and revisions atomically inside a single WAL commit (`EC-09`).

        Args:
            items: Canonical `ContentItem` records to upsert first (FK parent).
            revisions: `ContentRevision` snapshots to upsert second (FK child).

        Returns:
            Total rows persisted (`0` commits if both sequences are empty).

        Raises:
            StorageError: If either `executemany` fails (rolls back atomically).
        """
        # Avoid empty WAL transactions when neither items nor revisions arrived.
        if not items and not revisions:
            return 0
        # Pack item and revision tuples before opening the WAL transaction lock.
        item_rows: list[_SqlRow] = []
        for it in items:
            a = (it.item_id, it.source_id, it.canonical_url, it.source_locale, it.title)
            b = (it.lifecycle_state.value, it.latest_content_sha256, it.simhash_64)
            c = (it.cluster_parent_id, it.retry_count, it.attribution_text)
            item_rows.append((*a, *b, *c, it.discovered_at, it.updated_at))
        rev_rows: list[_SqlRow] = []
        for rv in revisions:
            h = (rv.revision_id, rv.item_id, rv.revision_number, rv.content_sha256)
            rev_rows.append((*h, rv.delta_ratio, rv.word_count, rv.markdown_body, rv.retrieved_at))
        try:
            # Items commit before revisions inside one WAL transaction for O(1) fsync.
            with self._conn:
                if item_rows:
                    self._conn.executemany(_sql.UPSERT_ITEM_SQL, item_rows)
                if rev_rows:
                    self._conn.executemany(_sql.UPSERT_REV_SQL, rev_rows)
        except sqlite3.Error as err:
            raise StorageError(f"Failed to save discovery batch: {err}") from err
        self.commit_count += 1
        self.db_commit_calls += 1
        return len(item_rows) + len(rev_rows)

    def save_triage_evaluations(self, evaluations: Sequence[TriageEvaluation]) -> int:
        """Persist Stage-1 `TriageEvaluation` records in one `executemany` commit.

        Args:
            evaluations: Deterministically scored triage records.

        Returns:
            Number of rows persisted (`0` commits when empty).

        Raises:
            StorageError: If batch persistence fails.
        """
        # Skip empty evaluation batches with zero database writes.
        if not evaluations:
            return 0
        # Persist deterministic scores alongside sorted locale angles JSON.
        rows: list[_SqlRow] = []
        for ev in evaluations:
            sc = ev.scores
            fmt = ev.recommended_format.value if ev.recommended_format is not None else None
            ang = _jdump(dict(sorted(ev.learner_angles_by_locale.items())))
            rat = _jdump(ev.rationale)
            h = (ev.eval_id, ev.revision_id, ev.audience_profile_id, ev.weighted_score)
            m = (sc.conceptual_depth, sc.visual_explainability, sc.learner_relevance)
            t = (
                sc.language_gap,
                sc.hook_strength,
                fmt,
                ang,
                rat,
                ev.model_name,
                ev.evaluated_at,
                ev.recommended_archetype.value,
            )
            rows.append((*h, *m, *t))
        try:
            # Single executemany transaction commits the whole evaluation batch atomically.
            with self._conn:
                self._conn.executemany(_sql.UPSERT_EVAL_SQL, rows)
        except sqlite3.Error as err:
            raise StorageError(f"Failed to save triage evaluations: {err}") from err
        self.commit_count += 1
        self.db_commit_calls += 1
        return len(evaluations)

    def get_monthly_spend_usd(self, billing_month: str) -> float:
        """Return cumulative recorded API spend (USD) for `YYYY-MM`.

        Args:
            billing_month: Billing period formatted as `YYYY-MM`.

        Returns:
            Sum of `estimated_usd` recorded in `API_BUDGET_LEDGER`.

        Raises:
            StorageError: If querying `API_BUDGET_LEDGER` fails.
        """
        # COALESCE returns 0.0 instead of NULL when no rows match billing_month.
        sql = (
            "SELECT COALESCE(SUM(estimated_usd),0.0) AS total "
            "FROM API_BUDGET_LEDGER WHERE billing_month=?"
        )
        rows = self._query_all(sql, (billing_month,), "query monthly spend")
        return float(rows[0]["total"]) if rows else 0.0

    def record_budget_usage(self, entry: BudgetUsageEntry) -> None:
        """Append a single API spend entry to `API_BUDGET_LEDGER`.

        Args:
            entry: Immutable `BudgetUsageEntry` record to insert.

        Raises:
            StorageError: If inserting the ledger entry fails.
        """
        # Append-only insert prevents silent overwrite of historical spend rows.
        h = (entry.entry_id, entry.billing_month, entry.provider, entry.operation)
        c = (entry.input_tokens, entry.output_tokens, entry.tts_chars)
        self._tx_one(
            _sql.INSERT_BUDGET_SQL,
            (*h, *c, entry.estimated_usd, entry.recorded_at),
            "record budget usage",
        )

    def save_synthesis_brief(self, item_id: str, brief: SynthesisBrief, json_path: str) -> None:
        """Persist metadata for an approved `SynthesisBrief` v1 handoff artifact.

        Args:
            item_id: Foreign key to the approved `ContentItem`.
            brief: Immutable `SynthesisBrief` v1 payload.
            json_path: Path where the JSON artifact was written.

        Raises:
            StorageError: If persisting brief metadata fails.
        """
        # Record Z-suffixed UTC timestamp alongside SHA-256 for Context B provenance checks.
        locs = _jdump(list(brief.target_locales))
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        h = (brief.brief_id, item_id, brief.schema_version, locs)
        self._tx_one(
            _sql.UPSERT_BRIEF_SQL, (*h, json_path, brief.brief_sha256, ts), "save synthesis brief"
        )

    def get_items_by_canonical_urls(self, canonical_urls: Sequence[str]) -> dict[str, ContentItem]:
        """Batch-load existing items keyed by canonical URL in chunks of 500.

        Args:
            canonical_urls: Canonical HTTPS URLs to query.

        Returns:
            Mapping of canonical URL to stored `ContentItem`.

        Raises:
            StorageError: If the batch query fails.
        """
        # Empty URL sequences skip SQLite entirely and return an empty lookup map.
        if not canonical_urls:
            return {}
        # Preserve caller order while collapsing duplicate URLs before JSON1 chunking.
        unique_urls = list(dict.fromkeys(canonical_urls))
        found: dict[str, ContentItem] = {}
        # Chunk JSON array binds to bound per-query json_each work cleanly.
        for start in range(0, len(unique_urls), _URL_CHUNK_SIZE):
            chunk = unique_urls[start : start + _URL_CHUNK_SIZE]
            for row in self._query_all(
                _sql.SELECT_ITEMS_BY_URLS_SQL, (_jdump(chunk),), "load items by canonical URLs"
            ):
                item = _row_to_item(row)
                found[item.canonical_url] = item
        return found

    def list_recent_simhashes(self, *, limit: int = 500) -> list[tuple[str, str]]:
        """List recent `(item_id, simhash_64)` pairs for near-duplicate clustering.

        Args:
            limit: Maximum number of recently updated rows to return.

        Returns:
            Pairs of `(item_id, simhash_64)` ordered newest update first.

        Raises:
            StorageError: If querying `CONTENT_ITEMS` fails.
        """
        # Non-positive limits short-circuit without touching SQLite.
        if limit <= 0:
            return []
        # Tie-break equal timestamps by rowid DESC for deterministic ordering.
        sql = (
            "SELECT item_id, simhash_64 FROM CONTENT_ITEMS "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        )
        return [
            (str(r["item_id"]), str(r["simhash_64"]))
            for r in self._query_all(sql, (limit,), "list simhashes")
        ]

    def list_items_by_state(self, state: ContentState, *, limit: int = 100) -> list[ContentItem]:
        """List items currently in lifecycle `state`, oldest update first.

        Args:
            state: Lifecycle state filter.
            limit: Maximum number of rows to return.

        Returns:
            Matching `ContentItem` records ordered oldest update first.

        Raises:
            StorageError: If querying `CONTENT_ITEMS` fails.
        """
        # Non-positive limits short-circuit without touching SQLite.
        if limit <= 0:
            return []
        # Gate 1 queues prioritize oldest pending items first per StoragePort contract.
        return [
            _row_to_item(r)
            for r in self._query_all(
                _sql.SELECT_ITEMS_BY_STATE_SQL, (state.value, limit), "list items by state"
            )
        ]

    def update_item_state(self, item_id: str, new_state: ContentState, *, updated_at: str) -> None:
        """Validate via lifecycle FSM and persist an atomic item state transition.

        Args:
            item_id: Target item identifier.
            new_state: Desired lifecycle state.
            updated_at: ISO-8601 UTC timestamp recorded on update.
        Raises:
            StorageError: If `item_id` is missing or SQLite fails.
            ContentStateError: If the transition violates the lifecycle FSM.
        """
        # Acquire WAL write lock upfront so read + FSM check + update commit atomically.
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT lifecycle_state FROM CONTENT_ITEMS WHERE item_id = ?", (item_id,)
            ).fetchone()
            # Missing item IDs fail loudly instead of updating zero rows silently.
            if row is None:
                raise StorageError(f"ContentItem not found: {item_id!r}")
            try:
                current = ContentState(str(row["lifecycle_state"]))
            except ValueError as err:
                raise StorageError(f"Corrupt lifecycle state for {item_id!r}: {err}") from err
            # Let ContentStateError propagate directly on illegal FSM transitions.
            validate_transition(current, new_state)
            self._conn.execute(
                "UPDATE CONTENT_ITEMS SET lifecycle_state = ?, updated_at = ? WHERE item_id = ?",
                (new_state.value, updated_at, item_id),
            )
            self._conn.commit()
        except sqlite3.Error as err:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise StorageError(f"Failed to update item state for {item_id!r}: {err}") from err
        except BaseException:
            # Always release WAL write lock when domain validation fails mid-transaction.
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        self.commit_count += 1
        self.db_commit_calls += 1

    def update_source_poll_metadata(
        self, source_id: str, *, etag: str | None, last_modified: str | None, last_polled_at: str
    ) -> None:
        """Persist conditional HTTP polling headers and timestamp for a seed source.

        Args:
            source_id: Identifier of an existing `SOURCES` row.
            etag: Optional HTTP `ETag` validator.
            last_modified: Optional HTTP `Last-Modified` header value.
            last_polled_at: ISO-8601 UTC timestamp of the poll attempt.
        Raises:
            StorageError: If `source_id` is missing or the update fails.
        """
        sql = "UPDATE SOURCES SET etag=?, last_modified=?, last_polled_at=? WHERE source_id=?"
        # Reject unknown source_id explicitly instead of silently updating zero rows.
        updated = self._tx_one(
            sql,
            (etag, last_modified, last_polled_at, source_id),
            f"update poll metadata for {source_id!r}",
        )
        if updated == 0:
            raise StorageError(f"Source not found: {source_id!r}")

    def get_source_poll_metadata(self, source_id: str) -> tuple[str | None, str | None]:
        """Return cached `(etag, last_modified)` headers for a seed source.

        Args:
            source_id: Seed source identifier.
        Returns:
            Tuple of `(etag, last_modified)`, or `(None, None)` if unset/absent.
        Raises:
            StorageError: If querying `SOURCES` fails.
        """
        # Missing source row yields (None, None) for first-time unconditional polling.
        rows = self._query_all(
            "SELECT etag, last_modified FROM SOURCES WHERE source_id = ?",
            (source_id,),
            f"read poll metadata for {source_id!r}",
        )
        if not rows:
            return None, None
        # Normalize SQL NULLs to Python None while keeping string typing strict.
        row = rows[0]
        etag = str(row["etag"]) if row["etag"] is not None else None
        last_mod = str(row["last_modified"]) if row["last_modified"] is not None else None
        return etag, last_mod

    def get_latest_revisions_by_item_ids(
        self, item_ids: Sequence[str]
    ) -> dict[str, ContentRevision]:
        """Load the latest `ContentRevision` per `item_id` using chunked `json_each(?)`.

        Args:
            item_ids: Item identifiers to fetch revisions for.

        Returns:
            Mapping from `item_id` to its newest stored `ContentRevision`.

        Raises:
            StorageError: If reading `CONTENT_REVISIONS` fails.
        """
        unique_ids = list(dict.fromkeys(item_ids))
        if not unique_ids:
            return {}
        found: dict[str, ContentRevision] = {}
        # Chunk bind arrays below SQLite's bind ceiling while preserving O(1) queries.
        for start in range(0, len(unique_ids), _URL_CHUNK_SIZE):
            chunk = unique_ids[start : start + _URL_CHUNK_SIZE]
            rows = self._query_all(
                _sql.SELECT_LATEST_REVS_BY_ITEMS_SQL, (_jdump(chunk),), "load latest revisions"
            )
            for r in rows:
                iid = str(r["item_id"])
                found[iid] = ContentRevision(
                    str(r["revision_id"]),
                    iid,
                    int(r["revision_number"]),
                    str(r["content_sha256"]),
                    float(r["delta_ratio"]),
                    int(r["word_count"]),
                    str(r["markdown_body"]),
                    str(r["retrieved_at"]),
                )
        return found

    def get_latest_evaluations_by_item_ids(
        self, item_ids: Sequence[str]
    ) -> dict[str, TriageEvaluation]:
        """Load the latest `TriageEvaluation` per `item_id` using chunked `json_each(?)`.

        Args:
            item_ids: Item identifiers to fetch evaluations for.

        Returns:
            Mapping from `item_id` to its newest `TriageEvaluation`.

        Raises:
            StorageError: If reading or decoding `TRIAGE_EVALUATIONS` fails.
        """
        unique_ids = list(dict.fromkeys(item_ids))
        if not unique_ids:
            return {}
        found: dict[str, TriageEvaluation] = {}
        for start in range(0, len(unique_ids), _URL_CHUNK_SIZE):
            chunk = unique_ids[start : start + _URL_CHUNK_SIZE]
            rows = self._query_all(
                _sql.SELECT_LATEST_EVALS_BY_ITEMS_SQL, (_jdump(chunk),), "load latest evaluations"
            )
            for r in rows:
                ang = {str(k): str(v) for k, v in json.loads(str(r["learner_angles_json"])).items()}
                fmt_raw = r["recommended_format"]
                w = float(r["weighted_score"])
                # Derive Stage-1 routing state consistently from stored weighted_score.
                triaged, dropped = ContentState.TRIAGED_CANDIDATE, ContentState.REJECTED_LOW_SIGNAL
                nxt = triaged if w >= 65.0 else dropped
                sc = TriageScores(
                    conceptual_depth=int(r["depth_score"]),
                    visual_explainability=int(r["visual_score"]),
                    learner_relevance=int(r["learner_relevance_score"]),
                    language_gap=int(r["language_gap_score"]),
                    hook_strength=int(r["hook_score"]),
                )
                raw_arch = r["recommended_archetype"]
                # Warn on corrupt/unknown DB archetype text before safe fallback hydration.
                if (
                    not isinstance(raw_arch, str)
                    or raw_arch.strip().upper() not in _VALID_ARCHETYPES
                ):
                    logger.warning(
                        "Unexpected recommended_archetype %.40r for eval_id=%s; defaulting.",
                        raw_arch,
                        r["eval_id"],
                    )
                iid = str(r["item_id"])
                found[iid] = TriageEvaluation(
                    eval_id=str(r["eval_id"]),
                    item_id=iid,
                    revision_id=str(r["revision_id"]),
                    audience_profile_id=str(r["audience_profile_id"]),
                    scores=sc,
                    weighted_score=w,
                    recommended_format=VideoFormat(str(fmt_raw)) if fmt_raw is not None else None,
                    next_state=nxt,
                    learner_angles_by_locale=ang,
                    rationale=str(json.loads(str(r["rationale_json"]))),
                    model_name=str(r["model_name"]),
                    evaluated_at=str(r["evaluated_at"]),
                    recommended_archetype=normalize_content_archetype(raw_arch),
                )
        return found

    def list_clustered_children(self, parent_item_id: str) -> list[ContentItem]:
        """Return child `ContentItem` rows pointing at canonical `parent_item_id`.

        Args:
            parent_item_id: Canonical primary `ContentItem` identifier.

        Returns:
            Ordered list of clustered duplicate child items.

        Raises:
            StorageError: If querying `CONTENT_ITEMS` fails.
        """
        return [
            _row_to_item(r)
            for r in self._query_all(
                _sql.SELECT_CLUSTERED_CHILDREN_SQL, (parent_item_id,), "list clustered children"
            )
        ]
