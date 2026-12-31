"""Crash-safe multi-brief `studio-batch` scheduler and live CLI runner.

Orchestrates flat `episode` (sequential, `chapter_concurrency <= 2`) and `short`
(bounded semaphore `<= 2`) jobs without nested fan-out, preserving HITL Gate 2
by default and emitting atomic `batch_manifest.json` + `concurrency_audit.json`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from src.adapters._batch_manifest import (
    BATCH_CLI_FLAGS,
    BatchFormatMode,
    BatchJobFn,
    BatchJobKind,
    BatchJobRecord,
    BatchJobSpec,
    BatchJobStatus,
    BatchManifest,
    BatchRunResult,
    DiscoveredBrief,
    JobExecutionOutcome,
    can_resume_approved_job,
    discover_batch_briefs,
    load_manifest_safe,
    persist_manifest_all,
    plan_batch_jobs,
    safe_brief_slug,
    utc_now_iso,
)
from src.adapters.ffmpeg_media_finalizer import atomic_write_text
from src.adapters.gpu_resource_lock import (
    GpuLockRecorder,
    GpuResourceLock,
    build_concurrency_audit,
    resolve_concurrency,
    write_concurrency_audit,
)
from src.curation.exceptions import BudgetExceededError, LucidiaError
from src.studio.exceptions import StudioError
from src.studio.models import AspectProfile

_logger = logging.getLogger(__name__)


# Clone argparse.Namespace safely without duplicate keyword collisions.
def _clone_args(args: argparse.Namespace, **overrides: Any) -> argparse.Namespace:
    """Return a shallow copy of `args` updated with `overrides`."""
    # Merge into a plain dict so overriding existing CLI keys never raises TypeError.
    merged = dict(vars(args))
    merged.update(overrides)
    return argparse.Namespace(**merged)


# Crash-safe flat-concurrency batch orchestrator (<= 2 global active workers).
class StudioBatchRunner:
    """Orchestrate multi-brief `short` and `episode` jobs with flat `<= 2` concurrency."""

    def __init__(
        self,
        *,
        run_short: BatchJobFn,
        run_episode: BatchJobFn,
        concurrency_mode: str = "auto",
        max_workers: int = 1,
        auto_approve_gate2: bool = False,
        stop_on_error: bool = False,
        max_briefs: int | None = None,
        dry_run: bool = False,
        gpu_lock: GpuResourceLock | None = None,
    ) -> None:
        """Initialize `StudioBatchRunner` with injected job handlers and safety caps.

        Args:
            run_short: Async executor for a single `short` job.
            run_episode: Async executor for a single `episode` job.
            concurrency_mode: Requested CLI mode (`"auto"`, `"1"`, or `"2"`).
            max_workers: Resolved global worker cap (`1` or `2`).
            auto_approve_gate2: Whether to auto-approve HITL Gate 2 for unattended runs.
            stop_on_error: Abort immediately on first job failure when True.
            max_briefs: Optional positive cap on non-resumed briefs processed per run.
            dry_run: Whether running in deterministic offline dry-run mode.
            gpu_lock: Optional shared `GpuResourceLock` aggregated into `concurrency_audit.json`.

        Raises:
            ValueError: If `max_workers` is outside `[1, 2]` or `max_briefs <= 0`.
        """
        # Reject bools and out-of-range caps up front before touching disk or GPUs.
        if isinstance(max_workers, bool) or not (1 <= max_workers <= 2):
            raise ValueError(f"max_workers must be 1 or 2, got {max_workers!r}.")
        if max_briefs is not None and (isinstance(max_briefs, bool) or max_briefs <= 0):
            raise ValueError(f"--max-briefs must be a positive integer, got {max_briefs!r}.")
        self._run_short = run_short
        self._run_episode = run_episode
        self._concurrency_mode = concurrency_mode
        self._max_workers = max_workers
        self._auto_approve_gate2 = auto_approve_gate2
        self._stop_on_error = stop_on_error
        self._max_briefs = max_briefs
        self._dry_run = dry_run
        self._gpu_lock = gpu_lock

    async def run(
        self,
        *,
        briefs: Sequence[DiscoveredBrief],
        format_mode: BatchFormatMode,
        also_short: bool,
        output_dir: Path,
        checkpoint_dir: Path,
        drive_checkpoint_dir: Path | None = None,
    ) -> BatchRunResult:
        """Execute selected jobs with atomic manifest transitions and flat concurrency.

        Args:
            briefs: Sorted verified `DiscoveredBrief` inputs.
            format_mode: Job routing mode (`"auto"`, `"short"`, or `"episode"`).
            also_short: Whether to include a companion `short` job for each `episode`.
            output_dir: Local root directory for rendered outputs and manifests.
            checkpoint_dir: Local root directory for per-job checkpoints and session DBs.
            drive_checkpoint_dir: Optional Google Drive mirror directory for manifests.

        Returns:
            `BatchRunResult` carrying exit code (`0`/`1`/`2`), `BatchManifest`, and audit.
        """
        # Canonicalize roots early so containment checks compare resolved paths.
        out_root = output_dir.resolve()
        ckpt_root = checkpoint_dir.resolve()
        drive_root = drive_checkpoint_dir.resolve() if drive_checkpoint_dir is not None else None
        out_root.mkdir(parents=True, exist_ok=True)
        ckpt_root.mkdir(parents=True, exist_ok=True)

        # Hydrate prior manifest (fail-closed on poisoned/oversized JSON) and plan flat jobs.
        prev_manifest = load_manifest_safe(ckpt_root, drive_root)
        prev_by_id = {j.job_id: j for j in prev_manifest.jobs} if prev_manifest else {}
        all_jobs = plan_batch_jobs(briefs, format_mode=format_mode, also_short=also_short)

        # Skip verified APPROVED jobs; cap newly scheduled briefs via --max-briefs.
        records: dict[str, BatchJobRecord] = {}
        selected_jobs: list[BatchJobSpec] = []
        active_brief_ids: set[str] = set()
        now_iso = utc_now_iso()
        for job in all_jobs:
            prev = prev_by_id.get(job.job_id)
            if can_resume_approved_job(prev, job, out_root, drive_root) and prev is not None:
                # Preserve original outputs while tagging the record as resumed this run.
                records[job.job_id] = prev.model_copy(update={"resumed": True})
                continue
            pending_rec = BatchJobRecord(
                job_id=job.job_id,
                brief_id=job.brief.brief_id,
                brief_sha256=job.brief.brief_sha256,
                kind=job.kind,
                status="PENDING",
                updated_at_utc=now_iso,
            )
            records[job.job_id] = pending_rec
            # Count --max-briefs at the brief boundary so --also-short stays paired.
            if job.brief.brief_id not in active_brief_ids:
                if self._max_briefs is not None and len(active_brief_ids) >= self._max_briefs:
                    continue
                active_brief_ids.add(job.brief.brief_id)
            selected_jobs.append(job)

        # Serialize manifest writes across concurrent short jobs via one asyncio.Lock.
        manifest_lock = asyncio.Lock()

        def _snapshot() -> BatchManifest:
            # Emit jobs in deterministic planned order regardless of completion order.
            ordered = tuple(records[j.job_id] for j in all_jobs)
            return BatchManifest(
                format_mode=format_mode,
                concurrency_mode=self._concurrency_mode,
                max_workers=self._max_workers,
                auto_approve_gate2=self._auto_approve_gate2,
                dry_run=self._dry_run,
                total_jobs=len(ordered),
                approved_count=sum(1 for r in ordered if r.status == "APPROVED"),
                awaiting_gate2_count=sum(1 for r in ordered if r.status == "AWAITING_GATE2"),
                failed_count=sum(1 for r in ordered if r.status == "FAILED"),
                pending_count=sum(1 for r in ordered if r.status == "PENDING"),
                skipped_resumed=sum(1 for r in ordered if r.resumed),
                updated_at_utc=utc_now_iso(),
                jobs=ordered,
            )

        async def _commit(rec: BatchJobRecord) -> None:
            # Persist every transition atomically before returning to the scheduler.
            async with manifest_lock:
                records[rec.job_id] = rec
                await persist_manifest_all(_snapshot(), ckpt_root, out_root, drive_root)

        await persist_manifest_all(_snapshot(), ckpt_root, out_root, drive_root)

        run_start_mono_ns = time.monotonic_ns()
        run_start_s = time.monotonic()
        active_workers, peak_workers, sum_worker_wall_s = 0, 0, 0.0
        fatal_halt, budget_halted = False, False

        # Execute one isolated job, persisting RUNNING and terminal state atomically.
        async def _execute_one(job: BatchJobSpec) -> None:
            nonlocal active_workers, peak_workers, sum_worker_wall_s, fatal_halt, budget_halted
            if fatal_halt or budget_halted:
                return
            # Derive traversal-proof per-brief output and checkpoint directories.
            slug_out = safe_brief_slug(job.brief.brief_id, out_root) / job.kind
            slug_ckpt = safe_brief_slug(job.brief.brief_id, ckpt_root) / job.kind
            slug_out.mkdir(parents=True, exist_ok=True)
            slug_ckpt.mkdir(parents=True, exist_ok=True)
            await _commit(
                records[job.job_id].model_copy(
                    update={"status": "RUNNING", "error": None, "updated_at_utc": utc_now_iso()}
                )
            )
            active_workers += 1
            peak_workers = max(peak_workers, active_workers)
            t0 = time.monotonic()
            try:
                fn = self._run_episode if job.kind == "episode" else self._run_short
                outcome = await fn(job, slug_out, slug_ckpt)
                elapsed = round(max(0.0, time.monotonic() - t0), 3)
                # Fold episode internal chapter wall sums into the batch speedup metric.
                worker_wall = (
                    outcome.worker_wall_seconds
                    if outcome.worker_wall_seconds is not None
                    else elapsed
                )
                sum_worker_wall_s += max(0.0, worker_wall)
                if job.kind == "episode":
                    peak_workers = max(peak_workers, outcome.worker_peak)
                await _commit(
                    BatchJobRecord(
                        job_id=job.job_id,
                        brief_id=job.brief.brief_id,
                        brief_sha256=job.brief.brief_sha256,
                        kind=job.kind,
                        status=outcome.status,
                        output_paths=outcome.output_paths,
                        session_id=outcome.session_id,
                        interrupt_id=outcome.interrupt_id,
                        wall_seconds=elapsed,
                        updated_at_utc=utc_now_iso(),
                    )
                )
            except BudgetExceededError as err:
                # Monthly USD cap always halts the batch immediately regardless of flags.
                elapsed = round(max(0.0, time.monotonic() - t0), 3)
                sum_worker_wall_s += elapsed
                budget_halted, fatal_halt = True, True
                _logger.error("Batch halted by monthly budget cap on %s: %s", job.job_id, err)
                await _commit(
                    BatchJobRecord(
                        job_id=job.job_id,
                        brief_id=job.brief.brief_id,
                        brief_sha256=job.brief.brief_sha256,
                        kind=job.kind,
                        status="FAILED",
                        error=str(err),
                        wall_seconds=elapsed,
                        updated_at_utc=utc_now_iso(),
                    )
                )
            except Exception as err:
                # Isolate per-job failures by default unless --stop-on-error was requested.
                elapsed = round(max(0.0, time.monotonic() - t0), 3)
                sum_worker_wall_s += elapsed
                _logger.error("Batch job %s failed: %s", job.job_id, err)
                if self._stop_on_error:
                    fatal_halt = True
                await _commit(
                    BatchJobRecord(
                        job_id=job.job_id,
                        brief_id=job.brief.brief_id,
                        brief_sha256=job.brief.brief_sha256,
                        kind=job.kind,
                        status="FAILED",
                        error=str(err),
                        wall_seconds=elapsed,
                        updated_at_utc=utc_now_iso(),
                    )
                )
            finally:
                active_workers -= 1

        # Flat concurrency: episodes run sequentially (chapter_concurrency <= 2), shorts bounded.
        episode_jobs = [j for j in selected_jobs if j.kind == "episode"]
        short_jobs = [j for j in selected_jobs if j.kind == "short"]
        for ep_job in episode_jobs:
            if fatal_halt or budget_halted:
                break
            await _execute_one(ep_job)

        if short_jobs and not (fatal_halt or budget_halted):
            # Force serial shorts under --stop-on-error so later briefs remain PENDING.
            sem = asyncio.Semaphore(1 if self._stop_on_error else self._max_workers)

            async def _bounded_short(sj: BatchJobSpec) -> None:
                async with sem:
                    if fatal_halt or budget_halted:
                        return
                    await _execute_one(sj)

            await asyncio.gather(*(_bounded_short(sj) for sj in short_jobs))

        # Write final manifest and cross-process concurrency_audit.json atomically.
        final_manifest = _snapshot()
        await persist_manifest_all(final_manifest, ckpt_root, out_root, drive_root)
        audit = build_concurrency_audit(
            concurrency_mode=self._concurrency_mode,
            max_workers=self._max_workers,
            gpu_lock=self._gpu_lock,
            since_mono_ns=run_start_mono_ns,
            peak_active_workers=peak_workers,
            sum_worker_wall_seconds=sum_worker_wall_s,
            total_wall_seconds=max(0.0, time.monotonic() - run_start_s),
        )
        write_concurrency_audit(ckpt_root / "concurrency_audit.json", audit)
        write_concurrency_audit(out_root / "concurrency_audit.json", audit)
        if drive_root is not None:
            # Mirror audit off the asyncio loop to avoid blocking on Drive FUSE I/O.
            def _mirror_audit() -> None:
                drive_root.mkdir(parents=True, exist_ok=True)
                write_concurrency_audit(drive_root / "concurrency_audit.json", audit)

            await asyncio.to_thread(_mirror_audit)

        # Exit 1 on fatal/budget/stop-on-error, 2 on partial failure, 0 on clean/Gate2 pause.
        if budget_halted or (fatal_halt and self._stop_on_error):
            exit_code = 1
        elif final_manifest.failed_count > 0:
            exit_code = 2
        else:
            exit_code = 0
        return BatchRunResult(exit_code=exit_code, manifest=final_manifest, audit=audit)


# Mirror a verified output file to Drive outputs dir off the event loop when configured.
async def _mirror_output_to_drive(path: Path, out_root: Path, drive_root: Path | None) -> None:
    """Copy a completed local artifact to `<drive_root>/outputs/<rel>` asynchronously."""
    if drive_root is None or not path.is_file():
        return
    try:
        rel = path.resolve().relative_to(out_root.resolve())
    except ValueError:
        return

    # Copy via shutil.copy2 on a worker thread so Drive FUSE never stalls the loop.
    def _copy() -> None:
        dest = drive_root / "outputs" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)

    await asyncio.to_thread(_copy)


# CLI entrypoint wiring `lucidia_tool.py studio-batch` to concrete Studio adapters.
async def run_studio_batch(args: argparse.Namespace, repo: Any) -> int:
    """Execute `lucidia_tool studio-batch` with flat concurrency and crash-safe resume.

    Args:
        args: Parsed CLI namespace from `lucidia_tool.py`.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.

    Returns:
        Process exit code (`0` all approved/paused, `2` partial failure, `1` fatal error).
    """
    # Lazy-import Studio runners so Context A CLI startup stays completely ADK-free.
    from src.adapters.agents import AgentRunContext
    from src.adapters.agents.episode_planner.agent import run_episode_planner
    from src.adapters.episode_orchestrator import _build_dry_run_episode_plan, run_studio_episode
    from src.adapters.studio_cli_runner import (
        _build_studio_orchestrator,
        _close_orchestrator_resources,
        _make_chat_transport,
        _open_session_service,
        _resolve_aspect_profile,
        check_agy_cli_preflight,
        resolve_studio_gpu_lock,
        resolve_studio_profile,
        resolve_visual_style,
    )
    from src.studio.episode_models import EpisodeConfig
    from src.studio.model_routing import NodeRole, get_model_routing_profile

    try:
        # Validate concurrency, Drive FUSE lock guard, briefs, and preflight before work.
        dry_run = bool(getattr(args, "dry_run", False) or getattr(args, "dry_run_studio", False))
        conc_mode = str(getattr(args, "concurrency", "auto") or "auto").strip().lower()
        max_workers = resolve_concurrency(conc_mode, dry_run=dry_run)
        gpu_lock = resolve_studio_gpu_lock(args, recorder=GpuLockRecorder())

        briefs_dir = Path(args.briefs_dir) if getattr(args, "briefs_dir", None) else None
        brief_paths = [Path(p) for p in (getattr(args, "brief", None) or ())]
        discovered = discover_batch_briefs(briefs_dir=briefs_dir, brief_paths=brief_paths)

        if not dry_run:
            check_agy_cli_preflight(get_model_routing_profile(resolve_studio_profile(args.profile)))
        style = resolve_visual_style(args.style)
    except (LucidiaError, ValueError) as err:
        _logger.error("studio-batch startup error: %s", err)
        return 1

    out_root = Path(args.output_dir).resolve()
    ckpt_root = Path(args.checkpoint_dir).resolve()
    raw_drive = getattr(args, "drive_checkpoint_dir", None)
    drive_root = Path(raw_drive).resolve() if raw_drive else None
    auto_approve = bool(getattr(args, "auto_approve_gate2", False))
    # Share one GPU-locked chat transport across short jobs; flush VRAM once at batch end.
    shared_transport = _make_chat_transport(
        _clone_args(args, dry_run_studio=dry_run), gpu_lock=gpu_lock
    )

    # Short executor isolates per-brief SQLite session DB and honors Gate 2 default pause.
    async def _run_short(job: BatchJobSpec, job_out: Path, job_ckpt: Path) -> JobExecutionOutcome:
        from src.studio.graph import load_session_state

        raw_aspect = getattr(args, "aspect", "auto")
        aspect_str = "9:16" if raw_aspect == "auto" else raw_aspect
        aspect = _resolve_aspect_profile(aspect_str)
        # Keep ADK SQLite session DB strictly on local SSD inside the brief's checkpoint dir.
        session_db = job_ckpt / "adk_sessions.db"
        reviews_dir = job_ckpt / "reviews"
        audio_dir = str(job_ckpt / "audio")
        job_args = _clone_args(
            args,
            dry_run_studio=dry_run,
            output_dir=str(job_out),
            reviews_dir=str(reviews_dir),
            session_db=str(session_db),
            aspect=aspect_str,
        )
        svc = _open_session_service(session_db)
        draft_orch = _build_studio_orchestrator(
            job_args,
            repo,
            audio_dir=audio_dir,
            session_service=svc,
            chat_transport=shared_transport,
            enable_default_soundscape=True,
            gpu_lock=gpu_lock,
        )
        resume_orch: Any = None
        try:
            draft = await draft_orch.start(
                brief=job.brief,
                reviews_dir=reviews_dir,
                visual_style=style,
                aspect_profile=aspect,
                draft_audio=bool(getattr(args, "draft_audio", False)),
                output_dir=str(job_out),
                billing_month=getattr(args, "billing_month", None),
            )
            if not auto_approve:
                # Preserve HITL Gate 2 pause by default, surfacing resume handles.
                pend = draft.pending_interrupt
                return JobExecutionOutcome(
                    status="AWAITING_GATE2",
                    output_paths=tuple(draft.review_paths.values()),
                    session_id=draft.session_id,
                    interrupt_id=pend.interrupt_id if pend is not None else None,
                )
            # Auto-skip optional Stage A clarify pause then approve Gate 2 when opted in.
            cur = draft
            if cur.pending_interrupt is not None and cur.pending_interrupt.kind == "clarify":
                st = await load_session_state(svc, cur.session_id) if dry_run else None
                clr_orch = _build_studio_orchestrator(
                    job_args,
                    repo,
                    state=st,
                    audio_dir=audio_dir,
                    session_service=svc,
                    chat_transport=shared_transport,
                    enable_default_soundscape=True,
                    gpu_lock=gpu_lock,
                )
                try:
                    cur = await clr_orch.resume(
                        session_id=cur.session_id,
                        interrupt_id=cur.pending_interrupt.interrupt_id,
                        response={"answer": "", "skip_unclear_items": True},
                    )
                finally:
                    await _close_orchestrator_resources(clr_orch)
            if cur.pending_interrupt is None:
                raise StudioError(f"Short {job.job_id} did not pause at Gate 2 as expected.")
            st2 = await load_session_state(svc, cur.session_id) if dry_run else None
            resume_orch = _build_studio_orchestrator(
                job_args,
                repo,
                state=st2,
                audio_dir=audio_dir,
                session_service=svc,
                chat_transport=shared_transport,
                enable_default_soundscape=True,
                gpu_lock=gpu_lock,
            )
            done = await resume_orch.resume(
                session_id=cur.session_id,
                interrupt_id=cur.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        finally:
            # Close pooled media HTTP clients for every orchestrator created in this job.
            await _close_orchestrator_resources(draft_orch)
            if resume_orch is not None:
                await _close_orchestrator_resources(resume_orch)
        if done.status.value != "COMPLETED":
            raise StudioError(f"Short {job.job_id} finished with status={done.status.value}.")
        out_paths: list[str] = []
        for loc, loc_res in done.locale_results.items():
            if loc_res.status != "APPROVED":
                raise StudioError(f"Short {job.job_id} locale {loc} status={loc_res.status}.")
            if dry_run:
                # Materialize real non-empty placeholder files so dry-run crash-resume verifies.
                dry_mp4 = atomic_write_text(job_out / f"{loc}_dry.mp4", job_out, "dry-mp4")
                out_paths.append(str(dry_mp4))
                await _mirror_output_to_drive(dry_mp4, out_root, drive_root)
            elif loc_res.artifact is not None and loc_res.artifact.final_mp4_path:
                mp4_p = Path(loc_res.artifact.final_mp4_path)
                out_paths.append(str(mp4_p))
                await _mirror_output_to_drive(mp4_p, out_root, drive_root)
        if not out_paths:
            raise StudioError(f"Short {job.job_id} produced zero MP4 output paths.")
        return JobExecutionOutcome(
            status="APPROVED", output_paths=tuple(out_paths), session_id=done.session_id
        )

    # Episode executor pauses after episode_plan.json unless --auto-approve-gate2 is set.
    async def _run_episode(job: BatchJobSpec, job_out: Path, job_ckpt: Path) -> JobExecutionOutcome:
        raw_aspect = getattr(args, "aspect", "auto")
        ep_aspect_str = "16:9" if raw_aspect == "auto" else raw_aspect
        if not auto_approve:
            # Generate and checkpoint episode_plan.json only, pausing before chapter renders.
            target_s = round(float(getattr(args, "target_minutes", 4.0)) * 60.0, 1)
            raw_pal = str(getattr(args, "palette", None) or "editorial_light").strip()
            pal: Literal["editorial_light", "studio_dark"] = (
                "studio_dark" if raw_pal == "studio_dark" else "editorial_light"
            )
            ep_cfg = EpisodeConfig(
                target_total_seconds=target_s,
                aspect_profile=_resolve_aspect_profile(ep_aspect_str)
                or AspectProfile.LANDSCAPE_16X9,
                visual_style=style,
                palette_name=pal,
                locale=job.brief.target_locales[0],
            )
            if dry_run:
                plan = _build_dry_run_episode_plan(job.brief, ep_cfg)
            else:
                routing = get_model_routing_profile(resolve_studio_profile(args.profile))
                plan = await run_episode_planner(
                    brief=job.brief,
                    config=ep_cfg,
                    endpoint=routing.resolve(NodeRole.BLUEPRINT_ARCHITECT),
                    ctx=AgentRunContext(
                        transport=shared_transport,
                        storage=repo,
                        framework_name=getattr(args, "agent_framework", None) or "google_adk",
                    ),
                )
            plan_path = atomic_write_text(
                job_ckpt / "episode_plan.json", job_ckpt, plan.model_dump_json(indent=2)
            )
            return JobExecutionOutcome(
                status="AWAITING_GATE2",
                output_paths=(str(plan_path),),
                session_id=f"episode:{plan.episode_id}",
                interrupt_id=f"episode-plan:{plan.episode_id}",
            )

        # Delegate full unattended episode render with shared GPU lock and chapter cap.
        ep_drive = (drive_root / job_ckpt.parent.name / "episode") if drive_root else None
        ep_args = _clone_args(
            args,
            brief_json=str(job.source_path),
            dry_run_studio=dry_run,
            mode="episode",
            output_dir=str(job_out),
            episode_checkpoint_dir=str(job_ckpt),
            drive_checkpoint_dir=str(ep_drive) if ep_drive is not None else None,
            aspect=ep_aspect_str,
            concurrency=str(max_workers),
        )
        manifest = await run_studio_episode(ep_args, repo, gpu_lock=gpu_lock, emit_stdout=False)
        mp4_p = Path(manifest.final_mp4_path)
        await _mirror_output_to_drive(mp4_p, out_root, drive_root)
        # Propagate episode chapter peak and worker wall sum into the batch audit receipt.
        ep_peak, ep_sum_wall = max_workers, None
        ep_audit_path = job_ckpt / "concurrency_audit.json"
        if ep_audit_path.is_file():
            try:
                raw_audit = json.loads(ep_audit_path.read_text("utf-8"))
                ep_peak = int(raw_audit["peak_active_workers"])
                ep_sum_wall = float(raw_audit["sum_worker_wall_seconds"])
            except (OSError, ValueError, KeyError):
                ep_peak, ep_sum_wall = max_workers, None
        return JobExecutionOutcome(
            status="APPROVED",
            output_paths=(str(mp4_p),),
            session_id=manifest.episode_id,
            worker_peak=max(1, min(max_workers, ep_peak)),
            worker_wall_seconds=ep_sum_wall,
        )

    try:
        runner = StudioBatchRunner(
            run_short=_run_short,
            run_episode=_run_episode,
            concurrency_mode=conc_mode,
            max_workers=max_workers,
            auto_approve_gate2=auto_approve,
            stop_on_error=bool(getattr(args, "stop_on_error", False)),
            max_briefs=getattr(args, "max_briefs", None),
            dry_run=dry_run,
            gpu_lock=gpu_lock,
        )
        res = await runner.run(
            briefs=discovered,
            format_mode=args.format,
            also_short=bool(getattr(args, "also_short", False)),
            output_dir=out_root,
            checkpoint_dir=ckpt_root,
            drive_checkpoint_dir=drive_root,
        )
    except (LucidiaError, ValueError) as err:
        _logger.error("studio-batch startup/manifest error: %s", err)
        return 1
    finally:
        # Flush active local Ollama model once after all parallel jobs complete.
        if shared_transport is not None:
            try:
                await shared_transport.flush_active_ollama_model()
            except StudioError as err:
                _logger.warning("Ignoring Ollama flush error during batch cleanup: %s", err)
    print(res.manifest.model_dump_json())
    return res.exit_code


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "BATCH_CLI_FLAGS",
    "BatchFormatMode",
    "BatchJobFn",
    "BatchJobKind",
    "BatchJobRecord",
    "BatchJobSpec",
    "BatchJobStatus",
    "BatchManifest",
    "BatchRunResult",
    "DiscoveredBrief",
    "JobExecutionOutcome",
    "StudioBatchRunner",
    "discover_batch_briefs",
    "plan_batch_jobs",
    "run_studio_batch",
    "safe_brief_slug",
]
