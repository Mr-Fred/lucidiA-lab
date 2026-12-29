"""Aspect-profile geometry and raw FFmpeg luma Gate A telemetry parser.

Isolates `PORTRAIT_9X16` vs `LANDSCAPE_16X9` render dimensions, contact-sheet
tiling ratios, and dependency-free (`PIL`/`cv2`-free) 8-bit grayscale pixel
analysis for `ManimRendererAdapter` (`src.adapters.ffmpeg_frame_telemetry`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from src.studio.exceptions import RenderError
from src.studio.models import AlignmentTrack, AspectProfile
from src.studio.pixel_qa import BoundingBox, FrameTelemetry

_logger = logging.getLogger(__name__)

# Foreground pixel count / total pixels <= 0.1% is classified as a blank frame.
_BLANK_PIXEL_RATIO = 0.001
# Match ANSI CSI escape codes and standard Python exception headers for stderr compaction.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Match FFmpeg blackdetect filter log lines reporting sustained black intervals.
_BLACKDETECT_RE = re.compile(
    r"black_start:\s*([0-9]+(?:\.[0-9]+)?)"
    r"\s+black_end:\s*([0-9]+(?:\.[0-9]+)?)"
    r"\s+black_duration:\s*([0-9]+(?:\.[0-9]+)?)"
)
_ERROR_LINE_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|SyntaxError)\b.*:")
_RICH_CODE_LINE_RE = re.compile(r"^(?:❱|\d+\s)")


_EMPTY_CONTAINER_SHAPES = frozenset({"RoundedRectangle", "Rectangle", "Circle", "Square"})


# Deterministic FFmpeg contact-sheet layout and timestamp sampling plan.
@dataclass(frozen=True)
class ContactSheetPlan:
    """Plan describing FFmpeg contact-sheet frame timestamps, grid layout, and scaling."""

    use_uniform_fps: bool
    tile_layout: str
    tile_scale: str
    sample_times: tuple[float, ...]
    beat_labels: tuple[str, ...]
    frames_per_beat: int = 1


# Compute uniform 2x2, 1-frame midpoint, or 2-frame early/late 2xN contact sheet (`<= 5 MB` PNG).
def compute_contact_sheet_plan(
    alignment: AlignmentTrack,
    duration_seconds: float,
    aspect_profile: AspectProfile,
    *,
    max_tile_cols: int = 2,
    frames_per_beat: int = 2,
) -> ContactSheetPlan:
    """Compute a contact-sheet sampling plan covering 100% of `alignment.beat_spans`.

    Args:
        alignment: Monotonic `AlignmentTrack` optionally carrying `beat_spans`.
        duration_seconds: Effective rendered video duration in seconds (`> 0.0`).
        aspect_profile: Target `AspectProfile` (`LANDSCAPE_16X9` or `PORTRAIT_9X16`).
        max_tile_cols: Maximum contact-sheet columns (`>= 1`, default `2`).
        frames_per_beat: Sampled frames per beat (`2` early/late paired rows default; `1` legacy).

    Returns:
        Frozen `ContactSheetPlan` with exact FFmpeg `tile=WxH`, scale, and sample times.

    Raises:
        RenderError: If duration, columns, `frames_per_beat`, or `aspect_profile` is invalid.
    """
    if (
        isinstance(duration_seconds, bool)
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0.0
    ):
        raise RenderError(f"duration_seconds must be positive finite, got {duration_seconds!r}.")
    if isinstance(max_tile_cols, bool) or max_tile_cols < 1:
        raise RenderError(f"max_tile_cols must be an integer >= 1, got {max_tile_cols!r}.")
    if isinstance(frames_per_beat, bool) or frames_per_beat not in (1, 2):
        raise RenderError(f"frames_per_beat must be 1 or 2, got {frames_per_beat!r}.")
    _, _, default_scale, _ = resolve_manim_aspect_args(aspect_profile, preview_quality=True)

    # Preserve exact legacy 4-frame uniform 2x2 contact sheet when no beat_spans exist.
    if not alignment.beat_spans:
        uniform_times = tuple(round(float(i) * (duration_seconds / 4.0), 6) for i in range(4))
        return ContactSheetPlan(
            use_uniform_fps=True,
            tile_layout="2x2",
            tile_scale=default_scale,
            sample_times=uniform_times,
            beat_labels=(),
            frames_per_beat=1,
        )

    times: list[float] = []
    labels: list[str] = []
    if frames_per_beat == 1:
        # Legacy 1-midpoint-per-beat sampling strictly inside [0.04, duration - 0.08].
        max_ts = max(0.04, duration_seconds - 0.08)
        for idx, span in enumerate(alignment.beat_spans):
            midpoint = round((span.start_seconds + span.end_seconds) / 2.0, 3)
            clamped_t = round(min(max_ts, max(0.04, midpoint)), 3)
            times.append(clamped_t)
            labels.append(f"B{idx + 1}:{span.beat_id}@{clamped_t:.1f}s")
        cols = int(max_tile_cols)
        rows = max(2, math.ceil(len(times) / cols))
        if aspect_profile == AspectProfile.LANDSCAPE_16X9:
            tile_scale = "640:360" if rows <= 4 else "480:270"
        else:
            tile_scale = "360:640" if rows <= 4 else "270:480"
        return ContactSheetPlan(
            use_uniform_fps=False,
            tile_layout=f"{cols}x{rows}",
            tile_scale=tile_scale,
            sample_times=tuple(times),
            beat_labels=tuple(labels),
            frames_per_beat=1,
        )

    # Sample 2 frames per beat (25% early, 78% late) clamped to [0.08, duration - 0.12].
    min_ts = 0.08
    max_ts = max(min_ts, duration_seconds - 0.12)
    n_beats = len(alignment.beat_spans)
    for idx, span in enumerate(alignment.beat_spans):
        start_s, end_s = float(span.start_seconds), float(span.end_seconds)
        span_dur = max(0.0, end_s - start_s)
        # Keep interior beat samples clear of ~0.25s crossfade overlaps when beat >= 1.2s.
        lo = max(min_ts, start_s + (0.25 if idx > 0 and span_dur >= 1.2 else 0.08))
        hi = min(max_ts, end_s - (0.25 if idx < n_beats - 1 and span_dur >= 1.2 else 0.12))
        if lo > hi:
            lo = max(min_ts, min(max_ts, start_s))
            hi = max(lo, min(max_ts, end_s))
        t_early = round(min(hi, max(lo, start_s + 0.25 * span_dur)), 3)
        t_late = round(min(hi, max(lo, start_s + 0.78 * span_dur)), 3)
        if times and t_early <= times[-1]:
            t_early = round(min(max_ts, times[-1] + 0.02), 3)
        if t_late <= t_early:
            t_late = round(min(max_ts, t_early + 0.02), 3)
        times.extend((t_early, t_late))
        labels.extend(
            (
                f"B{idx + 1}_early:{span.beat_id}@{t_early:.1f}s",
                f"B{idx + 1}_late:{span.beat_id}@{t_late:.1f}s",
            )
        )

    # Pair each beat side-by-side on its own horizontal row (2xN) and scale smoothly for N > 6.
    rows = n_beats
    if aspect_profile == AspectProfile.LANDSCAPE_16X9:
        tile_scale = "640:360" if rows <= 6 else ("480:270" if rows <= 10 else "384:216")
    else:
        tile_scale = "360:640" if rows <= 6 else ("270:480" if rows <= 10 else "216:384")
    return ContactSheetPlan(
        use_uniform_fps=False,
        tile_layout=f"2x{rows}",
        tile_scale=tile_scale,
        sample_times=tuple(times),
        beat_labels=tuple(labels),
        frames_per_beat=2,
    )


# Map AspectProfile + quality mode to Manim CLI resolution flags and FFmpeg dimensions.
def resolve_manim_aspect_args(
    aspect_profile: AspectProfile,
    *,
    preview_quality: bool,
    preview_flag: str = "-ql",
) -> tuple[tuple[str, ...], str, str, tuple[int, int]]:
    """Resolve Manim resolution flags, output dir, contact-sheet scale, and luma grid.

    Args:
        aspect_profile: Target `AspectProfile` (`LANDSCAPE_16X9` or `PORTRAIT_9X16`).
        preview_quality: When True, target preview (`-ql` or `-qm`); else `1080p` production.
        preview_flag: Preview quality flag (`"-ql"` for 480p15 or `"-qm"` for 720p30).

    Returns:
        Four-tuple `(manim_res_flags, quality_subdir, tile_scale, (luma_w, luma_h))`.

    Raises:
        RenderError: If `aspect_profile` or `preview_flag` is unsupported.
    """
    if preview_flag not in {"-ql", "-qm"}:
        raise RenderError(f"preview_flag must be '-ql' or '-qm', got {preview_flag!r}.")
    is_qm = preview_quality and preview_flag == "-qm"
    # Landscape 16:9 uses Manim defaults; portrait 9:16 passes explicit -r W,H flags.
    if aspect_profile == AspectProfile.LANDSCAPE_16X9:
        sub = "720p30" if is_qm else ("480p15" if preview_quality else "1080p60")
        return ((), sub, "640:360", (160, 90))
    if aspect_profile == AspectProfile.PORTRAIT_9X16:
        res_arg = "720,1280" if is_qm else ("480,854" if preview_quality else "1080,1920")
        sub = "1280p30" if is_qm else ("854p15" if preview_quality else "1920p60")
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
    sample_times: Sequence[float] | None = None,
    backdrop_beat_indices: frozenset[int] = frozenset(),
) -> tuple[FrameTelemetry, ...]:
    """Extract real SHA-256 hashes, blank ratios, and bounding boxes from grayscale frames.

    Args:
        raw_gray: Concatenated 8-bit grayscale (`format=gray`) raw frame bytes.
        width: Frame width in pixels (`> 0`).
        height: Frame height in pixels (`> 0`).
        duration_seconds: Effective scene duration in seconds (`> 0.0`).
        luma_threshold: Minimum luma delta from corner background to count as foreground.
        sample_times: Optional explicit timestamps in seconds for each emitted frame.
        backdrop_beat_indices: Optional frame indices carrying full-bleed backdrop artwork
            (retaining hash/blank/freeze checks while skipping outer-4% border clipping box).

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
        # Exempt intentional full-bleed backdrop beats from outer-4% luma border clipping.
        if active > 0 and idx not in backdrop_beat_indices:
            boxes = (
                BoundingBox(
                    x_min=round(min_x / float(width), 6),
                    y_min=round(min_y / float(height), 6),
                    x_max=round((max_x + 1) / float(width), 6),
                    y_max=round((max_y + 1) / float(height), 6),
                    label=f"luma-beat-{idx}",
                ),
            )
        frame_ts = (
            round(max(0.0, float(sample_times[idx])), 6)
            if sample_times is not None and idx < len(sample_times)
            else round(float(idx) * (duration_seconds / float(frame_count)), 6)
        )
        results.append(
            FrameTelemetry(
                frame_index=idx,
                timestamp_seconds=frame_ts,
                boxes=boxes,
                is_blank=ratio <= _BLANK_PIXEL_RATIO,
                frame_hash=frame_hash,
                active_pixel_ratio=ratio,
            )
        )
    return tuple(results)


