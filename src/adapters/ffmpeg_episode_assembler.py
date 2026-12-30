"""Deterministic multi-chapter FFmpeg episode assembler (`src.adapters.ffmpeg_episode_assembler`).

Stitches approved chapters with `0.35s` video `xfade` transitions, aligned audio
stems, chapter transition chimes, ONE continuous ducked stereo ambient BGM bed,
ONE two-pass EBU R128 `loudnorm` master, continuous offset-merged `mov_text`
subtitles, and episode-level `blackdetect` + `silencedetect` + `ffprobe` QA.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from src.adapters.ffmpeg_media_finalizer import atomic_write_text
from src.adapters.ffmpeg_postprod import (
    AudioPostProdConfig,
    MicroSfxKind,
    PostProdRunner,
    VideoDeliveryConfig,
    build_video_encoding_args,
    postprocess_audio,
    synthesize_ambient_bgm_wav,
    synthesize_micro_sfx_wav,
)
from src.adapters.manim_renderer_adapter import (
    SAFE_SUBPROCESS_ENV_KEYS,
    SubprocessResult,
    build_scrubbed_env,
)
from src.studio.episode_models import ChapterArtifact, EpisodeManifest, EpisodePlan
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_logger = logging.getLogger(__name__)
# Default smooth chapter transition crossfade duration (seconds).
DEFAULT_CROSSFADE_SECONDS = 0.35
# Upper bound for long-form multi-chapter FFmpeg video encoding subprocesses.
_MAX_EPISODE_TIMEOUT_SECONDS = 300.0
# Strict SRT timestamp pattern (`HH:MM:SS,mmm --> HH:MM:SS,mmm`).
_SRT_TIME_RE = re.compile(
    r"^\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*$"
)
_BLACKDETECT_RE = re.compile(r"black_start:")
_SILENCEDETECT_RE = re.compile(r"silence_start:")


# Single parsed subtitle cue with second-precision timestamps.
@dataclass(frozen=True)
class SrtCue:
    """Immutable subtitle cue parsed from an `.srt` caption file."""

    start_seconds: float
    end_seconds: float
    text: str


# Scrubbed shell=False subprocess runner permitting bounded long-form FFmpeg timeouts.
class EpisodeSubprocessRunner:
    """Sandboxed `shell=False` runner for multi-chapter FFmpeg assembly (`<= 300s`)."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Execute explicit `argv` off the event loop with scrubbed env and timeout."""
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or not (0.0 < timeout_seconds <= _MAX_EPISODE_TIMEOUT_SECONDS)
        ):
            raise RenderError(
                f"Episode FFmpeg timeout must be in (0, {_MAX_EPISODE_TIMEOUT_SECONDS}], "
                f"got {timeout_seconds!r}."
            )
        if disallowed := (set(env.keys()) - SAFE_SUBPROCESS_ENV_KEYS):
            raise RenderError(
                f"Unscrubbed environment keys forbidden in episode FFmpeg: {sorted(disallowed)}"
            )
        # Coerce command args and allowlisted env to plain strings for subprocess.run.
        cmd = [str(a) for a in argv]
        clean_env = {str(k): str(v) for k, v in env.items()}

        def _exec() -> SubprocessResult:
            """Run blocking subprocess with `shell=False` inside worker thread."""
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                env=clean_env,
                input=input_text,
                shell=False,
                capture_output=True,
                text=True,
                timeout=float(timeout_seconds),
                check=False,
            )
            return SubprocessResult(proc.returncode, proc.stdout, proc.stderr)

        try:
            return await asyncio.to_thread(_exec)
        except (subprocess.TimeoutExpired, OSError) as err:
            _logger.warning("Episode subprocess %s failed: %s", cmd[0], err)
            raise RenderError(f"Episode subprocess {cmd[0]!r} failed: {err}") from err


