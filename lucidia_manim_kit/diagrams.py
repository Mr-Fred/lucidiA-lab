"""Clean-room rich-text markup and CAD-style callout diagram builders.

Provides `markup_highlight()` for XML-safe Pango `MarkupText` inline palette
highlights and `callout_pointer()` for auto-scaled, edge-anchored pointer pills
clamped inside `CanvasLayout` safe margins.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from typing import Any, Literal

from lucidia_manim_kit.components import (
    _anchor,
    _dim,
    _fit_to_safe_zone,
    _framed_card,
    _lbl,
    _load_manim,
    safe_text,
)
from lucidia_manim_kit.layout import CanvasLayout
from lucidia_manim_kit.palettes import (
    LucidiaPalette,
    get_active_palette,
    lucide_icon,
    resolve_palette,
)
from lucidia_manim_kit.telemetry import (
    _children_of,
    _normalize_bounds,
    _resolve_camera_viewport,
    extract_scene_bounding_boxes,
    get_active_scene,
)
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import LocaleFontProfile
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile
from src.studio.pixel_qa import BoundingBox

# Escape bare ampersands while preserving valid XML entities (`&amp;`, `&#123;`, etc.).
_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_SPAN_FG_RE = re.compile(r"""(<span\b[^>]*?\bforeground\s*=\s*)(["'])([^"']+)\2""", re.IGNORECASE)
_VALID_DIRECTIONS = frozenset({"up", "down", "left", "right"})
# Fallback side order when the requested callout direction collides with target or siblings.
_DIR_PRIORITY: dict[str, tuple[str, ...]] = {
    "up": ("up", "down", "right", "left"),
    "down": ("down", "up", "right", "left"),
    "left": ("left", "right", "down", "up"),
    "right": ("right", "left", "down", "up"),
}


# Resolve semantic palette role names inside `<span foreground="...">` attributes.
def _resolve_markup_colors(markup_text: str, pal: LucidiaPalette) -> str:
    """Replace semantic role names in `<span foreground="...">` with palette hex codes."""
    role_map = {
        "accent_positive": pal.accent_positive,
        "accent_primary": pal.accent_primary,
        "accent_secondary": pal.accent_secondary,
        "accent_warning": pal.accent_warning,
        "muted": pal.text_secondary,
        "positive": pal.accent_positive,
        "primary": pal.accent_primary,
        "secondary": pal.accent_secondary,
        "text_primary": pal.text_primary,
        "text_secondary": pal.text_secondary,
        "warning": pal.accent_warning,
    }

    # Resolve semantic palette roles before validating Pango XML well-formedness.
    def _sub(match: re.Match[str]) -> str:
        """Replace a matched `<span foreground="...">` value using `role_map`."""
        prefix, quote, raw_val = match.group(1), match.group(2), match.group(3)
        mapped = role_map.get(raw_val.strip().lower(), raw_val)
        return f"{prefix}{quote}{mapped}{quote}"

    return _SPAN_FG_RE.sub(_sub, markup_text)


# Validate Pango XML structure cleanly so malformed tags fail closed before Manim runs.
def _sanitize_pango_markup(raw_markup: str, pal: LucidiaPalette) -> str:
    """Normalize NFC, map palette roles, escape stray `&`, and validate XML tags."""
    cleaned = normalize_unicode_nfc(raw_markup).strip()
    if not cleaned:
        raise RenderError("markup_highlight requires non-blank markup_text.")
    resolved = _resolve_markup_colors(cleaned, pal)
    # Escape bare ampersands and fail closed on malformed XML markup tags.
    escaped = _BARE_AMP_RE.sub("&amp;", resolved)
    try:
        ET.fromstring(f"<root>{escaped}</root>")
    except ET.ParseError as err:
        raise RenderError(f"Invalid Pango XML markup in markup_highlight: {err}") from err
    return escaped


def markup_highlight(
    markup_text: str,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    font_size: float = 30.0,
    max_width_ratio: float = 0.92,
    color: str | None = None,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Render XML-safe `MarkupText` with palette-mapped inline `<span>` highlights.

    Args:
        markup_text: Pango-compatible markup string (supports role tokens such as
            `<span foreground="accent_primary">...</span>`).
        layout: Active `CanvasLayout` bounding the rendered text mobject.
        font_profile: Canonical `LocaleFontProfile` specifying font family.
        font_size: Initial font point size (`> 0.0`).
        max_width_ratio: Maximum fraction of `layout.safe_width` (`(0.0, 1.0]`).
        palette: Optional `LucidiaPalette` or preset name governing text and accents.

    Returns:
        Safe-zone-fitted Manim `MarkupText` mobject.

    Raises:
        RenderError: If `markup_text` is blank, contains malformed XML, or `manim`
            is unavailable.
        ValueError: If `font_size <= 0.0` or `max_width_ratio` is invalid.
    """
    # Validate font size, sanitize Pango markup, and render via MarkupText.
    if isinstance(font_size, bool) or not isinstance(font_size, (int, float)) or font_size <= 0.0:
        raise ValueError(f"font_size must be > 0.0, got {font_size!r}.")
    pal = resolve_palette(palette if palette is not None else get_active_palette())
    safe_markup = _sanitize_pango_markup(markup_text, pal)
    manim = _load_manim()
    markup_cls = getattr(manim, "MarkupText", manim.Text)
    mob = markup_cls(
        safe_markup,
        font=font_profile.font_family,
        font_size=float(font_size),
        color=color or pal.text_primary,
    )
    return _fit_to_safe_zone(mob, layout, max_width_ratio=max_width_ratio)


# Compute center coordinates of `mob` safely across real Manim and test doubles.
def _center_xy(mob: Any) -> tuple[float, float]:
    """Return `(cx, cy)` center coordinates for `mob`."""
    center_fn = getattr(mob, "get_center", None)
    pos = center_fn() if callable(center_fn) else getattr(mob, "pos", [0.0, 0.0, 0.0])
    return (float(pos[0]), float(pos[1]))


# Return True only when `target` is mounted inside `scene` (top-level or nested child).
def _scene_has_mob(scene: Any, target: Any) -> bool:
    """Walk `scene` mobjects and foregrounds to verify whether `target` is mounted."""
    stack = [*getattr(scene, "mobjects", ()), *getattr(scene, "foreground_mobjects", ())]
    seen: set[int] = set()
    while stack:
        m = stack.pop()
        if m is not None and id(m) not in seen:
            if id(m) == id(target):
                return True
            seen.add(id(m))
            stack.extend(_children_of(m))
    return False


# Build a normalized BoundingBox from Manim world coordinates and active viewport.
def _world_box(
    b: tuple[float, float, float, float], vp: tuple[float, float, float, float]
) -> BoundingBox:
    """Convert `(xl, xr, yb, yt)` world bounds into a clamped normalized `BoundingBox`."""
    x0, y0, x1, y1 = _normalize_bounds(b, vp)
    return BoundingBox(x_min=x0, y_min=y0, x_max=x1, y_max=y1)


# Resolve non-center target edge anchor and offset pill center along `direction`.
def _select_callout_placement(
    target: Any, direction: str, buff: float, pw: float, ph: float, layout: CanvasLayout
) -> tuple[str, float, float, float, float, str, str, float, float]:
    """Choose the best collision-free `(dir, cx, cy, fw, fh, t_m, p_m, t_dx, t_dy)`."""
    tcx, tcy = _center_xy(target)
    tw, th = _dim(target, "width", 1.0), _dim(target, "height", 0.6)
    sc = get_active_scene()
    if sc is not None and _scene_has_mob(sc, target):
        cam_vp, _ = _resolve_camera_viewport(sc, layout)
        obstacles = list(extract_scene_bounding_boxes(sc, layout))
    else:
        cam_vp, obstacles = (0.0, 0.0, layout.frame_width, layout.frame_height), []
    t_box = _world_box((tcx - tw / 2, tcx + tw / 2, tcy - th / 2, tcy + th / 2), cam_vp)
    obstacles = obstacles or [t_box]
    # Try requested side first, then opposite/perpendicular sides and clearance offsets.
    best: tuple[tuple[bool, float, float, int], Any] | None = None
    rank = 0
    for eb in (float(buff), min(float(buff), 0.16), float(buff) + 0.85, float(buff) + 1.70):
        dx, dy = tw / 2 + eb + pw / 2, th / 2 + eb + ph / 2
        specs = {
            "up": ("get_top", 0.0, th / 2, 0.0, dy, "get_bottom"),
            "down": ("get_bottom", 0.0, -th / 2, 0.0, -dy, "get_top"),
            "left": ("get_left", -tw / 2, 0.0, -dx, 0.0, "get_right"),
            "right": ("get_right", tw / 2, 0.0, dx, 0.0, "get_left"),
        }
        for cd in _DIR_PRIORITY[direction]:
            t_m, t_dx, t_dy, ox, oy, p_m = specs[cd]
            cx, cy, fw, fh = layout.clamp_box(tcx + ox, tcy + oy, pw, ph)
            cb = _world_box((cx - fw / 2, cx + fw / 2, cy - fh / 2, cy + fh / 2), cam_vp)
            m_iou = max((cb.iou(ob) for ob in obstacles), default=0.0)
            m_cont = max((cb.containment(ob) for ob in obstacles), default=0.0)
            t_iou = t_box.iou(cb)
            cand = (cd, cx, cy, fw, fh, t_m, p_m, t_dx, t_dy)
            if m_iou == 0.0 and m_cont == 0.0 and t_iou == 0.0:
                return cand
            sc_t = (m_iou > 0.15 or m_cont > 0.35, round(max(m_iou, m_cont * 0.45), 6), t_iou, rank)
            if best is None or sc_t < best[0]:
                best = (sc_t, cand)
            rank += 1
    assert best is not None
    return best[1]  # type: ignore[no-any-return]


def callout_pointer(
    target: Any,
    label: str,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    direction: Literal["up", "down", "left", "right"] = "up",
    buff: float = 0.45,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Build a CAD-style auto-scaled callout pill and edge-anchored pointer `Arrow`.

    Args:
        target: Target Manim mobject to annotate from an exterior edge.
        label: Non-blank localized callout annotation label.
        layout: Active `CanvasLayout` used to clamp the callout pill inside safe margins.
        font_profile: Canonical `LocaleFontProfile` for label typography.
        direction: Side of `target` where the callout pill is placed
            (`"up"`, `"down"`, `"left"`, `"right"`).
        buff: Clearance distance in Manim units between `target` edge and pill (`>= 0.05`).
        palette: Optional `LucidiaPalette` or preset name styling pill and arrow.

    Returns:
        Manim `Group` containing `(pill, arrow)` with `_lucidia_atomic_box = True`
        on `pill` and `_lucidia_ignore_telemetry = True` on `arrow`.

    Raises:
        RenderError: If `target` is `None`, `label` is blank, or `manim` is missing.
        ValueError: If `direction` is invalid or `buff < 0.05`.
    """
    if target is None:
        raise RenderError("callout_pointer requires a non-None target mobject.")
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(
            f"direction must be one of {sorted(_VALID_DIRECTIONS)}, got {direction!r}."
        )
    if (
        isinstance(buff, bool)
        or not isinstance(buff, (int, float))
        or not math.isfinite(buff)
        or buff < 0.05
    ):
        raise ValueError(f"buff must be a finite number >= 0.05, got {buff!r}.")

    # Normalize label text and resolve active palette colors.
    clean_label = normalize_unicode_nfc(label).strip()
    if not clean_label:
        raise RenderError("callout_pointer requires non-blank label text.")
    pal = resolve_palette(palette if palette is not None else get_active_palette())
    manim = _load_manim()

    # Construct framed callout pill tagged as atomic telemetry box.
    lbl_mob = safe_text(
        clean_label,
        layout=layout,
        font_profile=font_profile,
        font_size=20.0,
        max_width_ratio=0.45,
        wrap_chars=28,
        color=pal.text_primary,
    )
    req_w = max(1.2, _dim(lbl_mob, "width", 1.0) + 0.36)
    req_h = max(0.55, _dim(lbl_mob, "height", 0.35) + 0.24)
    pill, (pill_w, pill_h) = _framed_card(
        manim,
        (lbl_mob,),
        req_w,
        req_h,
        f"callout:{clean_label[:24]}",
        stroke_color=pal.accent_secondary,
        stroke_width=2.0,
        fill_color=pal.surface_alt,
        fill_opacity=0.95,
        corner_radius=0.12,
    )

    # Pick the best collision-free callout side inside CanvasLayout safe bounds.
    best_dir, cx, cy, fitted_w, fitted_h, t_method, p_method, t_dx, t_dy = (
        _select_callout_placement(target, direction, buff, pill_w, pill_h, layout)
    )
    target_anchor = _anchor(target, t_method, t_dx, t_dy)
    if fitted_w < pill_w and pill_w > 0.0 and callable(getattr(pill, "scale", None)):
        pill.scale(fitted_w / pill_w)
    pill.move_to([cx, cy, 0.0])

    # Anchor pointer arrow from facing pill border to target border (excluded from telemetry).
    p_dx = {"left": fitted_w / 2.0, "right": -fitted_w / 2.0}.get(best_dir, 0.0)
    p_dy = {"up": -fitted_h / 2.0, "down": fitted_h / 2.0}.get(best_dir, 0.0)
    pill_anchor = _anchor(pill, p_method, p_dx, p_dy)
    gap = math.hypot(
        float(pill_anchor[0]) - float(target_anchor[0]),
        float(pill_anchor[1]) - float(target_anchor[1]),
    )
    arrow_buff = min(0.08, max(0.01, gap * 0.25))
    arrow = manim.Arrow(pill_anchor, target_anchor, buff=arrow_buff, color=pal.accent_secondary)
    arrow._lucidia_ignore_telemetry = True
    return manim.Group(pill, arrow)


# Build one framed zone column (optional icon + title + stacked items) for barrier_split.
def _build_zone_spec(
    title: str,
    items: Sequence[str],
    icon_name: str | None,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    accent_color: str,
    text_color: str,
    is_portrait: bool,
) -> tuple[str, list[Any], float, float]:
    """Build positioned child mobjects and required dimensions for one split zone."""
    clean_title = normalize_unicode_nfc(title).strip()
    if not clean_title:
        raise RenderError("barrier_split requires non-blank left_title and right_title.")
    if not items:
        raise RenderError("barrier_split requires non-empty left_items and right_items.")
    clean_items = [normalize_unicode_nfc(it).strip() for it in items]
    if any(not it for it in clean_items):
        raise RenderError("barrier_split items must not contain blank strings.")

    # Give landscape split panels richer editorial typography and portrait full-width legibility.
    t_fs, i_fs = (24.0, 18.0) if is_portrait else (30.0, 22.0)
    ratio, wrap_c = (0.82, 26) if is_portrait else (0.42, 26)
    title_mob = _lbl(clean_title, layout, font_profile, t_fs, ratio, wrap_c, accent_color)
    icon_mob = (
        lucide_icon(icon_name, color=accent_color, size=0.34 if is_portrait else 0.38)
        if icon_name is not None
        else None
    )
    item_mobs = [
        _lbl(it, layout, font_profile, i_fs, ratio, wrap_c, text_color) for it in clean_items
    ]

    # Measure header row and stacked item rows before centering them inside the frame.
    t_w, t_h = _dim(title_mob, "width", 1.0), _dim(title_mob, "height", 0.35)
    iw = _dim(icon_mob, "width", 0.34) if icon_mob is not None else 0.0
    ih = _dim(icon_mob, "height", 0.34) if icon_mob is not None else 0.0
    hdr_w, hdr_h = t_w + (iw + 0.14 if icon_mob is not None else 0.0), max(t_h, ih)
    item_hs = [_dim(m, "height", 0.28) for m in item_mobs]
    inner_w = max(hdr_w, max((_dim(m, "width", 0.9) for m in item_mobs), default=0.0))
    inner_h = hdr_h + 0.22 + sum(item_hs) + 0.16 * max(0, len(item_mobs) - 1)
    y_cur = inner_h / 2.0
    hdr_y = y_cur - hdr_h / 2.0
    if icon_mob is not None:
        # Place icon left of zone title when a Lucide icon is specified.
        icon_mob.move_to([-hdr_w / 2.0 + iw / 2.0, hdr_y, 0.0])
        title_mob.move_to([hdr_w / 2.0 - t_w / 2.0, hdr_y, 0.0])
        children: list[Any] = [icon_mob, title_mob, *item_mobs]
    else:
        title_mob.move_to([0.0, hdr_y, 0.0])
        children = [title_mob, *item_mobs]
    y_cur -= hdr_h + 0.22
    for mob, mh in zip(item_mobs, item_hs, strict=True):
        mob.move_to([0.0, y_cur - mh / 2.0, 0.0])
        y_cur -= mh + 0.16
    pad_w, pad_h = (0.42, 0.44) if is_portrait else (0.50, 0.56)
    return clean_title, children, inner_w + pad_w, inner_h + pad_h


# Build a 2-zone comparison visual with an animated vertical dashed divider.
def barrier_split(
    left_title: str,
    left_items: Sequence[str],
    right_title: str,
    right_items: Sequence[str],
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    left_icon: str | None = None,
    right_icon: str | None = None,
    divider_color: str | None = None,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Build a 2-zone comparison/isolation visual with an animated vertical dashed divider.

    Args:
        left_title: Non-blank header label for the left zone.
        left_items: Non-empty sequence of non-blank text items in the left zone.
        right_title: Non-blank header label for the right zone.
        right_items: Non-empty sequence of non-blank text items in the right zone.
        layout: Active `CanvasLayout` governing 16:9 / 9:16 safe-zone sizing.
        font_profile: Canonical `LocaleFontProfile` for zone typography.
        left_icon: Optional Lucide icon name rendered next to `left_title`.
        right_icon: Optional Lucide icon name rendered next to `right_title`.
        divider_color: Optional hex color overriding `palette.border` for the divider.
        palette: Optional `LucidiaPalette` or preset name styling zones and accents.

    Returns:
        Safe-zone-fitted Manim `Group` tagged with `_lucidia_barrier_divider` and
        `_lucidia_barrier_zones` for progressive `CameraStage.present()` reveal.

    Raises:
        RenderError: If titles/items are blank, an icon name is unknown, or `manim`
            is unavailable.
    """
    pal, manim = (
        resolve_palette(palette if palette is not None else get_active_palette()),
        _load_manim(),
    )
    is_port = layout.aspect_profile == AspectProfile.PORTRAIT_9X16
    gap = 0.36
    col_w = (layout.safe_width * 0.94 - gap) / 2.0

    # Build both side columns with shared symmetric zone height.
    lt, lc, l_rw, l_rh = _build_zone_spec(
        left_title,
        left_items,
        left_icon,
        layout=layout,
        font_profile=font_profile,
        accent_color=pal.accent_primary,
        text_color=pal.text_primary,
        is_portrait=is_port,
    )
    rt, rc, r_rw, r_rh = _build_zone_spec(
        right_title,
        right_items,
        right_icon,
        layout=layout,
        font_profile=font_profile,
        accent_color=pal.accent_secondary,
        text_color=pal.text_primary,
        is_portrait=is_port,
    )
    # Frame left/right zones with distinct palette accents and surface fills.
    l_st = {"stroke_color": pal.accent_primary, "fill_color": pal.surface, "fill_opacity": 0.95}
    r_st = {
        "stroke_color": pal.accent_secondary,
        "fill_color": pal.surface_alt,
        "fill_opacity": 0.95,
    }
    div_cls = getattr(manim, "DashedLine", None) or getattr(manim, "Line", None)
    if not callable(div_cls):
        raise RenderError("Manim Line/DashedLine unavailable for barrier_split divider.")
    # Stack vertically with a horizontal divider on 9:16 portrait; side-by-side on 16:9.
    if is_port:
        zw = max(layout.safe_width * 0.88, l_rw, r_rw)
        l_zh, r_zh = max(1.30, l_rh), max(1.30, r_rh)
        l_zone, (lw, lh) = _framed_card(manim, lc, zw, l_zh, f"zone:{lt[:24]}", **l_st)
        r_zone, (rw, rh) = _framed_card(manim, rc, zw, r_zh, f"zone:{rt[:24]}", **r_st)
        l_zone.move_to([0.0, gap / 2.0 + lh / 2.0, 0.0])
        r_zone.move_to([0.0, -(gap / 2.0 + rh / 2.0), 0.0])
        div_w = max(lw, rw) * 0.94
        divider = div_cls(
            [-div_w / 2.0, 0.0, 0.0],
            [div_w / 2.0, 0.0, 0.0],
            color=divider_color or pal.border,
            stroke_width=2.5,
        )
    else:
        zh = max(1.95, l_rh, r_rh)
        min_zw = col_w * 0.90
        l_zone, (lw, lh) = _framed_card(manim, lc, max(min_zw, l_rw), zh, f"zone:{lt[:24]}", **l_st)
        r_zone, (rw, rh) = _framed_card(manim, rc, max(min_zw, r_rw), zh, f"zone:{rt[:24]}", **r_st)
        # Keep divider strictly centered in the gap so it never slices any text box.
        l_zone.move_to([-(gap / 2.0 + lw / 2.0), 0.0, 0.0])
        r_zone.move_to([gap / 2.0 + rw / 2.0, 0.0, 0.0])
        div_h = max(lh, rh) * 0.96
        divider = div_cls(
            [0.0, -div_h / 2.0, 0.0],
            [0.0, div_h / 2.0, 0.0],
            color=divider_color or pal.border,
            stroke_width=2.5,
        )
    # Tag divider so CameraStage.present() animates Create(divider) before revealing zones.
    divider._lucidia_label = "divider:barrier"
    grp = _fit_to_safe_zone(
        manim.Group(l_zone, divider, r_zone), layout, max_width_ratio=0.94, max_height_ratio=0.76
    )
    grp._lucidia_barrier_divider, grp._lucidia_barrier_zones = divider, (l_zone, r_zone)
    return grp


# Validate numeric bar value or max_value against bool, NaN/Inf, and sign bounds.
def _valid_float(val: Any, name: str, *, positive: bool = False) -> float:
    """Validate finite non-bool float `val` (`> 0` if `positive`, else `>= 0`)."""
    bad = isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val)
    if bad or (val <= 0.0 if positive else val < 0.0):
        raise ValueError(f"{name} must be finite and {'> 0' if positive else '>= 0'}, got {val!r}.")
    return float(val)


# Build a vertical bar chart with atomic bar+label groups bounded inside safe margins.
def mini_bar_chart(
    bars: Sequence[tuple[str, float]],
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    max_value: float | None = None,
    accent_color: str | None = None,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Build a vertical bar chart with category/value labels bounded inside safe margins.

    Args:
        bars: Non-empty sequence of `(label, value)` pairs (`value >= 0.0`).
        layout: Active `CanvasLayout` governing chart proportions and safe bounds.
        font_profile: Canonical `LocaleFontProfile` for category and numeric labels.
        max_value: Optional positive reference scale ceiling (`> 0.0`).
        accent_color: Optional hex color overriding `palette.accent_primary`.
        palette: Optional `LucidiaPalette` or preset name styling bars and labels.

    Returns:
        Safe-zone-fitted Manim `Group` tagged with `_lucidia_bar_chart = True`,
        `_lucidia_bar_rects`, `_lucidia_bar_labels`, and `_lucidia_progressive_parts`.

    Raises:
        RenderError: If `bars` is empty, any label is blank, or `manim` is missing.
        ValueError: If any bar value is bool/negative/non-finite or `max_value <= 0.0`.
    """
    if not bars:
        raise RenderError("mini_bar_chart requires at least one (label, value) pair.")
    # Normalize category labels and fail closed on invalid bar values or max_value.
    cleaned = []
    for raw_lbl, raw_val in bars:
        if not (lbl := normalize_unicode_nfc(raw_lbl).strip()):
            raise RenderError("mini_bar_chart requires non-blank bar labels.")
        cleaned.append((lbl, _valid_float(raw_val, "mini_bar_chart bar value")))
    scale_max = (
        _valid_float(max_value, "max_value", positive=True)
        if max_value is not None
        else (max((v for _, v in cleaned), default=0.0) or 1.0)
    )

    pal, manim = (
        resolve_palette(palette if palette is not None else get_active_palette()),
        _load_manim(),
    )
    bar_col = accent_color or pal.accent_primary
    rect_cls = getattr(manim, "Rectangle", None) or getattr(manim, "RoundedRectangle", None)
    if not callable(rect_cls):
        raise RenderError("Manim Rectangle unavailable for mini_bar_chart.")

    # Compute aspect-aware bar dimensions and category label wrapping limits.
    n = len(cleaned)
    ratio, wrap_c = min(0.28, max(0.14, 0.80 / max(1, n))), max(8, 28 // max(1, n))
    fs = 16.0 if layout.aspect_profile == AspectProfile.PORTRAIT_9X16 else 18.0
    max_bh, avail_w = min(3.2, layout.safe_height * 0.48), layout.safe_width * 0.88
    gap = min(0.45, max(0.18, avail_w * 0.05))
    bar_w = min(1.1, max(0.32, max(0.48, (avail_w - gap * max(0, n - 1)) / max(1, n)) * 0.62))

    # Build category and value labels first so slot spacing guarantees zero overlap.
    lms = [_lbl(lb, layout, font_profile, fs, ratio, wrap_c, pal.text_primary) for lb, _ in cleaned]
    vms = [
        _lbl(f"{v:g}", layout, font_profile, max(14.0, fs - 2.0), ratio, None, pal.text_secondary)
        for _, v in cleaned
    ]
    slot_w = max(
        bar_w + 0.14,
        max(_dim(m, "width", 0.5) for m in lms),
        max(_dim(m, "width", 0.4) for m in vms),
    )

    bar_groups, bar_rects, bar_pairs = [], [], []
    # Clamp zero-value bars to >= 0.08 units so bounding boxes remain strictly positive.
    for idx, ((lbl, val), lm, vm) in enumerate(zip(cleaned, lms, vms, strict=True)):
        xp = -(n - 1) / 2.0 * (slot_w + gap) + idx * (slot_w + gap)
        bh = max(0.08, min(1.0, val / scale_max) * max_bh)
        rect = rect_cls(
            width=bar_w,
            height=bh,
            color=bar_col,
            fill_color=bar_col,
            fill_opacity=0.88,
            stroke_width=1.5,
        )
        bar_lbl = f"bar:{lbl[:24]}"
        rect._lucidia_atomic_box, rect._lucidia_label = True, bar_lbl
        rect.move_to([xp, bh / 2.0, 0.0])
        vm.move_to([xp, bh + _dim(vm, "height", 0.28) / 2.0 + 0.12, 0.0])
        lm.move_to([xp, -_dim(lm, "height", 0.30) / 2.0 - 0.14, 0.0])
        # Tag each bar rect and group as atomic so intermediate GrowFromEdge frames pass Gate A.
        grp = manim.Group(rect, lm, vm)
        grp._lucidia_atomic_box, grp._lucidia_label = True, bar_lbl
        bar_groups.append(grp)
        bar_rects.append(rect)
        bar_pairs.append((lm, vm))

    grp = _fit_to_safe_zone(
        manim.Group(*bar_groups), layout, max_width_ratio=0.94, max_height_ratio=0.72
    )
    grp._lucidia_bar_chart, grp._lucidia_bar_rects = True, tuple(bar_rects)
    grp._lucidia_bar_labels, grp._lucidia_progressive_parts = tuple(bar_pairs), tuple(bar_groups)
    return grp


__all__ = [
    "barrier_split",
    "callout_pointer",
    "markup_highlight",
    "mini_bar_chart",
]
