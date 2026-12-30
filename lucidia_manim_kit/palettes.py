"""Editorial palettes and clean-room MIT-style Lucide vector glyphs.

Provides immutable `LucidiaPalette` presets (`EDITORIAL_LIGHT` warm paper and
`STUDIO_DARK` slate), `resolve_palette()`, and lazy-Manim `lucide_icon()`
builders for crisp vector icons with zero top-level `manim` dependency.
"""

from __future__ import annotations

import importlib
import math
from dataclasses import dataclass
from typing import Any

from src.studio.exceptions import RenderError


# Frozen color-system specification governing backdrop, cards, accents, and footer chrome.
@dataclass(frozen=True)
class LucidiaPalette:
    """Immutable color palette for Lucidia Manim scenes and kit components."""

    name: str
    background: str
    surface: str
    surface_alt: str
    border: str
    text_primary: str
    text_secondary: str
    accent_primary: str
    accent_secondary: str
    accent_positive: str
    accent_warning: str
    code_formatter_style: str
    footer_bg: str
    footer_text: str

    @property
    def accent_1(self) -> str:
        """Alias for `accent_primary` preventing LLM attribute typos."""
        return self.accent_primary

    @property
    def accent_2(self) -> str:
        """Alias for `accent_secondary` preventing LLM attribute typos."""
        return self.accent_secondary

    # Support `palette["accent_primary"]` subscript access for valid palette role fields.
    def __getitem__(self, role: str) -> str:
        """Return hex color string for a valid `LucidiaPalette` field name."""
        key = str(role).strip()
        if key == "accent_1":
            return self.accent_primary
        if key == "accent_2":
            return self.accent_secondary
        if key in self.__dataclass_fields__:
            return str(getattr(self, key))
        raise KeyError(f"Unknown LucidiaPalette role {role!r}.")


# Construct preset palettes from compact whitespace-separated role strings.
def _mk_palette(spec: str) -> LucidiaPalette:
    """Build a `LucidiaPalette` from 14 whitespace-delimited field tokens."""
    p = spec.split()
    return LucidiaPalette(
        p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], p[9], p[10], p[11], p[12], p[13]
    )


# Warm editorial light-mode palette (paper backdrop, crisp ink, cobalt/amber/emerald).
EDITORIAL_LIGHT = _mk_palette(
    "editorial_light #FAF7F2 #FFFFFF #F3EFE6 #D6CFC2 #1E293B #475569 "
    "#2563EB #D97706 #059669 #D97706 monokai #F3EFE6 #1E293B"
)

# Default dark-slate studio palette preserving existing scene contrast and aesthetics.
STUDIO_DARK = _mk_palette(
    "studio_dark #0B1120 #0F172A #1E293B #334155 #F8FAFC #E2E8F0 "
    "#38BDF8 #818CF8 #34D399 #FBBF24 monokai #0F172A #E2E8F0"
)

_PALETTE_ALIASES: dict[str, LucidiaPalette] = {
    "dark": STUDIO_DARK,
    "editorial": EDITORIAL_LIGHT,
    "editorial_light": EDITORIAL_LIGHT,
    "light": EDITORIAL_LIGHT,
    "studio": STUDIO_DARK,
    "studio_dark": STUDIO_DARK,
}

