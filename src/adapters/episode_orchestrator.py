"""Resumable multi-chapter episode orchestrator and CLI runner (`episode_orchestrator.py`).

Layers `EpisodePlanner` -> per-chapter `StudioGraphOrchestrator` (unchanged!) ->
`FfmpegEpisodeAssembler` with crash-safe per-chapter checkpointing and optional
Google Drive mirroring so Colab disconnects resume cleanly from the next chapter.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError

from src.adapters.agent_runtime import DefaultStudioChatTransport
from src.adapters.agents import AgentRunContext
from src.adapters.agents.episode_planner import run_episode_planner
from src.adapters.ffmpeg_episode_assembler import FfmpegEpisodeAssembler
from src.adapters.ffmpeg_media_finalizer import atomic_write_text, probe_wav_duration_seconds
from src.adapters.ffmpeg_postprod import (
    VALID_MICRO_SFX_KINDS,
    MicroSfxKind,
    VideoDeliveryConfig,
)
from src.adapters.gpu_resource_lock import (
    GpuLockRecorder,
    GpuResourceLock,
    build_concurrency_audit,
    resolve_concurrency,
    write_concurrency_audit,
)
from src.adapters.sqlite_repository import SqliteRepository
from src.curation.exceptions import BudgetExceededError
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.episode_models import (
    ChapterArtifact,
    ChapterBrief,
    EpisodeConfig,
    EpisodeManifest,
    EpisodePlan,
    EpisodeStyleSheet,
    build_chapter_synthesis_brief,
)
from src.studio.exceptions import StudioError
from src.studio.model_routing import NodeRole, get_model_routing_profile
from src.studio.models import AspectProfile

_logger = logging.getLogger(__name__)

type PlanEpisodeFn = Callable[[SynthesisBrief, EpisodeConfig], Awaitable[EpisodePlan]]
type RenderChapterFn = Callable[
    [SynthesisBrief, EpisodePlan, ChapterBrief, Path], Awaitable[ChapterArtifact]
]
type AssembleEpisodeFn = Callable[
    [EpisodePlan, Sequence[ChapterArtifact], Path], Awaitable[EpisodeManifest]
]


# Compute cumulative [start, end] fraction within [0, 1] for one chapter's progress bar.
def compute_episode_progress_range(
    plan: EpisodePlan,
    chapter: ChapterBrief,
) -> tuple[float, float]:
    """Compute `[start, end]` in `[0.0, 1.0]` for `chapter` across `plan.chapters`.

    Args:
        plan: Parent validated `EpisodePlan` containing all ordered chapters.
        chapter: Target `ChapterBrief` inside `plan.chapters`.

    Returns:
        Normalized `(start, end)` progress range summing cleanly from `0.0` to `1.0`.
    """
    ordered = sorted(plan.chapters, key=lambda c: c.chapter_index)
    total_target = sum(float(c.target_duration_seconds) for c in ordered)
    if total_target <= 0.0:
        return (0.0, 1.0)
    cum = 0.0
    for idx, ch in enumerate(ordered):
        dur = float(ch.target_duration_seconds)
        start_frac = round(cum / total_target, 6)
        cum += dur
        end_frac = 1.0 if idx == len(ordered) - 1 else round(cum / total_target, 6)
        if ch.chapter_index == chapter.chapter_index or ch.chapter_id == chapter.chapter_id:
            return (max(0.0, start_frac), min(1.0, max(start_frac + 1e-4, end_frac)))
    return (0.0, 1.0)


# Copy a file safely when source and destination differ (tolerates re-runs cleanly).
def _copy_if_distinct(src: Path, dst: Path) -> Path:
    """Copy `src` to `dst` unless both resolve to the same filesystem path."""
    # Ensure target parent exists before preserving timestamps via copy2.
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != dst.resolve():
        shutil.copy2(src, dst)
    return dst


# Probe actual MP4 duration via ffprobe for exact xfade offset alignment.
def _probe_mp4_duration(mp4_path: Path, fallback_seconds: float) -> float:
    """Return `ffprobe` format duration for `mp4_path`, falling back safely if unavailable."""
    # Query exact muxed container duration without shell interpolation.
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(mp4_path),
            ],
            shell=False,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0:
            val = float(proc.stdout.strip())
            if val > 0.0:
                return round(val, 4)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return round(float(fallback_seconds), 4)


# Load a valid approved chapter checkpoint if all referenced files exist on disk.
def _load_approved_chapter_checkpoint(ch_dir: Path) -> ChapterArtifact | None:
    """Return checkpointed `ChapterArtifact` when approved and all media files exist."""
    meta_path = ch_dir / "chapter_artifact.json"
    # Missing chapter metadata indicates this chapter has not completed yet.
    if not meta_path.is_file():
        return None
    try:
        art = ChapterArtifact.model_validate_json(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None
    if not art.gate_a_passed or art.gate_b_verdict != "APPROVE":
        return None
    # Verify video, audio, and subtitle files are all present and non-empty on disk.
    required = (Path(art.raw_video_path), Path(art.raw_audio_path), Path(art.subtitle_path))
    if any(not p.is_file() or p.stat().st_size <= 0 for p in required):
        return None
    return art


# Hydrate a missing local chapter checkpoint from persistent Drive storage if present.
def _hydrate_chapter_from_drive(
    ch_dir: Path,
    drive_ch_dir: Path,
) -> ChapterArtifact | None:
    """Copy a previously approved chapter checkpoint from Drive to local disk and rebase paths."""
    drive_meta = drive_ch_dir / "chapter_artifact.json"
    if not drive_meta.is_file():
        return None
    try:
        raw = ChapterArtifact.model_validate_json(drive_meta.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None
    # Ignore unapproved Drive checkpoints so failed chapters always re-run cleanly.
    if not raw.gate_a_passed or raw.gate_b_verdict != "APPROVE":
        return None
    # Copy canonical chapter media files to local disk so FFmpeg runs off local NVMe.
    ch_dir.mkdir(parents=True, exist_ok=True)
    local_map: dict[str, str] = {}
    for field_name, fname in (
        ("raw_video_path", "chapter.mp4"),
        ("raw_audio_path", "voice.wav"),
        ("subtitle_path", "captions.srt"),
    ):
        src_file = drive_ch_dir / fname
        if not src_file.is_file() or src_file.stat().st_size <= 0:
            return None
        local_map[field_name] = str(_copy_if_distinct(src_file, ch_dir / fname))
    sheet_src = drive_ch_dir / "contact_sheet.png"
    local_sheet = (
        str(_copy_if_distinct(sheet_src, ch_dir / "contact_sheet.png"))
        if sheet_src.is_file()
        else ""
    )
    rebased = raw.model_copy(update={**local_map, "contact_sheet_path": local_sheet})
    atomic_write_text(ch_dir / "chapter_artifact.json", ch_dir, rebased.model_dump_json(indent=2))
    return rebased


# Stage self-contained chapter media inside ch_dir and optionally mirror to Drive.
def _persist_chapter_checkpoint(
    artifact: ChapterArtifact,
    ch_dir: Path,
    drive_ch_dir: Path | None,
) -> ChapterArtifact:
    """Copy chapter media into `ch_dir`, persist metadata atomically, and mirror to Drive."""
    ch_dir.mkdir(parents=True, exist_ok=True)
    staged_vid = _copy_if_distinct(Path(artifact.raw_video_path), ch_dir / "chapter.mp4")
    staged_aud = _copy_if_distinct(Path(artifact.raw_audio_path), ch_dir / "voice.wav")
    staged_srt = _copy_if_distinct(Path(artifact.subtitle_path), ch_dir / "captions.srt")
    staged_sheet = ""
    if artifact.contact_sheet_path and Path(artifact.contact_sheet_path).is_file():
        staged_sheet = str(
            _copy_if_distinct(Path(artifact.contact_sheet_path), ch_dir / "contact_sheet.png")
        )
    # Rewrite paths to self-contained checkpoint files independent of temp work dirs.
    staged = artifact.model_copy(
        update={
            "raw_video_path": str(staged_vid),
            "raw_audio_path": str(staged_aud),
            "subtitle_path": str(staged_srt),
            "contact_sheet_path": staged_sheet,
        }
    )
    atomic_write_text(ch_dir / "chapter_artifact.json", ch_dir, staged.model_dump_json(indent=2))
    # Mirror approved chapter immediately to Drive so runtime disconnects lose zero work.
    if drive_ch_dir is not None:
        drive_ch_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("chapter.mp4", "voice.wav", "captions.srt", "chapter_artifact.json"):
            src_f = ch_dir / fname
            if src_f.is_file():
                _copy_if_distinct(src_f, drive_ch_dir / fname)
        if staged_sheet and Path(staged_sheet).is_file():
            _copy_if_distinct(Path(staged_sheet), drive_ch_dir / "contact_sheet.png")
    return staged


# Single-threaded asyncio reserve/reconcile tracker capping cross-chapter broll_hero <= 2.
class SharedEpisodeQuota:
    """Track episode-wide `broll_hero` reservations safely across concurrent chapters."""

    def __init__(self, *, max_broll_hero: int = 2, initial_used: int = 0) -> None:
        """Initialize quota with hard cap and already-consumed count from resumed chapters."""
        self._max = max(0, int(max_broll_hero))
        self._used = max(0, int(initial_used))
        self._reserved = 0

    def reserve(self) -> int:
        """Reserve at most 1 `broll_hero` slot synchronously before starting a chapter."""
        if self._used + self._reserved < self._max:
            self._reserved += 1
            return 1
        return 0

    def reconcile(self, reserved: int, actual_used: int) -> None:
        """Release `reserved` slots and commit `actual_used` slots on chapter finish/failure."""
        self._reserved = max(0, self._reserved - max(0, int(reserved)))
        self._used = min(self._max, self._used + max(0, int(actual_used)))


# Resumable multi-chapter episode orchestrator layered cleanly above StudioGraphOrchestrator.
class EpisodeOrchestrator:
    """Plan, checkpoint-render per chapter, and assemble a cohesive 3-5 min episode."""

    def __init__(
        self,
        *,
        plan_episode: PlanEpisodeFn,
        render_chapter: RenderChapterFn,
        assemble_episode: AssembleEpisodeFn,
        chapter_concurrency: int = 1,
        gpu_lock: GpuResourceLock | None = None,
        concurrency_mode: str = "1",
    ) -> None:
        """Initialize the orchestrator with injectable hooks and bounded concurrency cap."""
        if (
            isinstance(chapter_concurrency, bool)
            or not isinstance(chapter_concurrency, int)
            or not (1 <= chapter_concurrency <= 2)
        ):
            raise ValueError(f"chapter_concurrency must be 1 or 2, got {chapter_concurrency!r}.")
        # Store injected async collaborators and bounded concurrency configuration.
        self._plan_episode = plan_episode
        self._render_chapter = render_chapter
        self._assemble_episode = assemble_episode
        self._chapter_concurrency = chapter_concurrency
        self._gpu_lock = gpu_lock
        self._concurrency_mode = concurrency_mode

    async def run(
        self,
        *,
        source_brief: SynthesisBrief,
        config: EpisodeConfig,
        output_dir: Path,
        checkpoint_dir: Path,
        drive_checkpoint_dir: Path | None = None,
    ) -> EpisodeManifest:
        """Execute or resume a full multi-chapter episode with per-chapter checkpointing.

        Args:
            source_brief: Verified Context A `SynthesisBrief` for the full source article.
            config: Target `EpisodeConfig` (duration, aspect, palette, style, locale).
            output_dir: Local directory receiving the final stitched episode MP4 & manifest.
            checkpoint_dir: Local checkpoint root storing `episode_plan.json` and `chapters/`.
            drive_checkpoint_dir: Optional persistent Drive mirror for crash-safe recovery.

        Returns:
            Validated `EpisodeManifest` after assembling all approved chapters.

        Raises:
            StudioError: If any chapter fails Gate A/B approval.
        """
        ckpt_root = checkpoint_dir.resolve()
        out_root = output_dir.resolve()
        drive_root = drive_checkpoint_dir.resolve() if drive_checkpoint_dir is not None else None
        ckpt_root.mkdir(parents=True, exist_ok=True)
        out_root.mkdir(parents=True, exist_ok=True)

        # 1. Load checkpointed EpisodePlan on resume, else plan once and persist atomically.
        plan_path = ckpt_root / "episode_plan.json"
        if not plan_path.is_file() and drive_root is not None:
            drive_plan = drive_root / "episode_plan.json"
            if drive_plan.is_file():
                _copy_if_distinct(drive_plan, plan_path)
        if plan_path.is_file():
            plan = EpisodePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
            _logger.info("Resuming episode %s from checkpointed EpisodePlan.", plan.episode_id)
        else:
            plan = await self._plan_episode(source_brief, config)
            atomic_write_text(plan_path, ckpt_root, plan.model_dump_json(indent=2))
            if drive_root is not None:
                _copy_if_distinct(plan_path, drive_root / "episode_plan.json")

        # 2. Pre-hydrate all approved chapter checkpoints before launching pending chapters.
        run_start_mono_ns = time.monotonic_ns()
        run_start_s = time.monotonic()
        approved: list[ChapterArtifact] = []
        pending_jobs: list[tuple[ChapterBrief, Path, Path | None]] = []
        for chapter in plan.chapters:
            slug = f"ch_{chapter.chapter_index:02d}"
            ch_dir = ckpt_root / "chapters" / slug
            drive_ch_dir = (drive_root / "chapters" / slug) if drive_root is not None else None
            existing = _load_approved_chapter_checkpoint(ch_dir)
            if existing is None and drive_ch_dir is not None:
                existing = await asyncio.to_thread(
                    _hydrate_chapter_from_drive, ch_dir, drive_ch_dir
                )
            if existing is not None:
                _logger.info(
                    "Resuming episode %s: skipping already-approved Chapter %d (%s).",
                    plan.episode_id,
                    chapter.chapter_index,
                    chapter.chapter_id,
                )
                approved.append(existing)
            else:
                pending_jobs.append((chapter, ch_dir, drive_ch_dir))

        # Run unapproved chapters under bounded semaphore; persist each passing sibling cleanly.
        sem = asyncio.Semaphore(self._chapter_concurrency)
        active_workers = 0
        peak_active_workers = 0
        sum_worker_wall_s = 0.0
        stop_scheduling = False

        async def _run_chapter_job(
            chapter: ChapterBrief, ch_dir: Path, drive_ch_dir: Path | None
        ) -> ChapterArtifact | None:
            nonlocal active_workers, peak_active_workers, sum_worker_wall_s, stop_scheduling
            async with sem:
                # Skip unstarted chapters after an earlier failure (in-flight sibling finishes).
                if stop_scheduling:
                    return None
                active_workers += 1
                peak_active_workers = max(peak_active_workers, active_workers)
                t0 = time.monotonic()
                try:
                    _logger.info(
                        "Rendering episode %s Chapter %d/%d (%s, target=%.0fs).",
                        plan.episode_id,
                        chapter.chapter_index,
                        len(plan.chapters),
                        chapter.chapter_id,
                        chapter.target_duration_seconds,
                    )
                    artifact = await self._render_chapter(source_brief, plan, chapter, ch_dir)
                    if not artifact.gate_a_passed or artifact.gate_b_verdict != "APPROVE":
                        raise StudioError(
                            f"Chapter {chapter.chapter_index} ({chapter.chapter_id}) failed QA "
                            f"(gate_a={artifact.gate_a_passed}, gate_b={artifact.gate_b_verdict})."
                        )
                    return await asyncio.to_thread(
                        _persist_chapter_checkpoint, artifact, ch_dir, drive_ch_dir
                    )
                except BaseException:
                    stop_scheduling = True
                    raise
                finally:
                    sum_worker_wall_s += max(0.0, time.monotonic() - t0)
                    active_workers -= 1

        if pending_jobs:
            raw_results = await asyncio.gather(
                *[_run_chapter_job(ch, cd, dd) for ch, cd, dd in pending_jobs],
                return_exceptions=True,
            )
            errors: list[BaseException] = []
            for res in raw_results:
                if isinstance(res, BaseException):
                    errors.append(res)
                elif res is not None:
                    approved.append(res)
            if errors:
                for exc in errors:
                    if isinstance(exc, BudgetExceededError):
                        raise exc
                raise errors[0]

        # Sort strictly by chapter_index so xfade, SRT offsets, and manifests stay deterministic.
        approved.sort(key=lambda a: a.chapter_index)

        # 3. Assemble all approved chapters with xfade, single continuous BGM, and loudnorm.
        manifest = await self._assemble_episode(plan, approved, out_root)
        manifest_json = manifest.model_dump_json(indent=2)
        atomic_write_text(out_root / "episode_manifest.json", out_root, manifest_json)
        atomic_write_text(ckpt_root / "episode_manifest.json", ckpt_root, manifest_json)
        audit = build_concurrency_audit(
            concurrency_mode=self._concurrency_mode,
            max_workers=self._chapter_concurrency,
            gpu_lock=self._gpu_lock,
            since_mono_ns=run_start_mono_ns,
            peak_active_workers=peak_active_workers,
            sum_worker_wall_seconds=sum_worker_wall_s,
            total_wall_seconds=max(0.0, time.monotonic() - run_start_s),
        )
        write_concurrency_audit(out_root / "concurrency_audit.json", audit)
        write_concurrency_audit(ckpt_root / "concurrency_audit.json", audit)
        # Mirror final mastered MP4, continuous SRT, manifest, and audit to persistent Drive.
        if drive_root is not None:
            final_drive = drive_root / "final"
            final_drive.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(
                _copy_if_distinct,
                Path(manifest.final_mp4_path),
                final_drive / f"{plan.episode_id}.mp4",
            )
            await asyncio.to_thread(
                _copy_if_distinct,
                Path(manifest.subtitle_path),
                final_drive / f"{plan.episode_id}.srt",
            )
            await asyncio.to_thread(
                _copy_if_distinct,
                out_root / "episode_manifest.json",
                final_drive / "episode_manifest.json",
            )
            await asyncio.to_thread(
                _copy_if_distinct,
                out_root / "concurrency_audit.json",
                final_drive / "concurrency_audit.json",
            )
        return manifest


# Build a deterministic dry-run EpisodePlan for offline CLI testing with zero APIs.
def _build_dry_run_episode_plan(brief: SynthesisBrief, config: EpisodeConfig) -> EpisodePlan:
    """Synthesize a deterministic 4-chapter `EpisodePlan` for `--dry-run-studio`."""
    # Split target episode duration evenly across 4 distinct dry-run chapters.
    per_ch = round(float(config.target_total_seconds) / 4.0, 1)
    titles = (
        "Core Bottleneck and Motivation",
        "System Architecture Decomposition",
        "Data Movement and Runtime Mechanics",
        "Measured Benchmarks and Takeaways",
    )
    chapters = tuple(
        ChapterBrief(
            chapter_id=f"ch{idx:02d}_dry",
            chapter_index=idx,
            title=titles[idx - 1],
            target_duration_seconds=per_ch,
            source_excerpt=brief.merged_source_markdown[:300],
            key_points=(f"Primary concept {idx}", f"Secondary tradeoff {idx}"),
            transition_from_prev="" if idx == 1 else f"Continuing from chapter {idx - 1}.",
            transition_to_next="" if idx == 4 else f"Next we unpack chapter {idx + 1}.",
            recommended_visual_style=config.visual_style,
        )
        for idx in range(1, 5)
    )
    style_sheet = EpisodeStyleSheet(
        palette_name=config.palette_name,
        aspect_profile=config.aspect_profile,
        locale=config.locale,
        voice_id=config.voice_id,
        attribution_footer=" | ".join(brief.cc_by_attribution_lines),
        preserved_tech_terms=brief.preserved_tech_terms,
        art_direction_seed="Clean ceramic architectural hardware blocks with blue lighting",
    )
    return EpisodePlan(
        episode_id=f"{brief.brief_id[:40].lower()}-ep",
        title=f"Episode: {brief.brief_id}",
        target_total_seconds=config.target_total_seconds,
        style_sheet=style_sheet,
        chapters=chapters,
    )


# CLI entrypoint for `lucidia_tool.py studio-draft --mode episode --target-minutes N`.
async def run_studio_episode(
    args: argparse.Namespace,
    repo: SqliteRepository,
    *,
    gpu_lock: GpuResourceLock | None = None,
    emit_stdout: bool = True,
) -> EpisodeManifest:
    """Run a resumable multi-chapter episode from CLI `studio-draft --mode episode`.

    Args:
        args: Parsed CLI namespace carrying `--target-minutes`, `--aspect`, `--style`, etc.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.

    Returns:
        Completed `EpisodeManifest` after assembling all approved chapters.
    """
    # Import studio_cli_runner helpers lazily to keep module coupling clean and one-way.
    from src.adapters.studio_cli_runner import (
        _build_studio_orchestrator,
        _close_orchestrator_resources,
        _load_verified_brief,
        _make_chat_transport,
        _open_artifact_store,
        _open_session_service,
        _resolve_aspect_profile,
        check_agy_cli_preflight,
        resolve_studio_gpu_lock,
        resolve_studio_profile,
        resolve_visual_style,
    )
    from src.studio.graph import load_session_state

    brief = _load_verified_brief(Path(args.brief_json))
    target_minutes = float(getattr(args, "target_minutes", 4.0))
    target_total_s = round(target_minutes * 60.0, 1)
    # Enforce 3-6 minute episode bounds matching EpisodeConfig validation.
    if not (180.0 <= target_total_s <= 360.0):
        raise StudioError(
            f"--target-minutes must map to 180..360s (3..6 minutes), got {target_minutes!r}."
        )
    style = resolve_visual_style(args.style)
    aspect = (
        _resolve_aspect_profile(getattr(args, "aspect", "auto")) or AspectProfile.LANDSCAPE_16X9
    )
    raw_palette = str(getattr(args, "palette", None) or "editorial_light").strip()
    palette: Literal["editorial_light", "studio_dark"] = (
        "studio_dark" if raw_palette == "studio_dark" else "editorial_light"
    )
    config = EpisodeConfig(
        target_total_seconds=target_total_s,
        aspect_profile=aspect,
        visual_style=style,
        palette_name=palette,
        locale=brief.target_locales[0],
    )
    routing = get_model_routing_profile(resolve_studio_profile(args.profile))
    if not args.dry_run_studio:
        check_agy_cli_preflight(routing)
    out_dir = Path(args.output_dir).resolve()
    raw_ckpt = getattr(args, "episode_checkpoint_dir", None)
    ckpt_dir = Path(raw_ckpt).resolve() if raw_ckpt else (out_dir / "episode_checkpoint")
    raw_drive = getattr(args, "drive_checkpoint_dir", None)
    drive_dir = Path(raw_drive).resolve() if raw_drive else None
    conc_mode = str(getattr(args, "concurrency", "auto") or "auto").strip().lower()
    chapter_concurrency = resolve_concurrency(conc_mode, dry_run=bool(args.dry_run_studio))
    active_gpu_lock = gpu_lock or resolve_studio_gpu_lock(args, recorder=GpuLockRecorder())
    chat_transport: DefaultStudioChatTransport | None = _make_chat_transport(
        args, gpu_lock=active_gpu_lock
    )
    # Share ONE ArtifactStorePort across all chapters so Track C Media RAG reuses assets.
    if args.dry_run_studio:
        from src.adapters.fakes.fake_studio_ports import FakeArtifactStorePort

        shared_art_store: Any = FakeArtifactStorePort()
    else:
        raw_art_dir = getattr(args, "artifacts_dir", None) or str(out_dir / "artifacts")
        shared_art_store = _open_artifact_store(Path(str(raw_art_dir)).resolve())

    # Planner hook delegates to episode_planner and flushes Ollama VRAM afterward.
    async def _plan_fn(src_brief: SynthesisBrief, ep_cfg: EpisodeConfig) -> EpisodePlan:
        """Invoke `episode_planner` (or deterministic dry-run plan) and flush VRAM."""
        if args.dry_run_studio:
            return _build_dry_run_episode_plan(src_brief, ep_cfg)
        endpoint = routing.resolve(NodeRole.BLUEPRINT_ARCHITECT)
        ctx = AgentRunContext(
            transport=chat_transport,
            storage=repo,
            framework_name=getattr(args, "agent_framework", None) or "google_adk",
        )
        try:
            return await run_episode_planner(
                brief=src_brief, config=ep_cfg, endpoint=endpoint, ctx=ctx
            )
        finally:
            if chat_transport is not None:
                await chat_transport.flush_active_ollama_model()

    # Seed broll_hero quota from local + Drive chapter checkpoints (survives VM restarts).
    seen_ch: dict[str, int] = {}
    for root_dir in (ckpt_dir, drive_dir):
        ch_root = (root_dir / "chapters") if root_dir is not None else None
        if ch_root is not None and ch_root.is_dir():
            for ch_sub in sorted(ch_root.iterdir()):
                if ch_sub.name not in seen_ch:
                    prev_ckpt = _load_approved_chapter_checkpoint(ch_sub)
                    if prev_ckpt is not None:
                        seen_ch[ch_sub.name] = int(prev_ckpt.broll_hero_count)
    quota = SharedEpisodeQuota(max_broll_hero=2, initial_used=sum(seen_ch.values()))

    # Chapter hook executes unchanged StudioGraphOrchestrator with skip_final_master=True.
    async def _render_chapter_fn(
        src_brief: SynthesisBrief,
        plan: EpisodePlan,
        chapter: ChapterBrief,
        ch_dir: Path,
    ) -> ChapterArtifact:
        """Run `StudioGraphOrchestrator` on one chapter with `skip_final_master=True`."""
        ch_brief = build_chapter_synthesis_brief(src_brief, plan, chapter)
        ep_progress_range = compute_episode_progress_range(plan, chapter)
        ch_work = ch_dir / "work"
        ch_work.mkdir(parents=True, exist_ok=True)
        # Reserve cross-chapter broll_hero slot atomically via SharedEpisodeQuota (<= 2 total).
        reserved_broll = quota.reserve()
        quota_reconciled = False
        chapter_args = argparse.Namespace(**{**vars(args), "_remaining_broll_hero": reserved_broll})
        # Keep ADK SQLite session DB strictly on local disk inside chapter work dir.
        svc = _open_session_service(ch_work / "adk_sessions.db")
        draft_orch: Any = None
        resume_orch: Any = None
        try:
            draft_orch = _build_studio_orchestrator(
                chapter_args,
                repo,
                audio_dir=str(ch_work / "audio"),
                session_service=svc,
                chat_transport=chat_transport,
                artifact_store=shared_art_store,
                enable_default_soundscape=False,
                skip_final_master=True,
                episode_progress_range=ep_progress_range,
                gpu_lock=active_gpu_lock,
            )
            draft = await draft_orch.start(
                brief=ch_brief,
                reviews_dir=ch_work / "reviews",
                visual_style=chapter.recommended_visual_style,
                aspect_profile=plan.style_sheet.aspect_profile,
                output_dir=str(ch_work / "renders"),
                billing_month=args.billing_month,
            )
            if draft.status.value != "AWAITING_HITL_GATE2" or draft.pending_interrupt is None:
                raise StudioError(
                    f"Chapter {chapter.chapter_index} unexpected draft status: {draft.status.value}"
                )
            state = await load_session_state(svc, draft.session_id) if args.dry_run_studio else None
            resume_orch = _build_studio_orchestrator(
                chapter_args,
                repo,
                state=state,
                audio_dir=str(ch_work / "audio"),
                session_service=svc,
                chat_transport=chat_transport,
                artifact_store=shared_art_store,
                enable_default_soundscape=False,
                skip_final_master=True,
                episode_progress_range=ep_progress_range,
                gpu_lock=active_gpu_lock,
            )
            render = await resume_orch.resume(
                session_id=draft.session_id,
                interrupt_id=draft.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        except BaseException:
            quota.reconcile(reserved_broll, 0)
            quota_reconciled = True
            raise
        finally:
            await _close_orchestrator_resources(draft_orch)
            await _close_orchestrator_resources(resume_orch)

        locale = plan.style_sheet.locale
        loc_res = render.locale_results.get(locale)
        if render.status.value != "COMPLETED" or loc_res is None or loc_res.status != "APPROVED":
            if not quota_reconciled:
                quota.reconcile(reserved_broll, 0)
            raise StudioError(
                f"Chapter {chapter.chapter_index} ({chapter.chapter_id}) failed render: "
                f"status={render.status.value}"
            )
        # Extract chapter Media RAG and broll_hero counters from the enriching renderer.
        last_enr = getattr(getattr(resume_orch, "_renderer_port", None), "last_enrichment", None)
        ch_rag_hits = int(getattr(last_enr, "media_rag_hits", 0)) if last_enr is not None else 0
        ch_rag_misses = int(getattr(last_enr, "media_rag_misses", 0)) if last_enr is not None else 0
        ch_broll_used = len(getattr(last_enr, "video_results", ())) if last_enr is not None else 0
        quota.reconcile(reserved_broll, ch_broll_used)
        if args.dry_run_studio:
            # Materialize placeholder non-empty dry-run files for hermetic CLI testing.
            v_p = atomic_write_text(ch_work / "dry.mp4", ch_work, "dry-mp4")
            a_p = atomic_write_text(ch_work / "dry.wav", ch_work, "dry-wav")
            s_p = atomic_write_text(
                ch_work / "dry.srt",
                ch_work,
                f"1\n00:00:00,200 --> 00:00:04,000\nChapter {chapter.chapter_index}\n",
            )
            return ChapterArtifact(
                chapter_id=chapter.chapter_id,
                chapter_index=chapter.chapter_index,
                raw_video_path=str(v_p),
                raw_audio_path=str(a_p),
                subtitle_path=str(s_p),
                duration_seconds=float(chapter.target_duration_seconds),
                gate_a_passed=True,
                gate_b_verdict="APPROVE",
                cost_usd=0.0,
                media_rag_hits=ch_rag_hits,
                media_rag_misses=ch_rag_misses,
                broll_hero_count=ch_broll_used,
            )

        art = loc_res.artifact
        if art is None or not art.final_mp4_path or not loc_res.audio_path:
            raise StudioError(f"Chapter {chapter.chapter_index} missing final MP4 or audio path.")
        mp4_path = Path(art.final_mp4_path)
        srt_path = mp4_path.parent / "captions.srt"
        # Fallback to empty SRT file if alignment yielded zero subtitle cues.
        if not srt_path.is_file():
            srt_path = atomic_write_text(ch_work / "captions.srt", ch_work, "")
        fallback_dur = max(
            float(loc_res.alignment.total_duration_seconds) if loc_res.alignment else 1.0,
            probe_wav_duration_seconds(loc_res.audio_path) or 0.0,
        )
        exact_dur = _probe_mp4_duration(mp4_path, fallback_dur)
        return ChapterArtifact(
            chapter_id=chapter.chapter_id,
            chapter_index=chapter.chapter_index,
            raw_video_path=str(mp4_path),
            raw_audio_path=str(loc_res.audio_path),
            subtitle_path=str(srt_path),
            contact_sheet_path=str(art.contact_sheet_path or ""),
            duration_seconds=exact_dur,
            gate_a_passed=True,
            gate_b_verdict="APPROVE",
            cost_usd=0.0,
            media_rag_hits=ch_rag_hits,
            media_rag_misses=ch_rag_misses,
            broll_hero_count=ch_broll_used,
        )

    # Assembly hook stitches approved chapters via single-pass FFmpeg mastering.
    async def _assemble_fn(
        plan: EpisodePlan,
        artifacts: Sequence[ChapterArtifact],
        assemble_out: Path,
    ) -> EpisodeManifest:
        """Assemble chapters with FFmpeg (or dry-run stub when `--dry-run-studio` is set)."""
        if args.dry_run_studio:
            mp4 = atomic_write_text(assemble_out / f"{plan.episode_id}.mp4", assemble_out, "dry")
            srt = atomic_write_text(assemble_out / f"{plan.episode_id}.srt", assemble_out, "1\n")
            return EpisodeManifest(
                episode_id=plan.episode_id,
                title=plan.title,
                final_mp4_path=str(mp4),
                subtitle_path=str(srt),
                duration_seconds=sum(float(a.duration_seconds) for a in artifacts),
                chapters=tuple(artifacts),
                blackdetect_count=0,
                silencedetect_count=0,
                total_cost_usd=0.0,
                media_rag_hits=sum(int(a.media_rag_hits) for a in artifacts),
                media_rag_misses=sum(int(a.media_rag_misses) for a in artifacts),
            )
        delivery_cfg = VideoDeliveryConfig(
            burn_captions=bool(getattr(args, "burn_captions", False)),
            encoding_profile=getattr(args, "encoding_profile", "standard") or "standard",
        )
        raw_vol = getattr(args, "bgm_volume_db", None)
        bgm_vol = -14.0 if raw_vol is None else float(raw_vol)
        raw_accent = str(getattr(args, "accent_sfx", None) or "lock_on_ping").strip()
        if raw_accent not in VALID_MICRO_SFX_KINDS:
            raise StudioError(f"Unsupported --accent-sfx value: {raw_accent!r}")
        return await FfmpegEpisodeAssembler(
            bgm_volume_db=bgm_vol,
            delivery_config=delivery_cfg,
            chapter_sfx_kind=cast(MicroSfxKind, raw_accent),
        ).assemble(plan, artifacts, assemble_out)

    orchestrator = EpisodeOrchestrator(
        plan_episode=_plan_fn,
        render_chapter=_render_chapter_fn,
        assemble_episode=_assemble_fn,
        chapter_concurrency=chapter_concurrency,
        gpu_lock=active_gpu_lock,
        concurrency_mode=conc_mode,
    )
    try:
        manifest = await orchestrator.run(
            source_brief=brief,
            config=config,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    finally:
        # Flush active Ollama model once at episode end without masking primary failures.
        if chat_transport is not None:
            try:
                await chat_transport.flush_active_ollama_model()
            except StudioError as err:
                _logger.warning("Ignoring Ollama flush error during episode cleanup: %s", err)
    _logger.info(
        "Episode %s complete: media_rag_hits=%d media_rag_misses=%d",
        manifest.episode_id,
        manifest.media_rag_hits,
        manifest.media_rag_misses,
    )
    if emit_stdout:
        print(json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False))
    return manifest


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "EpisodeOrchestrator",
    "SharedEpisodeQuota",
    "compute_episode_progress_range",
    "run_studio_episode",
]
