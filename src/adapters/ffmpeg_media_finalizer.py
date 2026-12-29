"""Shared engine-agnostic FFmpeg media finalization helpers.

Provides atomic workspace writes, contact-sheet FFmpeg command construction,
and the shared `ffprobe` -> `tpad`/`setpts` -> `loudnorm`/BGM -> `.srt`/burn ->
`Nx2` contact sheet -> Gate A luma telemetry pipeline used by both
`ManimRendererAdapter` and `RemotionRendererAdapter`.
"""

from __future__ import annotations

import logging
import math
import os
import tempfile
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from src.adapters.ffmpeg_frame_telemetry import (
    ContactSheetPlan,
    append_blackdetect_telemetry,
    collect_gate_a_telemetry,
    compute_contact_sheet_plan,
)
from src.adapters.ffmpeg_postprod import (
    AudioPostProdConfig,
    VideoDeliveryConfig,
    build_burn_captions_filter,
    build_loudnorm_filter,
    build_video_encoding_args,
    postprocess_audio,
)
from src.ports.studio_port import RenderResult
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import AlignmentTrack, SceneArtifact, SceneBlueprint

_logger = logging.getLogger(__name__)


# Minimal async subprocess protocol avoiding circular imports with renderer adapters.
class _FinalizerRunner(Protocol):
    """Minimal structural protocol matching `manim_renderer_adapter.SubprocessRunner`."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> Any:
        """Execute one explicit `argv` command without shell interpolation.

        Args:
            argv: Explicit command and arguments sequence.
            cwd: Working directory for the child process.
            env: Allowlisted scrubbed environment mapping.
            timeout_seconds: Bounded execution timeout (`<= 60.0`).
            input_text: Optional UTF-8 stdin text supplied to the child process.

        Returns:
            Subprocess result carrying `returncode`, `stdout`, and `stderr`.
        """
        ...


# Probe local PCM WAV duration without spawning an extra ffprobe subprocess.
def probe_wav_duration_seconds(path: str | Path) -> float | None:
    """Return exact duration in seconds for a valid local PCM WAV file, or `None`.

    Args:
        path: Local filesystem path to a candidate WAV audio file.

    Returns:
        Positive duration in seconds rounded to 6 decimals, or `None` if unavailable/invalid.
    """
    try:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
    except (OSError, wave.Error, EOFError):
        return None
    if frames <= 0 or rate <= 0:
        return None
    return round(frames / float(rate), 6)


# Atomic UTF-8 writer verifying containment inside the per-scene workspace root.
def atomic_write_text(path: Path, root: Path, content: str) -> Path:
    """Atomically write UTF-8 text inside `root`, verifying traversal containment.

    Args:
        path: Target file path inside `root`.
        root: Bounded directory root that `path` must remain inside.
        content: UTF-8 string content to write.

    Returns:
        Resolved written `Path`.

    Raises:
        RenderError: If `path` escapes `root` or filesystem write fails.
    """
    base = root.resolve()
    target = path.resolve()
    if not target.is_relative_to(base):
        raise RenderError(f"Artifact path {target} escapes working directory {base}.")
    # Write to same-directory temp file and close before os.replace (Windows-safe).
    tmp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=target.parent, prefix=".tmp-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(content)
            tmp.flush()
        os.replace(tmp_name, target)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise RenderError(f"Failed writing artifact {target}: {err}") from err
    return target


# Escape colons, apostrophes, backslashes, and percents for FFmpeg drawtext labels.
def _escape_drawtext_label(label: str) -> str:
    """Escape `drawtext` control characters (`\\`, `:`, `'`, `%`) safely."""
    return label.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")


# Construct FFmpeg argv for either legacy 2x2 uniform sheets or multi-beat Nx2 sheets.
def build_contact_sheet_cmd(
    *,
    ffmpeg_bin: str,
    final_mp4: Path,
    sheet_png: Path,
    telemetry_gray: Path,
    plan: ContactSheetPlan,
    effective_dur: float,
    luma_w: int,
    luma_h: int,
    include_drawtext: bool,
) -> list[str]:
    """Build FFmpeg args for contact sheet PNG and raw grayscale luma telemetry.

    Args:
        ffmpeg_bin: Executable path or name for FFmpeg.
        final_mp4: Muxed final MP4 path.
        sheet_png: Destination path for the contact-sheet PNG.
        telemetry_gray: Destination path for raw 8-bit grayscale telemetry frames.
        plan: Deterministic `ContactSheetPlan` specifying layout and timestamps.
        effective_dur: Effective rendered video duration in seconds.
        luma_w: Grayscale telemetry width in pixels.
        luma_h: Grayscale telemetry height in pixels.
        include_drawtext: Whether to overlay per-beat `drawtext` tile labels.

    Returns:
        Explicit FFmpeg `argv` list suitable for `shell=False` execution.
    """
    if plan.use_uniform_fps:
        # Uniform 2x2 sampling keeps legacy scenes without beat_spans compatible.
        sample_fps = round(4.0 / effective_dur, 6)
        return [
            ffmpeg_bin,
            "-y",
            "-i",
            str(final_mp4),
            "-vf",
            f"fps={sample_fps:.6f},scale={plan.tile_scale},"
            f"tile={plan.tile_layout}:padding=8:margin=8:color=0x334155",
            "-frames:v",
            "1",
            str(sheet_png),
            "-vf",
            f"fps={sample_fps:.6f},scale={luma_w}:{luma_h},format=gray",
            "-frames:v",
            "4",
            "-f",
            "rawvideo",
            str(telemetry_gray),
            "-vf",
            "blackdetect=d=0.05:pix_th=0.10",
            "-an",
            "-f",
            "null",
            "-",
        ]

    # Select one frame at each beat midpoint timestamp using non-repeating edge triggers.
    select_terms = [
        f"(isnan(prev_t)+lt(prev_t,{ts:.3f}))*gte(t,{ts:.3f})" for ts in plan.sample_times
    ]
    select_vf = f"select='{'+'.join(select_terms)}'"
    sheet_chain: list[str] = [select_vf, f"scale={plan.tile_scale}"]
    if include_drawtext:
        # Label each beat tile directly for Gate B multi-beat visual critique.
        for idx, label in enumerate(plan.beat_labels):
            escaped = _escape_drawtext_label(label)
            sheet_chain.append(
                f"drawtext=text='{escaped}':enable='eq(n,{idx})'"
                ":fontcolor=white:fontsize=11:box=1:boxcolor=black@0.72:boxborderw=2:x=4:y=2"
            )
    sheet_chain.append(f"tile={plan.tile_layout}:padding=8:margin=8:color=0x334155")
    frame_count = str(len(plan.sample_times))
    return [
        ffmpeg_bin,
        "-y",
        "-i",
        str(final_mp4),
        "-vf",
        ",".join(sheet_chain),
        "-vsync",
        "vfr",
        "-frames:v",
        "1",
        str(sheet_png),
        "-vf",
        f"{select_vf},scale={luma_w}:{luma_h},format=gray",
        "-vsync",
        "vfr",
        "-frames:v",
        frame_count,
        "-f",
        "rawvideo",
        str(telemetry_gray),
        "-vf",
        "blackdetect=d=0.05:pix_th=0.10",
        "-an",
        "-f",
        "null",
        "-",
    ]


# Shared FFmpeg probe, pad/mux, contact sheet, and Gate A luma telemetry pipeline.
async def finalize_rendered_media(
    *,
    raw_mp4: Path,
    work_dir: Path,
    source_code: str,
    blueprint: SceneBlueprint,
    script_pack: LocalizedScriptPack,
    locale: str,
    alignment: AlignmentTrack,
    audio_path: str,
    srt_path: Path,
    srt_text: str,
    luma_size: tuple[int, int],
    postprod_config: AudioPostProdConfig,
    delivery_config: VideoDeliveryConfig,
    runner: _FinalizerRunner,
    env: Mapping[str, str],
    timeout_seconds: float,
    ffprobe_bin: str,
    ffmpeg_bin: str,
    backdrop_beat_indices: frozenset[int] = frozenset(),
    skip_final_master: bool = False,
) -> RenderResult:
    """Probe, normalize/mix audio, mux captions, and emit Gate A contact-sheet telemetry.

    Args:
        raw_mp4: Raw rendered video MP4 produced by Manim or Remotion.
        work_dir: Contained per-scene workspace directory.
        source_code: Validated scene source stored on the resulting `SceneArtifact`.
        blueprint: Storyboard blueprint matching `source_code`.
        script_pack: Localized script pack supplying typography metadata.
        locale: Canonical validated BCP-47 locale tag.
        alignment: Monotonic `AlignmentTrack` synchronized with `audio_path`.
        audio_path: Path to the synthesized narration WAV file.
        srt_path: Path to the generated `.srt` caption file.
        srt_text: UTF-8 contents of the `.srt` caption file.
        luma_size: Tuple `(luma_w, luma_h)` matching the target aspect profile.
        postprod_config: FFmpeg audio loudness/BGM/SFX configuration.
        delivery_config: FFmpeg H.264 encoding and burned-in caption settings.
        runner: Scrubbed `shell=False` subprocess runner seam.
        env: Allowlisted scrubbed environment mapping.
        timeout_seconds: Bounded execution timeout (`<= 60.0`).
        ffprobe_bin: Executable name/path for FFprobe.
        ffmpeg_bin: Executable name/path for FFmpeg.
        backdrop_beat_indices: Optional frame indices carrying full-bleed backdrop artwork.
        skip_final_master: When True, omit BGM/chime mixing and loudnorm so a downstream
            episode assembler can master all chapters in one continuous pass.

    Returns:
        `RenderResult` carrying `SceneArtifact`, Gate A `FrameTelemetry`, and durations.

    Raises:
        RenderError: If `ffprobe` or `ffmpeg` fails or returns invalid duration output.
    """
    luma_w, luma_h = luma_size
    # 1. Probe raw rendered video duration via ffprobe.
    probe_res = await runner.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(raw_mp4),
        ],
        cwd=work_dir,
        env=env,
        timeout_seconds=timeout_seconds,
    )
    if probe_res.returncode != 0:
        raise RenderError(f"ffprobe failed (rc={probe_res.returncode}): {probe_res.stderr}")
    # Fail closed on non-numeric or non-positive probed video durations.
    try:
        video_dur = float(probe_res.stdout.strip())
    except ValueError as err:
        raise RenderError(f"Invalid ffprobe duration output: {probe_res.stdout!r}") from err
    if not math.isfinite(video_dur) or video_dur <= 0.0:
        raise RenderError(f"ffprobe duration must be finite and > 0.0, got {video_dur!r}.")

    # 2. Expand transition chimes across beat boundaries, then mix or pass narration through.
    needs_mix = False
    if skip_final_master:
        # Defer BGM, chimes, and loudnorm to single-pass episode mastering while keeping raw audio.
        mux_audio_path = audio_path.strip()
    else:
        effective_cfg = postprod_config
        auto_events: list[tuple[str, float]] = []
        if postprod_config.transition_sfx_path and len(alignment.beat_spans) > 1:
            auto_events.extend(
                (postprod_config.transition_sfx_path, max(0.0, float(span.start_seconds)))
                for span in alignment.beat_spans[1:]
            )
        if postprod_config.accent_sfx_path and len(alignment.beat_spans) > 1:
            # Schedule subtle lock_on_ping on the final takeaway/hero beat boundary.
            auto_events.append(
                (
                    postprod_config.accent_sfx_path,
                    max(0.0, float(alignment.beat_spans[-1].start_seconds)),
                )
            )
        if auto_events:
            effective_cfg = AudioPostProdConfig(
                target_lufs=postprod_config.target_lufs,
                true_peak_db=postprod_config.true_peak_db,
                lra=postprod_config.lra,
                bgm_path=postprod_config.bgm_path,
                bgm_volume_db=postprod_config.bgm_volume_db,
                sfx_events=(*postprod_config.sfx_events, *auto_events),
                duck_threshold=postprod_config.duck_threshold,
                duck_ratio=postprod_config.duck_ratio,
                transition_sfx_path=postprod_config.transition_sfx_path,
                accent_sfx_path=postprod_config.accent_sfx_path,
            )
        needs_mix = effective_cfg.bgm_path is not None or bool(effective_cfg.sfx_events)
        if needs_mix:
            postprod_wav = work_dir / f"{blueprint.scene_id}_{locale}_postprod.wav"
            mux_audio_path = str(
                await postprocess_audio(
                    audio_path.strip(),
                    postprod_wav,
                    work_dir=work_dir,
                    config=effective_cfg,
                    runner=runner,
                    env=env,
                    timeout_seconds=timeout_seconds,
                    ffmpeg_bin=ffmpeg_bin,
                )
            )
        else:
            mux_audio_path = audio_path.strip()

    final_mp4 = work_dir / f"{blueprint.scene_id}_{locale}.mp4"
    mux_cmd: list[str] = [ffmpeg_bin, "-y", "-i", str(raw_mp4), "-i", mux_audio_path]
    has_srt = bool(srt_text.strip())
    if has_srt:
        mux_cmd.extend(["-i", str(srt_path)])
    # Map video from raw_mp4 and audio from mux_audio_path so container dummy tracks never win.
    mux_cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
    if has_srt:
        mux_cmd.extend(["-map", "2:s:0"])
    # Extend video target duration to cover the actual WAV length so speech is never cut.
    probed_audio_dur = probe_wav_duration_seconds(mux_audio_path)
    target_dur = max(float(alignment.total_duration_seconds), probed_audio_dur or 0.0)
    pad_delta = round(target_dur - video_dur, 6)
    fitted_overshoot = False
    vf_filters: list[str] = []
    # Extend final frame via tpad clone if audio overflows; setpts-fit moderate video overshoot.
    if pad_delta > 1e-6:
        vf_filters.append(f"tpad=stop_mode=clone:stop_duration={pad_delta:.6f}")
    elif pad_delta < -1e-6 and video_dur <= target_dur * 2.0:
        pts_factor = round(target_dur / video_dur, 6)
        vf_filters.append(f"setpts={pts_factor:.6f}*PTS")
        fitted_overshoot = True
    # Optionally burn high-contrast SRT captions after timing pad/scale adjustments.
    if delivery_config.burn_captions and srt_text.strip():
        vf_filters.append(
            build_burn_captions_filter(
                srt_path,
                aspect_profile=blueprint.aspect_profile,
                font_family=script_pack.font_family,
                work_dir=work_dir,
            )
        )
    if vf_filters:
        mux_cmd.extend(["-vf", ",".join(vf_filters)])
    # Apply EBU R128 loudness normalization inline when single-video mastering is active.
    if not skip_final_master and not needs_mix:
        mux_cmd.extend(["-af", build_loudnorm_filter(postprod_config)])
    mux_cmd.extend(build_video_encoding_args(delivery_config))
    if srt_text.strip():
        # Mux SRT captions as a soft mov_text subtitle stream inside the MP4 container.
        mux_cmd.extend(["-c:s", "mov_text"])
    mux_cmd.append(str(final_mp4))
    mux_res = await runner.run(mux_cmd, cwd=work_dir, env=env, timeout_seconds=timeout_seconds)
    if mux_res.returncode != 0:
        raise RenderError(f"ffmpeg mux failed (rc={mux_res.returncode}): {mux_res.stderr}")

    # 3. Generate 2x2 or multi-beat Nx2 contact sheet PNG + grayscale frames for Gate A.
    effective_dur = round(target_dur if fitted_overshoot else max(video_dur, target_dur), 6)
    plan = compute_contact_sheet_plan(alignment, effective_dur, blueprint.aspect_profile)
    sheet_png = work_dir / f"{blueprint.scene_id}_{locale}_sheet.png"
    telemetry_gray = work_dir / "telemetry.gray"
    telemetry_gray.unlink(missing_ok=True)
    sheet_cmd = build_contact_sheet_cmd(
        ffmpeg_bin=ffmpeg_bin,
        final_mp4=final_mp4,
        sheet_png=sheet_png,
        telemetry_gray=telemetry_gray,
        plan=plan,
        effective_dur=effective_dur,
        luma_w=luma_w,
        luma_h=luma_h,
        include_drawtext=True,
    )
    sheet_res = await runner.run(sheet_cmd, cwd=work_dir, env=env, timeout_seconds=timeout_seconds)
    # Retry cleanly without drawtext if FFmpeg was compiled without libfreetype.
    if (
        sheet_res.returncode != 0
        and not plan.use_uniform_fps
        and "drawtext" in (sheet_res.stderr or "").lower()
    ):
        _logger.warning(
            "FFmpeg drawtext unavailable (%s); retrying %s contact sheet without labels.",
            (sheet_res.stderr or "").strip()[:160],
            plan.tile_layout,
        )
        telemetry_gray.unlink(missing_ok=True)
        sheet_cmd = build_contact_sheet_cmd(
            ffmpeg_bin=ffmpeg_bin,
            final_mp4=final_mp4,
            sheet_png=sheet_png,
            telemetry_gray=telemetry_gray,
            plan=plan,
            effective_dur=effective_dur,
            luma_w=luma_w,
            luma_h=luma_h,
            include_drawtext=False,
        )
        sheet_res = await runner.run(
            sheet_cmd, cwd=work_dir, env=env, timeout_seconds=timeout_seconds
        )
    if sheet_res.returncode != 0:
        telemetry_gray.unlink(missing_ok=True)
        raise RenderError(f"ffmpeg sheet failed (rc={sheet_res.returncode}): {sheet_res.stderr}")

    # Expand beat-level backdrop exemptions to cover all sampled frames per beat (e.g. early+late).
    effective_backdrop_indices = (
        frozenset(
            beat_idx * plan.frames_per_beat + slot
            for beat_idx in backdrop_beat_indices
            for slot in range(plan.frames_per_beat)
        )
        if (not plan.use_uniform_fps and plan.frames_per_beat > 1)
        else backdrop_beat_indices
    )
    # Merge FFmpeg luma/freeze hashes with timestamp-aligned mobject boxes and blackdetect hits.
    frames = collect_gate_a_telemetry(
        work_dir=work_dir,
        scene_id=blueprint.scene_id,
        locale=locale,
        luma_w=luma_w,
        luma_h=luma_h,
        duration_seconds=float(effective_dur),
        sample_times=None if plan.use_uniform_fps else plan.sample_times,
        backdrop_beat_indices=effective_backdrop_indices,
    )
    frames = append_blackdetect_telemetry(frames, sheet_res.stderr or "")
    # Package final artifact metadata alongside sampled Gate A telemetry frames.
    artifact = SceneArtifact(
        scene_id=blueprint.scene_id,
        locale=locale,
        visual_style=blueprint.visual_style,
        source_code=source_code,
        preview_path=str(raw_mp4),
        contact_sheet_path=str(sheet_png),
        final_mp4_path=str(final_mp4),
    )
    # Propagate both effective padded duration and original raw render duration.
    return RenderResult(
        artifact=artifact,
        frame_telemetry=frames,
        scene_duration_seconds=float(effective_dur),
        raw_duration_seconds=float(video_dur),
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "atomic_write_text",
    "build_contact_sheet_cmd",
    "finalize_rendered_media",
    "probe_wav_duration_seconds",
]
