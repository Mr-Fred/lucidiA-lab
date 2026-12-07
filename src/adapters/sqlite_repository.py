"""SQLite WAL repository (`O(1)` batch commits) and monthly API budget guard."""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from pathlib import Path
from types import TracebackType
from typing import Self

from src.curation.content_models import BudgetUsageEntry
from src.curation.exceptions import BudgetExceededError, StorageError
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

_INSERT_BUDGET_SQL = (
    "INSERT INTO API_BUDGET_LEDGER (entry_id,billing_month,provider,operation,"
    "input_tokens,output_tokens,tts_chars,estimated_usd,recorded_at) VALUES (?,?,?,?,?,?,?,?,?)"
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
            for pragma in (
                "journal_mode=WAL",
                "foreign_keys=ON",
                "busy_timeout=5000",
                "synchronous=NORMAL",
            ):
                conn.execute(f"PRAGMA {pragma};")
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
