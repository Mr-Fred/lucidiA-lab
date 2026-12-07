"""SQLite WAL repository (`O(1)` batch commits) and monthly API budget guard."""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from src.curation.content_models import (
    BudgetUsageEntry,
    ContentItem,
    ContentRevision,
    ContentState,
    SourceSpec,
)
from src.curation.exceptions import BudgetExceededError, StorageError
from src.curation.lifecycle_fsm import validate_transition
from src.curation.synthesis_brief import SynthesisBrief
from src.curation.triage_scoring import TriageEvaluation
from src.ports.storage_port import StoragePort

logger = logging.getLogger(__name__)
# Fullmatch rejects trailing newlines so malformed billing months cannot bypass caps.
_BILLING_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
# Chunk canonical URL lookups safely beneath SQLite's bind-parameter ceiling.
_URL_CHUNK_SIZE = 500
_SqlRow = tuple[str | int | float | None, ...]
# All 7 tables and 2 query indexes required by docs/ARCHITECTURE.md §6.
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS SOURCES (source_id TEXT PRIMARY KEY,seed_url TEXT NOT NULL,
 source_locale TEXT NOT NULL,primary_tier TEXT NOT NULL,allowed_hosts_json TEXT NOT NULL,
 path_prefixes_json TEXT NOT NULL,etag TEXT,last_modified TEXT,license_type TEXT NOT NULL,
 last_polled_at TEXT);
