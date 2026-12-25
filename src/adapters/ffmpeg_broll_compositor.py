"""Sandboxed `shell=False` FFmpeg overlay compositor for Track B media assets.

Composites timed `MediaOverlayCue` keyframes (`pip_card`, `cutaway` with
optional Ken Burns zoom, and `backdrop`) and muted B-roll clips onto rendered
Manim or Remotion base videos while preserving original narration/BGM/SFX audio
via explicit `-map` stream selection. Also provides `merge_sfx_into_postprod_config`.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from pathlib import Path

from src.adapters.ffmpeg_postprod import AudioPostProdConfig, PostProdRunner
from src.adapters.manim_renderer_adapter import DefaultSubprocessRunner, build_scrubbed_env
from src.ports.media_worker_port import MediaOverlayCue, SfxAssetResult
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_logger = logging.getLogger(__name__)
_MAX_OVERLAYS = 8
_MAX_TIMEOUT_SECONDS = 60.0

# Safe-zone canvas dimensions and PiP card geometry per aspect profile.
_CANVAS_BY_ASPECT: dict[AspectProfile, tuple[int, int]] = {
    AspectProfile.LANDSCAPE_16X9: (1920, 1080),
    AspectProfile.PORTRAIT_9X16: (1080, 1920),
}
_PIP_BY_ASPECT: dict[AspectProfile, tuple[int, int, int, int]] = {
    AspectProfile.LANDSCAPE_16X9: (688, 388, 1136, 152),
    AspectProfile.PORTRAIT_9X16: (480, 480, 528, 252),
}


# Format floats concisely for FFmpeg filter parameters (`1.0` -> `1`, `0.65` -> `0.65`).
def _fmt_num(value: float) -> str:
    """Format finite float cleanly for FFmpeg filter expressions."""
    return str(int(value)) if value.is_integer() else f"{value:g}"


# Append generated Track B SFX cues onto an existing immutable AudioPostProdConfig.
def merge_sfx_into_postprod_config(
    base_config: AudioPostProdConfig | None,
    sfx_results: Sequence[SfxAssetResult],
) -> AudioPostProdConfig:
    """Merge generated `SfxAssetResult` items into `AudioPostProdConfig.sfx_events`.

    Args:
        base_config: Optional existing `AudioPostProdConfig` (defaults to standard EBU R128).
        sfx_results: Generated WAV SFX results carrying `(audio_path, cue_time_seconds)`.

    Returns:
        New immutable `AudioPostProdConfig` preserving all existing settings and SFX events.
    """
    cfg = base_config or AudioPostProdConfig()
    if not sfx_results:
        return cfg
    merged_events = (
        *cfg.sfx_events,
        *((item.audio_path, item.cue_time_seconds) for item in sfx_results),
    )
    return AudioPostProdConfig(
        target_lufs=cfg.target_lufs,
        true_peak_db=cfg.true_peak_db,
        lra=cfg.lra,
        bgm_path=cfg.bgm_path,
        bgm_volume_db=cfg.bgm_volume_db,
        sfx_events=merged_events,
        duck_threshold=cfg.duck_threshold,
        duck_ratio=cfg.duck_ratio,
    )


# Construct deterministic shell=False FFmpeg overlay compositor argv.
def build_broll_compositor_args(
    base_video_path: Path | str,
    output_video_path: Path | str,
    overlays: Sequence[MediaOverlayCue],
    *,
    aspect_profile: AspectProfile,
    work_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    fps: int = 60,
) -> list[str]:
    """Build explicit `shell=False` FFmpeg arguments to composite timed overlays.

    Args:
        base_video_path: Rendered Manim or Remotion base MP4 path.
        output_video_path: Target composited MP4 path strictly inside `work_dir`.
        overlays: Non-empty sequence (`1..8`) of timed `MediaOverlayCue` descriptors.
        aspect_profile: Target aspect ratio selecting canvas and PiP coordinates.
        work_dir: Bounded workspace root enforcing `output_video_path` containment.
        ffmpeg_bin: FFmpeg executable name or path.
        fps: Target frame rate for Ken Burns `zoompan` filter (`15..60`).

    Returns:
        Explicit `argv` list suitable for `shell=False` execution.

    Raises:
        RenderError: On blank paths, empty/`> 8` overlays, bad fps, or `work_dir` escape.
    """
    base_str = str(base_video_path).strip()
    out_str = str(output_video_path).strip()
    bin_str = ffmpeg_bin.strip()
    if not base_str or not out_str or not bin_str:
        raise RenderError("base_video_path, output_video_path, and ffmpeg_bin must not be blank.")
    if isinstance(fps, bool) or not isinstance(fps, int) or fps < 15 or fps > 60:
        raise RenderError(f"fps must be an integer in [15, 60], got {fps!r}.")
    if not overlays or len(overlays) > _MAX_OVERLAYS:
        raise RenderError(f"overlays count must be in [1, {_MAX_OVERLAYS}], got {len(overlays)}.")

    # Enforce strict workspace containment before constructing FFmpeg argv.
    root = work_dir.resolve()
    resolved_out = Path(out_str).resolve()
    if not resolved_out.is_relative_to(root):
        raise RenderError(f"Compositor output {resolved_out} escapes workspace {root}.")

    canvas_w, canvas_h = _CANVAS_BY_ASPECT[aspect_profile]
    pip_w, pip_h, pip_x, pip_y = _PIP_BY_ASPECT[aspect_profile]
    argv: list[str] = [bin_str, "-y", "-i", base_str]
    filters: list[str] = []
    cur_label = "[0:v]"

    # Append each looping keyframe/B-roll input and chain its timed overlay filter.
    for idx, cue in enumerate(overlays, start=1):
        if cue.asset_kind == "keyframe":
            argv.extend(["-loop", "1", "-i", cue.asset_path])
        else:
            argv.extend(["-stream_loop", "-1", "-i", cue.asset_path])

        prep_label = f"[ov{idx}]"
        next_label = f"[v{idx}]"
        start_s = _fmt_num(cue.start_seconds)
        end_s = _fmt_num(cue.end_seconds)

        if cue.mode == "pip_card":
            chain = (
                f"scale={pip_w}:{pip_h}:force_original_aspect_ratio=increase,crop={pip_w}:{pip_h}"
            )
            ox, oy = str(pip_x), str(pip_y)
        else:
            chain = (
                f"scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=increase,"
                f"crop={canvas_w}:{canvas_h}"
            )
            # Optional gentle Ken Burns zoom on full-frame keyframe cutaways.
            if cue.mode == "cutaway" and cue.asset_kind == "keyframe" and cue.ken_burns:
                chain += f",zoompan=z='min(zoom+0.0012,1.08)':d=1:s={canvas_w}x{canvas_h}:fps={fps}"
            ox, oy = "0", "0"

        # Apply alpha opacity when configured (or backdrop mode).
        if cue.opacity < 1.0 or cue.mode == "backdrop":
            chain += f",format=rgba,colorchannelmixer=aa={_fmt_num(cue.opacity)}"
        filters.append(f"[{idx}:v]{chain}{prep_label}")
        filters.append(
            f"{cur_label}{prep_label}overlay=x={ox}:y={oy}"
            f":enable='between(t,{start_s},{end_s})':eof_action=pass{next_label}"
        )
        cur_label = next_label

    # Strictly preserve base video's audio stream (0:a?) and ignore any B-roll audio.
    argv.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            cur_label,
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-shortest",
            str(resolved_out),
        ]
    )
    return argv


# Execute sandboxed FFmpeg overlay compositing with scrubbed environment and <= 60s timeout.
async def compose_media_overlays(
    base_video_path: Path | str,
    output_video_path: Path | str,
    overlays: Sequence[MediaOverlayCue],
    *,
    aspect_profile: AspectProfile,
    work_dir: Path,
    runner: PostProdRunner | None = None,
    ffmpeg_bin: str = "ffmpeg",
    timeout_seconds: float = _MAX_TIMEOUT_SECONDS,
    fps: int = 60,
) -> str:
    """Composite timed keyframes and muted B-roll clips onto `base_video_path`.

    Args:
        base_video_path: Rendered base MP4 path.
        output_video_path: Target output MP4 path strictly inside `work_dir`.
        overlays: Sequence of `MediaOverlayCue` descriptors (empty returns base path).
        aspect_profile: Target video aspect ratio profile.
        work_dir: Bounded workspace root for cwd and output containment.
        runner: Optional `PostProdRunner` seam for hermetic tests.
        ffmpeg_bin: FFmpeg executable name or path.
        timeout_seconds: Bounded execution timeout (`(0, 60.0]`).
        fps: Target FPS for Ken Burns `zoompan`.

    Returns:
        Path string of the composited MP4 (or `str(base_video_path)` when no overlays).

    Raises:
        RenderError: If inputs are missing, timeout is invalid, FFmpeg fails, or output is empty.
    """
    if not overlays:
        return str(base_video_path)
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0.0
        or timeout_seconds > _MAX_TIMEOUT_SECONDS
    ):
        raise RenderError(f"timeout_seconds must be in (0, 60.0], got {timeout_seconds!r}.")

    # Fail closed before launching FFmpeg if base MP4 or any overlay asset is missing.
    base_path = Path(str(base_video_path))
    if not base_path.is_file():
        raise RenderError(f"Base video file not found: {base_path}")
    for cue in overlays:
        if not Path(cue.asset_path).is_file():
            raise RenderError(f"Overlay asset not found for beat {cue.beat_id!r}: {cue.asset_path}")

    cmd = build_broll_compositor_args(
        base_path,
        output_video_path,
        overlays,
        aspect_profile=aspect_profile,
        work_dir=work_dir,
        ffmpeg_bin=ffmpeg_bin,
        fps=fps,
    )
    resolved_out = Path(cmd[-1])
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    active_runner: PostProdRunner = runner or DefaultSubprocessRunner()
    res = await active_runner.run(
        cmd,
        cwd=work_dir.resolve(),
        env=build_scrubbed_env(),
        timeout_seconds=float(timeout_seconds),
    )
    if res.returncode != 0:
        _logger.warning("FFmpeg overlay compositor failed (rc=%d)", res.returncode)
        raise RenderError(
            f"FFmpeg overlay compositor failed (rc={res.returncode}): {res.stderr[-300:]}"
        )
    if not resolved_out.is_file() or resolved_out.stat().st_size == 0:
        raise RenderError(f"Compositor produced missing or empty output: {resolved_out}")
    return str(resolved_out)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "build_broll_compositor_args",
    "compose_media_overlays",
    "merge_sfx_into_postprod_config",
]
