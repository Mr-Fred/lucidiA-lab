"""Hermetic unit tests for resumable multi-chapter `EpisodeOrchestrator` & CLI mode."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

import lucidia_tool
from src.adapters.episode_orchestrator import EpisodeOrchestrator
from src.curation.content_models import VideoFormat
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.episode_models import (
    ChapterArtifact,
    ChapterBrief,
    EpisodeConfig,
    EpisodeManifest,
    EpisodePlan,
    EpisodeStyleSheet,
)
from src.studio.models import AspectProfile, VisualStyle


# Construct a verified Context A SynthesisBrief fixture for orchestrator tests.
def _make_brief() -> SynthesisBrief:
    """Create a checksum-verified sample `SynthesisBrief`."""
    unsigned: dict[str, Any] = {
        "audience_profile_id": "developers_global_v1",
        "brief_id": "brief-resume-test",
        "cc_by_attribution_lines": ["Source: Google Developers Blog (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "learner_angles_by_locale": {"en-US": "Explain multi-chapter resumption cleanly."},
        "merged_source_markdown": "# Disaggregated Serving\n\nPrefill and decode scale cleanly.",
        "preserved_tech_terms": ["MoE", "KV-Cache"],
        "primary_url": "https://developers.googleblog.com/en/resume-test",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": VideoFormat.DUAL_FUNNEL.value,
        "target_locales": ["en-US"],
    }
    canon = json.dumps(unsigned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    unsigned["brief_sha256"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return SynthesisBrief.model_validate(unsigned)


# Construct a valid 4-chapter EpisodePlan totaling 240s.
def _make_plan() -> EpisodePlan:
    """Build a valid 4-chapter `EpisodePlan` fixture."""
    style = EpisodeStyleSheet(
        palette_name="editorial_light",
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        locale="en-US",
        voice_id="af_heart",
        attribution_footer="Source: Google Developers Blog (CC-BY-4.0)",
        preserved_tech_terms=("MoE", "KV-Cache"),
        art_direction_seed="Clean ceramic hardware blocks with cobalt optical lines",
    )
    titles = (
        "Why Colocated Prefill Stalls Decode",
        "Dedicated Compute and Memory Pools",
        "Streaming KV-Cache Across NVLink",
        "Production SLOs and Autoscaling",
    )
    chapters = tuple(
        ChapterBrief(
            chapter_id=f"ch{idx:02d}_part",
            chapter_index=idx,
            title=titles[idx - 1],
            target_duration_seconds=60.0,
            source_excerpt=f"Excerpt for chapter {idx}.",
            key_points=(f"Point A{idx}", f"Point B{idx}"),
            recommended_visual_style=VisualStyle.REMOTION_MOTION,
        )
        for idx in range(1, 5)
    )
    return EpisodePlan(
        episode_id="moe-resume-ep",
        title="Disaggregated MoE Deep Dive",
        target_total_seconds=240.0,
        style_sheet=style,
        chapters=chapters,
    )


# Verify crash after Chapter 2 resumes cleanly, skipping planner and Chapters 1-2.
def test_episode_orchestrator_checkpoint_resume_after_chapter_2_crash(tmp_path: Path) -> None:
    """Simulate a crash on Chapter 3 and verify resume skips Chapters 1-2 and Drive mirrors."""
    brief = _make_brief()
    plan = _make_plan()
    cfg = EpisodeConfig(target_total_seconds=240.0)
    ckpt_dir = tmp_path / "local_ckpt"
    drive_dir = tmp_path / "drive_ckpt"
    out_dir = tmp_path / "episode_out"

    # Track planner invocations, rendered chapters, and assembled sequence.
    plan_calls = 0
    rendered_indices: list[int] = []
    assembled_chapters: list[ChapterArtifact] = []
    should_crash_ch3 = True

    async def _plan_fn(src: SynthesisBrief, ep_cfg: EpisodeConfig) -> EpisodePlan:
        """Count EpisodePlanner invocations."""
        nonlocal plan_calls
        del src, ep_cfg
        plan_calls += 1
        return plan

    async def _render_fn(
        src: SynthesisBrief,
        ep_plan: EpisodePlan,
        ch: ChapterBrief,
        ch_dir: Path,
    ) -> ChapterArtifact:
        """Render chapters 1-2, crash once on chapter 3, then succeed on resume."""
        del src, ep_plan
        if ch.chapter_index == 3 and should_crash_ch3:
            raise RuntimeError("Simulated Colab runtime disconnect on Chapter 3")
        rendered_indices.append(ch.chapter_index)
        # Write non-empty placeholder chapter media before returning artifact.
        src_dir = ch_dir / "raw"
        src_dir.mkdir(parents=True, exist_ok=True)
        vid = src_dir / "v.mp4"
        aud = src_dir / "a.wav"
        srt = src_dir / "c.srt"
        vid.write_bytes(b"mp4-data")
        aud.write_bytes(b"wav-data")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
        return ChapterArtifact(
            chapter_id=ch.chapter_id,
            chapter_index=ch.chapter_index,
            raw_video_path=str(vid),
            raw_audio_path=str(aud),
            subtitle_path=str(srt),
            duration_seconds=55.0,
            gate_a_passed=True,
            gate_b_verdict="APPROVE",
            cost_usd=0.0,
        )

    async def _assemble_fn(
        ep_plan: EpisodePlan,
        arts: Sequence[ChapterArtifact],
        assemble_out: Path,
    ) -> EpisodeManifest:
        """Record final assembled chapters and emit dummy final MP4/SRT."""
        assembled_chapters.extend(arts)
        # Emit final episode MP4 and merged SRT stubs for manifest verification.
        mp4 = assemble_out / f"{ep_plan.episode_id}.mp4"
        srt = assemble_out / f"{ep_plan.episode_id}.srt"
        mp4.write_bytes(b"final-episode-mp4")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nMerged\n", encoding="utf-8")
        return EpisodeManifest(
            episode_id=ep_plan.episode_id,
            title=ep_plan.title,
            final_mp4_path=str(mp4),
            subtitle_path=str(srt),
            duration_seconds=218.95,
            chapters=tuple(arts),
            blackdetect_count=0,
            silencedetect_count=0,
            total_cost_usd=0.0,
        )

    orch = EpisodeOrchestrator(
        plan_episode=_plan_fn,
        render_chapter=_render_fn,
        assemble_episode=_assemble_fn,
    )

    # First run crashes on Chapter 3 after checkpointing Chapters 1 & 2 locally and to Drive.
    with pytest.raises(RuntimeError, match="Simulated Colab runtime disconnect"):
        asyncio.run(
            orch.run(
                source_brief=brief,
                config=cfg,
                output_dir=out_dir,
                checkpoint_dir=ckpt_dir,
                drive_checkpoint_dir=drive_dir,
            )
        )
    # Verify Chapters 1-2 were checkpointed locally and mirrored to Drive before crash.
    assert plan_calls == 1
    assert rendered_indices == [1, 2]
    assert (drive_dir / "chapters" / "ch_01" / "chapter_artifact.json").is_file()
    assert (drive_dir / "chapters" / "ch_02" / "chapter_artifact.json").is_file()
    assert not (drive_dir / "chapters" / "ch_03" / "chapter_artifact.json").exists()

    # Second run resumes after simulated disconnect: skips planner AND Chapters 1-2!
    should_crash_ch3 = False
    manifest = asyncio.run(
        orch.run(
            source_brief=brief,
            config=cfg,
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
            drive_checkpoint_dir=drive_dir,
        )
    )
    # Verify resume reused episode_plan.json and rendered only Chapters 3 and 4.
    assert plan_calls == 1
    assert rendered_indices == [1, 2, 3, 4]
    assert [c.chapter_index for c in assembled_chapters] == [1, 2, 3, 4]
    assert manifest.duration_seconds == pytest.approx(218.95)
    assert (drive_dir / "final" / "moe-resume-ep.mp4").is_file()
    assert (drive_dir / "final" / "episode_manifest.json").is_file()

    # Third run on a wiped local checkpoint hydrates ALL 4 chapters directly from Drive!
    fresh_local = tmp_path / "fresh_colab_vm_ckpt"
    fresh_out = tmp_path / "fresh_out"
    rendered_indices.clear()
    assembled_chapters.clear()
    asyncio.run(
        orch.run(
            source_brief=brief,
            config=cfg,
            output_dir=fresh_out,
            checkpoint_dir=fresh_local,
            drive_checkpoint_dir=drive_dir,
        )
    )
    assert plan_calls == 1
    assert rendered_indices == []
    assert [c.chapter_index for c in assembled_chapters] == [1, 2, 3, 4]


# Verify backward-compatible CLI --mode flag defaults to single and dry-run episode runs E2E.
def test_cli_episode_mode_flags_and_dry_run_execution(tmp_path: Path) -> None:
    """Confirm `--mode single` default and `--mode episode --target-minutes 4 --dry-run-studio`."""
    parser = lucidia_tool.build_parser()
    # Default single mode remains 100% backward compatible.
    single_args = parser.parse_args(["studio-draft", "brief.json"])
    assert single_args.mode == "single"
    assert single_args.target_minutes == pytest.approx(4.0)

    # Dry-run episode mode completes all 4 chapters cleanly via lucidia_tool.run_async_cli.
    brief = _make_brief()
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(brief.model_dump_json(), encoding="utf-8")
    out_dir = tmp_path / "ep_renders"
    ckpt_dir = tmp_path / "ep_ckpt"
    rc = asyncio.run(
        lucidia_tool.run_async_cli(
            [
                "studio-draft",
                str(brief_path),
                "--db",
                str(tmp_path / "lucidia.db"),
                "--mode",
                "episode",
                "--target-minutes",
                "4",
                "--style",
                "REMOTION_MOTION",
                "--aspect",
                "16:9",
                "--output-dir",
                str(out_dir),
                "--episode-checkpoint-dir",
                str(ckpt_dir),
                "--dry-run-studio",
            ]
        )
    )
    # Verify episode CLI exited cleanly and persisted a 4-chapter manifest.
    assert rc == 0
    manifest_file = out_dir / "episode_manifest.json"
    assert manifest_file.is_file()
    manifest = EpisodeManifest.model_validate_json(manifest_file.read_text(encoding="utf-8"))
    assert len(manifest.chapters) == 4
    assert manifest.duration_seconds == pytest.approx(240.0)


# PR #45 Part A: Verify contiguous [0.0..1.0] episode progress ranges across all chapters.
def test_pr45_compute_episode_progress_range_sweeps_zero_to_one() -> None:
    """Confirm per-chapter progress ranges tile `[0.0, 1.0]` seamlessly without resets."""
    from src.adapters.episode_orchestrator import compute_episode_progress_range

    plan = _make_plan()
    # Compute ranges across all 4 chapters and assert exact contiguous boundary tiling.
    ranges = [compute_episode_progress_range(plan, ch) for ch in plan.chapters]
    assert ranges[0][0] == pytest.approx(0.0)
    assert ranges[-1][1] == pytest.approx(1.0)
    for idx in range(len(ranges) - 1):
        assert ranges[idx][1] == pytest.approx(ranges[idx + 1][0])
        assert ranges[idx][1] > ranges[idx][0]


# PR #46 Slice S3: Verify mixed-engine episode dispatches Remotion + Manim with progress ranges.
def test_pr46_mixed_engine_episode_routes_styles_and_manim_progress_range(tmp_path: Path) -> None:
    """Mixed episodes route Ch.3 as MANIM_TECHNICAL and pass episode_progress_range to Manim."""
    from src.adapters.episode_orchestrator import compute_episode_progress_range
    from src.adapters.studio_cli_runner import _build_studio_orchestrator

    plan = _make_plan()
    mixed_chapters = tuple(
        ch.model_copy(
            update={
                "recommended_visual_style": (
                    VisualStyle.MANIM_TECHNICAL
                    if ch.chapter_index == 3
                    else VisualStyle.REMOTION_MOTION
                )
            }
        )
        for ch in plan.chapters
    )
    mixed_plan = plan.model_copy(update={"chapters": mixed_chapters})

    # Verify Manim Chapter 3 gets exact continuous [0.50, 0.75] slice of episode progress.
    ranges = [compute_episode_progress_range(mixed_plan, ch) for ch in mixed_plan.chapters]
    assert ranges[2][0] == pytest.approx(ranges[1][1])
    assert ranges[2][1] == pytest.approx(ranges[3][0])
    assert ranges[0][0] == pytest.approx(0.0) and ranges[-1][1] == pytest.approx(1.0)

    # Confirm studio_cli_runner forwards episode_progress_range to BOTH Remotion and Manim adapters.
    from src.adapters.sqlite_repository import SqliteRepository

    parser = lucidia_tool.build_parser()
    args = parser.parse_args(
        [
            "studio-draft",
            "brief.json",
            "--profile",
            "local_l4_v2",
            "--db",
            str(tmp_path / "l.db"),
            "--keyframes",
            "off",
        ]
    )
    repo_db = SqliteRepository(str(tmp_path / "l.db"))
    orch = _build_studio_orchestrator(
        args,
        repo_db,
        audio_dir=str(tmp_path / "audio"),
        episode_progress_range=(0.5, 0.75),
    )
    dispatcher = orch._steps._renderer_port
    assert dispatcher.remotion._episode_progress_range == (0.5, 0.75)
    assert dispatcher.manim._episode_progress_range == (0.5, 0.75)


# PR #52 Slice 1b: Shared episode ArtifactStorePort RAG reuse & cross-chapter broll_hero <= 2 cap.
def test_pr52_episode_shared_media_rag_and_cross_chapter_broll_cap(tmp_path: Path) -> None:
    """Confirm episode chapters share Media RAG store, sum totals, and preserve broll_hero <= 2."""
    from src.adapters.episode_orchestrator import _persist_chapter_checkpoint
    from src.adapters.ffmpeg_episode_assembler import FfmpegEpisodeAssembler
    from src.adapters.manim_renderer_adapter import SubprocessResult
    from src.studio.episode_models import ChapterArtifact

    # 1. Dry-run episode with --keyframes on reuses keyframes across chapters via shared store.
    brief_path = tmp_path / "brief_ep_rag.json"
    brief_path.write_text(_make_brief().model_dump_json(indent=2), encoding="utf-8")
    out_dir = tmp_path / "ep_rag_out"
    ckpt_dir = tmp_path / "ep_rag_ckpt"
    rc = asyncio.run(
        lucidia_tool.run_async_cli(
            [
                "studio-draft",
                str(brief_path),
                "--db",
                str(tmp_path / "ep_rag.db"),
                "--mode",
                "episode",
                "--target-minutes",
                "4.0",
                "--aspect",
                "16:9",
                "--keyframes",
                "on",
                "--media-rag",
                "auto",
                "--output-dir",
                str(out_dir),
                "--episode-checkpoint-dir",
                str(ckpt_dir),
                "--dry-run-studio",
            ]
        )
    )
    assert rc == 0
    manifest = EpisodeManifest.model_validate_json(
        (out_dir / "episode_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest.media_rag_misses >= 1
    assert manifest.media_rag_hits >= 1
    assert manifest.media_rag_hits == sum(c.media_rag_hits for c in manifest.chapters)
    assert manifest.media_rag_misses == sum(c.media_rag_misses for c in manifest.chapters)

    # 2. Cross-chapter broll_hero cap <= 2 is enforced across checkpointed chapters on resume.
    ckpt_broll = tmp_path / "ep_broll_ckpt"
    plan = _make_plan()
    (ckpt_broll).mkdir(parents=True, exist_ok=True)
    (ckpt_broll / "episode_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    for idx in (1, 2):
        ch_dir = ckpt_broll / "chapters" / f"ch_{idx:02d}"
        ch_dir.mkdir(parents=True, exist_ok=True)
        mp4 = ch_dir / "src.mp4"
        wav = ch_dir / "src.wav"
        srt = ch_dir / "src.srt"
        mp4.write_bytes(b"mp4")
        wav.write_bytes(b"wav")
        srt.write_text("1\n00:00:00,100 --> 00:00:01,000\nhi\n", encoding="utf-8")
        _persist_chapter_checkpoint(
            ChapterArtifact(
                chapter_id=f"ch0{idx}_ckpt",
                chapter_index=idx,
                raw_video_path=str(mp4),
                raw_audio_path=str(wav),
                subtitle_path=str(srt),
                duration_seconds=60.0,
                gate_a_passed=True,
                gate_b_verdict="APPROVE",
                media_rag_hits=idx,
                media_rag_misses=1,
                broll_hero_count=1,
            ),
            ch_dir,
            None,
        )
    # Resume with --enable-broll --keyframes on: Chapters 3-4 get remaining_broll_hero == 0!
    out_broll = tmp_path / "ep_broll_out"
    rc_b = asyncio.run(
        lucidia_tool.run_async_cli(
            [
                "studio-draft",
                str(brief_path),
                "--db",
                str(tmp_path / "ep_broll.db"),
                "--mode",
                "episode",
                "--target-minutes",
                "4.0",
                "--aspect",
                "16:9",
                "--keyframes",
                "on",
                "--enable-broll",
                "--output-dir",
                str(out_broll),
                "--episode-checkpoint-dir",
                str(ckpt_broll),
                "--dry-run-studio",
            ]
        )
    )
    assert rc_b == 0
    man_b = EpisodeManifest.model_validate_json(
        (out_broll / "episode_manifest.json").read_text(encoding="utf-8")
    )
    assert sum(c.broll_hero_count for c in man_b.chapters) == 2
    assert man_b.chapters[2].broll_hero_count == 0
    assert man_b.chapters[3].broll_hero_count == 0

    # 3. FfmpegEpisodeAssembler sums ChapterArtifact media_rag_hits/misses onto EpisodeManifest.
    from collections.abc import Mapping

    class _StubAsmRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del cwd, env, timeout_seconds, input_text
            # Create non-empty output file for ffmpeg calls; emit numeric duration for ffprobe.
            if argv and "ffprobe" in Path(argv[0]).name:
                return SubprocessResult(returncode=0, stdout="119.65\n", stderr="")
            if argv and not argv[-1].startswith("-") and argv[-1] != "-":
                Path(argv[-1]).write_bytes(b"stub-media")
            return SubprocessResult(returncode=0, stdout="", stderr="")

    asm_dir = tmp_path / "asm_rag"
    asm_dir.mkdir()
    chs: list[ChapterArtifact] = []
    for idx in (1, 2):
        v = asm_dir / f"c{idx}.mp4"
        a = asm_dir / f"c{idx}.wav"
        s = asm_dir / f"c{idx}.srt"
        v.write_bytes(b"mp4")
        a.write_bytes(b"wav")
        s.write_text("1\n00:00:00,200 --> 00:00:01,500\nLine\n", encoding="utf-8")
        chs.append(
            ChapterArtifact(
                chapter_id=f"ch0{idx}_asm",
                chapter_index=idx,
                raw_video_path=str(v),
                raw_audio_path=str(a),
                subtitle_path=str(s),
                duration_seconds=60.0,
                gate_a_passed=True,
                gate_b_verdict="APPROVE",
                media_rag_hits=idx,
                media_rag_misses=2 - idx,
            )
        )
    ep_man = asyncio.run(
        FfmpegEpisodeAssembler(runner=_StubAsmRunner()).assemble(
            plan.model_copy(update={"chapters": plan.chapters[:2], "target_total_seconds": 180.0}),
            chs,
            asm_dir,
        )
    )
    assert ep_man.media_rag_hits == 3
    assert ep_man.media_rag_misses == 1


# PR #54 Slice 3: overlapped chapters, 1..N assembly, cross-process audit, SharedEpisodeQuota.
def test_pr54_episode_orchestrator_concurrency_quota_and_cross_process_audit(
    tmp_path: Path,
) -> None:
    """Verify chapter_concurrency=2 overlaps, orders 1..N, enforces quota<=2, and logs audit."""
    import json
    import subprocess
    import sys
    import time

    from src.adapters.episode_orchestrator import EpisodeOrchestrator, SharedEpisodeQuota
    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock

    # 1. SharedEpisodeQuota enforces <= 2 total across resume and concurrent reservations.
    q_resume = SharedEpisodeQuota(max_broll_hero=2, initial_used=2)
    assert q_resume.reserve() == 0
    q_live = SharedEpisodeQuota(max_broll_hero=2, initial_used=0)
    r1, r2, r3 = q_live.reserve(), q_live.reserve(), q_live.reserve()
    assert (r1, r2, r3) == (1, 1, 0)
    # Chapter 1 fails (actual=0) -> releases 1 slot so Chapter 3 can reserve cleanly.
    q_live.reconcile(r1, 0)
    assert q_live.reserve() == 1

    # 2. Invalid chapter_concurrency fails closed.
    async def _noop_plan(b: Any, c: Any) -> Any:
        return _make_plan()

    async def _noop_render(b: Any, p: Any, ch: Any, d: Any) -> Any:
        raise RuntimeError("unused")

    async def _noop_assemble(p: Any, arts: Any, o: Any) -> Any:
        raise RuntimeError("unused")

    for bad_c in (0, 3, True):
        with pytest.raises(ValueError, match="chapter_concurrency"):
            EpisodeOrchestrator(
                plan_episode=_noop_plan,
                render_chapter=_noop_render,
                assemble_episode=_noop_assemble,
                chapter_concurrency=bad_c,
            )

    # 3. Overlapped chapters finish out-of-order, assemble 1..4, and merge cross-proc audit.
    lock_path = tmp_path / "ep_gpu.lock"
    rec = GpuLockRecorder()
    lock = GpuResourceLock(lock_path, poll_interval_s=0.005, recorder=rec)
    assembled_indices: list[int] = []
    active = 0
    peak = 0
    child_spawned = False

    async def _render_ch(
        _brief: SynthesisBrief,
        _plan: EpisodePlan,
        ch: ChapterBrief,
        ch_dir: Path,
    ) -> ChapterArtifact:
        nonlocal active, peak, child_spawned
        active += 1
        peak = max(peak, active)
        try:
            # Make Chapter 1 slower than Chapter 2 so Ch2 finishes first (proving index sort).
            delay = 0.08 if ch.chapter_index % 2 == 1 else 0.02
            await asyncio.sleep(delay)
            if not child_spawned:
                child_spawned = True
                # Emit a genuine separate-process `flux_worker` lock event on the same lock file!
                code = (
                    "import sys, time; from pathlib import Path\n"
                    "from src.adapters.gpu_resource_lock import GpuResourceLock\n"
                    "lk = GpuResourceLock(Path(sys.argv[1]), poll_interval_s=0.005)\n"
                    "with lk.acquire_sync('flux_worker', timeout_s=5.0):\n"
                    "    time.sleep(0.01)\n"
                )
                assert (
                    subprocess.run(
                        [sys.executable, "-c", code, str(lock_path)], check=False
                    ).returncode
                    == 0
                )
            async with lock.acquire_async("chatterbox_tts", timeout_s=5.0):
                await asyncio.sleep(0.01)
            ch_dir.mkdir(parents=True, exist_ok=True)
            v = ch_dir / f"v_{ch.chapter_index}.mp4"
            a = ch_dir / f"a_{ch.chapter_index}.wav"
            s = ch_dir / f"s_{ch.chapter_index}.srt"
            v.write_text("mp4", encoding="utf-8")
            a.write_text("wav", encoding="utf-8")
            s.write_text("srt", encoding="utf-8")
            return ChapterArtifact(
                chapter_id=ch.chapter_id,
                chapter_index=ch.chapter_index,
                raw_video_path=str(v),
                raw_audio_path=str(a),
                subtitle_path=str(s),
                duration_seconds=55.0,
                gate_a_passed=True,
                gate_b_verdict="APPROVE",
                cost_usd=0.0,
            )
        finally:
            active -= 1

    async def _assemble(
        plan: EpisodePlan, arts: Sequence[ChapterArtifact], out_dir: Path
    ) -> EpisodeManifest:
        assembled_indices.extend(a.chapter_index for a in arts)
        mp4 = out_dir / "ep.mp4"
        srt = out_dir / "ep.srt"
        mp4.write_text("ep", encoding="utf-8")
        srt.write_text("srt", encoding="utf-8")
        return EpisodeManifest(
            episode_id=plan.episode_id,
            title=plan.title,
            final_mp4_path=str(mp4),
            subtitle_path=str(srt),
            duration_seconds=220.0,
            chapters=tuple(arts),
            blackdetect_count=0,
            silencedetect_count=0,
            total_cost_usd=0.0,
        )

    orch = EpisodeOrchestrator(
        plan_episode=_noop_plan,
        render_chapter=_render_ch,
        assemble_episode=_assemble,
        chapter_concurrency=2,
        gpu_lock=lock,
        concurrency_mode="2",
    )
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    t0 = time.monotonic()
    asyncio.run(
        orch.run(
            source_brief=_make_brief(),
            config=EpisodeConfig(target_total_seconds=240.0),
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
        )
    )
    _elapsed = time.monotonic() - t0
    assert peak == 2
    assert assembled_indices == [1, 2, 3, 4]
    audit = json.loads((out_dir / "concurrency_audit.json").read_text(encoding="utf-8"))
    assert audit["peak_active_workers"] == 2
    assert audit["gpu_overlap_violations"] == 0
    # Cross-process flux_worker (1) + 4 main-process chatterbox_tts = 5 total acquisitions merged!
    assert audit["gpu_lock_acquisitions"] == 5
    assert audit["overlap_speedup_ratio"] >= 1.0

    # 4. Full resume (0 chapters rendered) must avoid ZeroDivisionError cleanly.
    assembled_indices.clear()
    asyncio.run(
        orch.run(
            source_brief=_make_brief(),
            config=EpisodeConfig(target_total_seconds=240.0),
            output_dir=out_dir,
            checkpoint_dir=ckpt_dir,
        )
    )
    resumed_audit = json.loads((out_dir / "concurrency_audit.json").read_text(encoding="utf-8"))
    assert resumed_audit["peak_active_workers"] == 0
    assert resumed_audit["overlap_speedup_ratio"] == 1.0


# Verify Drive-only chapter checkpoints seed SharedEpisodeQuota across Colab VM restarts.
def test_pr54_drive_only_checkpoints_seed_broll_quota(tmp_path: Path) -> None:
    """Confirm scanning local + Drive chapters caps broll_hero <= 2 after a VM restart."""
    from src.adapters.episode_orchestrator import (
        SharedEpisodeQuota,
        _load_approved_chapter_checkpoint,
    )

    local_ckpt = tmp_path / "local_ckpt"
    drive_ckpt = tmp_path / "drive_ckpt"
    local_ckpt.mkdir()
    for idx in (1, 3):
        ch_dir = drive_ckpt / "chapters" / f"ch_{idx:02d}"
        ch_dir.mkdir(parents=True)
        mp4 = ch_dir / "chapter.mp4"
        wav = ch_dir / "voice.wav"
        srt = ch_dir / "captions.srt"
        mp4.write_bytes(b"mp4")
        wav.write_bytes(b"wav")
        srt.write_text("1\n", encoding="utf-8")
        art = ChapterArtifact(
            chapter_id=f"ch-{idx}",
            chapter_index=idx,
            raw_video_path=str(mp4),
            raw_audio_path=str(wav),
            subtitle_path=str(srt),
            duration_seconds=30.0,
            gate_a_passed=True,
            gate_b_verdict="APPROVE",
            cost_usd=0.0,
            broll_hero_count=1,
        )
        (ch_dir / "chapter_artifact.json").write_text(art.model_dump_json(), encoding="utf-8")

    # Local SSD is empty; Drive holds ch_01 + ch_03 (2 broll_hero used -> 0 left for ch_02).
    seen: dict[str, int] = {}
    for root in (local_ckpt, drive_ckpt):
        croot = root / "chapters"
        if croot.is_dir():
            for sub in sorted(croot.iterdir()):
                if sub.name not in seen:
                    prev = _load_approved_chapter_checkpoint(sub)
                    if prev is not None:
                        seen[sub.name] = int(prev.broll_hero_count)
    quota = SharedEpisodeQuota(max_broll_hero=2, initial_used=sum(seen.values()))
    assert quota.reserve() == 0
