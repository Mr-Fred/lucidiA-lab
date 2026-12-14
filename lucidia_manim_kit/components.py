"""Clean-room Manim CE `v0.20+` scene component helpers (`lucidia_manim_kit.components`).

Imports `manim` lazily via `importlib.import_module("manim")` inside builder
functions so lightweight CI and Context A environments import `lucidia_manim_kit`
cleanly without requiring Cairo, Pango, or FFmpeg installed.
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from typing import Any

from lucidia_manim_kit.layout import CanvasLayout, wrap_localized_text
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import LocaleFontProfile
from src.studio.exceptions import RenderError


# Lazy module loader isolating optional `manim` dependency from CI/Context A.
def _load_manim() -> Any:
    """Lazily import `manim` only when constructing runtime mobjects.

    Returns:
        Imported `manim` module object.

    Raises:
        RenderError: If the optional `manim` media extra is not installed.
    """
    # Lazy import keeps CI (`pip install -e ".[dev]"`) free of native Cairo/Pango deps.
    try:
        return importlib.import_module("manim")
    except ImportError as err:
        raise RenderError(
            "Manim is not installed; install optional extra `.[media]` to build scenes."
        ) from err


# Scale oversized mobjects uniformly inside `CanvasLayout` safe-zone bounds.
def _fit_to_safe_zone(
    mobject: Any,
    layout: CanvasLayout,
    *,
    max_width_ratio: float = 1.0,
    max_height_ratio: float = 1.0,
) -> Any:
    """Uniformly scale `mobject` down when it exceeds safe-zone width or height ratios.

    Args:
        mobject: Manim mobject exposing `.width`, `.height`, and `.scale(...)`.
        layout: Active `CanvasLayout` defining safe-zone dimensions.
        max_width_ratio: Maximum fraction of `layout.safe_width` permitted (`(0.0, 1.0]`).
        max_height_ratio: Maximum fraction of `layout.safe_height` permitted (`(0.0, 1.0]`).

    Returns:
        The scaled (or unchanged) `mobject` contained within the requested ratios.

    Raises:
        ValueError: If width/height ratios are outside `(0.0, 1.0]`.
    """
    if not (0.0 < max_width_ratio <= 1.0) or not (0.0 < max_height_ratio <= 1.0):
        raise ValueError("max_width_ratio and max_height_ratio must be in (0.0, 1.0].")
    max_w = layout.safe_width * max_width_ratio
    max_h = layout.safe_height * max_height_ratio
    cur_w = float(getattr(mobject, "width", 0.0) or 0.0)
    cur_h = float(getattr(mobject, "height", 0.0) or 0.0)
    scale = 1.0
    # Compute tightest uniform downscale factor so aspect ratio is never distorted.
    if cur_w > max_w and cur_w > 0.0:
        scale = min(scale, max_w / cur_w)
    if cur_h > max_h and cur_h > 0.0:
        scale = min(scale, max_h / cur_h)
    if scale < 1.0:
        mobject.scale(scale)
    return mobject


# Render localized NFC text using `LocaleFontProfile` font and safe auto-scaling.
def safe_text(
    text: str,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    font_size: float = 32.0,
    max_width_ratio: float = 1.0,
    wrap_chars: int | None = None,
    color: str = "#F8FAFC",
) -> Any:
    """Create a locale-aware Manim `Text` mobject auto-fitted inside `layout` safe bounds.

    Args:
        text: Localized display text (normalized to Unicode NFC).
        layout: Target `CanvasLayout` providing safe-zone bounds.
        font_profile: Canonical `LocaleFontProfile` dictating font family and direction.
        font_size: Initial Manim font point size (`> 0.0`).
        max_width_ratio: Fraction of `layout.safe_width` available (`(0.0, 1.0]`).
        wrap_chars: Optional line-wrap column limit preserving NFC diacritics/RTL.
        color: Hex foreground color string.

    Returns:
        Configured and safe-zone-fitted Manim `Text` mobject.

    Raises:
        RenderError: If `manim` is unavailable or text is blank.
        ValueError: If `font_size <= 0.0` or `max_width_ratio` is invalid.
    """
    if font_size <= 0.0:
        raise ValueError("font_size must be > 0.0.")
    cleaned = normalize_unicode_nfc(text).strip()
    if not cleaned:
        raise RenderError("safe_text requires non-blank localized text.")
    # Apply optional line wrapping preserving French diacritics and RTL word order.
    if wrap_chars is not None:
        cleaned = wrap_localized_text(cleaned, wrap_chars, direction=font_profile.direction)
    manim = _load_manim()
    mob = manim.Text(cleaned, font=font_profile.font_family, font_size=font_size, color=color)
    return _fit_to_safe_zone(mob, layout, max_width_ratio=max_width_ratio)


# Framed syntax-highlighted code block fitted safely inside the canvas safe zone.
def code_card(
    code: str,
    *,
    layout: CanvasLayout,
    language: str = "python",
    font_profile: LocaleFontProfile | None = None,
    max_width_ratio: float = 0.92,
) -> Any:
    """Build a framed syntax-highlighted Manim `Code` card fitted inside the safe zone.

    Args:
        code: Source snippet to display verbatim.
        layout: Active `CanvasLayout` controlling card scaling.
        language: Syntax highlighter language name (default `"python"`).
        font_profile: Optional `LocaleFontProfile` supplying `code_font_family`.
        max_width_ratio: Fraction of `layout.safe_width` available (`(0.0, 1.0]`).

    Returns:
        Manim `Group` containing the rounded card container and `Code` block.

    Raises:
        RenderError: If `manim` is unavailable or `code` is blank.
    """
    if not code.strip():
        raise RenderError("code_card requires non-blank source code.")
    manim = _load_manim()
    # Manim CE v0.20+ uses `Code(code_string=..., language=...)` inside a Group container.
    code_kwargs: dict[str, Any] = {
        "code_string": code,
        "language": language,
        "tab_width": 4,
        "background": "rectangle",
    }
    if font_profile is not None:
        code_kwargs["paragraph_config"] = {"font": font_profile.code_font_family}
    code_mob = manim.Code(**code_kwargs)
    frame = manim.RoundedRectangle(
        corner_radius=0.14,
        width=float(getattr(code_mob, "width", 4.0)) + 0.45,
        height=float(getattr(code_mob, "height", 2.0)) + 0.45,
        stroke_color="#38BDF8",
        stroke_width=2.0,
        fill_color="#0F172A",
        fill_opacity=0.85,
    )
    # Wrap rounded card border and Code mobject in Group (never VGroup).
    group = manim.Group(frame, code_mob)
    return _fit_to_safe_zone(group, layout, max_width_ratio=max_width_ratio)


# Left-to-right node-and-arrow DAG layout builder using `Group`-only containers.
def architecture_dag(
    nodes: Sequence[tuple[str, str]],
    edges: Sequence[tuple[str, str]],
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
) -> Any:
    """Lay out a clean-room left-to-right `Group` diagram of labeled nodes and `Arrow`s.

    Args:
        nodes: Non-empty sequence of `(node_id, label)` pairs.
        edges: Sequence of `(source_id, target_id)` pairs referencing `nodes`.
        layout: Active `CanvasLayout` bounding the assembled DAG.
        font_profile: Canonical `LocaleFontProfile` for node label typography.

    Returns:
        Manim `Group` containing node boxes, localized labels, and directed `Arrow`s.

    Raises:
        RenderError: If `manim` is unavailable, `nodes` is empty, or an edge
            references an unknown node identifier.
    """
    if not nodes:
        raise RenderError("architecture_dag requires at least one node.")
    manim = _load_manim()
    node_groups: dict[str, Any] = {}
    ordered_nodes: list[Any] = []
    spacing = min(3.0, layout.safe_width / max(1, len(nodes)))
    x_start = -spacing * (len(nodes) - 1) / 2.0

    # Place each node card cleanly along the horizontal axis inside a single Group.
    for idx, (node_id, label) in enumerate(nodes):
        lbl = safe_text(
            label,
            layout=layout,
            font_profile=font_profile,
            font_size=24.0,
            max_width_ratio=0.35,
        )
        box = manim.RoundedRectangle(
            corner_radius=0.12,
            width=max(1.6, float(getattr(lbl, "width", 1.2)) + 0.45),
            height=max(0.85, float(getattr(lbl, "height", 0.5)) + 0.35),
            stroke_color="#60A5FA",
            fill_color="#1E293B",
            fill_opacity=0.9,
        )
        node_grp = manim.Group(box, lbl)
        node_grp.move_to([x_start + idx * spacing, 0.0, 0.0])
        node_groups[node_id] = node_grp
        ordered_nodes.append(node_grp)

    # Connect directed edges between resolved node right/left anchors.
    arrows: list[Any] = []
    for src_id, dst_id in edges:
        if src_id not in node_groups or dst_id not in node_groups:
            raise RenderError(
                f"architecture_dag edge references unknown node: {(src_id, dst_id)!r}"
            )
        arrows.append(
            manim.Arrow(
                node_groups[src_id].get_right(),
                node_groups[dst_id].get_left(),
                buff=0.12,
                color="#94A3B8",
            )
        )
    dag = manim.Group(*ordered_nodes, *arrows)
    return _fit_to_safe_zone(dag, layout, max_width_ratio=0.95)


# Vertical MathTex equation stack highlighting active step and dimming others.
def dim_and_reveal_tex(
    tex_lines: Sequence[str],
    *,
    active_index: int = 0,
    layout: CanvasLayout,
    dim_opacity: float = 0.30,
) -> Any:
    """Build a vertical `MathTex` stack highlighting `active_index` and dimming siblings.

    Args:
        tex_lines: Non-empty sequence of LaTeX math expressions.
        active_index: Zero-based index of the highlighted expression.
        layout: Active `CanvasLayout` bounding the rendered `MathTex` group.
        dim_opacity: Opacity applied to non-active lines in `[0.0, 1.0]`.

    Returns:
        Manim `Group` of vertically arranged `MathTex` mobjects.

    Raises:
        RenderError: If `manim` is unavailable, `tex_lines` is empty, or
            `active_index` is out of range.
        ValueError: If `dim_opacity` is outside `[0.0, 1.0]`.
    """
    if not tex_lines:
        raise RenderError("dim_and_reveal_tex requires at least one TeX expression.")
    if not (0 <= active_index < len(tex_lines)):
        raise RenderError(f"active_index {active_index} out of range for {len(tex_lines)} lines.")
    if not (0.0 <= dim_opacity <= 1.0):
        raise ValueError(f"dim_opacity must be in [0.0, 1.0], got {dim_opacity!r}.")
    manim = _load_manim()
    items: list[Any] = []
    # Stack MathTex equations vertically and spotlight only the active step.
    for idx, expr in enumerate(tex_lines):
        tex = manim.MathTex(expr)
        tex.set_opacity(1.0 if idx == active_index else dim_opacity)
        items.append(tex)
    group = manim.Group(*items)
    group.arrange(manim.DOWN, buff=0.35)
    return _fit_to_safe_zone(group, layout, max_width_ratio=0.92, max_height_ratio=0.85)


# Mandatory CC-BY-4.0 source attribution footer pinned inside bottom safe margin.
def attribution_footer(
    attribution_text: str,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    font_size: float = 18.0,
) -> Any:
    """Build and pin the mandatory CC-BY-4.0 attribution footer inside bottom safe bounds.

    Args:
        attribution_text: Non-blank CC-BY-4.0 source attribution text.
        layout: Active `CanvasLayout` providing bottom safe-margin coordinates.
        font_profile: Canonical `LocaleFontProfile` for footer text rendering.
        font_size: Footer text size in points (default `18.0`).

    Returns:
        Safe-zone-fitted Manim `Text` mobject positioned above `layout.y_min_safe`.

    Raises:
        RenderError: If `manim` is unavailable or `attribution_text` is blank.
    """
    footer = safe_text(
        attribution_text,
        layout=layout,
        font_profile=font_profile,
        font_size=font_size,
        max_width_ratio=0.96,
        color="#CBD5E1",
    )
    half_h = float(getattr(footer, "height", 0.3) or 0.3) / 2.0
    # Pin center above y_min_safe so the bottom edge never clips the 4% safe margin.
    footer.move_to([0.0, layout.y_min_safe + half_h + 0.05, 0.0])
    return footer


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "architecture_dag",
    "attribution_footer",
    "code_card",
    "dim_and_reveal_tex",
    "safe_text",
]
