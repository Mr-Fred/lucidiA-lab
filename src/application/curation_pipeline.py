"""Context A Stage-0/1 triage, budget guard, digest, and brief exporter (`EC-08`..`EC-14`)."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from src.application._protocols import _BudgetGuardPort
from src.curation.content_models import (
    BudgetUsageEntry,
    ContentArchetype,
    ContentItem,
    ContentState,
    VideoFormat,
)
from src.curation.content_normalizer import (
    fence_untrusted_content,
    filter_grounded_tech_terms,
    strip_related_sections,
)
from src.curation.exceptions import StorageError
from src.curation.lifecycle_fsm import validate_transition
from src.curation.locale_policy import get_audience_profile, resolve_target_locales
from src.curation.synthesis_brief import (
    SynthesisBrief,
    build_synthesis_brief,
    render_gate1_digest_markdown,
    verify_brief_integrity,
)
from src.curation.triage_scoring import TriageEvaluation, evaluate_triage_item, run_stage0_prefilter
from src.ports.llm_port import BatchTriageLlmPort
from src.ports.storage_port import StoragePort

logger = logging.getLogger(__name__)
_CS = ContentState
# Restrict brief output IDs to safe single-segment filenames inside briefs_dir.
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
# Conservative per-item fallback USD charge when offline/fake LLMs omit ledger entries.
_FALLBACK_USD_PER_ITEM = 0.002


@dataclass(frozen=True, slots=True)
class TriageRunReport:
    """Immutable execution summary produced by `CurationPipeline.run_triage()`."""

    stage0_passed: int
    stage0_rejected: int
    llm_batches: int
    triaged_candidates: int
    rejected_low_signal: int
    estimated_cost_usd: float
    unknown_ids_skipped: int


def _utc_now(now_iso: str | None) -> str:
    """Return provided UTC timestamp or current `Z`-suffixed ISO-8601 string.

    Args:
        now_iso: Optional explicit ISO-8601 UTC timestamp override.

    Returns:
        Provided timestamp or current UTC ISO-8601 string ending in `Z`.
    """
    return now_iso or datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _atomic_write_text(dest: Path, content: str) -> Path:
    """Atomically write UTF-8 text into `dest` via `NamedTemporaryFile` and `os.replace`.

    Args:
        dest: Target file path.
        content: Text content to persist.
    Returns:
        Written `Path`.
    Raises:
        StorageError: If writing or renaming fails.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        # Stage in dest.parent so os.replace remains atomic on one filesystem.
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=dest.parent, prefix=".tmp-", delete=False
        ) as fh:
            tmp_name = fh.name
            fh.write(content)
            fh.flush()
        os.replace(tmp_name, dest)
        return dest
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise StorageError(f"Atomic write failed for {dest}: {err}") from err