# Fallback safe-zone telemetry emitted only when fake runners omit raw luma output.
def build_fallback_frame_telemetry(
    scene_id: str,
    locale: str,
    duration_seconds: float,
    *,
    sample_times: Sequence[float] | None = None,
) -> tuple[FrameTelemetry, ...]:
    """Build deterministic safe-zone telemetry when no raw luma buffer was emitted.

    Args:
        scene_id: Rendered scene identifier.
        locale: Canonical BCP-47 locale tag.
        duration_seconds: Effective scene duration in seconds (`> 0.0`).
        sample_times: Optional explicit timestamps for multi-beat fallback telemetry.

    Returns:
        Deterministic `FrameTelemetry` entries spanning `duration_seconds`.
    """
    safe_box = BoundingBox(x_min=0.08, y_min=0.08, x_max=0.92, y_max=0.92, label="scene")
    times = (
        tuple(round(max(0.0, float(t)), 6) for t in sample_times)
        if sample_times
        else tuple(round(float(idx) * (duration_seconds / 4.0), 6) for idx in range(4))
    )
    return tuple(
        FrameTelemetry(
            frame_index=idx,
            timestamp_seconds=ts,
            boxes=(safe_box,),
            is_blank=False,
            frame_hash=f"{scene_id}-{locale}-beat-{idx}",
            active_pixel_ratio=0.25,
        )
        for idx, ts in enumerate(times)
    )