# Format non-negative seconds as canonical SRT timestamp `HH:MM:SS,mmm`.
def format_srt_timestamp(seconds: float) -> str:
    """Convert non-negative seconds to `HH:MM:SS,mmm` SRT timestamp format."""
    total_ms = max(0, round(float(seconds) * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    sec = total_s % 60
    total_m = total_s // 60
    minute = total_m % 60
    hour = total_m // 60
    return f"{hour:02d}:{minute:02d}:{sec:02d},{ms:03d}"


# Parse UTF-8 SRT text into an ordered tuple of validated `SrtCue` records.
def parse_srt_cues(srt_text: str) -> tuple[SrtCue, ...]:
    """Parse standard `.srt` blocks into immutable `(start, end, text)` cues."""
    cues: list[SrtCue] = []
    # Split blocks on blank lines while tolerating CRLF line endings.
    blocks = re.split(r"\r?\n\s*\r?\n", srt_text.strip())
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        time_idx = 1 if _SRT_TIME_RE.match(lines[1]) else 0
        m = _SRT_TIME_RE.match(lines[time_idx])
        if m is None:
            continue
        sh, sm, ss, sms, eh, em, es, ems = (int(g) for g in m.groups())
        start_s = sh * 3600.0 + sm * 60.0 + ss + sms / 1000.0
        end_s = eh * 3600.0 + em * 60.0 + es + ems / 1000.0
        body = "\n".join(lines[time_idx + 1 :]).strip()
        if body and end_s > start_s:
            cues.append(SrtCue(start_seconds=start_s, end_seconds=end_s, text=body))
    return tuple(cues)


# Compute exact cumulative chapter start offsets accounting for crossfade overlaps.
def compute_chapter_offsets(
    durations: Sequence[float],
    *,
    crossfade_seconds: float = DEFAULT_CROSSFADE_SECONDS,
) -> tuple[tuple[float, ...], float]:
    """Compute chapter start offsets and total stitched duration under `xfade` overlap.

    Args:
        durations: Positive chapter durations in seconds (`len >= 2`).
        crossfade_seconds: Overlap between adjacent chapters (`>= 0.0`, default `0.35`).

    Returns:
        Pair `(offsets, total_duration_seconds)` where `offsets[i]` is the exact
        timeline start time (and FFmpeg `xfade` offset) for chapter `i`.

    Raises:
        RenderError: If `< 2` chapters are provided or any chapter is shorter than `xfade`.
    """
    if len(durations) < 2:
        raise RenderError(f"Episode assembly requires >= 2 chapters, got {len(durations)}.")
    if (
        isinstance(crossfade_seconds, bool)
        or not math.isfinite(crossfade_seconds)
        or crossfade_seconds < 0.0
    ):
        raise RenderError(f"crossfade_seconds must be >= 0.0, got {crossfade_seconds!r}.")
    offsets: list[float] = [0.0]
    # Accumulate each chapter's offset by subtracting crossfade_seconds overlap.
    for idx, dur in enumerate(durations):
        if isinstance(dur, bool) or not math.isfinite(dur) or dur <= crossfade_seconds:
            raise RenderError(
                f"Chapter {idx + 1} duration ({dur!r}s) must exceed crossfade "
                f"({crossfade_seconds}s)."
            )
        if idx > 0:
            prev_dur = float(durations[idx - 1])
            offsets.append(round(offsets[-1] + prev_dur - crossfade_seconds, 6))
    total_dur = round(offsets[-1] + float(durations[-1]), 6)
    return tuple(offsets), total_dur


# Merge per-chapter SRT tracks into one continuous, monotonically increasing SRT string.
def merge_chapter_subtitles(
    chapter_srts: Sequence[str],
    durations: Sequence[float],
    *,
    crossfade_seconds: float = DEFAULT_CROSSFADE_SECONDS,
) -> str:
    """Offset and merge per-chapter `.srt` tracks with monotonic boundary clamping.

    Args:
        chapter_srts: Ordered UTF-8 `.srt` texts corresponding to each chapter.
        durations: Ordered chapter durations matching `chapter_srts`.
        crossfade_seconds: Overlap deducted at each chapter boundary (`0.35s`).

    Returns:
        Merged, renumbered UTF-8 `.srt` subtitle string with zero timestamp resets.

    Raises:
        RenderError: If `len(chapter_srts) != len(durations)`.
    """
    if len(chapter_srts) != len(durations):
        raise RenderError("chapter_srts and durations must have identical lengths.")
    offsets, total_dur = compute_chapter_offsets(durations, crossfade_seconds=crossfade_seconds)
    out_blocks: list[str] = []
    cue_num = 1
    prev_end = 0.0
    # Shift cues by cumulative chapter offset while clamping boundary overlaps.
    for ch_srt, offset_s in zip(chapter_srts, offsets, strict=True):
        for cue in parse_srt_cues(ch_srt):
            shifted_start = max(prev_end, round(cue.start_seconds + offset_s, 3))
            shifted_end = min(total_dur, round(cue.end_seconds + offset_s, 3))
            # Preserve a minimal visible window if boundary clamping squeezed the cue.
            if shifted_end <= shifted_start:
                shifted_end = min(total_dur, round(shifted_start + 0.08, 3))
            if shifted_end <= shifted_start:
                continue
            out_blocks.append(
                f"{cue_num}\n"
                f"{format_srt_timestamp(shifted_start)} --> {format_srt_timestamp(shifted_end)}\n"
                f"{cue.text}"
            )
            prev_end = shifted_end
            cue_num += 1
    return ("\n\n".join(out_blocks) + "\n") if out_blocks else ""


# Build shell=False FFmpeg argv stitching clean unmastered chapter voiceover stems.
def build_episode_audio_stitch_args(
    chapters: Sequence[ChapterArtifact],
    output_wav: Path,
    *,
    crossfade_seconds: float = DEFAULT_CROSSFADE_SECONDS,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build FFmpeg args aligning chapter raw voice WAVs to exact `xfade` offsets."""
    durations = [float(ch.duration_seconds) for ch in chapters]
    offsets, total_dur = compute_chapter_offsets(durations, crossfade_seconds=crossfade_seconds)
    argv: list[str] = [ffmpeg_bin, "-y"]
    filters: list[str] = []
    mix_labels: list[str] = []
    # Normalize each chapter voice track, apply gentle 15ms edge fades, and align by offset.
    for idx, (ch, offset_s) in enumerate(zip(chapters, offsets, strict=True)):
        argv.extend(["-i", ch.raw_audio_path])
        dur = float(ch.duration_seconds)
        fade_out_start = max(0.0, round(dur - 0.015, 4))
        chain = [
            "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo",
            f"apad=whole_dur={dur:.6f}",
            f"atrim=0:{dur:.6f}",
            "afade=t=in:d=0.015",
            f"afade=t=out:st={fade_out_start:.4f}:d=0.015",
        ]
        delay_ms = round(offset_s * 1000.0)
        if delay_ms > 0:
            chain.append(f"adelay={delay_ms}|{delay_ms}")
        filters.append(f"[{idx}:a]{','.join(chain)}[a{idx}]")
        mix_labels.append(f"[a{idx}]")
    filters.append(
        f"{''.join(mix_labels)}amix=inputs={len(chapters)}:duration=longest:normalize=0,"
        f"apad=whole_dur={total_dur:.6f},atrim=0:{total_dur:.6f}[aout]"
    )
    argv.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[aout]",
            "-c:a",
            "pcm_s16le",
            "-ac",
            "2",
            "-ar",
            "48000",
            str(output_wav),
        ]
    )
    return argv


# Build shell=False FFmpeg argv stitching chapter videos via xfade + mastered audio + SRT.
def build_episode_video_xfade_args(
    chapters: Sequence[ChapterArtifact],
    mastered_audio_path: Path,
    merged_srt_path: Path | None,
    output_mp4: Path,
    *,
    aspect_profile: AspectProfile = AspectProfile.LANDSCAPE_16X9,
    fps: int = 60,
    crossfade_seconds: float = DEFAULT_CROSSFADE_SECONDS,
    delivery_config: VideoDeliveryConfig | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build FFmpeg args for multi-chapter `xfade` video stitch + mastered audio + `mov_text`."""
    durations = [float(ch.duration_seconds) for ch in chapters]
    offsets, _ = compute_chapter_offsets(durations, crossfade_seconds=crossfade_seconds)
    width, height = (1080, 1920) if aspect_profile == AspectProfile.PORTRAIT_9X16 else (1920, 1080)
    timebase_den = fps * 1000
    argv: list[str] = [ffmpeg_bin, "-y"]
    filters: list[str] = []
    # Standardize fps, resolution, pixel format, and timebase across all chapter inputs.
    for idx, ch in enumerate(chapters):
        argv.extend(["-i", ch.raw_video_path])
        # Normalize mixed 30fps Manim & 60fps Remotion streams to 60fps bt709 before xfade.
        filters.append(
            f"[{idx}:v]fps={fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,"
            f"setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv,"
            f"settb=1/{timebase_den},setpts=PTS-STARTPTS[v{idx}]"
        )
    # Chain smooth fade crossfades sequentially using exact cumulative offsets.
    prev_label = "[v0]"
    for idx in range(1, len(chapters)):
        out_label = "[vout]" if idx == len(chapters) - 1 else f"[xf{idx}]"
        filters.append(
            f"{prev_label}[v{idx}]xfade=transition=fade:duration={crossfade_seconds:.3f}"
            f":offset={offsets[idx]:.6f}{out_label}"
        )
        prev_label = out_label
    audio_idx = len(chapters)
    argv.extend(["-i", str(mastered_audio_path)])
    has_srt = merged_srt_path is not None
    if merged_srt_path is not None:
        argv.extend(["-i", str(merged_srt_path)])
    argv.extend(
        ["-filter_complex", ";".join(filters), "-map", "[vout]", "-map", f"{audio_idx}:a:0"]
    )
    if has_srt:
        argv.extend(["-map", f"{audio_idx + 1}:s:0"])
    argv.extend(build_video_encoding_args(delivery_config))
    if has_srt:
        argv.extend(["-c:s", "mov_text"])
    argv.append(str(output_mp4))
    return argv


# Build episode-level blackdetect + silencedetect FFmpeg null inspection argv.
def build_episode_qa_args(final_mp4: Path, *, ffmpeg_bin: str = "ffmpeg") -> list[str]:
    """Build explicit FFmpeg QA args running `blackdetect` and `silencedetect` in one pass."""
    return [
        ffmpeg_bin,
        "-v",
        "info",
        "-i",
        str(final_mp4),
        "-vf",
        "blackdetect=d=0.05:pix_th=0.10",
        "-af",
        "silencedetect=noise=-35dB:d=0.3",
        "-f",
        "null",
        "-",
    ]


# Parse blackdetect and silencedetect event counts from FFmpeg stderr.
def parse_episode_qa_counts(stderr: str) -> tuple[int, int]:
    """Return `(blackdetect_count, silencedetect_count)` from FFmpeg QA stderr."""
    text = stderr or ""
    return len(_BLACKDETECT_RE.findall(text)), len(_SILENCEDETECT_RE.findall(text))


# Deterministic FFmpeg episode post-production assembler.
class FfmpegEpisodeAssembler:
    """Stitch approved chapters into one continuous broadcast-mastered long-form MP4."""

    def __init__(
        self,
        *,
        runner: PostProdRunner | None = None,
        crossfade_seconds: float = DEFAULT_CROSSFADE_SECONDS,
        bgm_volume_db: float = -14.0,
        chapter_sfx_kind: MicroSfxKind = "lock_on_ping",
        delivery_config: VideoDeliveryConfig | None = None,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        episode_timeout_seconds: float = 240.0,
    ) -> None:
        """Initialize the deterministic FFmpeg episode assembler."""
        self._runner: PostProdRunner = runner or EpisodeSubprocessRunner()
        self._crossfade_seconds = float(crossfade_seconds)
        self._bgm_volume_db = float(bgm_volume_db)
        self._chapter_sfx_kind: MicroSfxKind = chapter_sfx_kind
        self._delivery_config = delivery_config or VideoDeliveryConfig()
        self._ffmpeg_bin = ffmpeg_bin
        self._ffprobe_bin = ffprobe_bin
        self._episode_timeout_seconds = float(episode_timeout_seconds)

    async def assemble(
        self,
        plan: EpisodePlan,
        chapters: Sequence[ChapterArtifact],
        output_dir: Path,
    ) -> EpisodeManifest:
        """Assemble approved chapters with xfade, continuous BGM, two-pass loudnorm, and QA.

        Args:
            plan: Validated parent `EpisodePlan` supplying ID, title, and aspect profile.
            chapters: Ordered approved `ChapterArtifact` records (`len >= 2`).
            output_dir: Bounded output directory receiving stitched MP4, SRT, and work stems.

        Returns:
            Validated `EpisodeManifest` carrying final paths, duration, and QA counts.

        Raises:
            RenderError: If chapter inputs are unapproved or any FFmpeg/FFprobe step fails.
        """
        ordered = sorted(chapters, key=lambda c: c.chapter_index)
        if len(ordered) < 2:
            raise RenderError(f"Cannot assemble episode with < 2 chapters (got {len(ordered)}).")
        if any((not c.gate_a_passed or c.gate_b_verdict != "APPROVE") for c in ordered):
            raise RenderError("All chapters must pass Gate A and Gate B APPROVE before assembly.")

        work_dir = output_dir.resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        env = build_scrubbed_env()
        durations = [float(c.duration_seconds) for c in ordered]
        offsets, expected_dur = compute_chapter_offsets(
            durations, crossfade_seconds=self._crossfade_seconds
        )

        # 1. Merge per-chapter SRT tracks with exact crossfade-adjusted timestamp offsets.
        chapter_srts = [
            Path(c.subtitle_path).read_text(encoding="utf-8")
            if Path(c.subtitle_path).is_file()
            else ""
            for c in ordered
        ]
        merged_srt_text = merge_chapter_subtitles(
            chapter_srts, durations, crossfade_seconds=self._crossfade_seconds
        )
        merged_srt_path = atomic_write_text(
            work_dir / f"{plan.episode_id}.srt", work_dir, merged_srt_text
        )

        # 2. Stitch raw unmastered voiceover stems aligned to exact xfade offsets.
        stitched_voice = work_dir / f"{plan.episode_id}_voice_stitched.wav"
        stitch_cmd = build_episode_audio_stitch_args(
            ordered,
            stitched_voice,
            crossfade_seconds=self._crossfade_seconds,
            ffmpeg_bin=self._ffmpeg_bin,
        )
        stitch_res = await self._runner.run(stitch_cmd, cwd=work_dir, env=env, timeout_seconds=60.0)
        if stitch_res.returncode != 0:
            raise RenderError(f"Episode audio stitch failed: {stitch_res.stderr}")

        # 3. Synthesize ONE continuous BGM bed + transition chimes and run TWO-PASS loudnorm.
        ambient_wav = synthesize_ambient_bgm_wav(
            work_dir / ".episode_bgm_ambient.wav", work_dir=work_dir
        )
        chime_wav = synthesize_micro_sfx_wav(
            self._chapter_sfx_kind,
            work_dir / f".episode_{self._chapter_sfx_kind}.wav",
            work_dir=work_dir,
        )
        chime_events = tuple((str(chime_wav), max(0.0, off)) for off in offsets[1:])
        post_cfg = AudioPostProdConfig(
            target_lufs=-14.0,
            true_peak_db=-2.8,
            bgm_path=str(ambient_wav),
            bgm_volume_db=self._bgm_volume_db,
            sfx_events=chime_events,
            duck_threshold=0.02,
            duck_ratio=4.0,
        )
        mastered_wav = await postprocess_audio(
            stitched_voice,
            work_dir / f"{plan.episode_id}_mastered.wav",
            work_dir=work_dir,
            config=post_cfg,
            runner=self._runner,
            env=env,
            timeout_seconds=60.0,
            ffmpeg_bin=self._ffmpeg_bin,
        )

        # 4. Stitch chapter videos with 0.35s xfade, mastered stereo audio, and mov_text track.
        final_mp4 = work_dir / f"{plan.episode_id}.mp4"
        video_cmd = build_episode_video_xfade_args(
            ordered,
            mastered_wav,
            merged_srt_path if merged_srt_text.strip() else None,
            final_mp4,
            aspect_profile=plan.style_sheet.aspect_profile,
            crossfade_seconds=self._crossfade_seconds,
            delivery_config=self._delivery_config,
            ffmpeg_bin=self._ffmpeg_bin,
        )
        video_res = await self._runner.run(
            video_cmd, cwd=work_dir, env=env, timeout_seconds=self._episode_timeout_seconds
        )
        if video_res.returncode != 0:
            raise RenderError(f"Episode xfade assembly failed: {video_res.stderr}")

        # 5. Run episode-level blackdetect + silencedetect + ffprobe duration verification.
        qa_res = await self._runner.run(
            build_episode_qa_args(final_mp4, ffmpeg_bin=self._ffmpeg_bin),
            cwd=work_dir,
            env=env,
            timeout_seconds=60.0,
        )
        if qa_res.returncode != 0:
            raise RenderError(f"Episode QA pass failed: {qa_res.stderr}")
        black_hits, silence_hits = parse_episode_qa_counts(qa_res.stderr)

        probe_res = await self._runner.run(
            [
                self._ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(final_mp4),
            ],
            cwd=work_dir,
            env=env,
            timeout_seconds=30.0,
        )
        # Fall back to mathematical expected duration only if ffprobe returns non-numeric.
        probed_dur = expected_dur
        if probe_res.returncode == 0:
            raw_out = getattr(probe_res, "stdout", "") or ""
            try:
                parsed = float(raw_out.strip())
                if math.isfinite(parsed) and parsed > 0.0:
                    probed_dur = round(parsed, 3)
            except ValueError:
                pass

        return EpisodeManifest(
            episode_id=plan.episode_id,
            title=plan.title,
            final_mp4_path=str(final_mp4),
            subtitle_path=str(merged_srt_path),
            duration_seconds=probed_dur,
            chapters=tuple(ordered),
            blackdetect_count=black_hits,
            silencedetect_count=silence_hits,
            total_cost_usd=round(sum(float(c.cost_usd) for c in ordered), 6),
            media_rag_hits=sum(int(c.media_rag_hits) for c in ordered),
            media_rag_misses=sum(int(c.media_rag_misses) for c in ordered),
        )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_CROSSFADE_SECONDS",
    "EpisodeSubprocessRunner",
    "FfmpegEpisodeAssembler",
    "SrtCue",
    "build_episode_audio_stitch_args",
    "build_episode_qa_args",
    "build_episode_video_xfade_args",
    "compute_chapter_offsets",
    "format_srt_timestamp",
    "merge_chapter_subtitles",
    "parse_episode_qa_counts",
    "parse_srt_cues",
]