# Compact SVG-style stroke segment specs `"x0,y0,x1,y1 ..."` in `[-0.5, 0.5]`.
_ICON_SEGMENTS: dict[str, str] = {
    "alert": "0,.42,-.44,-.36 0,.42,.44,-.36 -.44,-.36,.44,-.36 0,.14,0,-.1",
    "arrow_right": "-.4,0,.4,0 .12,.28,.4,0 .12,-.28,.4,0",
    "check": "-.38,-.02,-.1,-.28 -.1,-.28,.4,.28",
    "clock": "0,0,0,.26 0,0,.2,-.12",
    "code": "-.22,.24,-.44,0 -.44,0,-.22,-.24 .22,.24,.44,0 .44,0,.22,-.24 -.08,-.28,.08,.28",
    "cpu": (
        "-.16,.32,-.16,.48 .16,.32,.16,.48 -.16,-.32,-.16,-.48 .16,-.32,.16,-.48 "
        "-.32,-.16,-.48,-.16 -.32,.16,-.48,.16 .32,-.16,.48,-.16 .32,.16,.48,.16"
    ),
    "database": "-.36,.3,-.36,-.3 .36,.3,.36,-.3 -.36,0,.36,0 -.36,-.3,.36,-.3",
}
_SUPPORTED_ICONS = frozenset(_ICON_SEGMENTS) | {"layers"}
SUPPORTED_LUCIDE_ICONS: frozenset[str] = _SUPPORTED_ICONS
_ACTIVE_PALETTE: LucidiaPalette | None = None


# Track the active stage palette so standalone safe_text() matches light/dark ink.
def set_active_palette(palette: LucidiaPalette | str | None) -> None:
    """Set or clear the active scene `LucidiaPalette` for palette-aware defaults.

    Args:
        palette: `LucidiaPalette` instance, preset name, or `None` to clear.
    """
    global _ACTIVE_PALETTE
    _ACTIVE_PALETTE = None if palette is None else resolve_palette(palette)


# Read the active scene palette if a BeatStage/CameraStage initialized one.
def get_active_palette() -> LucidiaPalette | None:
    """Return the active scene `LucidiaPalette`, or `None` when unset."""
    return _ACTIVE_PALETTE


# Resolve preset string aliases or passthrough LucidiaPalette instances.
def resolve_palette(palette: LucidiaPalette | str | None = None) -> LucidiaPalette:
    """Resolve a `LucidiaPalette` from an instance, preset name, or `None`.

    Args:
        palette: `LucidiaPalette`, preset (`"editorial_light"`, `"studio_dark"`), or `None`.

    Returns:
        Resolved frozen `LucidiaPalette` (defaults to `EDITORIAL_LIGHT`).

    Raises:
        RenderError: If `palette` is an unknown string identifier.
    """
    if palette is None:
        return EDITORIAL_LIGHT
    if isinstance(palette, LucidiaPalette):
        return palette
    key = str(palette).strip().lower().replace("-", "_")
    resolved = _PALETTE_ALIASES.get(key)
    if resolved is None:
        raise RenderError(f"Unknown palette {palette!r}; use 'editorial_light' or 'studio_dark'.")
    return resolved


# Instantiate a positioned Manim shape primitive with safe RoundedRectangle fallback.
def _glyph_shape(
    manim: Any,
    kind: str,
    w: float = 0.4,
    h: float = 0.4,
    r: float = 0.2,
    center: tuple[float, float] = (0.0, 0.0),
    color: str = "#38BDF8",
    fill_opacity: float = 0.0,
) -> Any:
    """Build a normalized vector shape centered at `center`."""
    sw = 2.6
    # Use native Circle/Rectangle when present, else RoundedRectangle fallback.
    if kind == "circle" and callable(cls := getattr(manim, "Circle", None)):
        mob = cls(radius=r, color=color, stroke_width=sw, fill_opacity=fill_opacity)
    elif kind == "rect" and callable(cls := getattr(manim, "Rectangle", None)):
        mob = cls(width=w, height=h, color=color, stroke_width=sw, fill_opacity=fill_opacity)
    else:
        cr = r if kind == "circle" else (0.04 if kind == "rect" else 0.08)
        rw, rh = (r * 2.0, r * 2.0) if kind == "circle" else (w, h)
        mob = manim.RoundedRectangle(
            width=rw,
            height=rh,
            corner_radius=cr,
            stroke_color=color,
            stroke_width=sw,
            fill_opacity=fill_opacity,
        )
    if callable(getattr(mob, "move_to", None)):
        mob.move_to([center[0], center[1], 0.0])
    return mob


