"""Fail-safe Manim mobject bounding-box extraction and telemetry hooks.

Extracts normalized `[0.0, 1.0]` collision boxes directly from live Manim
mobjects at each `Scene.play`/`Scene.wait`/`BeatStage` checkpoint while
excluding connector strokes (`Arrow`, `CurvedArrow`, `Line`) and full-canvas
background plates so Gate A detects real overlaps and edge clipping.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import weakref
from pathlib import Path
from typing import Any

from lucidia_manim_kit.layout import CanvasLayout
from src.studio.pixel_qa import BoundingBox

_logger = logging.getLogger(__name__)
# Connector and background-plate types excluded from collision/margin overlap checks.
_CONNECTOR_CLASSES = frozenset(
    {
        "Arc",
        "ArcBetweenPoints",
        "Arrow",
        "CubicBezier",
        "CurvedArrow",
        "DoubleArrow",
        "Elbow",
        "Vector",
    }
)
# Divider line classes emitted as `divider:{cls_name}` boxes unless explicitly ignored.
_LINE_CLASSES = frozenset({"DashedLine", "Line"})
_LEAF_TEXT_CLASSES = frozenset(
    {"Code", "MarkupText", "MathTex", "Paragraph", "SingleStringMathTex", "Tex", "Text"}
)
_MIN_SLIVER = 0.0001
# Module-level hook registry enabling idempotent installation and clean teardown restore.
_HOOK_STATE: dict[str, Any] = {}
# Weak reference to the active stage scene for obstacle-aware callout placement.
_ACTIVE_SCENE_REF: Any = None


# Track the active stage scene weakly so callout builders avoid existing mobjects.
def set_active_scene(scene: Any | None) -> None:
    """Register or clear the active Manim scene using a weak reference.

    Args:
        scene: Active Manim `Scene` instance (or test double), or `None` to clear.
    """
    global _ACTIVE_SCENE_REF
    if scene is None:
        _ACTIVE_SCENE_REF = None
        return
    try:
        _ACTIVE_SCENE_REF = weakref.ref(scene)
    except TypeError:

        def _keep() -> Any:
            """Return strong fallback reference for non-weak-referenceable test doubles."""
            return scene

        _ACTIVE_SCENE_REF = _keep


# Return the currently registered active stage scene, if still alive.
def get_active_scene() -> Any | None:
    """Return the active stage scene or `None` if unset or garbage-collected.

    Returns:
        Active `Scene` object when registered and alive, otherwise `None`.
    """
    return _ACTIVE_SCENE_REF() if callable(_ACTIVE_SCENE_REF) else None


# Clamp a normalized coordinate span into [0.0, 1.0] while preserving sliver width.
def _clamp_span(lo: float, hi: float) -> tuple[float, float]:
    """Clamp `(lo, hi)` into `[0.0, 1.0]` with `>= 0.0001` span for offscreen boxes."""
    if hi <= 0.0:
        return (0.0, _MIN_SLIVER)
    if lo >= 1.0:
        return (round(1.0 - _MIN_SLIVER, 6), 1.0)
    c_lo = round(max(0.0, min(1.0 - _MIN_SLIVER, lo)), 6)
    c_hi = round(min(1.0, max(c_lo + _MIN_SLIVER, hi)), 6)
    if c_lo >= c_hi:
        c_lo = round(max(0.0, c_hi - _MIN_SLIVER), 6)
    return (c_lo, c_hi)


# Compute `(x_left, x_right, y_bottom, y_top)` in Manim coordinates.
def _mob_bounds(
    mob: Any, *, allow_line_sliver: bool = False
) -> tuple[float, float, float, float] | None:
    """Resolve axis-aligned Manim world bounds for `mob` across real or stub objects."""
    getters = tuple(
        getattr(mob, name, None) for name in ("get_left", "get_right", "get_bottom", "get_top")
    )
    if all(callable(fn) for fn in getters):
        xl = float(getters[0]()[0])  # type: ignore[misc]
        xr = float(getters[1]()[0])  # type: ignore[misc]
        yb = float(getters[2]()[1])  # type: ignore[misc]
        yt = float(getters[3]()[1])  # type: ignore[misc]
    else:
        w = float(getattr(mob, "width", 0.0) or 0.0)
        h = float(getattr(mob, "height", 0.0) or 0.0)
        center_fn = getattr(mob, "get_center", None)
        pos = center_fn() if callable(center_fn) else getattr(mob, "pos", [0.0, 0.0, 0.0])
        cx, cy = float(pos[0]), float(pos[1])
        xl, xr, yb, yt = cx - w / 2.0, cx + w / 2.0, cy - h / 2.0, cy + h / 2.0
    if allow_line_sliver and xr == xl and yt == yb:
        endpoints_fn = getattr(mob, "get_start_and_end", None)
        if callable(endpoints_fn):
            start, end = endpoints_fn()
            xl, xr = min(float(start[0]), float(end[0])), max(float(start[0]), float(end[0]))
            yb, yt = min(float(start[1]), float(end[1])), max(float(start[1]), float(end[1]))
    if allow_line_sliver:
        if xr < xl or yt < yb or (xr == xl and yt == yb):
            return None
        return (xl, xr, yb, yt)
    if xr <= xl or yt <= yb:
        return None
    return (xl, xr, yb, yt)


# Return child mobjects from either Manim (`submobjects`) or test doubles (`children`).
def _children_of(mob: Any) -> list[Any]:
    """Return immediate child mobjects for composite containers."""
    raw = getattr(mob, "submobjects", None)
    if raw is None:
        raw = getattr(mob, "children", None)
    return list(raw) if raw else []


# Safely read fill or stroke opacity without triggering Manim `Group.__getattr__` crashes.
def _safe_opacity(mob: Any, method_name: str, attr_name: str) -> float | None:
    """Return numeric opacity from attribute or getter, or `None` if unsupported."""
    raw = getattr(mob, attr_name, None)
    if isinstance(raw, (int, float)):
        return float(raw)
    fn = getattr(mob, method_name, None)
    if not callable(fn):
        return None
    try:
        val = fn()
    except (AttributeError, TypeError, ValueError):
        return None
    return float(val) if isinstance(val, (int, float)) else None


# Return False when a mobject is effectively faded out / invisible.
def _is_visible(mob: Any, *, is_container: bool) -> bool:
    """Return True when `mob` should be treated as visually present."""
    raw_op = getattr(mob, "opacity", None)
    if isinstance(raw_op, (int, float)) and float(raw_op) <= 0.02:
        return False
    if is_container:
        return True
    f_op = _safe_opacity(mob, "get_fill_opacity", "fill_opacity")
    s_op = _safe_opacity(mob, "get_stroke_opacity", "stroke_opacity")
    if f_op is not None or s_op is not None:
        return max(f_op or 0.0, s_op or 0.0) > 0.02
    # For atomic Manim Groups lacking opacity attrs, infer fade-out from child VMobjects.
    children = _children_of(mob)
    return not children or any(_is_visible(ch, is_container=False) for ch in children)


# Derive concise human-readable telemetry label for Gate A repair messages.
def _mob_label(mob: Any) -> str:
    """Extract concise semantic label for a mobject or atomic card."""
    explicit = getattr(mob, "_lucidia_label", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()[:48]
    kwargs = getattr(mob, "kwargs", None)
    raw_text = getattr(mob, "text", None) or getattr(mob, "original_text", None)
    if raw_text is None and isinstance(kwargs, dict):
        raw_text = kwargs.get("text")
    if isinstance(raw_text, str) and raw_text.strip():
        return f"text:{' '.join(raw_text.split())[:28]}"
    if isinstance(kwargs, dict) and isinstance(expr := kwargs.get("expr"), str) and expr.strip():
        return f"tex:{expr.strip()[:28]}"
    if isinstance(kwargs, dict) and "code_string" in kwargs:
        return "code_card"
    return type(mob).__name__


# Compute world-coordinate 2D AABB IoU and smaller-box containment ratio.
def _world_iou_and_containment(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> tuple[float, float]:
    """Return `(iou, smaller_box_containment)` for two world-space AABBs."""
    axl, axr, ayb, ayt = box_a
    bxl, bxr, byb, byt = box_b
    inter_w = max(0.0, min(axr, bxr) - max(axl, bxl))
    inter_h = max(0.0, min(ayt, byt) - max(ayb, byb))
    inter_area = inter_w * inter_h
    if inter_area <= 0.0:
        return (0.0, 0.0)
    area_a = max(0.0, (axr - axl) * (ayt - ayb))
    area_b = max(0.0, (bxr - bxl) * (byt - byb))
    union_area = area_a + area_b - inter_area
    iou = inter_area / union_area if union_area > 0.0 else 0.0
    min_area = min(area_a, area_b)
    containment = inter_area / min_area if min_area > 0.0 else 0.0
    return (iou, containment)


# Check whether a world-space divider line strictly intersects a text box interior.
def _world_divider_intersects_text(
    divider: tuple[float, float, float, float],
    text_box: tuple[float, float, float, float],
) -> bool:
    """Return True when a divider `Line`/`DashedLine` crosses a text box interior."""
    dxl, dxr, dyb, dyt = divider
    txl, txr, tyb, tyt = text_box
    pad_x = min(0.015, max(0.0, (txr - txl) * 0.05))
    pad_y = min(0.015, max(0.0, (tyt - tyb) * 0.05))
    ixl, ixr = txl + pad_x, txr - pad_x
    iyb, iyt = tyb + pad_y, tyt - pad_y
    if dxr <= dxl:
        dxl, dxr = dxl - 1e-4, dxr + 1e-4
    if dyt <= dyb:
        dyb, dyt = dyb - 1e-4, dyt + 1e-4
    return max(dxl, ixl) < min(dxr, ixr) and max(dyb, iyb) < min(dyt, iyt)


# Detect an untagged single-frame card containing nested text labels inside its border.
def _framed_card_label(children: list[Any]) -> str | None:
    """Return a merged card label when `children` is one frame enclosing text labels."""
    # Ignore glyph/line submobjects nested inside leaf text/TeX/code/dashed-line classes.
    if len(children) < 2 or any(
        _children_of(ch)
        for ch in children
        if type(ch).__name__ not in (_LEAF_TEXT_CLASSES | _LINE_CLASSES)
    ):
        return None
    texts: list[tuple[Any, tuple[float, float, float, float]]] = []
    shapes: list[tuple[Any, tuple[float, float, float, float]]] = []
    dividers: list[tuple[Any, tuple[float, float, float, float]]] = []
    for ch in children:
        if getattr(ch, "_lucidia_ignore_telemetry", False):
            continue
        ch_cls = type(ch).__name__
        if ch_cls in _CONNECTOR_CLASSES:
            return None
        if ch_cls in _LINE_CLASSES:
            d_bounds = _mob_bounds(ch, allow_line_sliver=True)
            if d_bounds is not None:
                dividers.append((ch, d_bounds))
            continue
        bounds = _mob_bounds(ch)
        if bounds is None:
            continue
        is_text = ch_cls in _LEAF_TEXT_CLASSES or bool(
            isinstance(getattr(ch, "kwargs", None), dict) and "text" in ch.kwargs
        )
        (texts if is_text else shapes).append((ch, bounds))
    if len(shapes) != 1 or not texts:
        return None
    f_xl, f_xr, f_yb, f_yt = shapes[0][1]
    # Confirm full-edge containment of every text child inside the single enclosing frame.
    for _, (txl, txr, tyb, tyt) in texts:
        if not (
            txl >= f_xl - 0.02 and txr <= f_xr + 0.02 and tyb >= f_yb - 0.02 and tyt <= f_yt + 0.02
        ):
            return None
    # Reject collapsing if intra-Group text pairs collide or bury one another.
    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            iou, cont = _world_iou_and_containment(texts[i][1], texts[j][1])
            if iou > 0.15 or cont > 0.35:
                return None
    # Reject collapsing if any divider line inside the Group slices across a text child.
    for _, d_bounds in dividers:
        for _, t_bounds in texts:
            if _world_divider_intersects_text(d_bounds, t_bounds):
                return None
    snippet = _mob_label(texts[0][0]).removeprefix("text:")
    return f"card:{snippet[:28]}"


# Resolve active camera viewport `(cx, cy, w, h)` and whether camera is zoomed/panned.
def _resolve_camera_viewport(
    scene: Any, layout: CanvasLayout
) -> tuple[tuple[float, float, float, float], bool]:
    """Return `((cam_cx, cam_cy, cam_w, cam_h), is_zoomed_or_panned)` from `camera.frame`."""
    default_vp = (0.0, 0.0, layout.frame_width, layout.frame_height)
    frame = getattr(getattr(scene, "camera", None), "frame", None)
    if frame is None:
        return (default_vp, False)
    center_fn = getattr(frame, "get_center", None)
    pos = center_fn() if callable(center_fn) else getattr(frame, "pos", [0.0, 0.0, 0.0])
    cx, cy = float(pos[0]), float(pos[1])
    w, h = float(getattr(frame, "width", 0.0) or 0.0), float(getattr(frame, "height", 0.0) or 0.0)
    if (w <= 0.0 or h <= 0.0) and (f_bounds := _mob_bounds(frame)) is not None:
        w = w if w > 0.0 else (f_bounds[1] - f_bounds[0])
        h = h if h > 0.0 else (f_bounds[3] - f_bounds[2])
    if w > 0.0 and h <= 0.0:
        h = w * (layout.frame_height / layout.frame_width)
    elif h > 0.0 and w <= 0.0:
        w = h * (layout.frame_width / layout.frame_height)
    if w <= 0.0 or h <= 0.0:
        return (default_vp, False)
    moved = any(abs(a - b) > 1e-4 for a, b in zip((cx, cy, w, h), default_vp, strict=True))
    return ((cx, cy, w, h), moved)


# Return True when world bounds lie completely outside the active camera viewport.
def _outside_viewport(
    b: tuple[float, float, float, float], vp: tuple[float, float, float, float]
) -> bool:
    """Return True if `b` has zero overlap with `vp`."""
    return (
        b[1] <= vp[0] - vp[2] / 2.0
        or b[0] >= vp[0] + vp[2] / 2.0
        or b[3] <= vp[1] - vp[3] / 2.0
        or b[2] >= vp[1] + vp[3] / 2.0
    )


# Map world bounds into clamped `[0.0, 1.0]` coordinates relative to `vp`.
def _normalize_bounds(
    b: tuple[float, float, float, float], vp: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    """Normalize `(xl, xr, yb, yt)` against `(cx, cy, vw, vh)` into `(x0, y0, x1, y1)`."""
    cx, cy, vw, vh = vp
    x0, x1 = _clamp_span((b[0] - (cx - vw / 2.0)) / vw, (b[1] - (cx - vw / 2.0)) / vw)
    y0, y1 = _clamp_span(((cy + vh / 2.0) - b[3]) / vh, ((cy + vh / 2.0) - b[2]) / vh)
    return (x0, y0, x1, y1)


# Recursively collect normalized BoundingBox telemetry from scene mobjects.
def _collect_mob_boxes(
    mob: Any,
    layout: CanvasLayout,
    out: list[BoundingBox],
    *,
    viewport: tuple[float, float, float, float] | None = None,
    screen_viewport: tuple[float, float, float, float] | None = None,
    zoomed: bool = False,
    camera_frame: Any = None,
    seen_ids: set[int] | None = None,
) -> None:
    """Collect atomic leaf or card `BoundingBox` entries into `out`."""
    if mob is None or getattr(mob, "_lucidia_ignore_telemetry", False):
        return
    if seen_ids is not None:
        if id(mob) in seen_ids:
            return
        seen_ids.add(id(mob))
    # Never treat MovingCameraScene's active camera.frame viewport box as a visible stage mobject.
    if camera_frame is not None and mob is camera_frame:
        return
    cls_name = type(mob).__name__
    if cls_name in _CONNECTOR_CLASSES:
        return
    # Defense-in-depth: skip invisible/unstroked ScreenRectangle frames even if detached.
    if (
        cls_name == "ScreenRectangle"
        and float(getattr(mob, "stroke_width", 1.0) or 0.0) <= 0.0
        and (_safe_opacity(mob, "get_fill_opacity", "fill_opacity") or 0.0) <= 0.02
    ):
        return
    scr_vp = screen_viewport or (0.0, 0.0, layout.frame_width, layout.frame_height)
    cam_vp = viewport or scr_vp
    is_hud = bool(getattr(mob, "_lucidia_camera_hud", False))
    world_locked = bool(getattr(mob, "_lucidia_hud_world_locked", False))
    active_vp = scr_vp if (is_hud and not world_locked) else cam_vp
    skip_offscreen = zoomed and not is_hud
    # Emit non-ignored Line/DashedLine mobjects as `divider:{cls_name}` sliver boxes.
    if cls_name in _LINE_CLASSES:
        if not _is_visible(mob, is_container=False):
            return
        line_bounds = _mob_bounds(mob, allow_line_sliver=True)
        if line_bounds is None or (skip_offscreen and _outside_viewport(line_bounds, active_vp)):
            return
        x0, y0, x1, y1 = _normalize_bounds(line_bounds, active_vp)
        explicit = getattr(mob, "_lucidia_label", None)
        lbl = explicit.strip()[:48] if isinstance(explicit, str) and explicit.strip() else ""
        out.append(
            BoundingBox(x_min=x0, y_min=y0, x_max=x1, y_max=y1, label=lbl or f"divider:{cls_name}")
        )
        return
    children = _children_of(mob)
    atomic = bool(getattr(mob, "_lucidia_atomic_box", False))
    kwargs = getattr(mob, "kwargs", None)
    is_leaf_text = cls_name in _LEAF_TEXT_CLASSES or (
        isinstance(kwargs, dict) and bool({"text", "expr", "code_string"} & set(kwargs))
    )
    if not _is_visible(mob, is_container=bool(children) and not (atomic or is_leaf_text)):
        return
    bounds = _mob_bounds(mob)
    if bounds is not None and not atomic:
        # Exclude full-canvas backdrop rectangles spanning >= 85% of the frame.
        xl, xr, yb, yt = bounds
        if (xr - xl) >= 0.85 * layout.frame_width and (yt - yb) >= 0.85 * layout.frame_height:
            return
    if bounds is not None and skip_offscreen and _outside_viewport(bounds, active_vp):
        return

    if atomic or is_leaf_text or not children:
        if bounds is None:
            return
        x0, y0, x1, y1 = _normalize_bounds(bounds, active_vp)
        out.append(BoundingBox(x_min=x0, y_min=y0, x_max=x1, y_max=y1, label=_mob_label(mob)))
        return

    card_label = _framed_card_label(children)
    if card_label is not None and bounds is not None:
        x0, y0, x1, y1 = _normalize_bounds(bounds, active_vp)
        out.append(BoundingBox(x_min=x0, y_min=y0, x_max=x1, y_max=y1, label=card_label))
        return

    for child in children:
        _collect_mob_boxes(
            child,
            layout,
            out,
            viewport=cam_vp,
            screen_viewport=scr_vp,
            zoomed=zoomed,
            camera_frame=camera_frame,
            seen_ids=seen_ids,
        )


# Read current Manim scene timeline timestamp from renderer.time or scene.time.
def _scene_timestamp(scene: Any) -> float:
    """Return non-negative finite Manim clock time in seconds."""
    renderer = getattr(scene, "renderer", None)
    raw = getattr(renderer, "time", None) if renderer is not None else None
    if raw is None:
        raw = getattr(scene, "time", 0.0)
    try:
        val = float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, val), 6)


# Collapse bare frame rectangles cleanly enclosing non-overlapping interior text/icons.
def _collapse_enclosing_frames(boxes: list[BoundingBox]) -> list[BoundingBox]:
    """Merge clean `RoundedRectangle`/`Rectangle` + interior `text:` into one `card:` box.

    Never collapses empty frames, overflowing text crossing a frame border, frames
    with colliding interior elements (`IoU > 0.15` or text burial `> 0.35`), or
    frames where a `divider:*` line crosses any interior text box.
    """
    consumed: set[int] = set()
    replaced: dict[int, BoundingBox] = {}
    frames = {"RoundedRectangle", "Rectangle"}
    dividers = [b for b in boxes if b.label.strip().startswith("divider:")]
    for f_idx, f in enumerate(boxes):
        if f_idx in consumed or f.label not in frames:
            continue
        texts: list[tuple[int, BoundingBox]] = []
        icons: list[tuple[int, BoundingBox]] = []
        overflow = False
        for i, b in enumerate(boxes):
            if i == f_idx or i in consumed:
                continue
            inside = f.x_min - 0.005 <= b.x_min and b.x_max <= f.x_max + 0.005
            inside = inside and f.y_min - 0.005 <= b.y_min and b.y_max <= f.y_max + 0.005
            if b.label.startswith("text:"):
                if inside:
                    texts.append((i, b))
                elif f.iou(b) > 0.0:
                    overflow = True
                    break
            elif (
                inside
                and not b.label.startswith(("card:", "footer:", "divider:"))
                and b.label not in frames
            ):
                icons.append((i, b))
        # Refuse to hide colliding or buried text/icon elements inside the same frame.
        members = [*texts, *icons]
        collides = any(
            members[a][1].iou(members[b][1]) > 0.15
            or (
                members[a][1].label.startswith("text:")
                and members[b][1].label.startswith("text:")
                and members[a][1].containment(members[b][1]) > 0.35
            )
            for a in range(len(members))
            for b in range(a + 1, len(members))
        )
        divider_hits_text = any(
            max(d.x_min, t.x_min + 0.002) < min(d.x_max, t.x_max - 0.002)
            and max(d.y_min, t.y_min + 0.002) < min(d.y_max, t.y_max - 0.002)
            for d in dividers
            for _, t in texts
        )
        if overflow or not texts or collides or divider_hits_text:
            continue
        snippet = texts[0][1].label.removeprefix("text:")[:28]
        replaced[f_idx] = f.model_copy(update={"label": f"card:{snippet}"})
        consumed.update(i for i, _ in members)
    return [replaced.get(i, b) for i, b in enumerate(boxes) if i not in consumed]


# Extract all visible collision boxes currently on `scene`.
def extract_scene_bounding_boxes(scene: Any, layout: CanvasLayout) -> tuple[BoundingBox, ...]:
    """Extract normalized `[0.0, 1.0]` `BoundingBox` entries for active scene mobjects.

    Args:
        scene: Active Manim `Scene` (or compatible test double with `.mobjects`).
        layout: Active `CanvasLayout` defining frame width/height bounds.

    Returns:
        Tuple of normalized `BoundingBox` records excluding connectors and backdrops.
    """
    out: list[BoundingBox] = []
    screen_vp = (0.0, 0.0, layout.frame_width, layout.frame_height)
    cam_vp, zoomed = _resolve_camera_viewport(scene, layout)
    camera_frame = getattr(getattr(scene, "camera", None), "frame", None)
    # Deduplicate top-level, foreground, and nested Group children while preserving draw order.
    seen: set[int] = set()
    for mob in (*getattr(scene, "mobjects", ()), *getattr(scene, "foreground_mobjects", ())):
        _collect_mob_boxes(
            mob,
            layout,
            out,
            viewport=cam_vp,
            screen_viewport=screen_vp,
            zoomed=zoomed,
            camera_frame=camera_frame,
            seen_ids=seen,
        )
    return tuple(_collapse_enclosing_frames(out))


# Append a timestamped mobject telemetry snapshot to `scene._lucidia_snapshots`.
def record_scene_snapshot(scene: Any, layout: CanvasLayout) -> tuple[BoundingBox, ...]:
    """Record a fail-safe timestamped snapshot of live `scene` mobjects.

    Args:
        scene: Active Manim `Scene` (or compatible test double).
        layout: Active `CanvasLayout` defining frame coordinate bounds.

    Returns:
        Tuple of normalized `BoundingBox` entries captured in the snapshot.
    """
    boxes = extract_scene_bounding_boxes(scene, layout)
    ts = _scene_timestamp(scene)
    snaps = getattr(scene, "_lucidia_snapshots", None)
    if not isinstance(snaps, list):
        snaps = []
        scene._lucidia_snapshots = snaps
    entry = {"timestamp_seconds": ts, "boxes": [b.model_dump() for b in boxes]}
    # Replace an identical-timestamp entry (e.g., BeatStage + play wrapper) rather than duplicating.
    if snaps and abs(float(snaps[-1]["timestamp_seconds"]) - ts) <= 1e-6:
        snaps[-1] = entry
    else:
        snaps.append(entry)
    return boxes


# Atomically flush recorded scene telemetry JSON inside `work_dir` without crashing renders.
def _atomic_write_telemetry(scene: Any, path: Path) -> None:
    """Write `mobject_telemetry.json` atomically via temp file + `os.replace`."""
    tmp_name: str | None = None
    try:
        snaps = list(getattr(scene, "_lucidia_snapshots", []) or [])
        payload = {"total_scene_time": _scene_timestamp(scene), "snapshots": snaps}
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=".tmp-mob-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            json.dump(payload, tmp)
            tmp.flush()
        os.replace(tmp_name, path)
    except Exception as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        _logger.debug("Skipping mobject telemetry flush at %s: %s", path, err)


# Restore wrapped `Scene` lifecycle methods cleanly.
def uninstall_manim_telemetry_hook() -> None:
    """Restore original `manim.Scene` methods if the telemetry hook is installed."""
    scene_cls = _HOOK_STATE.get("scene_cls")
    if scene_cls is None:
        return
    try:
        for attr, orig_key in (
            ("play", "orig_play"),
            ("wait", "orig_wait"),
            ("tear_down", "orig_tear_down"),
        ):
            orig = _HOOK_STATE.get(orig_key)
            if orig is not None:
                setattr(scene_cls, attr, orig)
            elif hasattr(scene_cls, attr):
                delattr(scene_cls, attr)
        scene_cls._lucidia_telemetry_hooked = False
    finally:
        _HOOK_STATE.clear()


# Idempotently attach automatic play/wait/tear_down telemetry hooks when manim is imported.
def install_manim_telemetry_hook(*, layout: CanvasLayout, work_dir: Path) -> None:
    """Attach fail-safe bounding-box telemetry hooks to loaded `manim.Scene` cleanly.

    Args:
        layout: Active `CanvasLayout` used for world-to-frame normalization.
        work_dir: Render workspace directory receiving `mobject_telemetry.json`.
    """
    manim_mod = sys.modules.get("manim")
    scene_cls = getattr(manim_mod, "Scene", None) if manim_mod is not None else None
    if scene_cls is None:
        return
    _HOOK_STATE["layout"] = layout
    _HOOK_STATE["work_dir"] = Path(work_dir)
    if _HOOK_STATE.get("scene_cls") is scene_cls and getattr(
        scene_cls, "_lucidia_telemetry_hooked", False
    ):
        return

    orig_play = getattr(scene_cls, "play", None)
    orig_wait = getattr(scene_cls, "wait", None)
    orig_tear_down = getattr(scene_cls, "tear_down", None)
    _HOOK_STATE.update(
        {
            "scene_cls": scene_cls,
            "orig_play": orig_play,
            "orig_wait": orig_wait,
            "orig_tear_down": orig_tear_down,
        }
    )

    def _safe_record(scene: Any) -> None:
        """Record snapshot fail-safely so telemetry bugs never fail a render."""
        try:
            active_layout = _HOOK_STATE.get("layout", layout)
            record_scene_snapshot(scene, active_layout)
        except Exception as err:
            _logger.debug("Telemetry snapshot skipped: %s", err)

    if callable(orig_play):

        def _wrapped_play(self: Any, *args: Any, **kwargs: Any) -> Any:
            """Forward `Scene.play` and record post-animation bounding boxes."""
            res = orig_play(self, *args, **kwargs)
            _safe_record(self)
            return res

        scene_cls.play = _wrapped_play

    if callable(orig_wait):

        def _wrapped_wait(self: Any, *args: Any, **kwargs: Any) -> Any:
            """Forward `Scene.wait` and capture wait-state bounding boxes."""
            res = orig_wait(self, *args, **kwargs)
            _safe_record(self)
            return res

        scene_cls.wait = _wrapped_wait

    def _wrapped_tear_down(self: Any, *args: Any, **kwargs: Any) -> Any:
        """Flush `mobject_telemetry.json` atomically and restore `Scene` hooks."""
        try:
            if callable(orig_tear_down):
                orig_tear_down(self, *args, **kwargs)
            _safe_record(self)
            target_dir = Path(_HOOK_STATE.get("work_dir", work_dir))
            _atomic_write_telemetry(self, target_dir / "mobject_telemetry.json")
        finally:
            uninstall_manim_telemetry_hook()

    scene_cls.tear_down = _wrapped_tear_down
    scene_cls._lucidia_telemetry_hooked = True


__all__ = [
    "extract_scene_bounding_boxes",
    "get_active_scene",
    "install_manim_telemetry_hook",
    "record_scene_snapshot",
    "set_active_scene",
    "uninstall_manim_telemetry_hook",
]
