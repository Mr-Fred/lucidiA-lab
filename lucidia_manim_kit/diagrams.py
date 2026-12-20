"""Clean-room rich-text markup and CAD-style callout diagram builders.

Provides `markup_highlight()` for XML-safe Pango `MarkupText` inline palette
highlights and `callout_pointer()` for auto-scaled, edge-anchored pointer pills
clamped inside `CanvasLayout` safe margins.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from typing import Any, Literal

from lucidia_manim_kit.components import (
    _anchor,
    _dim,
    _fit_to_safe_zone,
    _framed_card,
    _load_manim,
    safe_text,
)
from lucidia_manim_kit.layout import CanvasLayout
from lucidia_manim_kit.palettes import LucidiaPalette, resolve_palette
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import LocaleFontProfile
from src.studio.exceptions import RenderError

# Escape bare ampersands while preserving valid XML entities (`&amp;`, `&#123;`, etc.).
_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_SPAN_FG_RE = re.compile(r"""(<span\b[^>]*?\bforeground\s*=\s*)(["'])([^"']+)\2""", re.IGNORECASE)
_VALID_DIRECTIONS = frozenset({"up", "down", "left", "right"})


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
    pal = resolve_palette(palette)
    safe_markup = _sanitize_pango_markup(markup_text, pal)
    manim = _load_manim()
    markup_cls = getattr(manim, "MarkupText", manim.Text)
    mob = markup_cls(
        safe_markup,
        font=font_profile.font_family,
        font_size=float(font_size),
        color=pal.text_primary,
    )
    return _fit_to_safe_zone(mob, layout, max_width_ratio=max_width_ratio)


# Compute center coordinates of `mob` safely across real Manim and test doubles.
def _center_xy(mob: Any) -> tuple[float, float]:
    """Return `(cx, cy)` center coordinates for `mob`."""
    center_fn = getattr(mob, "get_center", None)
    pos = center_fn() if callable(center_fn) else getattr(mob, "pos", [0.0, 0.0, 0.0])
    return (float(pos[0]), float(pos[1]))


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
    pal = resolve_palette(palette)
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

    # Resolve non-center target edge anchor and offset pill center along `direction`.
    tcx, tcy = _center_xy(target)
    tw, th = _dim(target, "width", 1.0), _dim(target, "height", 0.6)
    anchor_map: dict[str, tuple[str, float, float, float, float, str]] = {
        "up": ("get_top", 0.0, th / 2.0, 0.0, th / 2.0 + buff + pill_h / 2.0, "get_bottom"),
        "down": ("get_bottom", 0.0, -th / 2.0, 0.0, -(th / 2.0 + buff + pill_h / 2.0), "get_top"),
        "left": ("get_left", -tw / 2.0, 0.0, -(tw / 2.0 + buff + pill_w / 2.0), 0.0, "get_right"),
        "right": ("get_right", tw / 2.0, 0.0, tw / 2.0 + buff + pill_w / 2.0, 0.0, "get_left"),
    }
    t_method, t_dx, t_dy, off_x, off_y, p_method = anchor_map[direction]
    target_anchor = _anchor(target, t_method, t_dx, t_dy)

    # Clamp callout pill center and dimensions strictly inside CanvasLayout safe bounds.
    cx, cy, fitted_w, fitted_h = layout.clamp_box(tcx + off_x, tcy + off_y, pill_w, pill_h)
    if fitted_w < pill_w and pill_w > 0.0 and callable(getattr(pill, "scale", None)):
        pill.scale(fitted_w / pill_w)
    pill.move_to([cx, cy, 0.0])

    # Anchor pointer arrow from facing pill border to target border (excluded from telemetry).
    p_dx = {"left": fitted_w / 2.0, "right": -fitted_w / 2.0}.get(direction, 0.0)
    p_dy = {"up": -fitted_h / 2.0, "down": fitted_h / 2.0}.get(direction, 0.0)
    pill_anchor = _anchor(pill, p_method, p_dx, p_dy)
    arrow = manim.Arrow(pill_anchor, target_anchor, buff=0.08, color=pal.accent_secondary)
    arrow._lucidia_ignore_telemetry = True
    return manim.Group(pill, arrow)


__all__ = [
    "callout_pointer",
    "markup_highlight",
]
