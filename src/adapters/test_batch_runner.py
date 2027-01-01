"""Hermetic tests for `studio-batch` manifest, security guards, and flat concurrency."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from src.adapters.batch_runner import (
    BatchJobSpec,
    JobExecutionOutcome,
    StudioBatchRunner,
    discover_batch_briefs,
    plan_batch_jobs,
    safe_brief_slug,
)
from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
from src.curation.content_models import ContentArchetype, VideoFormat
from src.curation.exceptions import BudgetExceededError
from src.curation.synthesis_brief import SynthesisBrief, compute_brief_sha256


# Helper writing a checksum-verified SynthesisBrief JSON onto disk for hermetic tests.
def _write_brief(
    directory: Path,
    filename: str,
    brief_id: str,
    *,
    target_format: VideoFormat = VideoFormat.SHORT_ONLY,
    body_suffix: str = "",
) -> Path:
    """Create and persist a valid `SynthesisBrief` JSON file in `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    raw = {
        "brief_id": brief_id,
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_locales": ["en-US"],
        "audience_profile_id": "francophone_africa_v1",
        "primary_url": f"https://developers.googleblog.com/en/{abs(hash(brief_id)) % 10000}",
        "clustered_source_urls": [],
        "cc_by_attribution_lines": ["Source: Google Developers Blog (CC-BY-4.0)"],
        "merged_source_markdown": f"# {brief_id}\n\nTechnical explainer.{body_suffix}",
        "target_format": target_format.value,
        "content_archetype": ContentArchetype.CONCEPT_EXPLAINER.value,
        "learner_angles_by_locale": {"en-US": "Explain clearly."},
        "preserved_tech_terms": ["TPU"],
    }
    raw["brief_sha256"] = compute_brief_sha256(raw)
    brief = SynthesisBrief.model_validate(raw)
    path = directory / filename
    path.write_text(brief.model_dump_json(indent=2), encoding="utf-8")
    return path


# Test sorted non-recursive discovery, deduplication, and hostile-path defenses.
def test_discover_briefs_sorting_dedupe_and_security_rejections(tmp_path: Path) -> None:
    """Verify sorted non-recursive discovery, dedupe, symlink/size/dupe/slug defenses."""
    bdir = tmp_path / "briefs"
    p_b = _write_brief(bdir, "02_b.json", "brief-b")
    _write_brief(bdir, "01_a.json", "brief-a")
    # Nested directory JSON must be ignored (non-recursive scan).
    _write_brief(bdir / "nested", "nested.json", "brief-nested")
    # Exact duplicate passed via --brief deduplicates cleanly.
    found = discover_batch_briefs(briefs_dir=bdir, brief_paths=[p_b])
    assert [d.brief.brief_id for d in found] == ["brief-a", "brief-b"]

    # Duplicate brief_id with mismatched brief_sha256 fails closed.
    other = _write_brief(tmp_path / "alt", "alt_b.json", "brief-b", body_suffix=" mutated")
    with pytest.raises(ValueError, match="mismatched brief_sha256"):
        discover_batch_briefs(briefs_dir=bdir, brief_paths=[other])

    # Symlinked brief JSON fails closed via O_NOFOLLOW.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / "link.json").symlink_to(p_b)
    with pytest.raises(ValueError, match="Rejected brief JSON"):
        discover_batch_briefs(briefs_dir=sym_dir)

    # Oversized (> 2 MiB) brief JSON fails closed before parsing.
    big_dir = tmp_path / "big"
    big_dir.mkdir()
    (big_dir / "huge.json").write_bytes(b"{" + b" " * (2 * 1024 * 1024 + 32) + b"}")
    with pytest.raises(ValueError, match="oversized"):
        discover_batch_briefs(briefs_dir=big_dir)

    # Empty briefs dir fails closed.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="No brief JSON"):
        discover_batch_briefs(briefs_dir=empty_dir)

    # Traversal brief_id values stay strictly contained and collision-free.
    root = tmp_path / "out"
    root.mkdir()
    slug_a = safe_brief_slug("../../escape/a", root)
    slug_b = safe_brief_slug("../../escape/b", root)
    assert slug_a.is_relative_to(root.resolve())
    assert slug_b.is_relative_to(root.resolve())
    assert slug_a != slug_b


# Test --format auto|short|episode routing and --also-short job expansion.
def test_plan_batch_jobs_format_routing_and_also_short(tmp_path: Path) -> None:
    """Verify --format auto|short|episode routing and --also-short companion jobs."""
    bdir = tmp_path / "briefs"
    _write_brief(bdir, "a.json", "brief-dual", target_format=VideoFormat.DUAL_FUNNEL)
    _write_brief(bdir, "b.json", "brief-short", target_format=VideoFormat.SHORT_ONLY)
    discovered = discover_batch_briefs(briefs_dir=bdir)

    # auto maps DUAL_FUNNEL -> episode and SHORT_ONLY -> short.
    auto_jobs = plan_batch_jobs(discovered, format_mode="auto", also_short=False)
    assert [(j.job_id, j.kind) for j in auto_jobs] == [
        ("brief-dual:episode", "episode"),
        ("brief-short:short", "short"),
    ]

    # --also-short adds a companion short only for DUAL_FUNNEL episodes.
    also_jobs = plan_batch_jobs(discovered, format_mode="auto", also_short=True)
    assert [(j.job_id, j.kind) for j in also_jobs] == [
        ("brief-dual:episode", "episode"),
        ("brief-dual:short", "short"),
        ("brief-short:short", "short"),
    ]

    # Explicit --format short overrides DUAL_FUNNEL without duplicate jobs.
    forced_short = plan_batch_jobs(discovered, format_mode="short", also_short=True)
    assert [(j.job_id, j.kind) for j in forced_short] == [
        ("brief-dual:short", "short"),
        ("brief-short:short", "short"),
    ]


# Test HITL Gate 2 default pause records session_id/interrupt_id and exits 0.
def test_batch_runner_gate2_default_pause_records_handles_and_exits_0(tmp_path: Path) -> None:
    """Verify --auto-approve-gate2=False pauses cleanly with session_id/interrupt_id & exit 0."""
    bdir = tmp_path / "briefs"
    _write_brief(bdir, "a.json", "brief-a", target_format=VideoFormat.SHORT_ONLY)
    _write_brief(bdir, "b.json", "brief-b", target_format=VideoFormat.DUAL_FUNNEL)
    discovered = discover_batch_briefs(briefs_dir=bdir)

    async def _short_pause(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        sheet = ckpt_d / "review.md"
        sheet.write_text("# Gate 2", encoding="utf-8")
        return JobExecutionOutcome(
            status="AWAITING_GATE2",
            output_paths=(str(sheet),),
            session_id=f"sess-{job.brief.brief_id}",
            interrupt_id=f"gate2-{job.brief.brief_id}",
        )

    async def _ep_pause(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        plan_p = ckpt_d / "episode_plan.json"
        plan_p.write_text("{}", encoding="utf-8")
        return JobExecutionOutcome(
            status="AWAITING_GATE2",
            output_paths=(str(plan_p),),
            session_id=f"episode:{job.brief.brief_id}",
            interrupt_id=f"episode-plan:{job.brief.brief_id}",
        )

    runner = StudioBatchRunner(
        run_short=_short_pause,
        run_episode=_ep_pause,
        concurrency_mode="1",
        max_workers=1,
        auto_approve_gate2=False,
    )
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    drive_dir = tmp_path / "drive"
    res = asyncio.run(
        runner.run(
            briefs=discovered,
            format_mode="auto",
            also_short=False,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    )
    assert res.exit_code == 0
    assert res.manifest.awaiting_gate2_count == 2
    assert res.manifest.failed_count == 0
    by_id = {j.job_id: j for j in res.manifest.jobs}
    assert by_id["brief-a:short"].session_id == "sess-brief-a"
    assert by_id["brief-a:short"].interrupt_id == "gate2-brief-a"
    assert by_id["brief-b:episode"].interrupt_id == "episode-plan:brief-b"
    # Confirm atomic manifest and concurrency audit mirror across all 3 roots.
    for root in (out_dir, ckpt_dir, drive_dir):
        assert (root / "batch_manifest.json").is_file()
        assert (root / "concurrency_audit.json").is_file()


# Test crash-resume across episode/short pairs, Drive hydration, and SHA checks.
def test_batch_runner_crash_resume_independent_also_short_and_drive_hydration(
    tmp_path: Path,
) -> None:
    """Verify independent episode/short resume, Drive hydration, and SHA invalidation."""
    bdir = tmp_path / "briefs"
    _write_brief(bdir, "a.json", "brief-dual", target_format=VideoFormat.DUAL_FUNNEL)
    _write_brief(bdir, "b.json", "brief-short", target_format=VideoFormat.SHORT_ONLY)
    discovered = discover_batch_briefs(briefs_dir=bdir)

    out_dir, ckpt_dir, drive_dir = tmp_path / "out", tmp_path / "ckpt", tmp_path / "drive"
    executed: list[str] = []
    fail_dual_short = True

    async def _run_short(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        del ckpt_d
        executed.append(job.job_id)
        if job.job_id == "brief-dual:short" and fail_dual_short:
            raise RuntimeError("transient Gate B failure")
        mp4 = out_d / "final.mp4"
        mp4.write_bytes(b"mp4-bytes")
        return JobExecutionOutcome(status="APPROVED", output_paths=(str(mp4),))

    async def _run_episode(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        del ckpt_d
        executed.append(job.job_id)
        mp4 = out_d / "episode.mp4"
        mp4.write_bytes(b"ep-bytes")
        return JobExecutionOutcome(status="APPROVED", output_paths=(str(mp4),))

    runner = StudioBatchRunner(
        run_short=_run_short,
        run_episode=_run_episode,
        concurrency_mode="1",
        max_workers=1,
        auto_approve_gate2=True,
    )
    first = asyncio.run(
        runner.run(
            briefs=discovered,
            format_mode="auto",
            also_short=True,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    )
    assert first.exit_code == 2
    assert first.manifest.approved_count == 2
    assert first.manifest.failed_count == 1

    # Remove local manifest so resume must hydrate from Drive mirror.
    (ckpt_dir / "batch_manifest.json").unlink()
    executed.clear()
    fail_dual_short = False
    second = asyncio.run(
        runner.run(
            briefs=discovered,
            format_mode="auto",
            also_short=True,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    )
    assert second.exit_code == 0
    assert second.manifest.skipped_resumed == 2
    assert executed == ["brief-dual:short"]

    # Mutating brief-short on disk invalidates its brief_sha256 and forces re-render.
    _write_brief(
        bdir, "b.json", "brief-short", target_format=VideoFormat.SHORT_ONLY, body_suffix=" v2"
    )
    discovered_v2 = discover_batch_briefs(briefs_dir=bdir)
    executed.clear()
    third = asyncio.run(
        runner.run(
            briefs=discovered_v2,
            format_mode="auto",
            also_short=True,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    )
    assert third.exit_code == 0
    assert third.manifest.skipped_resumed == 2
    assert executed == ["brief-short:short"]


# Test poisoned Drive manifests fail closed and out-of-root outputs re-render.
def test_batch_runner_rejects_poisoned_drive_manifest_and_escape_paths(tmp_path: Path) -> None:
    """Verify poisoned Drive manifests fail closed and out-of-root outputs never skip render."""
    bdir = tmp_path / "briefs"
    _write_brief(bdir, "a.json", "brief-a", target_format=VideoFormat.SHORT_ONLY)
    discovered = discover_batch_briefs(briefs_dir=bdir)

    out_dir, ckpt_dir, drive_dir = tmp_path / "out", tmp_path / "ckpt", tmp_path / "drive"
    drive_dir.mkdir(parents=True)
    # Extra field violates Pydantic extra='forbid' -> must fail closed.
    (drive_dir / "batch_manifest.json").write_text(
        json.dumps({"schema_version": "1.0", "poison": True}), encoding="utf-8"
    )

    async def _noop(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        del job, ckpt_d
        mp4 = out_d / "fresh.mp4"
        mp4.write_bytes(b"ok")
        return JobExecutionOutcome(status="APPROVED", output_paths=(str(mp4),))

    runner = StudioBatchRunner(
        run_short=_noop, run_episode=_noop, max_workers=1, auto_approve_gate2=True
    )
    with pytest.raises(ValueError, match=r"poisoned batch_manifest\.json"):
        asyncio.run(
            runner.run(
                briefs=discovered,
                format_mode="auto",
                also_short=False,
                output_dir=out_dir,
                checkpoint_dir=ckpt_dir,
                drive_checkpoint_dir=drive_dir,
            )
        )

    # Valid manifest pointing to a file OUTSIDE out_root/drive_root must NOT skip render.
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("not-an-output", encoding="utf-8")
    evil_manifest = {
        "schema_version": "1.0",
        "format_mode": "auto",
        "concurrency_mode": "1",
        "max_workers": 1,
        "auto_approve_gate2": True,
        "dry_run": False,
        "total_jobs": 1,
        "approved_count": 1,
        "awaiting_gate2_count": 0,
        "failed_count": 0,
        "pending_count": 0,
        "skipped_resumed": 0,
        "updated_at_utc": "2026-12-30T00:00:00Z",
        "jobs": [
            {
                "job_id": "brief-a:short",
                "brief_id": "brief-a",
                "brief_sha256": discovered[0].brief.brief_sha256,
                "kind": "short",
                "status": "APPROVED",
                "output_paths": [str(outside_file)],
                "resumed": False,
                "wall_seconds": 1.0,
                "updated_at_utc": "2026-12-30T00:00:00Z",
            }
        ],
    }
    (drive_dir / "batch_manifest.json").write_text(json.dumps(evil_manifest), encoding="utf-8")
    res = asyncio.run(
        runner.run(
            briefs=discovered,
            format_mode="auto",
            also_short=False,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    )
    assert res.exit_code == 0
    assert res.manifest.skipped_resumed == 0
    assert res.manifest.jobs[0].output_paths != (str(outside_file),)


# Test failure isolation (exit 2), --stop-on-error (exit 1), and budget halt.
def test_batch_runner_failure_isolation_stop_on_error_and_budget_halt(tmp_path: Path) -> None:
    """Verify exit 2 isolation, --stop-on-error exit 1, and BudgetExceededError halt."""
    bdir = tmp_path / "briefs"
    _write_brief(bdir, "a.json", "brief-1", target_format=VideoFormat.SHORT_ONLY)
    _write_brief(bdir, "b.json", "brief-2", target_format=VideoFormat.SHORT_ONLY)
    discovered = discover_batch_briefs(briefs_dir=bdir)

    async def _fail_first(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        del ckpt_d
        if job.brief.brief_id == "brief-1":
            raise RuntimeError("boom")
        mp4 = out_d / "ok.mp4"
        mp4.write_bytes(b"ok")
        return JobExecutionOutcome(status="APPROVED", output_paths=(str(mp4),))

    # 1. Default isolation: brief-2 still succeeds -> exit code 2.
    r_iso = StudioBatchRunner(
        run_short=_fail_first, run_episode=_fail_first, max_workers=1, stop_on_error=False
    )
    res_iso = asyncio.run(
        r_iso.run(
            briefs=discovered,
            format_mode="auto",
            also_short=False,
            output_dir=tmp_path / "out1",
            checkpoint_dir=tmp_path / "ck1",
        )
    )
    assert res_iso.exit_code == 2
    assert [j.status for j in res_iso.manifest.jobs] == ["FAILED", "APPROVED"]

    # 2. --stop-on-error: brief-2 remains PENDING -> exit code 1.
    r_stop = StudioBatchRunner(
        run_short=_fail_first, run_episode=_fail_first, max_workers=2, stop_on_error=True
    )
    res_stop = asyncio.run(
        r_stop.run(
            briefs=discovered,
            format_mode="auto",
            also_short=False,
            output_dir=tmp_path / "out2",
            checkpoint_dir=tmp_path / "ck2",
        )
    )
    assert res_stop.exit_code == 1
    assert [j.status for j in res_stop.manifest.jobs] == ["FAILED", "PENDING"]

    # 3. BudgetExceededError halts unconditionally even when stop_on_error=False -> exit code 1.
    async def _budget_first(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        del out_d, ckpt_d
        if job.brief.brief_id == "brief-1":
            raise BudgetExceededError("Hard cap reached")
        return JobExecutionOutcome(status="APPROVED", output_paths=())

    r_bud = StudioBatchRunner(
        run_short=_budget_first, run_episode=_budget_first, max_workers=1, stop_on_error=False
    )
    res_bud = asyncio.run(
        r_bud.run(
            briefs=discovered,
            format_mode="auto",
            also_short=False,
            output_dir=tmp_path / "out3",
            checkpoint_dir=tmp_path / "ck3",
        )
    )
    assert res_bud.exit_code == 1
    assert [j.status for j in res_bud.manifest.jobs] == ["FAILED", "PENDING"]


# Test --max-briefs cap, flat <= 2 concurrency overlap, and GPU audit telemetry.
def test_batch_runner_max_briefs_and_flat_concurrency_with_gpu_audit(tmp_path: Path) -> None:
    """Verify --max-briefs cap, flat <= 2 concurrency overlap, and GPU audit telemetry."""
    bdir = tmp_path / "briefs"
    _write_brief(bdir, "a.json", "brief-1", target_format=VideoFormat.SHORT_ONLY)
    _write_brief(bdir, "b.json", "brief-2", target_format=VideoFormat.SHORT_ONLY)
    _write_brief(bdir, "c.json", "brief-3", target_format=VideoFormat.SHORT_ONLY)
    discovered = discover_batch_briefs(briefs_dir=bdir)

    async def _fast(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        del ckpt_d
        mp4 = out_d / f"{job.brief.brief_id}.mp4"
        mp4.write_bytes(b"ok")
        return JobExecutionOutcome(status="APPROVED", output_paths=(str(mp4),))

    with pytest.raises(ValueError, match="--max-briefs"):
        StudioBatchRunner(run_short=_fast, run_episode=_fast, max_briefs=0)

    # --max-briefs 1 processes ONLY brief-1 and leaves brief-2 & brief-3 PENDING.

    r_cap = StudioBatchRunner(run_short=_fast, run_episode=_fast, max_workers=2, max_briefs=1)
    res_cap = asyncio.run(
        r_cap.run(
            briefs=discovered,
            format_mode="auto",
            also_short=False,
            output_dir=tmp_path / "out_cap",
            checkpoint_dir=tmp_path / "ck_cap",
        )
    )
    assert res_cap.exit_code == 0
    assert [j.status for j in res_cap.manifest.jobs] == ["APPROVED", "PENDING", "PENDING"]

    # Flat concurrency=2 overlaps shorts while GPU mutex serializes VRAM with 0 violations.
    # Use a 5ms poll interval and 150ms non-GPU overlap so CI I/O jitter cannot mask speedup.
    gpu_lock = GpuResourceLock(
        tmp_path / "gpu.lock", poll_interval_s=0.005, recorder=GpuLockRecorder()
    )
    active = 0
    observed_peak = 0

    async def _overlap_short(job: BatchJobSpec, out_d: Path, ckpt_d: Path) -> JobExecutionOutcome:
        nonlocal active, observed_peak
        del ckpt_d
        active += 1
        observed_peak = max(observed_peak, active)
        try:
            await asyncio.sleep(0.15)
            async with gpu_lock.acquire_async(f"short:{job.brief.brief_id}"):
                await asyncio.sleep(0.015)
            mp4 = out_d / "out.mp4"
            mp4.write_bytes(b"ok")
            return JobExecutionOutcome(status="APPROVED", output_paths=(str(mp4),))
        finally:
            active -= 1

    r_par = StudioBatchRunner(
        run_short=_overlap_short,
        run_episode=_fast,
        concurrency_mode="2",
        max_workers=2,
        gpu_lock=gpu_lock,
    )
    res_par = asyncio.run(
        r_par.run(
            briefs=discovered[:2],
            format_mode="auto",
            also_short=False,
            output_dir=tmp_path / "out_par",
            checkpoint_dir=tmp_path / "ck_par",
        )
    )
    assert res_par.exit_code == 0
    assert observed_peak == 2
    assert res_par.audit.peak_active_workers == 2
    assert res_par.audit.gpu_lock_acquisitions == 2
    # Confirm zero cross-worker GPU mutex overlaps and real wall-time speedup.
    assert res_par.audit.gpu_overlap_violations == 0
    assert res_par.audit.overlap_speedup_ratio > 1.1


# Ratchet test: every _build_studio_orchestrator call in CLI/episode/batch runners passes gpu_lock.
def test_pr54_all_orchestrator_call_sites_forward_gpu_lock() -> None:
    """Ensure every production `_build_studio_orchestrator(...)` call passes `gpu_lock=`."""
    import ast

    adapters_dir = Path(__file__).resolve().parent
    targets = (
        adapters_dir / "studio_cli_runner.py",
        adapters_dir / "episode_orchestrator.py",
        adapters_dir / "batch_runner.py",
    )
    checked = 0
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_build_studio_orchestrator"
            ):
                checked += 1
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                assert "gpu_lock" in kw_names, f"{path.name}:{node.lineno} missing gpu_lock="
    assert checked >= 9


# Verify FIFO brief JSON fails instantly via O_NONBLOCK and dry-run-studio validates FUSE path.
def test_pr54_fifo_brief_rejected_instantly_and_dry_run_validates_fuse_lock(
    tmp_path: Path,
) -> None:
    """Confirm FIFO brief fails non-blocking and dry-run-studio rejects Drive FUSE lock paths."""
    import argparse
    import os
    import sys
    import time

    from src.adapters.studio_cli_runner import resolve_studio_gpu_lock

    if sys.platform != "win32" and hasattr(os, "mkfifo"):
        bdir = tmp_path / "fifo_briefs"
        bdir.mkdir()
        fifo = bdir / "pipe.json"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        with pytest.raises(ValueError, match=r"non-regular|Rejected"):
            discover_batch_briefs(briefs_dir=bdir)
        assert (time.monotonic() - t0) < 0.5
    else:
        # On Windows without POSIX FIFOs, a directory matching *.json fails closed immediately.
        bdir = tmp_path / "dir_briefs"
        bdir.mkdir()
        (bdir / "not_a_file.json").mkdir()
        t0 = time.monotonic()
        with pytest.raises(ValueError, match=r"non-regular|Rejected"):
            discover_batch_briefs(briefs_dir=bdir)
        assert (time.monotonic() - t0) < 0.5

    # Explicit Drive FUSE --gpu-lock-path must fail closed even in --dry-run-studio mode.
    ns = argparse.Namespace(dry_run_studio=True, gpu_lock_path="/content/drive/MyDrive/x.lock")
    with pytest.raises(ValueError, match="Drive FUSE"):
        resolve_studio_gpu_lock(ns)