CREATE TABLE IF NOT EXISTS CONTENT_ITEMS (item_id TEXT PRIMARY KEY,
 source_id TEXT NOT NULL REFERENCES SOURCES(source_id),canonical_url TEXT NOT NULL UNIQUE,
 source_locale TEXT NOT NULL,title TEXT NOT NULL,lifecycle_state TEXT NOT NULL,
 latest_content_sha256 TEXT NOT NULL,simhash_64 TEXT NOT NULL,cluster_parent_id TEXT,
 retry_count INTEGER NOT NULL DEFAULT 0,attribution_text TEXT NOT NULL,
 discovered_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_content_items_state_updated
 ON CONTENT_ITEMS(lifecycle_state,updated_at);
CREATE TABLE IF NOT EXISTS CONTENT_REVISIONS (revision_id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES CONTENT_ITEMS(item_id),revision_number INTEGER NOT NULL,
 content_sha256 TEXT NOT NULL,delta_ratio REAL NOT NULL,word_count INTEGER NOT NULL,
 markdown_body TEXT NOT NULL,retrieved_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS TRIAGE_EVALUATIONS (eval_id TEXT PRIMARY KEY,
 revision_id TEXT NOT NULL REFERENCES CONTENT_REVISIONS(revision_id),
 audience_profile_id TEXT NOT NULL,weighted_score REAL NOT NULL,depth_score INTEGER NOT NULL,
 visual_score INTEGER NOT NULL,learner_relevance_score INTEGER NOT NULL,
 language_gap_score INTEGER NOT NULL,hook_score INTEGER NOT NULL,recommended_format TEXT,
 learner_angles_json TEXT NOT NULL,rationale_json TEXT NOT NULL,model_name TEXT NOT NULL,
 evaluated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS HITL_DECISIONS (decision_id TEXT PRIMARY KEY,
 eval_id TEXT NOT NULL REFERENCES TRIAGE_EVALUATIONS(eval_id),gate_name TEXT NOT NULL,
 decision TEXT NOT NULL,chosen_format TEXT,target_locales_json TEXT NOT NULL,
 human_notes TEXT,decided_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS SYNTHESIS_BRIEFS (brief_id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES CONTENT_ITEMS(item_id),schema_version TEXT NOT NULL,
 target_locales_json TEXT NOT NULL,brief_json_path TEXT NOT NULL,brief_sha256 TEXT NOT NULL,
 created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS API_BUDGET_LEDGER (entry_id TEXT PRIMARY KEY,
 billing_month TEXT NOT NULL,provider TEXT NOT NULL,operation TEXT NOT NULL,
 input_tokens INTEGER NOT NULL DEFAULT 0,output_tokens INTEGER NOT NULL DEFAULT 0,
 tts_chars INTEGER NOT NULL DEFAULT 0,estimated_usd REAL NOT NULL,recorded_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_budget_ledger_month ON API_BUDGET_LEDGER(billing_month);
"""


def _jdump(value: object) -> str:
    """Serialize JSON preserving non-ASCII Unicode characters.

    Args:
        value: JSON-serializable object.

    Returns:
        UTF-8-safe JSON string.
    """
    # ensure_ascii=False preserves French/Arabic scripts verbatim in SQLite JSON columns.
    return json.dumps(value, ensure_ascii=False)


# Static parameterized SQL literals (zero f-string SQL interpolation anywhere).
_UPSERT_SOURCE_SQL = """INSERT INTO SOURCES (source_id,seed_url,source_locale,primary_tier,
allowed_hosts_json,path_prefixes_json,license_type) VALUES (?,?,?,?,?,?,?)
ON CONFLICT(source_id) DO UPDATE SET seed_url=excluded.seed_url,
source_locale=excluded.source_locale,primary_tier=excluded.primary_tier,
allowed_hosts_json=excluded.allowed_hosts_json,path_prefixes_json=excluded.path_prefixes_json,
license_type=excluded.license_type"""
# Preserve discovered_at on upsert so original discovery timestamps stay immutable.
_UPSERT_ITEM_SQL = """INSERT INTO CONTENT_ITEMS (item_id,source_id,canonical_url,source_locale,
title,lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,
attribution_text,discovered_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(item_id) DO UPDATE SET source_id=excluded.source_id,
canonical_url=excluded.canonical_url,source_locale=excluded.source_locale,
title=excluded.title,lifecycle_state=excluded.lifecycle_state,
latest_content_sha256=excluded.latest_content_sha256,simhash_64=excluded.simhash_64,
cluster_parent_id=excluded.cluster_parent_id,retry_count=excluded.retry_count,
attribution_text=excluded.attribution_text,updated_at=excluded.updated_at"""
_UPSERT_REV_SQL = """INSERT INTO CONTENT_REVISIONS (revision_id,item_id,revision_number,
content_sha256,delta_ratio,word_count,markdown_body,retrieved_at) VALUES (?,?,?,?,?,?,?,?)
ON CONFLICT(revision_id) DO UPDATE SET item_id=excluded.item_id,
revision_number=excluded.revision_number,content_sha256=excluded.content_sha256,
delta_ratio=excluded.delta_ratio,word_count=excluded.word_count,
markdown_body=excluded.markdown_body,retrieved_at=excluded.retrieved_at"""
_UPSERT_EVAL_SQL = """INSERT INTO TRIAGE_EVALUATIONS (eval_id,revision_id,audience_profile_id,
weighted_score,depth_score,visual_score,learner_relevance_score,language_gap_score,hook_score,
recommended_format,learner_angles_json,rationale_json,model_name,evaluated_at)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(eval_id) DO UPDATE SET
revision_id=excluded.revision_id,audience_profile_id=excluded.audience_profile_id,
weighted_score=excluded.weighted_score,depth_score=excluded.depth_score,
visual_score=excluded.visual_score,learner_relevance_score=excluded.learner_relevance_score,
language_gap_score=excluded.language_gap_score,hook_score=excluded.hook_score,
recommended_format=excluded.recommended_format,learner_angles_json=excluded.learner_angles_json,
rationale_json=excluded.rationale_json,model_name=excluded.model_name,
evaluated_at=excluded.evaluated_at"""
_UPSERT_BRIEF_SQL = """INSERT INTO SYNTHESIS_BRIEFS (brief_id,item_id,schema_version,
target_locales_json,brief_json_path,brief_sha256,created_at) VALUES (?,?,?,?,?,?,?)
ON CONFLICT(brief_id) DO UPDATE SET item_id=excluded.item_id,
schema_version=excluded.schema_version,target_locales_json=excluded.target_locales_json,
brief_json_path=excluded.brief_json_path,brief_sha256=excluded.brief_sha256,
created_at=excluded.created_at"""
_INSERT_BUDGET_SQL = """INSERT INTO API_BUDGET_LEDGER (entry_id,billing_month,provider,
operation,input_tokens,output_tokens,tts_chars,estimated_usd,recorded_at)
VALUES (?,?,?,?,?,?,?,?,?)"""
# Parameterized JSON1 IN query avoids dynamic `?` placeholder string interpolation.
_SELECT_ITEMS_BY_URLS_SQL = """SELECT item_id,source_id,canonical_url,source_locale,title,
lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,
attribution_text,discovered_at,updated_at
FROM CONTENT_ITEMS WHERE canonical_url IN (SELECT value FROM json_each(?))"""
_SELECT_ITEMS_BY_STATE_SQL = """SELECT item_id,source_id,canonical_url,source_locale,title,
lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,
attribution_text,discovered_at,updated_at
FROM CONTENT_ITEMS WHERE lifecycle_state=? ORDER BY updated_at ASC, rowid ASC LIMIT ?"""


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


class MonthlyBudgetGuard:
    """Soft-stop and hard-cap monthly USD spend circuit breaker (`EC-13`)."""

    def __init__(
        self, storage: StoragePort, *, soft_stop_usd: float = 25.0, hard_cap_usd: float = 30.0
    ) -> None:
        """Initialize budget guard caps against a `StoragePort` ledger.

        Args:
            storage: Persistence port queried for cumulative `YYYY-MM` spend.
            soft_stop_usd: Default circuit-breaker stop (USD).
            hard_cap_usd: Absolute spend ceiling (USD) even with soft override.

        Raises:
            ValueError: If limits are non-finite, `<= 0`, or `soft_stop_usd > hard_cap_usd`.
        """
        # Reject NaN/Inf and inverted caps before any paid LLM/TTS RPC can run.
        if not all(math.isfinite(x) and x > 0.0 for x in (soft_stop_usd, hard_cap_usd)):
            raise ValueError("Budget caps must be finite and > 0.0.")
        if soft_stop_usd > hard_cap_usd:
            raise ValueError("soft_stop_usd must be <= hard_cap_usd.")
        self._storage, self._soft_stop_usd, self._hard_cap_usd = (
            storage,
            soft_stop_usd,
            hard_cap_usd,
        )

    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float:
        """Verify projected monthly spend remains within soft/hard caps.

        Args:
            billing_month: Billing period (`YYYY-MM`).
            estimated_next_usd: Non-negative finite USD estimate for the next RPC.
            allow_soft_override: Permit spend up to `hard_cap_usd`.

        Returns:
            Remaining USD budget under the active cap.

        Raises:
            ValueError: If arguments are invalid.
            BudgetExceededError: If current or projected spend breaches the active cap.
        """
        # Validate period format and non-negative finite increment before querying storage.
        if _BILLING_MONTH_RE.fullmatch(billing_month) is None:
            raise ValueError(f"Invalid billing_month {billing_month!r}; expected YYYY-MM.")
        if not math.isfinite(estimated_next_usd) or estimated_next_usd < 0.0:
            raise ValueError("estimated_next_usd must be finite and >= 0.0.")
        current = self._storage.get_monthly_spend_usd(billing_month)
        # Fail closed if underlying storage returns NaN or negative spend.
        if not math.isfinite(current) or current < 0.0:
            raise StorageError(f"Corrupt monthly spend {current!r} for {billing_month}.")
        projected = current + estimated_next_usd
        # Hard cap always blocks; soft stop yields only on explicit override.
        hit_hard = current >= self._hard_cap_usd or projected > self._hard_cap_usd
        cap, label = (
            (self._hard_cap_usd, "hard cap")
            if allow_soft_override or hit_hard
            else (self._soft_stop_usd, "soft stop")
        )
        # Emit lazy structured warning before halting paid LLM/TTS calls.
        if current >= cap or projected > cap:
            logger.warning(
                "Monthly %s hit for %s: %.2f -> %.2f", label, billing_month, current, projected
            )
            raise BudgetExceededError(
                f"Monthly {label} (USD {cap:.2f}) exceeded for {billing_month}."
            )
        return cap - projected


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
            conn.executescript(_SCHEMA_SQL)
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
                self._conn.executemany(_UPSERT_SOURCE_SQL, rows)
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
                    self._conn.executemany(_UPSERT_ITEM_SQL, item_rows)
                if rev_rows:
                    self._conn.executemany(_UPSERT_REV_SQL, rev_rows)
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
            t = (sc.language_gap, sc.hook_strength, fmt, ang, rat, ev.model_name, ev.evaluated_at)
            rows.append((*h, *m, *t))
        try:
            # Single executemany transaction commits the whole evaluation batch atomically.
            with self._conn:
                self._conn.executemany(_UPSERT_EVAL_SQL, rows)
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
            _INSERT_BUDGET_SQL,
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
        # Record UTC timestamp alongside SHA-256 for Context B provenance checks.
        locs, ts = _jdump(list(brief.target_locales)), datetime.now(UTC).isoformat()
        h = (brief.brief_id, item_id, brief.schema_version, locs)
        self._tx_one(
            _UPSERT_BRIEF_SQL, (*h, json_path, brief.brief_sha256, ts), "save synthesis brief"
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
                _SELECT_ITEMS_BY_URLS_SQL, (_jdump(chunk),), "load items by canonical URLs"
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
                _SELECT_ITEMS_BY_STATE_SQL, (state.value, limit), "list items by state"
            )
        ]

    def update_item_state(self, item_id: str, new_state: ContentState, *, updated_at: str) -> None:
        """Validate via lifecycle FSM and persist an item state transition.

        Args:
            item_id: Target item identifier.
            new_state: Desired lifecycle state.
            updated_at: ISO-8601 UTC timestamp recorded on update.
        Raises:
            StorageError: If `item_id` is missing or SQLite fails.
            ContentStateError: If the transition violates the lifecycle FSM.
        """
        # Fetch current lifecycle state first so illegal edges fail before writing.
        rows = self._query_all(
            "SELECT lifecycle_state FROM CONTENT_ITEMS WHERE item_id = ?",
            (item_id,),
            f"read item state for {item_id!r}",
        )
        # Missing item IDs fail loudly instead of updating zero rows silently.
        if not rows:
            raise StorageError(f"ContentItem not found: {item_id!r}")
        try:
            current = ContentState(str(rows[0]["lifecycle_state"]))
        except ValueError as err:
            raise StorageError(f"Corrupt lifecycle state for {item_id!r}: {err}") from err
        # Let ContentStateError propagate directly on illegal FSM transitions.
        validate_transition(current, new_state)
        sql = "UPDATE CONTENT_ITEMS SET lifecycle_state = ?, updated_at = ? WHERE item_id = ?"
        self._tx_one(
            sql, (new_state.value, updated_at, item_id), f"update item state for {item_id!r}"
        )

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