# Construct clean-room MIT-style Lucide vector glyphs in normalized unit coordinates.
def _build_icon_parts(manim: Any, key: str, color: str) -> list[Any]:
    """Assemble line and shape parts for a named Lucide icon."""
    parts: list[Any] = []
    # Add line stroke segments ignored by Gate A divider detection.
    for seg in _ICON_SEGMENTS.get(key, "").split():
        x0, y0, x1, y1 = (float(v) for v in seg.split(","))
        line = manim.Line([x0, y0, 0.0], [x1, y1, 0.0], color=color, stroke_width=2.6)
        line._lucidia_ignore_telemetry = True
        parts.append(line)
    # Add geometric frames or dots specific to composite glyphs.
    if key == "cpu":
        parts.extend(
            (
                _glyph_shape(manim, "rrect", 0.64, 0.64, color=color),
                _glyph_shape(manim, "rect", 0.28, 0.28, color=color),
            )
        )
    elif key == "database":
        parts.append(_glyph_shape(manim, "rrect", 0.72, 0.24, center=(0.0, 0.30), color=color))
    elif key == "alert":
        parts.append(
            _glyph_shape(
                manim, "circle", r=0.04, center=(0.0, -0.22), color=color, fill_opacity=1.0
            )
        )
    elif key == "clock":
        parts.append(_glyph_shape(manim, "circle", r=0.44, color=color))
    elif key == "layers":
        parts.extend(
            _glyph_shape(manim, "rrect", 0.76, 0.22, center=(0.0, cy), color=color)
            for cy in (0.28, 0.0, -0.28)
        )
    return parts


def lucide_icon(name: str, *, color: str | None = None, size: float = 0.36) -> Any:
    """Build a clean-room MIT-style Lucide vector icon scaled to `size` Manim units.

    Args:
        name: Icon name (`"cpu"`, `"database"`, `"arrow_right"`, `"check"`, `"alert"`,
            `"clock"`, `"layers"`, `"code"`).
        color: Optional hex stroke/fill color (defaults to active/editorial accent_primary).
        size: Target bounding width/height in Manim units (`> 0.0`).

    Returns:
        Atomic Manim `VGroup` (or `Group`) containing the scaled vector glyph.

    Raises:
        ValueError: If `size` is non-finite, bool, or `<= 0.0`.
        RenderError: If `name` is unknown or `manim` is unavailable.
    """
    # Reject bools, non-finite sizes, and unknown glyph names fail-closed.
    bad_size = isinstance(size, bool) or not isinstance(size, (int, float))
    if bad_size or not math.isfinite(size) or size <= 0.0:
        raise ValueError(f"size must be a finite number > 0.0, got {size!r}.")
    key = name.strip().lower().replace("-", "_")
    if key not in _SUPPORTED_ICONS:
        raise RenderError(f"Unknown Lucide icon {name!r}; expected {sorted(_SUPPORTED_ICONS)}.")
    try:
        manim = importlib.import_module("manim")
    except ImportError as err:
        raise RenderError("Manim is not installed; install `.[media]` to build scenes.") from err
    # Scale normalized unit glyph uniformly to target `size` and tag as atomic icon.
    resolved_color = (
        color if color is not None else (get_active_palette() or EDITORIAL_LIGHT).accent_primary
    )
    icon = getattr(manim, "VGroup", manim.Group)(*_build_icon_parts(manim, key, resolved_color))
    cur_span = max(
        float(getattr(icon, "width", 1.0) or 1.0), float(getattr(icon, "height", 1.0) or 1.0), 0.1
    )
    if callable(getattr(icon, "scale", None)):
        icon.scale(float(size) / cur_span)
    if callable(getattr(icon, "move_to", None)):
        icon.move_to([0.0, 0.0, 0.0])
    icon._lucidia_atomic_box, icon._lucidia_label = True, f"icon:{key}"
    return icon


__all__ = [
    "EDITORIAL_LIGHT",
    "STUDIO_DARK",
    "SUPPORTED_LUCIDE_ICONS",
    "LucidiaPalette",
    "get_active_palette",
    "lucide_icon",
    "resolve_palette",
    "set_active_palette",
]
