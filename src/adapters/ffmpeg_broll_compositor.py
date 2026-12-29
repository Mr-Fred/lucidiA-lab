"""Sandboxed `shell=False` FFmpeg overlay compositor for Track B media assets.

Composites timed `MediaOverlayCue` keyframes (`pip_card`, `cutaway` with
center-anchored beat-synced Ken Burns zoom, and `backdrop` with opacity `<= 0.5`)
and muted B-roll clips onto rendered Manim or Remotion base videos (both full
`1080p` and preview sizes via proportional even-aligned `canvas_size`) while
preserving narration/BGM/SFX audio via explicit `-map` stream selection.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from src.adapters.ffmpeg_postprod import AudioPostProdConfig, PostProdRunner
from src.adapters.manim_renderer_adapter import DefaultSubprocessRunner, build_scrubbed_env
from src.ports.media_worker_port import MediaOverlayCue, SfxAssetResult
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_logger = logging.getLogger(__name__)
_MAX_OVERLAYS = 8
_MAX_TIMEOUT_SECONDS = 60.0
_MAX_BACKDROP_OPACITY = 0.5

# Canonical full-res canvas dimensions and non-overlapping top-right PiP geometry.
_CANVAS_BY_ASPECT: dict[AspectProfile, tuple[int, int]] = {
    AspectProfile.LANDSCAPE_16X9: (1920, 1080),
    AspectProfile.PORTRAIT_9X16: (1080, 1920),
}
_PIP_BY_ASPECT: dict[AspectProfile, tuple[int, int, int, int]] = {
    # 16:9 inset right-aligned to StageFrame 96px margin above centered hero/flow content.
    AspectProfile.LANDSCAPE_16X9: (448, 252, 1376, 56),
    AspectProfile.PORTRAIT_9X16: (480, 480, 528, 252),
}


# Format floats concisely for FFmpeg filter parameters (`1.0` -> `1`, `0.65` -> `0.65`).
def _fmt_num(value: float) -> str:
    """Format finite float cleanly for FFmpeg filter expressions."""
    return str(int(value)) if value.is_integer() else f"{value:g}"


# Round a positive float to the nearest even integer >= 2 for yuv420p alignment.
def _even(value: float) -> int:
    """Return nearest positive even integer `>= 2` for codec-safe scaling."""
    return max(2, round(value / 2.0) * 2)


# Reject blank strings, CLI option injection (`-...`), and remote protocol prefixes.
def _validate_input_path(raw: str, label: str) -> str:
    """Validate that a local FFmpeg input path is safe from flag/protocol injection.

    Args:
        raw: Candidate local path string.
        label: Field name used in raised error messages.

    Returns:
        Stripped safe local path string.

    Raises:
        RenderError: If `raw` is blank, starts with `"-"`, or contains `"://"`.
    """
    cleaned = raw.strip()
    if not cleaned:
        raise RenderError(f"{label} must not be blank.")
    if cleaned.startswith("-"):
        raise RenderError(f"{label} must not start with '-': {raw!r}.")
    if "://" in cleaned:
        raise RenderError(f"{label} must be a local path, not a URL/protocol: {raw!r}.")
    return cleaned


# Validate optional custom preview/final canvas_size and scale PiP geometry evenly.
def _resolve_canvas_and_pip(
    aspect_profile: AspectProfile, canvas_size: tuple[int, int] | None
) -> tuple[int, int, int, int, int, int]:
    """Compute `(canvas_w, canvas_h, pip_w, pip_h, pip_x, pip_y)` with even alignment.

    Args:
        aspect_profile: Canonical aspect profile supplying reference geometry.
        canvas_size: Optional `(width, height)` override for preview renders.

    Returns:
        Six-tuple `(canvas_w, canvas_h, pip_w, pip_h, pip_x, pip_y)`.

    Raises:
        RenderError: If `canvas_size` contains non-ints, bools, odd, `< 128`, or `> 3840`.
    """
    ref_w, ref_h = _CANVAS_BY_ASPECT[aspect_profile]
    ref_pw, ref_ph, ref_px, ref_py = _PIP_BY_ASPECT[aspect_profile]
    if canvas_size is None:
        return ref_w, ref_h, ref_pw, ref_ph, ref_px, ref_py
    if len(canvas_size) != 2:
        raise RenderError(f"canvas_size must be a (width, height) pair, got {canvas_size!r}.")
    cw, ch = canvas_size
    for dim, name in ((cw, "width"), (ch, "height")):
        if isinstance(dim, bool) or not isinstance(dim, int) or dim < 128 or dim > 3840:
            raise RenderError(f"canvas_size {name} must be an int in [128, 3840], got {dim!r}.")
        if dim % 2 != 0:
            raise RenderError(f"canvas_size {name} must be even, got {dim!r}.")
    # Scale reference PiP proportionally and clamp cleanly inside target canvas bounds.
    sx, sy = cw / ref_w, ch / ref_h
    pip_w = min(cw, _even(ref_pw * sx))
    pip_h = min(ch, _even(ref_ph * sy))
    pip_x = min(cw - pip_w, _even(ref_px * sx))
    pip_y = min(ch - pip_h, _even(ref_py * sy))
    return cw, ch, pip_w, pip_h, pip_x, pip_y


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
        transition_sfx_path=cfg.transition_sfx_path,
        accent_sfx_path=cfg.accent_sfx_path,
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
    canvas_size: tuple[int, int] | None = None,
) -> list[str]:
    """Build explicit `shell=False` FFmpeg arguments to composite timed overlays.

    Args:
        base_video_path: Rendered Manim or Remotion base MP4 path.
        output_video_path: Target composited MP4 path strictly inside `work_dir`.
        overlays: Non-empty sequence (`1..8`) of timed `MediaOverlayCue` descriptors.
        aspect_profile: Target aspect ratio selecting reference canvas and PiP geometry.
        work_dir: Bounded workspace root enforcing `output_video_path` containment.
        ffmpeg_bin: FFmpeg executable name or path.
        fps: Target frame rate for Ken Burns `zoompan` filter (`15..60`).
        canvas_size: Optional `(width, height)` override for preview-resolution renders.

    Returns:
        Explicit `argv` list suitable for `shell=False` execution.

    Raises:
        RenderError: On unsafe paths, collisions, invalid backdrop opacity, bad fps/size,
            empty/`> 8` overlays, or `work_dir` escape.
    """
    base_str = _validate_input_path(str(base_video_path), "base_video_path")
    out_str = str(output_video_path).strip()
    bin_str = ffmpeg_bin.strip()
    if not out_str or not bin_str:
        raise RenderError("output_video_path and ffmpeg_bin must not be blank.")
    if isinstance(fps, bool) or not isinstance(fps, int) or fps < 15 or fps > 60:
        raise RenderError(f"fps must be an integer in [15, 60], got {fps!r}.")
    if not overlays or len(overlays) > _MAX_OVERLAYS:
        raise RenderError(f"overlays count must be in [1, {_MAX_OVERLAYS}], got {len(overlays)}.")

    # Enforce strict workspace containment and reject in-place input/output collisions.
    root = work_dir.resolve()
    resolved_out = Path(out_str).resolve()
    if not resolved_out.is_relative_to(root):
        raise RenderError(f"Compositor output {resolved_out} escapes workspace {root}.")
    base_resolved = Path(base_str).resolve()
    if resolved_out == base_resolved:
        raise RenderError("Compositor output path must not collide with base_video_path.")

    canvas_w, canvas_h, pip_w, pip_h, pip_x, pip_y = _resolve_canvas_and_pip(
        aspect_profile, canvas_size
    )
    argv: list[str] = [bin_str, "-y", "-i", base_str]
    filters: list[str] = []
    cur_label = "[0:v]"

    # Append each overlay input and chain its timed scale/zoom/opacity filter graph.
    for idx, cue in enumerate(overlays, start=1):
        asset_str = _validate_input_path(cue.asset_path, f"overlays[{idx - 1}].asset_path")
        if resolved_out == Path(asset_str).resolve():
            raise RenderError(
                f"Compositor output path must not collide with overlay asset {asset_str!r}."
            )
        if cue.mode == "backdrop" and cue.opacity > _MAX_BACKDROP_OPACITY:
            raise RenderError(
                f"Backdrop overlay opacity must be <= {_MAX_BACKDROP_OPACITY}, "
                f"got {cue.opacity!r} for beat {cue.beat_id!r}."
            )
        is_ken_burns = cue.mode == "cutaway" and cue.asset_kind == "keyframe" and cue.ken_burns
        # Omit `-loop 1` for Ken Burns keyframes because `zoompan` generates `d` frames itself.
        if is_ken_burns:
            argv.extend(["-i", asset_str])
        elif cue.asset_kind == "keyframe":
            argv.extend(["-loop", "1", "-i", asset_str])
        else:
            argv.extend(["-stream_loop", "-1", "-i", asset_str])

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
            # Center-anchored Ken Burns zoom synced to beat duration and start timestamp.
            if is_ken_burns:
                frames = max(1, round((cue.end_seconds - cue.start_seconds) * fps))
                chain += (
                    f",zoompan=z='min(1+0.08*on/{frames},1.08)'"
                    f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                    f":d={frames}:s={canvas_w}x{canvas_h}:fps={fps}"
                    f",setpts=PTS+{start_s}/TB"
                )
            ox, oy = "0", "0"

        # Apply alpha opacity when configured (or backdrop mode).
        if cue.opacity < 1.0 or cue.mode == "backdrop":
            chain += f",format=rgba,colorchannelmixer=aa={_fmt_num(cue.opacity)}"
        filters.append(f"[{idx}:v]{chain}{prep_label}")
        # Cap only infinite looped overlay inputs; finite Ken Burns clips must never cut [0:v].
        shortest_opt = ":shortest=1" if not is_ken_burns else ""
        filters.append(
            f"{cur_label}{prep_label}overlay=x={ox}:y={oy}"
            f":enable='between(t,{start_s},{end_s})':eof_action=pass{shortest_opt}{next_label}"
        )
        cur_label = next_label

    # Preserve base audio (0:a?) and subtitles (0:s?) with BT.709 tags; omit global -shortest.
    argv.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            cur_label,
            "-map",
            "0:a?",
            "-map",
            "0:s?",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-c:a",
            "copy",
            "-c:s",
            "copy",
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
    canvas_size: tuple[int, int] | None = None,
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
        canvas_size: Optional `(width, height)` override for preview renders.

    Returns:
        Path string of the composited MP4 (or `str(base_video_path)` when no overlays).

    Raises:
        RenderError: If inputs are missing/unsafe, timeout is invalid, or FFmpeg fails.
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

    # Validate raw paths before resolving to absolute paths and confirming existence.
    base_raw = _validate_input_path(str(base_video_path), "base_video_path")
    base_path = Path(base_raw).resolve()
    if not base_path.is_file():
        raise RenderError(f"Base video file not found: {base_path}")
    resolved_overlays: list[MediaOverlayCue] = []
    for idx, cue in enumerate(overlays):
        asset_raw = _validate_input_path(cue.asset_path, f"overlays[{idx}].asset_path")
        asset_abs = Path(asset_raw).resolve()
        if not asset_abs.is_file():
            raise RenderError(f"Overlay asset not found for beat {cue.beat_id!r}: {asset_abs}")
        resolved_overlays.append(replace(cue, asset_path=str(asset_abs)))

    cmd = build_broll_compositor_args(
        base_path,
        output_video_path,
        resolved_overlays,
        aspect_profile=aspect_profile,
        work_dir=work_dir,
        ffmpeg_bin=ffmpeg_bin,
        fps=fps,
        canvas_size=canvas_size,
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