class CurationPipeline:
    """Plain `asyncio` orchestrator for Stage-0/1 triage and HITL Gate 1 exports."""

    def __init__(
        self,
        *,
        storage: StoragePort,
        llm: BatchTriageLlmPort,
        budget_guard: _BudgetGuardPort | None = None,
        model_name: str = "gemini-3.8-flash",
        record_fallback_cost: bool = True,
    ) -> None:
        """Bind storage, LLM port, and optional budget guard without creating clients.

        Args:
            storage: `StoragePort` backing batched queries and WAL commits.
            llm: `BatchTriageLlmPort` evaluating `5-10` fenced articles per RPC.
            budget_guard: Optional `MonthlyBudgetGuard` enforcing USD 25/30 spend caps.
            model_name: Model name recorded on saved `TriageEvaluation` rows.
            record_fallback_cost: Write estimated spend to the ledger when the LLM adapter
                did not; disable for dry-runs so fake spend never hits the real ledger.
        """
        # Hold injected ports cleanly without instantiating network or DB resources.
        self._db, self._llm, self._guard, self._model = storage, llm, budget_guard, model_name
        self._record_fallback = record_fallback_cost

    def run_stage0(
        self, *, limit: int = 200, now_iso: str | None = None
    ) -> tuple[list[ContentItem], list[ContentItem]]:
        """Pre-filter `FETCHED` items deterministically with zero LLM tokens (`EC-10`).

        Args:
            limit: Maximum number of `FETCHED` items to scan.
            now_iso: Optional ISO-8601 UTC timestamp override.
        Returns:
            Two-tuple `(passed_items, rejected_items)` committed in one batch.
        """
        ts = _utc_now(now_iso)
        fetched = self._db.list_items_by_state(_CS.FETCHED, limit=limit)
        if not fetched:
            return [], []
        revs = self._db.get_latest_revisions_by_item_ids([it.item_id for it in fetched])
        passed, rejected = list[ContentItem](), list[ContentItem]()
        for item in fetched:
            md = revs[item.item_id].markdown_body if item.item_id in revs else ""
            dec = run_stage0_prefilter(item.title, md)
            # Route via locked FSM: FETCHED -> TRIAGE_PENDING or PREFILTERED_OUT.
            upd = replace(
                item,
                lifecycle_state=validate_transition(_CS.FETCHED, dec.next_state),
                updated_at=ts,
            )
            (passed if dec.passed else rejected).append(upd)
        # Persist every Stage-0 transition in one O(1) WAL commit (EC-10).
        self._db.save_discovery_batch(passed + rejected, ())
        return passed, rejected

    async def run_triage(
        self,
        *,
        profile_id: str = "francophone_africa_v1",
        billing_month: str | None = None,
        allow_soft_override: bool = False,
        batch_size: int = 8,
        limit: int = 100,
        now_iso: str | None = None,
    ) -> TriageRunReport:
        """Run Stage-0 filter then batched, budget-guarded LLM Stage-1 scoring (`EC-10`, `EC-13`).

        Args:
            profile_id: Registered `AudienceProfile` identifier.
            billing_month: `YYYY-MM` ledger month (defaults to timestamp prefix).
            allow_soft_override: Allow spending between USD 25 soft stop and USD 30 hard cap.
            batch_size: Items sent per LLM RPC (`1..10`, target `5..10`).
            limit: Maximum `TRIAGE_PENDING` items to score.
            now_iso: Optional ISO-8601 UTC timestamp override.
        Returns:
            Frozen `TriageRunReport` summarizing stage counts, batches, cost, and skips.
        Raises:
            ValueError: If `batch_size` is outside `1..10`.
            BudgetExceededError: If `budget_guard` blocks spend prior to an RPC (`EC-13`).
        """
        if not 1 <= batch_size <= 10:
            raise ValueError(f"batch_size must be in 1..10, got {batch_size}")
        ts = _utc_now(now_iso)
        month, profile = (billing_month or ts[:7]), get_audience_profile(profile_id)
        s0_pass, s0_rej = self.run_stage0(limit=max(limit, 200), now_iso=ts)
        pending = self._db.list_items_by_state(_CS.TRIAGE_PENDING, limit=limit)
        if not pending:
            return TriageRunReport(len(s0_pass), len(s0_rej), 0, 0, 0, 0.0, 0)
        revs = self._db.get_latest_revisions_by_item_ids([it.item_id for it in pending])
        evals, upd_items = list[TriageEvaluation](), list[ContentItem]()
        batches = cand_n = rej_n = unknown_skips = 0
        total_usd = 0.0

        for start in range(0, len(pending), batch_size):
            chunk = [it for it in pending[start : start + batch_size] if it.item_id in revs]
            if not chunk:
                continue
            by_id = {it.item_id: it for it in chunk}
            est_usd = round(len(chunk) * _FALLBACK_USD_PER_ITEM, 6)
            # Check USD 25 soft stop / USD 30 hard cap BEFORE each paid LLM RPC (EC-13).
            if self._guard is not None:
                self._guard.check_can_spend(
                    month, estimated_next_usd=est_usd, allow_soft_override=allow_soft_override
                )
            spend_before = self._db.get_monthly_spend_usd(month)
            # Wrap untrusted articles in XML fences prior to building prompts (EC-03).
            fenced = [
                fence_untrusted_content(
                    it.item_id, it.canonical_url, revs[it.item_id].markdown_body
                )
                for it in chunk
            ]
            raw_items = await self._llm.evaluate_batch(fenced, profile)
            batches += 1
            if (delta := self._db.get_monthly_spend_usd(month) - spend_before) > 0:
                total_usd += delta
            elif est_usd > 0 and self._record_fallback:
                # Record fallback charge only if adapter did not write ledger spend itself.
                # uuid keeps entry_id unique even when repeated runs share one now_iso.
                eid = f"triage-{uuid.uuid4().hex}"
                self._db.record_budget_usage(
                    BudgetUsageEntry(eid, month, "gemini", "batch_triage", est_usd, ts)
                )
                total_usd += est_usd

            seen: set[str] = set()
            for llm_item in raw_items:
                if llm_item.item_id not in by_id or llm_item.item_id in seen:
                    # Drop hallucinated or duplicate IDs safely with lazy warning logs.
                    logger.warning(
                        "Skipping unknown or duplicate LLM item_id: %s", llm_item.item_id
                    )
                    unknown_skips += 1
                    continue
                seen.add(llm_item.item_id)
                item, rev = by_id[llm_item.item_id], revs[llm_item.item_id]
                # Score rubric deterministically using pure triage_scoring rules.
                ev = evaluate_triage_item(
                    llm_item,
                    eval_id=f"ev-{rev.revision_id}",
                    revision_id=rev.revision_id,
                    word_count=rev.word_count,
                    profile=profile,
                    model_name=self._model,
                    evaluated_at=ts,
                )
                nxt = validate_transition(_CS.TRIAGE_PENDING, ev.next_state)
                evals.append(ev)
                upd_items.append(replace(item, lifecycle_state=nxt, updated_at=ts))
                cand_n, rej_n = (
                    cand_n + int(nxt is _CS.TRIAGED_CANDIDATE),
                    rej_n + int(nxt is _CS.REJECTED_LOW_SIGNAL),
                )

        # Commit all scored evaluations and item transitions in O(1) WAL writes (EC-10).
        if evals:
            self._db.save_triage_evaluations(evals)
        if upd_items:
            self._db.save_discovery_batch(upd_items, ())
        return TriageRunReport(
            len(s0_pass), len(s0_rej), batches, cand_n, rej_n, round(total_usd, 6), unknown_skips
        )

    def export_gate1_digest(
        self, out_path: Path, *, limit: int = 50, now_iso: str | None = None
    ) -> Path:
        """Render ranked HITL Gate 1 Markdown digest and persist atomically.

        Args:
            out_path: Destination `.md` path.
            limit: Maximum triaged candidates included in the digest.
            now_iso: Optional ISO-8601 UTC timestamp header override.
        Returns:
            Written digest `Path`.
        """
        cands = self._db.list_items_by_state(_CS.TRIAGED_CANDIDATE, limit=limit)
        evals_map = self._db.get_latest_evaluations_by_item_ids([c.item_id for c in cands])
        # Exclude rows lacking evaluation rows cleanly rather than failing digest export.
        ranked = [evals_map[c.item_id] for c in cands if c.item_id in evals_map]
        by_id = {c.item_id: c for c in cands if c.item_id in evals_map}
        return _atomic_write_text(
            out_path, render_gate1_digest_markdown(ranked, by_id, _utc_now(now_iso))
        )

    def approve_and_export_brief(
        self,
        item_id: str,
        briefs_dir: Path,
        *,
        target_locales: Sequence[str],
        target_format: VideoFormat = VideoFormat.DUAL_FUNNEL,
        content_archetype: ContentArchetype | None = None,
        preserved_tech_terms: Sequence[str] = (),
        now_iso: str | None = None,
    ) -> tuple[SynthesisBrief, Path]:
        """Approve a primary candidate, merge clustered sources, and export brief JSON.

        Args:
            item_id: Canonical primary `ContentItem` slug approved at HITL Gate 1.
            briefs_dir: Output directory holding exported `.json` briefs.
            target_locales: Ordered BCP-47 locales (e.g., `["fr-FR", "en-US"]`).
            target_format: Target synthesis video format (`EC-14`).
            content_archetype: Optional Gate 1 archetype override (`None` inherits triage).
            preserved_tech_terms: Technical terms protected from translation/dubbing.
            now_iso: Optional ISO-8601 UTC timestamp override.
        Returns:
            Two-tuple `(SynthesisBrief, exported_json_path)`.
        Raises:
            ValueError: If `item_id` violates slug safety or escapes `briefs_dir`.
            LocaleError: If `target_locales` is invalid or empty.
            StorageError: If item, revision, evaluation, or SHA-256 verification fails.
        """
        # Block path traversal characters before resolving brief filenames inside briefs_dir.
        if not _SLUG_RE.fullmatch(item_id) or ".." in item_id:
            raise ValueError(f"Unsafe item_id slug for brief export: {item_id!r}")
        resolve_target_locales(target_locales)
        # Allow idempotent re-export for items already promoted to APPROVED_FOR_SYNTHESIS.
        cands = self._db.list_items_by_state(
            _CS.TRIAGED_CANDIDATE, limit=500
        ) + self._db.list_items_by_state(_CS.APPROVED_FOR_SYNTHESIS, limit=500)
        if (item := next((c for c in cands if c.item_id == item_id), None)) is None:
            raise StorageError(f"Eligible candidate not found for Gate 1 approval: {item_id!r}")
        revs = self._db.get_latest_revisions_by_item_ids([item_id])
        evals = self._db.get_latest_evaluations_by_item_ids([item_id])
        if item_id not in revs or item_id not in evals:
            raise StorageError(f"Missing revision or evaluation for {item_id!r}")

        kids = self._db.list_clustered_children(item_id)
        kid_revs = self._db.get_latest_revisions_by_item_ids([k.item_id for k in kids])
        # Append clustered duplicate sections after stripping related-post trailers (EC-08).
        parts = [strip_related_sections(revs[item_id].markdown_body)] + [
            f"\n\n---\n\n## Corroborating Source: {k.title}\n\n"
            f"{strip_related_sections(kid_revs[k.item_id].markdown_body)}"
            for k in kids
            if k.item_id in kid_revs
        ]
        merged_md = "".join(parts)
        brief_id, base_dir = f"brief-{item_id}", briefs_dir.resolve()
        out_file = (base_dir / f"{brief_id}.json").resolve()
        # Enforce strict directory containment even after symlink resolution.
        if not out_file.is_relative_to(base_dir):
            raise ValueError(f"Brief path escaped output directory: {out_file}")

        approved_item = (
            replace(
                item,
                lifecycle_state=validate_transition(
                    _CS.TRIAGED_CANDIDATE, _CS.APPROVED_FOR_SYNTHESIS
                ),
                updated_at=_utc_now(now_iso),
            )
            if item.lifecycle_state is _CS.TRIAGED_CANDIDATE
            else item
        )
        brief = build_synthesis_brief(
            brief_id=brief_id,
            primary_item=approved_item,
            evaluation=evals[item_id],
            clustered_items=kids,
            target_locales=target_locales,
            target_format=target_format,
            merged_source_markdown=merged_md,
            preserved_tech_terms=filter_grounded_tech_terms(merged_md, preserved_tech_terms),
            # Forward optional Gate 1 archetype override; None inherits evaluation recommendation.
            content_archetype=content_archetype,
        )
        if not verify_brief_integrity(brief):
            raise StorageError(f"SynthesisBrief checksum verification failed for {brief_id!r}")
        # Advance state first so a rejected transition leaves no orphan file or brief row.
        if item.lifecycle_state is _CS.TRIAGED_CANDIDATE:
            self._db.update_item_state(
                item_id, approved_item.lifecycle_state, updated_at=approved_item.updated_at
            )
        _atomic_write_text(out_file, brief.model_dump_json(indent=2) + "\n")
        self._db.save_synthesis_brief(item_id, brief, str(out_file))
        return brief, out_file
