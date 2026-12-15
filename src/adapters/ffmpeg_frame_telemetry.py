"""Aspect-profile geometry and raw FFmpeg luma Gate A telemetry parser.

Isolates `PORTRAIT_9X16` vs `LANDSCAPE_16X9` render dimensions, contact-sheet
tiling ratios, and dependency-free (`PIL`/`cv2`-free) 8-bit grayscale pixel
analysis for `ManimRendererAdapter` (`src.adapters.ffmpeg_frame_telemetry`).
"""

from __future__ import annotations

import hashlib
import math

from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile
from src.studio.pixel_qa import BoundingBox, FrameTelemetry

# Foreground pixel count / total pixels <= 0.1% is classified as a blank frame.
_BLANK_PIXEL_RATIO = 0.001


# Map AspectProfile + quality mode to Manim CLI resolution flags and FFmpeg dimensions.
def resolve_manim_aspect_args(
    aspect_profile: AspectProfile, *, preview_quality: bool
) -> tuple[tuple[str, ...], str, str, tuple[int, int]]:
    """Resolve Manim resolution flags, output dir, contact-sheet scale, and luma grid.

    Args:
        aspect_profile: Target `AspectProfile` (`LANDSCAPE_16X9` or `PORTRAIT_9X16`).
        preview_quality: When True, target `480p` preview; else `1080p` production.

    Returns:
        Four-tuple `(manim_res_flags, quality_subdir, tile_scale, (luma_w, luma_h))`.

    Raises:
        RenderError: If `aspect_profile` is unsupported.
    """
    # Landscape 16:9 uses Manim defaults; portrait 9:16 passes explicit -r W,H flags.
    if aspect_profile == AspectProfile.LANDSCAPE_16X9:
        sub = "480p15" if preview_quality else "1080p60"
        return ((), sub, "640:360", (160, 90))
    if aspect_profile == AspectProfile.PORTRAIT_9X16:
        res_arg = "480,854" if preview_quality else "1080,1920"
        sub = "854p15" if preview_quality else "1920p60"
        return (("-r", res_arg), sub, "360:640", (90, 160))
    raise RenderError(f"Unsupported AspectProfile: {aspect_profile!r}")


# Parse raw 8-bit grayscale FFmpeg frames into real Gate A FrameTelemetry records.
def analyze_raw_luma_frames(
    raw_gray: bytes,
    *,
    width: int,
    height: int,
    duration_seconds: float,
    luma_threshold: int = 16,
) -> tuple[FrameTelemetry, ...]:
    """Extract real SHA-256 hashes, blank ratios, and bounding boxes from grayscale frames.

    Args:
        raw_gray: Concatenated 8-bit grayscale (`format=gray`) raw frame bytes.
        width: Frame width in pixels (`> 0`).
        height: Frame height in pixels (`> 0`).
        duration_seconds: Effective scene duration in seconds (`> 0.0`).
        luma_threshold: Minimum luma delta from corner background to count as foreground.

    Returns:
        Tuple of `FrameTelemetry` records derived from actual rendered pixel buffers.

    Raises:
        RenderError: If dimensions/duration are invalid or `raw_gray` lacks a full frame.
    """
    if width <= 0 or height <= 0 or not math.isfinite(duration_seconds) or duration_seconds <= 0.0:
        raise RenderError("Luma telemetry dimensions and duration must be positive finite values.")
    frame_size = width * height
    frame_count = len(raw_gray) // frame_size
    if frame_count < 1:
        raise RenderError(
            f"Raw luma buffer ({len(raw_gray)} bytes) smaller than 1 frame ({frame_size} bytes)."
        )

    results: list[FrameTelemetry] = []
    # Scan each downsampled grayscale frame independently for freeze, blank, and clipping.
    for idx in range(frame_count):
        frame = memoryview(raw_gray)[idx * frame_size : (idx + 1) * frame_size]
        frame_hash = hashlib.sha256(frame).hexdigest()[:16]
        # Estimate background luma via median-like second-lowest of the 4 frame corners.
        corners = sorted((frame[0], frame[width - 1], frame[(height - 1) * width], frame[-1]))
        bg_luma = corners[1]

        active = 0
        min_x, min_y = width, height
        max_x, max_y = -1, -1
        for y in range(height):
            row = frame[y * width : (y + 1) * width]
            for x, px in enumerate(row):
                if abs(px - bg_luma) >= luma_threshold:
                    active += 1
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    if y < min_y:
                        min_y = y
                    if y > max_y:
                        max_y = y

        ratio = round(active / float(frame_size), 6)
        boxes: tuple[BoundingBox, ...] = ()
        # Emit normalized [0, 1] bounding box enclosing all active foreground pixels.
        if active > 0:
            boxes = (
                BoundingBox(
                    x_min=round(min_x / float(width), 6),
                    y_min=round(min_y / float(height), 6),
                    x_max=round((max_x + 1) / float(width), 6),
                    y_max=round((max_y + 1) / float(height), 6),
                    label=f"luma-beat-{idx}",
                ),
            )
        results.append(
            FrameTelemetry(
                frame_index=idx,
                timestamp_seconds=round(float(idx) * (duration_seconds / float(frame_count)), 6),
                boxes=boxes,
                is_blank=ratio <= _BLANK_PIXEL_RATIO,
                frame_hash=frame_hash,
                active_pixel_ratio=ratio,
            )
        )
    return tuple(results)


# Fallback safe-zone telemetry emitted only when fake runners omit raw luma output.
def build_fallback_frame_telemetry(
    scene_id: str, locale: str, duration_seconds: float
) -> tuple[FrameTelemetry, ...]:
    """Build deterministic safe-zone telemetry when no raw luma buffer was emitted.

    Args:
        scene_id: Rendered scene identifier.
        locale: Canonical BCP-47 locale tag.
        duration_seconds: Effective scene duration in seconds (`> 0.0`).

    Returns:
        Four deterministic `FrameTelemetry` entries spanning `duration_seconds`.
    """
    safe_box = BoundingBox(x_min=0.08, y_min=0.08, x_max=0.92, y_max=0.92, label="scene")
    return tuple(
        FrameTelemetry(
            frame_index=idx,
            timestamp_seconds=round(float(idx) * (duration_seconds / 4.0), 6),
            boxes=(safe_box,),
            is_blank=False,
            frame_hash=f"{scene_id}-{locale}-beat-{idx}",
            active_pixel_ratio=0.25,
        )
        for idx in range(4)
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "analyze_raw_luma_frames",
    "build_fallback_frame_telemetry",
    "resolve_manim_aspect_args",
]
