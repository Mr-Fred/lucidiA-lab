"""Clean-room Manim CE `v0.20+` scene component helpers (`lucidia_manim_kit.components`).

Imports `manim` lazily via `importlib.import_module("manim")` inside builder
functions so lightweight CI and Context A environments import `lucidia_manim_kit`
cleanly without requiring Cairo, Pango, or FFmpeg installed.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from lucidia_manim_kit.layout import CanvasLayout, wrap_localized_text
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import LocaleFontProfile
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_ATTR_URL_RE = re.compile(r"https?://\S+")
_ATTR_CC_RE = re.compile(r"\(?\s*(CC-BY(?:-\d+(?:\.\d+)?)?)\s*\)?", re.IGNORECASE)
_ATTR_SOURCE_PREFIX_RE = re.compile(r"^source\s*:\s*", re.IGNORECASE)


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
    # Use tightest uniform downscale factor so aspect ratio is never distorted.
    cur_w, cur_h = _dim(mobject, "width", 0.0), _dim(mobject, "height", 0.0)
    scale = 1.0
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


# Extract a positive numeric dimension attribute with safe fallback.
def _dim(mob: Any, attr: str, default: float) -> float:
    """Return positive float dimension `getattr(mob, attr)` or `default`."""
    return float(getattr(mob, attr, default) or default)


# Wrap mobjects inside a padded rounded panel and tag atomic telemetry metadata.
def _framed_card(
    manim: Any, children: Sequence[Any], req_w: float, req_h: float, label: str, **panel_kw: Any
) -> tuple[Any, tuple[float, float]]:
    """Wrap `children` inside a dark-slate `RoundedRectangle` and tag telemetry metadata."""
    opts: dict[str, Any] = {
        "corner_radius": 0.14,
        "stroke_color": "#38BDF8",
        "stroke_width": 2.2,
        "fill_color": "#0F172A",
        "fill_opacity": 0.94,
        **panel_kw,
    }
    frame = manim.RoundedRectangle(width=req_w, height=req_h, **opts)
    group = manim.Group(frame, *children)
    group._lucidia_atomic_box, group._lucidia_label = True, label
    return group, (
        max(req_w, _dim(frame, "width", req_w)),
        max(req_h, _dim(frame, "height", req_h)),
    )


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
    # Style Manim CE v0.20+ Code native background directly to avoid double-border offset.
    code_kwargs: dict[str, Any] = {
        "code_string": code,
        "language": language,
        "tab_width": 4,
        "formatter_style": "monokai",
        "background": "rectangle",
        "background_config": {
            "stroke_color": "#38BDF8",
            "stroke_width": 2.0,
            "fill_color": "#0F172A",
            "fill_opacity": 0.94,
            "corner_radius": 0.14,
        },
    }
    if font_profile is not None:
        code_kwargs["paragraph_config"] = {"font": font_profile.code_font_family}
    code_mob = manim.Code(**code_kwargs)
    # Center Manim CE v0.20+ Code mobject at ORIGIN before atomic grouping.
    if callable(getattr(code_mob, "move_to", None)):
        code_mob.move_to([0.0, 0.0, 0.0])
    group = manim.Group(code_mob)
    group._lucidia_atomic_box, group._lucidia_label = True, "code_card"
    return _fit_to_safe_zone(group, layout, max_width_ratio=max_width_ratio)


# Resolve an anchor method (`get_top`, `get_left`, ...) with a geometry fallback.
def _anchor(mob: Any, method_name: str, dx: float, dy: float) -> list[float]:
    """Return `[x, y, z]` edge anchor from `mob` using `method_name` or center offsets."""
    fn = getattr(mob, method_name, None)
    if callable(fn):
        pt = fn()
        return [float(pt[0]), float(pt[1]), float(pt[2]) if len(pt) > 2 else 0.0]
    pos = getattr(mob, "pos", [0.0, 0.0, 0.0])
    return [float(pos[0]) + dx, float(pos[1]) + dy, 0.0]


# Position built card/node groups sequentially with deterministic spacing.
def _arrange_groups(
    groups: Sequence[Any], sizes: Sequence[tuple[float, float]], *, gap: float, vertical: bool
) -> None:
    """Arrange groups along horizontal or vertical axis without overlapping."""
    spans = [h if vertical else w for w, h in sizes]
    total = sum(spans) + gap * (len(groups) - 1)
    cursor = (total / 2.0) if vertical else (-total / 2.0)
    for grp, span in zip(groups, spans, strict=True):
        center = (cursor - span / 2.0) if vertical else (cursor + span / 2.0)
        grp.move_to([0.0, center, 0.0] if vertical else [center, 0.0, 0.0])
        cursor += (-span - gap) if vertical else (span + gap)


# Build one straight or curved non-colliding edge between two positioned DAG nodes.
def _build_dag_arrow(
    manim: Any,
    src: tuple[Any, int, tuple[float, float]],
    dst: tuple[Any, int, tuple[float, float]],
    *,
    vertical: bool,
) -> Any:
    """Create straight adjacent or curved skip/feedback arrow excluded from collision."""
    src_mob, src_idx, (sw, sh) = src
    dst_mob, dst_idx, (dw, dh) = dst
    curved_cls = getattr(manim, "CurvedArrow", None)
    if dst_idx == src_idx + 1:
        # Adjacent forward step uses a clean straight connector between facing borders.
        m1, m2 = ("get_bottom", "get_top") if vertical else ("get_right", "get_left")
        d1 = (0.0, -sh / 2.0) if vertical else (sw / 2.0, 0.0)
        d2 = (0.0, dh / 2.0) if vertical else (-dw / 2.0, 0.0)
        edge = manim.Arrow(
            _anchor(src_mob, m1, *d1), _anchor(dst_mob, m2, *d2), buff=0.12, color="#94A3B8"
        )
    elif dst_idx == src_idx and curved_cls is not None:
        # Self-loop arches tightly above the node's top edge.
        top = _anchor(src_mob, "get_top", 0.0, sh / 2.0)
        edge = curved_cls(
            [top[0] - 0.35, top[1] + 0.06, 0.0],
            [top[0] + 0.35, top[1] + 0.06, 0.0],
            angle=-1.1,
            color="#94A3B8",
        )
    elif curved_cls is not None:
        # Route forward skips on one side and feedback loops on the opposite side.
        fwd = dst_idx > src_idx
        sgn = 1.0 if fwd else -1.0
        m = ("get_left", "get_right")[fwd] if vertical else ("get_bottom", "get_top")[fwd]
        d1 = (sgn * sw / 2.0, 0.0) if vertical else (0.0, sgn * sh / 2.0)
        d2 = (sgn * dw / 2.0, 0.0) if vertical else (0.0, sgn * dh / 2.0)
        pad = (sgn * 0.06, 0.0) if vertical else (0.0, sgn * 0.06)
        p1, p2 = _anchor(src_mob, m, *d1), _anchor(dst_mob, m, *d2)
        edge = curved_cls(
            [p1[0] + pad[0], p1[1] + pad[1], 0.0],
            [p2[0] + pad[0], p2[1] + pad[1], 0.0],
            angle=-0.55,
            color="#94A3B8",
        )
    else:
        edge = manim.Arrow(
            _anchor(src_mob, "get_right", sw / 2.0, 0.0),
            _anchor(dst_mob, "get_left", -dw / 2.0, 0.0),
            buff=0.12,
            color="#94A3B8",
        )
    # Tag connector arrows so Gate A telemetry excludes stroke AABBs.
    edge._lucidia_ignore_telemetry = True
    return edge


# Left-to-right (16:9) or top-to-bottom (9:16) node-and-arrow DAG layout builder.
def architecture_dag(
    nodes: Sequence[tuple[str, str]],
    edges: Sequence[tuple[str, str]],
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
) -> Any:
    """Lay out a non-overlapping `Group` diagram of labeled nodes and routed `Arrow`s.

    Args:
        nodes: Non-empty sequence of `(node_id, label)` pairs.
        edges: Sequence of `(source_id, target_id)` pairs referencing `nodes`.
        layout: Active `CanvasLayout` bounding the assembled DAG.
        font_profile: Canonical `LocaleFontProfile` for node label typography.

    Returns:
        Manim `Group` containing atomic node cards and excluded directed arrows.

    Raises:
        RenderError: If `manim` is unavailable, `nodes` is empty, or an edge
            references an unknown node identifier.
    """
    if not nodes:
        raise RenderError("architecture_dag requires at least one node.")
    manim = _load_manim()
    vertical = layout.aspect_profile == AspectProfile.PORTRAIT_9X16 and len(nodes) >= 2
    lbl_ratio = 0.78 if vertical else min(0.28, round(0.76 / max(1, len(nodes)), 4))
    wrap_chars = 24 if vertical else max(14, 32 // max(1, len(nodes)))

    node_groups: dict[str, Any] = {}
    idx_by_id: dict[str, int] = {}
    sizes: dict[str, tuple[float, float]] = {}
    ordered_nodes: list[Any] = []
    ordered_sizes: list[tuple[float, float]] = []

    # Build bounded node cards first so sequential spacing prevents collisions.
    for idx, (node_id, label) in enumerate(nodes):
        lbl = safe_text(
            label,
            layout=layout,
            font_profile=font_profile,
            font_size=24.0,
            max_width_ratio=lbl_ratio,
            wrap_chars=wrap_chars,
        )
        req_w = max(1.6, _dim(lbl, "width", 1.2) + 0.50)
        req_h = max(0.90, _dim(lbl, "height", 0.5) + 0.40)
        node_grp, actual = _framed_card(
            manim, (lbl,), req_w, req_h, f"dag:{node_id}:{label[:24]}", fill_color="#1E293B"
        )
        node_groups[node_id], idx_by_id[node_id], sizes[node_id] = node_grp, idx, actual
        ordered_nodes.append(node_grp)
        ordered_sizes.append(actual)

    _arrange_groups(ordered_nodes, ordered_sizes, gap=0.55 if vertical else 0.65, vertical=vertical)

    # Pack (mob, index, size) tuples once to keep arrow helper calls compact.
    arrows: list[Any] = []
    for src_id, dst_id in edges:
        if src_id not in node_groups or dst_id not in node_groups:
            raise RenderError(
                f"architecture_dag edge references unknown node: {(src_id, dst_id)!r}"
            )
        src_t = (node_groups[src_id], idx_by_id[src_id], sizes[src_id])
        dst_t = (node_groups[dst_id], idx_by_id[dst_id], sizes[dst_id])
        arrows.append(_build_dag_arrow(manim, src_t, dst_t, vertical=vertical))
    dag = manim.Group(*ordered_nodes, *arrows)
    return _fit_to_safe_zone(dag, layout, max_width_ratio=0.94, max_height_ratio=0.72)


# Multi-card dark-slate layout builder preventing overlapping boxes and concentric stacks.
def feature_cards(
    cards: Sequence[tuple[str, str]],
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    accent_color: str = "#38BDF8",
) -> Any:
    """Build cleanly arranged high-contrast cards bounded inside the canvas safe zone.

    Args:
        cards: Non-empty sequence of `(title, body)` card tuples.
        layout: Active `CanvasLayout` governing safe-zone proportions.
        font_profile: Canonical `LocaleFontProfile` for card typography.
        accent_color: Hex border and title accent color (default `"#38BDF8"`).

    Returns:
        Manim `Group` of non-overlapping dark-slate cards fit inside safe margins.

    Raises:
        RenderError: If `manim` is unavailable, `cards` is empty, or any title is blank.
    """
    if not cards:
        raise RenderError("feature_cards requires at least one card.")
    manim = _load_manim()
    vertical = layout.aspect_profile == AspectProfile.PORTRAIT_9X16 or len(cards) > 3
    card_w_ratio = 0.84 if vertical else min(0.42, round(0.82 / max(1, len(cards)), 4))
    wrap_chars = 30 if vertical else max(16, 42 // max(1, len(cards)))

    built_cards: list[Any] = []
    card_sizes: list[tuple[float, float]] = []
    # Construct each card independently with bounded internal label wrapping.
    for title, body in cards:
        clean_title = normalize_unicode_nfc(title).strip()
        if not clean_title:
            raise RenderError("feature_cards requires non-blank card titles.")
        t_mob = safe_text(
            clean_title,
            layout=layout,
            font_profile=font_profile,
            font_size=26.0,
            max_width_ratio=card_w_ratio,
            wrap_chars=wrap_chars,
            color=accent_color,
        )
        t_w, t_h = _dim(t_mob, "width", 1.2), _dim(t_mob, "height", 0.4)
        children, inner_w, inner_h = [t_mob], t_w, t_h
        if body.strip():
            b_mob = safe_text(
                body,
                layout=layout,
                font_profile=font_profile,
                font_size=20.0,
                max_width_ratio=card_w_ratio,
                wrap_chars=wrap_chars,
                color="#E2E8F0",
            )
            b_w, b_h = _dim(b_mob, "width", 1.2), _dim(b_mob, "height", 0.4)
            inner_w, inner_h = max(t_w, b_w), t_h + 0.18 + b_h
            t_mob.move_to([0.0, inner_h / 2.0 - t_h / 2.0, 0.0])
            b_mob.move_to([0.0, -inner_h / 2.0 + b_h / 2.0, 0.0])
            children.append(b_mob)

        req_w, req_h = max(1.8, inner_w + 0.50), max(0.95, inner_h + 0.45)
        card_grp, actual = _framed_card(
            manim,
            children,
            req_w,
            req_h,
            f"card:{clean_title[:28]}",
            stroke_color=accent_color,
            fill_opacity=0.95,
        )
        built_cards.append(card_grp)
        card_sizes.append(actual)

    _arrange_groups(built_cards, card_sizes, gap=0.45, vertical=vertical)
    return _fit_to_safe_zone(
        manim.Group(*built_cards), layout, max_width_ratio=0.94, max_height_ratio=0.70
    )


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


# Compact one attribution segment into `<Source> • CC-BY-4.0 • <domain>` when verbose.
def _compact_attribution_segment(segment: str) -> str:
    """Compact a single source attribution segment into concise bullet-separated parts.

    Args:
        segment: Single-source attribution string possibly containing `Source:` or a URL.

    Returns:
        Compacted attribution segment, or the trimmed original when already concise.
    """
    cleaned = " ".join(segment.split())
    if not cleaned:
        return ""
    url_match = _ATTR_URL_RE.search(cleaned)
    domain = ""
    if url_match is not None:
        raw_url = url_match.group(0).rstrip(").,]>;")
        domain = urlsplit(raw_url).netloc.strip()
        cleaned = f"{cleaned[: url_match.start()]} {cleaned[url_match.end() :]}"
    has_source_prefix = _ATTR_SOURCE_PREFIX_RE.match(cleaned) is not None
    has_em_dash = "\u2014" in cleaned or "\u2013" in cleaned
    cc_match = _ATTR_CC_RE.search(cleaned)
    # Preserve concise license-only or already-short non-URL strings verbatim.
    if not domain and not has_source_prefix and not has_em_dash and len(cleaned) <= 28:
        return cleaned
    cc_tag = cc_match.group(1).upper() if cc_match is not None else ""
    if cc_match is not None:
        cleaned = f"{cleaned[: cc_match.start()]} {cleaned[cc_match.end() :]}"
    source_name = _ATTR_SOURCE_PREFIX_RE.sub("", cleaned).strip(" \t\r\n\u2014\u2013-,;|()")
    source_name = " ".join(source_name.split())
    parts = [part for part in (source_name, cc_tag, domain) if part]
    return " • ".join(parts) if parts else cleaned.strip()


# Compact verbose URL/Source attribution text before rendering the footer pill.
def _compact_attribution_text(raw: str) -> str:
    """Compact verbose CC-BY-4.0 URL attribution text into `<Source> • CC-BY-4.0 • <domain>`.

    Args:
        raw: Raw attribution string from a scene blueprint or script pack.

    Returns:
        Normalized and compacted attribution string ready for `safe_text`.
    """
    normalized = normalize_unicode_nfc(raw).strip()
    if not normalized:
        return ""
    if " | " in normalized:
        parts = [_compact_attribution_segment(part) for part in normalized.split(" | ")]
        return " | ".join(part for part in parts if part)
    return _compact_attribution_segment(normalized)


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
    compact_text = _compact_attribution_text(attribution_text)
    txt = safe_text(
        compact_text,
        layout=layout,
        font_profile=font_profile,
        font_size=font_size,
        max_width_ratio=0.92,
        color="#E2E8F0",
    )
    manim = _load_manim()
    # Back footer label with a dark-slate pill so CC-BY attribution stays readable.
    req_w, req_h = _dim(txt, "width", 3.0) + 0.36, _dim(txt, "height", 0.25) + 0.16
    footer, _ = _framed_card(
        manim,
        (txt,),
        req_w,
        req_h,
        "footer:CC-BY-4.0",
        stroke_color="#334155",
        stroke_width=1.2,
        fill_opacity=0.90,
        corner_radius=0.10,
    )
    _fit_to_safe_zone(footer, layout, max_width_ratio=0.96, max_height_ratio=0.12)
    half_h = _dim(footer, "height", 0.36) / 2.0
    # Pin center above y_min_safe so the bottom edge never clips the 4% safe margin.
    footer.move_to([0.0, layout.y_min_safe + half_h + 0.05, 0.0])
    return footer


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "architecture_dag",
    "attribution_footer",
    "code_card",
    "dim_and_reveal_tex",
    "feature_cards",
    "safe_text",
]
