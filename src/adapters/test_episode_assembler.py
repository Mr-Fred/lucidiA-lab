"""Hermetic unit tests for multi-chapter FFmpeg episode assembly (`ffmpeg_episode_assembler`)."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from src.adapters.ffmpeg_episode_assembler import (
    FfmpegEpisodeAssembler,
    build_episode_audio_stitch_args,
    build_episode_video_xfade_args,
    compute_chapter_offsets,
    merge_chapter_subtitles,
    parse_episode_qa_counts,
    parse_srt_cues,
)
from src.adapters.manim_renderer_adapter import SubprocessResult
from src.studio.episode_models import (
    ChapterArtifact,
    ChapterBrief,
    EpisodePlan,
    EpisodeStyleSheet,
)
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile, VisualStyle


# Build a 4-chapter EpisodePlan fixture matching typical 3-4 min long-form targets.
def _sample_plan() -> EpisodePlan:
    """Create a valid 4-chapter `EpisodePlan` fixture for assembler unit tests."""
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
        "Why Prefill and Decode Collide",
        "Dedicated Compute and Memory Pools",
        "Streaming KV-Cache Across Interconnects",
        "Production Throughput and Latency Gains",
    )
    chapters = tuple(
        ChapterBrief(
            chapter_id=f"ch{idx:02d}_step",
            chapter_index=idx,
            title=titles[idx - 1],
            target_duration_seconds=50.0,
            source_excerpt=f"Grounded excerpt for chapter {idx}.",
            key_points=(f"Key A{idx}", f"Key B{idx}"),
            recommended_visual_style=VisualStyle.REMOTION_MOTION,
        )
        for idx in range(1, 5)
    )
    return EpisodePlan(
        episode_id="moe-deep-dive",
        title="Disaggregated MoE Serving",
        target_total_seconds=200.0,
        style_sheet=style,
        chapters=chapters,
    )


# Verify exact cumulative xfade offsets and continuous monotonic SRT merging across 4 chapters.
def test_compute_offsets_and_merge_chapter_subtitles_monotonic() -> None:
    """Ensure SRT timestamps advance continuously across 4 chapters with zero resets."""
    durations = (50.0, 48.0, 52.0, 50.0)
    offsets, total_dur = compute_chapter_offsets(durations, crossfade_seconds=0.35)
    assert offsets == (0.0, 49.65, 97.3, 148.95)
    assert total_dur == pytest.approx(198.95)

    # Create 4 chapter SRTs starting from 00:00:00,000, including edge cues near chapter end.
    srts = [
        "1\n00:00:00,200 --> 00:00:04,500\nChapter 1 intro\n\n"
        "2\n00:00:46,000 --> 00:00:49,900\nChapter 1 outro\n",
        "1\n00:00:00,100 --> 00:00:03,800\nChapter 2 hook\n\n"
        "2\n00:00:44,000 --> 00:00:47,800\nChapter 2 close\n",
        "1\n00:00:00,000 --> 00:00:04,000\nChapter 3 start\n",
        "1\n00:00:00,500 --> 00:00:05,000\nChapter 4 finale\n",
    ]
    merged = merge_chapter_subtitles(srts, durations, crossfade_seconds=0.35)
    cues = parse_srt_cues(merged)
    assert len(cues) == 6
    # Verify timestamps strictly advance past every boundary with zero overlaps or resets.
    for prev, nxt in itertools.pairwise(cues):
        assert nxt.start_seconds >= prev.end_seconds
        assert nxt.end_seconds > nxt.start_seconds
    assert cues[2].text == "Chapter 2 hook"
    assert cues[2].start_seconds >= 49.9
    assert cues[5].text == "Chapter 4 finale"
    assert cues[5].start_seconds == pytest.approx(149.45)


# Verify deterministic FFmpeg xfade, audio stitch, two-pass loudnorm, and QA orchestration.
def test_episode_assembler_builds_xfade_bgm_loudnorm_and_qa(tmp_path: Path) -> None:
    """Confirm assembler runs single continuous BGM, two-pass loudnorm, xfade, and QA."""
    plan = _sample_plan()
    artifacts: list[ChapterArtifact] = []
    for idx in range(1, 5):
        srt_p = tmp_path / f"ch{idx}.srt"
        srt_p.write_text(
            f"1\n00:00:00,500 --> 00:00:04,500\nChapter {idx} line\n", encoding="utf-8"
        )
        artifacts.append(
            ChapterArtifact(
                chapter_id=f"ch{idx:02d}_step",
                chapter_index=idx,
                raw_video_path=str(tmp_path / f"ch{idx}.mp4"),
                raw_audio_path=str(tmp_path / f"ch{idx}.wav"),
                subtitle_path=str(srt_p),
                duration_seconds=50.0,
                gate_a_passed=True,
                gate_b_verdict="APPROVE",
                cost_usd=0.0,
            )
        )

    # Verify standalone command builders directly before testing full assemble() sequence.
    stitch_cmd = build_episode_audio_stitch_args(artifacts, tmp_path / "voice.wav")
    assert "adelay=49650|49650" in " ".join(stitch_cmd)
    assert "amix=inputs=4" in " ".join(stitch_cmd)

    xfade_cmd = build_episode_video_xfade_args(
        artifacts, tmp_path / "master.wav", tmp_path / "ep.srt", tmp_path / "ep.mp4"
    )
    xfade_str = " ".join(xfade_cmd)
    assert xfade_str.count("xfade=transition=fade:duration=0.350") == 3
    assert "offset=49.650000" in xfade_str
    assert "offset=99.300000" in xfade_str
    assert "offset=148.950000" in xfade_str
    assert "-c:s mov_text" in xfade_str
    assert "-colorspace bt709" in xfade_str
    assert "-shortest" not in xfade_str

    # Record every FFmpeg/FFprobe command invoked during full assemble().
    recorded: list[list[str]] = []

    class _FakeAssemblerRunner:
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
            cmd = [str(a) for a in argv]
            recorded.append(cmd)
            cmd_str = " ".join(cmd)
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "198.950\n", "")
            # Emit realistic Pass-1 loudnorm JSON so Pass 2 runs linear=true.
            if "print_format=json" in cmd_str:
                stats = (
                    '{"input_i":"-18.2","input_lra":"6.4","input_tp":"-4.1",'
                    '"input_thresh":"-28.5","target_offset":"0.12"}'
                )
                return SubprocessResult(0, "", stats)
            return SubprocessResult(0, "", "")

    assembler = FfmpegEpisodeAssembler(runner=_FakeAssemblerRunner())
    out_dir = tmp_path / "episode_out"
    manifest = asyncio.run(assembler.assemble(plan, artifacts, out_dir))

    # Exactly 6 subprocess calls: audio stitch, loudnorm pass1, pass2, video xfade, QA, ffprobe.
    assert len(recorded) == 6
    all_cmds = "\n".join(" ".join(c) for c in recorded)
    assert "-stream_loop -1" in all_cmds
    assert "linear=true" in all_cmds
    assert "blackdetect=d=0.05:pix_th=0.10" in all_cmds
    assert "silencedetect=noise=-35dB:d=0.3" in all_cmds
    assert manifest.duration_seconds == pytest.approx(198.95)
    assert manifest.blackdetect_count == 0
    assert manifest.silencedetect_count == 0
    assert Path(manifest.subtitle_path).is_file()
    assert len(parse_srt_cues(Path(manifest.subtitle_path).read_text(encoding="utf-8"))) == 4


# Verify QA parser and fail-closed rejection when any chapter is unapproved.
def test_qa_parser_and_unapproved_chapter_rejection(tmp_path: Path) -> None:
    """Count black/silence hits accurately and reject unapproved chapter assembly."""
    sample_stderr = (
        "[blackdetect] black_start:1.2 black_end:1.4\n"
        "[silencedetect] silence_start: 10.5\n"
        "[silencedetect] silence_start: 42.1\n"
    )
    assert parse_episode_qa_counts(sample_stderr) == (1, 2)

    plan = _sample_plan()
    bad_art = ChapterArtifact(
        chapter_id="ch01_step",
        chapter_index=1,
        raw_video_path="/tmp/a.mp4",
        raw_audio_path="/tmp/a.wav",
        subtitle_path="/tmp/a.srt",
        duration_seconds=50.0,
        gate_a_passed=True,
        gate_b_verdict="REVISE",
    )
    ok_art = bad_art.model_copy(
        update={"chapter_id": "ch02_step", "chapter_index": 2, "gate_b_verdict": "APPROVE"}
    )
    assembler = FfmpegEpisodeAssembler()
    with pytest.raises(RenderError, match="Gate B APPROVE"):
        asyncio.run(assembler.assemble(plan, (bad_art, ok_art), tmp_path))


# PR #46 Slice S3: Verify 30fps Manim + 60fps Remotion normalize to 60fps bt709 pre-xfade.
def test_pr46_mixed_engine_manim_30fps_and_remotion_60fps_bt709_xfade_normalization(
    tmp_path: Path,
) -> None:
    """Mixed Remotion + Manim chapters normalize identically to 1920x1080 @ 60fps bt709."""
    # Build a 4-chapter mixed episode: Ch.1, 2, 4 Remotion (60fps) + Ch.3 Manim (30fps).
    plan = _sample_plan()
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
    assert [c.recommended_visual_style for c in mixed_plan.chapters] == [
        VisualStyle.REMOTION_MOTION,
        VisualStyle.REMOTION_MOTION,
        VisualStyle.MANIM_TECHNICAL,
        VisualStyle.REMOTION_MOTION,
    ]
    # Construct approved raw chapter artifacts matching mixed-engine durations.
    artifacts = tuple(
        ChapterArtifact(
            chapter_id=ch.chapter_id,
            chapter_index=ch.chapter_index,
            raw_video_path=str(tmp_path / f"ch_{ch.chapter_index:02d}_raw.mp4"),
            raw_audio_path=str(tmp_path / f"ch_{ch.chapter_index:02d}_voice.wav"),
            subtitle_path=str(tmp_path / f"ch_{ch.chapter_index:02d}.srt"),
            duration_seconds=50.0,
            gate_a_passed=True,
            gate_b_verdict="APPROVE",
        )
        for ch in mixed_plan.chapters
    )
    argv = build_episode_video_xfade_args(
        artifacts,
        tmp_path / "mastered.wav",
        tmp_path / "merged.srt",
        tmp_path / "mixed_episode.mp4",
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        fps=60,
    )
    fc = argv[argv.index("-filter_complex") + 1]
    # Every chapter (including 30fps Manim ch_03) normalizes to 60fps bt709 tv yuv420p.
    for idx in range(4):
        expected_seg = (
            f"[{idx}:v]fps=60,scale=1920:1080:force_original_aspect_ratio=decrease,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,"
            "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv,"
            f"settb=1/60000,setpts=PTS-STARTPTS[v{idx}]"
        )
        assert expected_seg in fc
    # Confirm 3 sequential 0.35s crossfades bridge Remotion <-> Manim boundaries cleanly.
    assert fc.count("xfade=transition=fade:duration=0.350") == 3