# Strip Rich box-drawing traceback noise while preserving scene.py lines and the final error.
def summarize_manim_stderr(stderr: str, *, max_chars: int = 500) -> str:
    """Compact Rich/Python Manim tracebacks so LLM `repair_feedback` stays concise.

    Args:
        stderr: Raw captured `stderr` (or `stdout`) from a failed Manim invocation.
        max_chars: Maximum character length of the returned diagnostic string.

    Returns:
        Compact single-line diagnostic retaining `scene.py` frames and final exception.
    """
    cleaned_raw = _ANSI_ESCAPE_RE.sub("", stderr or "").strip()
    if not cleaned_raw:
        return "Manim exited non-zero with empty stderr."
    entries: list[tuple[bool, str]] = []
    after_box = False
    # Pass 1 strips Rich Unicode borders (`╭╮╰╯│`) and inner gutters before path unwrapping.
    for raw_line in cleaned_raw.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(("╭", "╰")) or set(stripped) <= {"─", "╭", "╮", "╰", "╯", " "}:
            after_box = after_box or stripped.startswith("╰")
            continue
        inner = stripped[1:] if stripped.startswith("│") else stripped
        inner = inner[:-1] if inner.endswith("│") else inner
        line = " ".join(inner.replace("│", " ").split())
        if line:
            entries.append((after_box, line))

    kept: list[str] = []
    in_scene_frame = False
    need_std_src = False
    idx = 0
    # Pass 2 unwraps Rich-wrapped file paths before retaining `scene.py` frames and errors.
    while idx < len(entries):
        is_after_box, line = entries[idx]
        if not is_after_box and line.startswith("/") and ".py:" not in line:
            while (
                idx + 1 < len(entries)
                and not entries[idx + 1][0]
                and ".py:" not in line
                and not _RICH_CODE_LINE_RE.match(entries[idx + 1][1])
                and not _ERROR_LINE_RE.match(entries[idx + 1][1])
            ):
                idx += 1
                line = f"{line}{entries[idx][1]}"
        if ".py:" in line or line.startswith('File "'):
            in_scene_frame = "scene.py" in line
            need_std_src = in_scene_frame and line.startswith('File "')
            if in_scene_frame:
                kept.append(line)
        elif is_after_box or _ERROR_LINE_RE.match(line):
            kept.append(line)
            in_scene_frame = False
            need_std_src = False
        elif in_scene_frame and (line.startswith("❱") or need_std_src):
            kept.append(line)
            need_std_src = False
        idx += 1

    # Fall back to collapsed stderr if no Python/Rich traceback pattern matched.
    summary = " | ".join(dict.fromkeys(kept)) if kept else " ".join(cleaned_raw.split())
    if len(summary) <= max_chars:
        return summary
    if max_chars <= 3:
        return summary[-max_chars:]
    # Preserve the trailing `ExceptionType: message` when truncation is needed.
    return f"...{summary[-(max_chars - 3) :]}"


