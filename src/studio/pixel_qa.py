"""Pure Gate A deterministic pixel-telemetry validator (`P2-EC-06`).

Evaluates sampled frame bounding boxes, blank/frozen frame indicators, pairwise
overlap IoU, safe-margin border clipping, and scene-vs-audio duration drift with
zero external image/CV dependencies (`PIL`/`cv2`).
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    model_validator,
)

from src.studio.exceptions import PixelQaError

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Frames with <= 0.1% active pixels are treated as effectively blank.
_BLANK_ACTIVE_RATIO_THRESHOLD = 0.001
# Flag opaque content pairs when the smaller box is > 35% buried inside the larger box.
_MAX_OPAQUE_CONTAINMENT = 0.35


# Identify solid text/card/code boxes where containment means real visual occlusion.
def _is_opaque_content_label(label: str) -> bool:
    """Return True for opaque text, card, or code labels (excluding icons and footers).

    Args:
        label: Telemetry label attached to a `BoundingBox`.

    Returns:
        True when `label` equals `"code_card"` or starts with `"text:"` or `"card:"`.
    """
    cleaned = label.strip()
    return cleaned == "code_card" or cleaned.startswith(("text:", "card:"))


# Normalized [0, 1] frame-space bounding box supporting IoU and safe-margin checks.
class BoundingBox(BaseModel):
    """Normalized `[0.0, 1.0]` frame-space bounding box for rendered visual elements."""

    model_config = _STRICT_CONFIG

    x_min: StrictFloat = Field(ge=0.0, le=1.0)
    y_min: StrictFloat = Field(ge=0.0, le=1.0)
    x_max: StrictFloat = Field(ge=0.0, le=1.0)
    y_max: StrictFloat = Field(ge=0.0, le=1.0)
    label: str = ""

    @model_validator(mode="after")
    def _validate_positive_area(self) -> BoundingBox:
        """Ensure bounding box coordinates span positive width and height.

        Returns:
            Validated `BoundingBox` instance.

        Raises:
            ValueError: If `x_min >= x_max` or `y_min >= y_max`.
        """
        # Reject zero-area or inverted bounding boxes at validation time.
        if self.x_min >= self.x_max or self.y_min >= self.y_max:
            raise ValueError("BoundingBox must satisfy x_min < x_max and y_min < y_max.")
        return self

    def iou(self, other: BoundingBox) -> float:
        """Compute Intersection-over-Union with another normalized `BoundingBox`.

        Args:
            other: Second bounding box in the same frame.

        Returns:
            IoU score in `[0.0, 1.0]`.
        """
        # Compute axis-aligned intersection rectangle.
        inter_x_min = max(self.x_min, other.x_min)
        inter_y_min = max(self.y_min, other.y_min)
        inter_x_max = min(self.x_max, other.x_max)
        inter_y_max = min(self.y_max, other.y_max)
        if inter_x_max <= inter_x_min or inter_y_max <= inter_y_min:
            return 0.0
        inter_area = (inter_x_max - inter_x_min) * (inter_y_max - inter_y_min)
        area_self = (self.x_max - self.x_min) * (self.y_max - self.y_min)
        area_other = (other.x_max - other.x_min) * (other.y_max - other.y_min)
        union_area = area_self + area_other - inter_area
        if union_area <= 0.0:
            return 0.0
        return round(min(1.0, inter_area / union_area), 6)

    def containment(self, other: BoundingBox) -> float:
        """Compute intersection area divided by the smaller box's area.

        Args:
            other: Second bounding box in the same frame.

        Returns:
            Containment score in `[0.0, 1.0]`.
        """
        # Compute axis-aligned intersection rectangle relative to the smaller box.
        inter_x_min = max(self.x_min, other.x_min)
        inter_y_min = max(self.y_min, other.y_min)
        inter_x_max = min(self.x_max, other.x_max)
        inter_y_max = min(self.y_max, other.y_max)
        if inter_x_max <= inter_x_min or inter_y_max <= inter_y_min:
            return 0.0
        inter_area = (inter_x_max - inter_x_min) * (inter_y_max - inter_y_min)
        area_self = (self.x_max - self.x_min) * (self.y_max - self.y_min)
        area_other = (other.x_max - other.x_min) * (other.y_max - other.y_min)
        min_area = min(area_self, area_other)
        if min_area <= 0.0:
            return 0.0
        return round(min(1.0, inter_area / min_area), 6)

    def clips_margin(self, safe_margin: float) -> bool:
        """Return True when any edge intrudes inside the normalized `safe_margin` border.

        Args:
            safe_margin: Normalized edge margin in `(0.0, 0.5)`.

        Returns:
            True if the box crosses the left, top, right, or bottom safe margin.

        Raises:
            PixelQaError: If `safe_margin` is non-finite, a bool, or not in `(0.0, 0.5)`.
        """
        margin = _validate_finite_float(safe_margin, "safe_margin")
        if not (0.0 < margin < 0.5):
            raise PixelQaError(f"safe_margin must be in (0.0, 0.5), got {margin!r}.")
        # Use 1e-9 tolerance so exact IEEE-754 decimals like `1.0 - 0.07` do not false-positive.
        tol = 1e-9
        return (
            self.x_min < margin - tol
            or self.y_min < margin - tol
            or self.x_max > (1.0 - margin + tol)
            or self.y_max > (1.0 - margin + tol)
        )


# Telemetry snapshot for a single sampled video frame.
class FrameTelemetry(BaseModel):
    """Per-frame deterministic telemetry extracted by a renderer or pixel sampler."""

    model_config = _STRICT_CONFIG

    frame_index: StrictInt = Field(ge=0)
    timestamp_seconds: StrictFloat = Field(ge=0.0)
    boxes: tuple[BoundingBox, ...] = ()
    is_blank: StrictBool = False
    frame_hash: str | None = None
    active_pixel_ratio: StrictFloat | None = Field(default=None, ge=0.0, le=1.0)


# Frozen Gate A verdict summarizing frame-level and duration-level defects.
class GateAReport(BaseModel):
    """Deterministic Gate A QA verdict summarizing geometric and timing checks."""

    model_config = _STRICT_CONFIG

    passed: StrictBool
    checked_frames: StrictInt = Field(ge=0)
    clipped_frames: tuple[StrictInt, ...]
    blank_frames: tuple[StrictInt, ...]
    frozen_frames: tuple[StrictInt, ...]
    overlapping_frames: tuple[StrictInt, ...]
    max_observed_iou: StrictFloat = Field(ge=0.0, le=1.0)
    duration_drift_seconds: StrictFloat = Field(ge=0.0)
    violations: tuple[str, ...]


# Guard numeric inputs against bool coercion and NaN/Inf values.
def _validate_finite_float(value: float, name: str) -> float:
    """Validate that a numeric parameter is a non-bool finite float.

    Args:
        value: Input number to validate.
        name: Parameter name for error reporting.

    Returns:
        Validated `float` value.

    Raises:
        PixelQaError: If `value` is a bool, non-numeric, or non-finite.
    """
    # Reject bools explicitly because `isinstance(True, int)` is True in Python.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PixelQaError(f"{name} must be a finite number, got {value!r}.")
    return float(value)


# Deterministic Gate A contract evaluator (`P2-EC-06`).
def evaluate_gate_a(
    frames: Sequence[FrameTelemetry],
    *,
    scene_duration_seconds: float,
    alignment_duration_seconds: float,
    safe_margin: float = 0.04,
    max_duration_drift: float = 0.35,
    max_overlap_iou: float = 0.15,
    raw_video_duration_seconds: float | None = None,
    max_tpad_seconds: float = 2.5,
) -> GateAReport:
    """Run deterministic Gate A QA checks on sampled frame telemetry (`P2-EC-06`).

    Args:
        frames: Sequence of `FrameTelemetry` snapshots sampled from the render.
        scene_duration_seconds: Actual rendered video duration in seconds.
        alignment_duration_seconds: Expected narration alignment duration in seconds.
        safe_margin: Normalized edge safe-margin threshold (default `0.04`, i.e., 4%).
        max_duration_drift: Maximum allowed absolute duration mismatch in seconds.
        max_overlap_iou: Maximum allowed pairwise bounding-box IoU within a frame.
        raw_video_duration_seconds: Optional pre-`tpad` Manim duration in seconds.
        max_tpad_seconds: Maximum allowed `tpad` tail clone duration before failing.

    Returns:
        Frozen `GateAReport` summarizing clipped, blank, frozen, and overlapping
        frames, observed IoU, duration drift, and human-readable violations.

    Raises:
        PixelQaError: If durations, margin, drift, or IoU parameters are invalid.
    """
    scene_dur = _validate_finite_float(scene_duration_seconds, "scene_duration_seconds")
    align_dur = _validate_finite_float(alignment_duration_seconds, "alignment_duration_seconds")
    margin = _validate_finite_float(safe_margin, "safe_margin")
    max_drift = _validate_finite_float(max_duration_drift, "max_duration_drift")
    max_iou = _validate_finite_float(max_overlap_iou, "max_overlap_iou")
    max_tpad = _validate_finite_float(max_tpad_seconds, "max_tpad_seconds")

    # Enforce domain bounds on durations, safe margin, drift, and IoU thresholds.
    if scene_dur <= 0.0 or align_dur <= 0.0:
        raise PixelQaError("scene_duration_seconds and alignment_duration_seconds must be > 0.0.")
    if not (0.0 < margin < 0.5):
        raise PixelQaError(f"safe_margin must be in (0.0, 0.5), got {margin!r}.")
    if max_drift < 0.0 or max_tpad < 0.0:
        raise PixelQaError("max_duration_drift and max_tpad_seconds must be >= 0.0.")
    if not (0.0 <= max_iou <= 1.0):
        raise PixelQaError(f"max_overlap_iou must be in [0.0, 1.0], got {max_iou!r}.")

    # Compute scene-vs-alignment duration drift before inspecting sampled frames.
    drift = round(abs(scene_dur - align_dur), 6)
    violations: list[str] = []
    if drift > max_drift:
        direction = "too long" if scene_dur > align_dur else "too short"
        violations.append(
            f"Duration drift {drift:.4f}s exceeds maximum {max_drift:.4f}s "
            f"(scene={scene_dur:.2f}s is {direction} vs audio={align_dur:.2f}s)."
        )
    # Catch long `tpad` tail clones caused by ending construct() before audio completes.
    if raw_video_duration_seconds is not None:
        raw_dur = _validate_finite_float(raw_video_duration_seconds, "raw_video_duration_seconds")
        if raw_dur <= 0.0:
            raise PixelQaError("raw_video_duration_seconds must be > 0.0.")
        if align_dur - raw_dur > max_tpad:
            violations.append(
                f"Raw video ({raw_dur:.2f}s) is {align_dur - raw_dur:.2f}s shorter than audio "
                f"({align_dur:.2f}s), exceeding max_tpad_seconds ({max_tpad:.2f}s); "
                "use stage.hold_until(clock.beat_end(beat_id)) and "
                "stage.hold_until(clock.total_duration)."
            )

    if not frames:
        violations.append("No frames sampled for Gate A evaluation.")
        return GateAReport(
            passed=False,
            checked_frames=0,
            clipped_frames=(),
            blank_frames=(),
            frozen_frames=(),
            overlapping_frames=(),
            max_observed_iou=0.0,
            duration_drift_seconds=drift,
            violations=tuple(violations),
        )

    # Sort frames chronologically so consecutive freeze detection is order-independent.
    ordered = sorted(frames, key=lambda frame: (frame.timestamp_seconds, frame.frame_index))
    clipped: list[int] = []
    clipped_details: list[str] = []
    blank: list[int] = []
    chrome_only_frames: list[int] = []
    frozen: list[int] = []
    overlapping: list[int] = []
    overlap_details: list[str] = []
    max_observed_iou = 0.0
    prev_hash: str | None = None

    # Inspect each frame deterministically for clipping, blankness, freeze, and overlap.
    for frame in ordered:
        frame_clipped = False
        for box in frame.boxes:
            if box.clips_margin(margin):
                frame_clipped = True
                if lbl := box.label.strip():
                    clipped_details.append(f"frame {frame.frame_index}:{lbl}")
        if frame_clipped:
            clipped.append(frame.frame_index)
        # Treat chrome-only frames (footer:* with no content boxes) as blank stages.
        chrome_only = bool(frame.boxes) and all(
            b.label.strip().startswith("footer:") for b in frame.boxes
        )
        if chrome_only:
            chrome_only_frames.append(frame.frame_index)
        if (
            frame.is_blank
            or chrome_only
            or (
                frame.active_pixel_ratio is not None
                and frame.active_pixel_ratio <= _BLANK_ACTIVE_RATIO_THRESHOLD
            )
        ):
            blank.append(frame.frame_index)
        normalized_hash = frame.frame_hash.strip() if frame.frame_hash is not None else ""
        if normalized_hash:
            if prev_hash is not None and normalized_hash == prev_hash:
                frozen.append(frame.frame_index)
            prev_hash = normalized_hash
        elif frame.active_pixel_ratio is not None or frame.is_blank:
            # Keep prev_hash intact across inserted mobject-only diagnostic snapshots.
            prev_hash = None

        # Evaluate unordered bounding-box pairs within the frame for overlap IoU and burial.
        frame_overlapped = False
        for i in range(len(frame.boxes)):
            for j in range(i + 1, len(frame.boxes)):
                box_a, box_b = frame.boxes[i], frame.boxes[j]
                iou_val = box_a.iou(box_b)
                if iou_val > max_observed_iou:
                    max_observed_iou = iou_val
                cont_val = (
                    box_a.containment(box_b)
                    if (
                        _is_opaque_content_label(box_a.label)
                        and _is_opaque_content_label(box_b.label)
                    )
                    else 0.0
                )
                if iou_val > max_iou or cont_val > _MAX_OPAQUE_CONTAINMENT:
                    frame_overlapped = True
                    b1 = box_a.label.strip()
                    b2 = box_b.label.strip()
                    if b1 or b2:
                        if iou_val > max_iou:
                            overlap_details.append(
                                f"frame {frame.frame_index}: {b1 or 'box'} vs {b2 or 'box'} "
                                f"IoU={iou_val:.2f}"
                            )
                        else:
                            overlap_details.append(
                                f"frame {frame.frame_index}: {b1 or 'box'} vs {b2 or 'box'} "
                                f"IoU={iou_val:.2f} (cover={cont_val:.2f})"
                            )
        if frame_overlapped:
            overlapping.append(frame.frame_index)

    # Summarize each defect category into explicit human-readable violations.
    if clipped:
        clip_suffix = f" ({', '.join(dict.fromkeys(clipped_details))})." if clipped_details else "."
        violations.append(f"Safe-margin border clipping on frames: {clipped}{clip_suffix}")
    if blank:
        chrome_hint = (
            " (chrome-only empty stage; do NOT call stage.clear_beat() at the end of construct())"
            if chrome_only_frames
            else ""
        )
        violations.append(f"Blank frames detected: {blank}{chrome_hint}.")
    if frozen:
        violations.append(
            f"Frozen consecutive frames detected: {frozen} "
            "(animate continuously across the full duration; avoid long self.wait pauses)."
        )
    if overlapping:
        ov_suffix = f" ({', '.join(dict.fromkeys(overlap_details))})." if overlap_details else "."
        violations.append(
            f"Bounding-box overlap (IoU > {max_iou:.2f}) on frames: {overlapping}{ov_suffix}"
        )

    return GateAReport(
        passed=len(violations) == 0,
        checked_frames=len(ordered),
        clipped_frames=tuple(clipped),
        blank_frames=tuple(blank),
        frozen_frames=tuple(frozen),
        overlapping_frames=tuple(overlapping),
        max_observed_iou=max_observed_iou,
        duration_drift_seconds=drift,
        violations=tuple(violations),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "BoundingBox",
    "FrameTelemetry",
    "GateAReport",
    "evaluate_gate_a",
]