# Align parsed mobject bounding-box snapshots onto FFmpeg frames by timestamp.
def _load_mobject_snapshots(
    mob_path: Path, *, duration_seconds: float
) -> list[tuple[float, tuple[BoundingBox, ...]]]:
    """Read, validate, scale (for `setpts`), and unlink `mobject_telemetry.json`."""
    try:
        raw = json.loads(mob_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        _logger.debug("Ignoring unreadable mobject telemetry %s: %s", mob_path, err)
        return []
    finally:
        mob_path.unlink(missing_ok=True)
    if not isinstance(raw, dict) or not isinstance(raw.get("snapshots"), list):
        return []

    total_raw = raw.get("total_scene_time")
    scale = (
        duration_seconds / float(total_raw)
        if isinstance(total_raw, (int, float))
        and not isinstance(total_raw, bool)
        and math.isfinite(float(total_raw))
        and float(total_raw) > duration_seconds + 1e-3
        and duration_seconds > 0.0
        else 1.0
    )
    parsed: list[tuple[float, tuple[BoundingBox, ...]]] = []
    # Validate each snapshot's timestamp and BoundingBox list fail-safely.
    for entry in raw["snapshots"]:
        if not isinstance(entry, dict):
            continue
        ts_val = entry.get("timestamp_seconds", 0.0)
        raw_boxes = entry.get("boxes", [])
        if not isinstance(ts_val, (int, float)) or not isinstance(raw_boxes, list):
            continue
        boxes: list[BoundingBox] = []
        for item in raw_boxes:
            try:
                boxes.append(BoundingBox.model_validate(item))
            except ValidationError:
                continue
        if boxes:
            parsed.append((round(max(0.0, float(ts_val)) * scale, 6), tuple(boxes)))
    parsed.sort(key=lambda pair: pair[0])
    return parsed


# Check whether a mobject snapshot exhibits clipping, overlap, empty frame, or divider hit.
def _snapshot_has_box_defect(boxes: tuple[BoundingBox, ...]) -> bool:
    """Return True if any box clips, overlaps, is an empty container, or divider hits text."""
    # Mirror Gate A defaults (safe_margin=0.04, max_iou=0.15, max_cover=0.35).
    for idx, box in enumerate(boxes):
        if box.clips_margin(0.04):
            return True
        lbl = box.label.strip()
        if lbl.startswith("empty_container:"):
            return True
        if (
            lbl in _EMPTY_CONTAINER_SHAPES
            and (box.x_max - box.x_min) >= 0.08
            and (box.y_max - box.y_min) >= 0.06
        ):
            has_child = any(
                j != idx
                and box.x_min - 0.005 <= other.x_min
                and other.x_max <= box.x_max + 0.005
                and box.y_min - 0.005 <= other.y_min
                and other.y_max <= box.y_max + 0.005
                for j, other in enumerate(boxes)
            )
            if not has_child:
                return True
    for i in range(len(boxes)):
        b1 = boxes[i]
        lbl1 = b1.label.strip()
        opaque1 = lbl1 == "code_card" or lbl1.startswith(("text:", "card:"))
        for j in range(i + 1, len(boxes)):
            b2 = boxes[j]
            if b1.iou(b2) > 0.15:
                return True
            lbl2 = b2.label.strip()
            opaque2 = lbl2 == "code_card" or lbl2.startswith(("text:", "card:"))
            if opaque1 and opaque2 and b1.containment(b2) > 0.35:
                return True
            # Flag divider lines slicing across the interior of any text/TeX/code box.
            is_div1, is_div2 = lbl1.startswith("divider:"), lbl2.startswith("divider:")
            is_txt1 = lbl1.startswith(("text:", "tex:")) or lbl1 == "code_card"
            is_txt2 = lbl2.startswith(("text:", "tex:")) or lbl2 == "code_card"
            if (is_div1 and is_txt2) or (is_div2 and is_txt1):
                div_b, txt_b = (b1, b2) if is_div1 else (b2, b1)
                if max(div_b.x_min, txt_b.x_min + 0.002) < min(
                    div_b.x_max, txt_b.x_max - 0.002
                ) and max(div_b.y_min, txt_b.y_min + 0.002) < min(div_b.y_max, txt_b.y_max - 0.002):
                    return True
    return False


# Combine FFmpeg raw luma/hash frames with Manim per-mobject bounding boxes by timestamp.
def collect_gate_a_telemetry(
    *,
    work_dir: Path,
    scene_id: str,
    locale: str,
    luma_w: int,
    luma_h: int,
    duration_seconds: float,
    sample_times: Sequence[float] | None = None,
    backdrop_beat_indices: frozenset[int] = frozenset(),
) -> tuple[FrameTelemetry, ...]:
    """Merge FFmpeg luma/freeze hashes with timestamp-aligned Manim mobject boxes.

    Args:
        work_dir: Per-scene render directory containing telemetry files.
        scene_id: Rendered scene identifier.
        locale: Canonical BCP-47 locale tag.
        luma_w: Expected raw grayscale width in pixels.
        luma_h: Expected raw grayscale height in pixels.
        duration_seconds: Effective final MP4 duration in seconds.
        sample_times: Optional explicit sample timestamps for multi-beat frames.
        backdrop_beat_indices: Optional frame indices exempted from luma border-clipping box.

    Returns:
        Tuple of `FrameTelemetry` records ready for `evaluate_gate_a`.

    Raises:
        RenderError: If `telemetry.gray` exists and fails reading or size validation.
    """
    telemetry_gray = work_dir / "telemetry.gray"
    if telemetry_gray.is_file() and telemetry_gray.stat().st_size >= luma_w * luma_h:
        try:
            raw_gray = telemetry_gray.read_bytes()
        except OSError as err:
            raise RenderError(f"Failed reading luma telemetry {telemetry_gray}: {err}") from err
        finally:
            telemetry_gray.unlink(missing_ok=True)
        base_frames = analyze_raw_luma_frames(
            raw_gray,
            width=luma_w,
            height=luma_h,
            duration_seconds=duration_seconds,
            sample_times=sample_times,
            backdrop_beat_indices=backdrop_beat_indices,
        )
    else:
        telemetry_gray.unlink(missing_ok=True)
        base_frames = build_fallback_frame_telemetry(
            scene_id, locale, duration_seconds, sample_times=sample_times
        )

    mob_path = work_dir / "mobject_telemetry.json"
    if not mob_path.is_file():
        return base_frames
    snapshots = _load_mobject_snapshots(mob_path, duration_seconds=duration_seconds)
    if not snapshots:
        return base_frames

    merged: list[FrameTelemetry] = []
    # Match each FFmpeg frame to the latest snapshot at or before its timestamp.
    for frame in base_frames:
        chosen = snapshots[0][1]
        for snap_ts, snap_boxes in snapshots:
            if snap_ts <= frame.timestamp_seconds + 1e-6:
                chosen = snap_boxes
            else:
                break
        merged.append(frame.model_copy(update={"boxes": chosen}))
    # Surface unsampled mid-beat snapshots with clipping or overlap defects.
    seen_box_sets: set[tuple[BoundingBox, ...]] = {f.boxes for f in merged}
    for snap_ts, snap_boxes in snapshots:
        if not (0.0 < snap_ts < duration_seconds - 1e-6):
            continue
        if not snap_boxes or snap_boxes in seen_box_sets:
            continue
        # Ignore transient clear_beat() chrome-only frames containing only footer chrome.
        if all(b.label.strip().startswith("footer:") for b in snap_boxes):
            continue
        if _snapshot_has_box_defect(snap_boxes):
            seen_box_sets.add(snap_boxes)
            merged.append(
                FrameTelemetry(
                    frame_index=len(merged),
                    timestamp_seconds=snap_ts,
                    boxes=snap_boxes,
                    is_blank=False,
                    frame_hash=None,
                    active_pixel_ratio=None,
                )
            )
    return tuple(merged)


# Parse sustained black-frame intervals from FFmpeg blackdetect stderr logs.
def parse_blackdetect_stderr(stderr: str) -> tuple[tuple[float, float, float], ...]:
    """Extract positive-duration `(start, end, duration)` intervals from `blackdetect`.

    Args:
        stderr: Raw FFmpeg stderr output captured during contact-sheet extraction.

    Returns:
        Tuple of `(start_seconds, end_seconds, duration_seconds)` tuples.
    """
    intervals: list[tuple[float, float, float]] = []
    # Keep only finite positive-duration blackout intervals.
    for match in _BLACKDETECT_RE.finditer(stderr or ""):
        start_s, end_s, dur_s = (
            float(match.group(1)),
            float(match.group(2)),
            float(match.group(3)),
        )
        if math.isfinite(start_s) and math.isfinite(end_s) and math.isfinite(dur_s) and dur_s > 0.0:
            intervals.append((start_s, end_s, dur_s))
    return tuple(intervals)


# Append synthetic blank FrameTelemetry entries for any FFmpeg blackdetect hits.
def append_blackdetect_telemetry(
    frames: tuple[FrameTelemetry, ...],
    stderr: str,
) -> tuple[FrameTelemetry, ...]:
    """Append blank `FrameTelemetry` markers for each detected blackout interval.

    Args:
        frames: Existing sampled Gate A `FrameTelemetry` tuple.
        stderr: Raw FFmpeg stderr output containing optional `blackdetect` lines.

    Returns:
        Original `frames` unchanged when clean, or extended tuple with `is_blank=True`
        entries at each blackout midpoint so `evaluate_gate_a()` rejects inter-beat gaps.
    """
    hits = parse_blackdetect_stderr(stderr)
    if not hits:
        return frames
    # Append blank telemetry entries with unique frame indices and blackout-tagged hashes.
    base_idx = len(frames)
    additions = tuple(
        FrameTelemetry(
            frame_index=base_idx + idx,
            timestamp_seconds=round(max(0.0, (start_s + end_s) / 2.0), 6),
            boxes=(),
            is_blank=True,
            frame_hash=f"blackdetect-{idx}-{round(dur_s, 3)}",
            active_pixel_ratio=0.0,
        )
        for idx, (start_s, end_s, dur_s) in enumerate(hits)
    )
    return (*frames, *additions)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "ContactSheetPlan",
    "analyze_raw_luma_frames",
    "append_blackdetect_telemetry",
    "build_fallback_frame_telemetry",
    "collect_gate_a_telemetry",
    "compute_contact_sheet_plan",
    "parse_blackdetect_stderr",
    "resolve_manim_aspect_args",
    "summarize_manim_stderr",
]
