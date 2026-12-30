"""Clean-room Manim CE `v0.20+` scene component helpers (`lucidia_manim_kit.components`).

Imports `manim` lazily via `importlib.import_module("manim")` inside builder
functions so lightweight CI and Context A environments import `lucidia_manim_kit`
cleanly without requiring Cairo, Pango, or FFmpeg installed.
"""

from __future__ import annotations

import contextlib
import importlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lucidia_manim_kit.layout import CanvasLayout, wrap_localized_text
from lucidia_manim_kit.palettes import (
    STUDIO_DARK,
    LucidiaPalette,
    get_active_palette,
    resolve_palette,
)
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import LocaleFontProfile
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_ATTR_URL_RE = re.compile(r"https?://\S+")
_ATTR_CC_RE = re.compile(r"\(?\s*(CC-BY(?:-\d+(?:\.\d+)?)?)\s*\)?", re.IGNORECASE)
_ATTR_SOURCE_PREFIX_RE = re.compile(r"^source\s*:\s*", re.IGNORECASE)
_PORTRAIT_CODE_MAX_CHARS = 40
_CODE_WRAP_BREAK_CHARS = (" ", ",", "(", "[", "{", "=", ".", "/", ":")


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
    color: str | None = None,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Create a locale-aware Manim `Text` mobject auto-fitted inside `layout` safe bounds.

    Args:
        text: Localized display text (normalized to Unicode NFC).
        layout: Target `CanvasLayout` providing safe-zone bounds.
        font_profile: Canonical `LocaleFontProfile` dictating font family and direction.
        font_size: Initial Manim font point size (`> 0.0`).
        max_width_ratio: Fraction of `layout.safe_width` available (`(0.0, 1.0]`).
        wrap_chars: Optional line-wrap column limit preserving NFC diacritics/RTL.
        color: Optional explicit hex foreground color string overriding palette defaults.
        palette: Optional `LucidiaPalette` or preset name overriding active stage palette.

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
    if color is not None:
        resolved_color = color
    elif palette is not None:
        resolved_color = resolve_palette(palette).text_primary
    elif (active_pal := get_active_palette()) is not None:
        resolved_color = active_pal.text_primary
    else:
        resolved_color = STUDIO_DARK.text_primary
    # Apply optional line wrapping preserving French diacritics and RTL word order.
    if wrap_chars is not None:
        cleaned = wrap_localized_text(cleaned, wrap_chars, direction=font_profile.direction)
    manim = _load_manim()
    mob = manim.Text(
        cleaned, font=font_profile.font_family, font_size=font_size, color=resolved_color
    )
    return _fit_to_safe_zone(mob, layout, max_width_ratio=max_width_ratio)


# Internal positional wrapper around `safe_text` keeping caller sites compact.
def _lbl(
    text: str,
    layout: CanvasLayout,
    fp: LocaleFontProfile,
    size: float,
    ratio: float,
    chars: int | None,
    color: str,
) -> Any:
    """Invoke `safe_text` with positional arguments for compact internal builder calls.

    Args:
        text: Localized display text string.
        layout: Active `CanvasLayout` safe-zone descriptor.
        fp: Canonical `LocaleFontProfile`.
        size: Initial font point size.
        ratio: Maximum safe-width ratio in `(0.0, 1.0]`.
        chars: Optional line-wrap column limit.
        color: Hex foreground color override.

    Returns:
        Safe-zone-fitted Manim `Text` mobject.
    """
    return safe_text(
        text,
        layout=layout,
        font_profile=fp,
        font_size=size,
        max_width_ratio=ratio,
        wrap_chars=chars,
        color=color,
    )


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


# Wrap long source lines for narrow canvases and track 1-based physical line spans.
def _wrap_code_lines(code: str, max_chars: int | None) -> tuple[str, tuple[tuple[int, int], ...]]:
    """Wrap source lines to `max_chars` and return `(wrapped_code, line_map)`.

    Args:
        code: Raw source snippet.
        max_chars: Optional maximum column width (`>= 1`); `None` disables wrapping.

    Returns:
        Tuple of `(wrapped_code, line_map)` where `line_map[i]` is the 1-based
        inclusive `(phys_start, phys_end)` physical line range for original line `i`.

    Raises:
        ValueError: If `max_chars` is provided and is a bool, non-int, or `<= 0`.
    """
    if max_chars is None:
        raw_lines = code.splitlines()
        return code, tuple((idx, idx) for idx in range(1, len(raw_lines) + 1))
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise ValueError(f"max_line_chars must be an integer > 0, got {max_chars!r}.")

    out_lines: list[str] = []
    line_map: list[tuple[int, int]] = []
    # Expand tabs using the same 4-space tab_width passed to manim.Code.
    for raw_line in code.expandtabs(4).splitlines():
        phys_start = len(out_lines) + 1
        if len(raw_line) <= max_chars:
            out_lines.append(raw_line)
            line_map.append((phys_start, phys_start))
            continue

        stripped = raw_line.lstrip(" ")
        if not stripped:
            # Collapse oversized whitespace-only lines into a single blank physical line.
            out_lines.append("")
            line_map.append((phys_start, phys_start))
            continue

        indent = raw_line[: len(raw_line) - len(stripped)]
        # Clamp both first-line and continuation prefixes strictly < max_chars.
        first_cap = max(0, max_chars // 2 if len(indent) >= max_chars else max_chars - 1)
        first_indent = indent[:first_cap]
        cont_cap = max(0, min(max_chars - 1, max_chars // 2))
        cont_indent = (indent[:cont_cap] + "  ")[:cont_cap]

        rest = stripped
        prefix = first_indent
        while rest:
            chunk_limit = max(1, max_chars - len(prefix))
            if len(rest) <= chunk_limit:
                out_lines.append(f"{prefix}{rest}")
                break

            # Prefer the rightmost safe break boundary inside the right half of chunk_limit.
            min_break = max(1, chunk_limit // 2)
            best_pos = -1
            best_ch = ""
            for ch in _CODE_WRAP_BREAK_CHARS:
                pos = rest.rfind(ch, 0, chunk_limit)
                if pos >= min_break and pos > best_pos:
                    best_pos, best_ch = pos, ch

            if best_pos >= min_break:
                cut = best_pos if best_ch == " " else best_pos + 1
                chunk = rest[:cut].rstrip(" ")
                next_start = best_pos + 1 if best_ch == " " else cut
            else:
                cut = max(1, chunk_limit)
                chunk = rest[:cut].rstrip(" ")
                next_start = cut

            out_lines.append(f"{prefix}{chunk}")
            rest = rest[next_start:].lstrip(" ")
            prefix = cont_indent

        line_map.append((phys_start, len(out_lines)))

    return "\n".join(out_lines), tuple(line_map)


# Framed syntax-highlighted code block fitted safely inside the canvas safe zone.
def code_card(
    code: str,
    *,
    layout: CanvasLayout,
    language: str = "python",
    font_profile: LocaleFontProfile | None = None,
    max_width_ratio: float = 0.92,
    palette: LucidiaPalette | str | None = None,
    max_line_chars: int | None = None,
) -> Any:
    """Build a framed syntax-highlighted Manim `Code` card fitted inside the safe zone.

    Args:
        code: Source snippet to display verbatim.
        layout: Active `CanvasLayout` controlling card scaling and default 9:16 wrap.
        language: Syntax highlighter language name (default `"python"`).
        font_profile: Optional `LocaleFontProfile` supplying `code_font_family`.
        max_width_ratio: Fraction of `layout.safe_width` available (`(0.0, 1.0]`).
        palette: Optional `LucidiaPalette` or preset name styling card colors.
        max_line_chars: Optional line-wrap column limit (`>= 1`). Defaults to `40`
            when `layout.aspect_profile == AspectProfile.PORTRAIT_9X16` and `None`
            (unwrapped) for `LANDSCAPE_16X9`.

    Returns:
        Manim `Group` containing the rounded card container and `Code` block.

    Raises:
        RenderError: If `manim` is unavailable or `code` is blank.
        ValueError: If `max_line_chars` is a bool, non-int, or `<= 0`.
    """
    if not code.strip():
        raise RenderError("code_card requires non-blank source code.")
    if max_line_chars is not None and (
        isinstance(max_line_chars, bool)
        or not isinstance(max_line_chars, int)
        or max_line_chars <= 0
    ):
        raise ValueError(f"max_line_chars must be an integer > 0, got {max_line_chars!r}.")
    wrap_limit = (
        max_line_chars
        if max_line_chars is not None
        else (
            _PORTRAIT_CODE_MAX_CHARS
            if layout.aspect_profile == AspectProfile.PORTRAIT_9X16
            else None
        )
    )
    wrapped_code, line_map = _wrap_code_lines(code, wrap_limit)
    pal = resolve_palette(palette if palette is not None else get_active_palette())
    manim = _load_manim()
    # Style Manim CE v0.20+ Code native background directly to avoid double-border offset.
    code_kwargs: dict[str, Any] = {
        "code_string": wrapped_code,
        "language": language,
        "tab_width": 4,
        "formatter_style": pal.code_formatter_style,
        "background": "rectangle",
        "background_config": {
            "stroke_color": pal.accent_primary,
            "stroke_width": 2.0,
            "fill_color": "#0F172A",
            "fill_opacity": 0.94,
            "corner_radius": 0.14,
        },
    }
    if font_profile is not None:
        code_kwargs["paragraph_config"] = {"font": font_profile.code_font_family}
    code_mob = manim.Code(**code_kwargs)
    # Record original-to-physical line map on code_mob (when assignable) and group.
    with contextlib.suppress(AttributeError):
        code_mob._lucidia_code_line_map = line_map
    # Center Manim CE v0.20+ Code mobject at ORIGIN before atomic grouping.
    if callable(getattr(code_mob, "move_to", None)):
        code_mob.move_to([0.0, 0.0, 0.0])
    group = manim.Group(code_mob)
    group._lucidia_atomic_box, group._lucidia_label = True, "code_card"
    group._lucidia_code_line_map = line_map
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


# Position built card/node groups in a centered 2D grid without overlapping.
def _arrange_grid(
    groups: Sequence[Any],
    sizes: Sequence[tuple[float, float]],
    *,
    cols: int,
    h_gap: float,
    v_gap: float,
) -> None:
    """Arrange groups in rows of at most `cols` centered around the origin."""
    rows = [
        list(zip(groups[i : i + cols], sizes[i : i + cols], strict=True))
        for i in range(0, len(groups), cols)
    ]
    row_heights = [max(sz[1] for _, sz in row) for row in rows]
    total_h = sum(row_heights) + v_gap * max(0, len(rows) - 1)
    y_cursor = total_h / 2.0
    for row, row_h in zip(rows, row_heights, strict=True):
        row_w = sum(sz[0] for _, sz in row) + h_gap * max(0, len(row) - 1)
        x_cursor = -row_w / 2.0
        row_y = y_cursor - row_h / 2.0
        for grp, (w, _) in row:
            grp.move_to([x_cursor + w / 2.0, row_y, 0.0])
            x_cursor += w + h_gap
        y_cursor -= row_h + v_gap


# Build one straight or curved non-colliding edge between two positioned DAG nodes.
def _build_dag_arrow(
    manim: Any,
    src: tuple[Any, int, tuple[float, float]],
    dst: tuple[Any, int, tuple[float, float]],
    *,
    vertical: bool,
    color: str = "#94A3B8",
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
            _anchor(src_mob, m1, *d1), _anchor(dst_mob, m2, *d2), buff=0.12, color=color
        )
    elif dst_idx == src_idx and curved_cls is not None:
        # Self-loop arches tightly above the node's top edge.
        top = _anchor(src_mob, "get_top", 0.0, sh / 2.0)
        edge = curved_cls(
            [top[0] - 0.35, top[1] + 0.06, 0.0],
            [top[0] + 0.35, top[1] + 0.06, 0.0],
            angle=-1.1,
            color=color,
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
            color=color,
        )
    else:
        edge = manim.Arrow(
            _anchor(src_mob, "get_right", sw / 2.0, 0.0),
            _anchor(dst_mob, "get_left", -dw / 2.0, 0.0),
            buff=0.12,
            color=color,
        )
    # Tag connector arrows so Gate A telemetry excludes stroke AABBs.
    edge._lucidia_ignore_telemetry = True
    return edge


# Left-to-right (16:9) or top-to-bottom (9:16) node-and-arrow DAG layout builder.
def architecture_dag(
    nodes: Sequence[tuple[str, str] | str],
    edges: Sequence[tuple[str | int, str | int]] | None = None,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Lay out a non-overlapping `Group` diagram of labeled nodes and routed `Arrow`s.

    Args:
        nodes: Non-empty sequence of `(node_id, label)` pairs.
        edges: Sequence of `(source_id, target_id)` pairs referencing `nodes`.
        layout: Active `CanvasLayout` bounding the assembled DAG.
        font_profile: Canonical `LocaleFontProfile` for node label typography.
        palette: Optional `LucidiaPalette` or preset name styling node cards and edges.

    Returns:
        Manim `Group` containing atomic node cards and excluded directed arrows.

    Raises:
        RenderError: If `manim` is unavailable, `nodes` is empty, or an edge
            references an unknown node identifier.
    """
    if not nodes:
        raise RenderError("architecture_dag requires at least one node.")
    eff_pal = palette if palette is not None else get_active_palette()
    pal = resolve_palette(eff_pal)
    manim = _load_manim()
    vertical = layout.aspect_profile == AspectProfile.PORTRAIT_9X16 and len(nodes) >= 2
    lbl_ratio = 0.78 if vertical else min(0.28, round(0.76 / max(1, len(nodes)), 4))
    wrap_chars = 24 if vertical else max(14, 32 // max(1, len(nodes)))
    node_fill = pal.surface_alt if eff_pal is not None else "#1E293B"
    edge_color = pal.text_secondary if eff_pal is not None else "#94A3B8"

    node_groups: dict[str, Any] = {}
    idx_by_id: dict[str, int] = {}
    sizes: dict[str, tuple[float, float]] = {}
    ordered_nodes: list[Any] = []
    ordered_sizes: list[tuple[float, float]] = []
    # Normalize plain string node labels into `(id, label)` pairs and keep ordered IDs.
    norm_nodes: list[tuple[str, str]] = [
        (f"n{i}", item) if isinstance(item, str) else (str(item[0]), str(item[1]))
        for i, item in enumerate(nodes)
    ]
    ordered_ids = [nid for nid, _ in norm_nodes]
    # Build bounded node cards first so sequential spacing prevents collisions.
    for idx, (node_id, label) in enumerate(norm_nodes):
        lbl = _lbl(label, layout, font_profile, 24.0, lbl_ratio, wrap_chars, pal.text_primary)
        req_w, req_h = (
            max(2.4 if vertical else 1.6, _dim(lbl, "width", 1.2) + 0.50),
            max(0.90, _dim(lbl, "height", 0.5) + 0.40),
        )
        kw = {"stroke_color": pal.accent_primary, "fill_color": node_fill}
        node_grp, actual = _framed_card(
            manim, (lbl,), req_w, req_h, f"dag:{node_id}:{label[:24]}", **kw
        )
        node_groups[node_id], idx_by_id[node_id], sizes[node_id] = node_grp, idx, actual
        ordered_nodes.append(node_grp)
        ordered_sizes.append(actual)

    _arrange_grid(
        ordered_nodes,
        ordered_sizes,
        cols=1 if vertical else len(ordered_nodes),
        h_gap=0.65,
        v_gap=0.55,
    )

    def _norm_ref(ref: str | int) -> str:
        if isinstance(ref, int) and not isinstance(ref, bool) and 0 <= ref < len(ordered_ids):
            return ordered_ids[ref]
        return str(ref)

    resolved_edges = (
        tuple((ordered_ids[i], ordered_ids[i + 1]) for i in range(len(ordered_ids) - 1))
        if edges is None
        else tuple((_norm_ref(s), _norm_ref(d)) for s, d in edges)
    )
    arrows: list[Any] = []
    for src_id, dst_id in resolved_edges:
        if src_id not in node_groups or dst_id not in node_groups:
            raise RenderError(
                f"architecture_dag edge references unknown node: {(src_id, dst_id)!r}"
            )
        src_t = (node_groups[src_id], idx_by_id[src_id], sizes[src_id])
        dst_t = (node_groups[dst_id], idx_by_id[dst_id], sizes[dst_id])
        arrows.append(_build_dag_arrow(manim, src_t, dst_t, vertical=vertical, color=edge_color))
    dag = manim.Group(*ordered_nodes, *arrows)
    fitted = _fit_to_safe_zone(dag, layout, max_width_ratio=0.94, max_height_ratio=0.72)
    # Tag DAG nodes, edges, and index pairs for progressive CameraStage & animate_flow.
    fitted._lucidia_dag_nodes = tuple(ordered_nodes)
    fitted._lucidia_dag_edges = tuple(arrows)
    fitted._lucidia_dag_edge_pairs = tuple((idx_by_id[s], idx_by_id[d]) for s, d in resolved_edges)
    return fitted


# Multi-card 2D grid/stack builder preventing overlapping boxes and concentric stacks.
def feature_cards(
    cards: Sequence[tuple[str, str]],
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    accent_color: str = "#38BDF8",
    cols: int | None = None,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Build cleanly arranged high-contrast cards bounded inside the canvas safe zone.

    Args:
        cards: Non-empty sequence of `(title, body)` card tuples.
        layout: Active `CanvasLayout` governing safe-zone proportions.
        font_profile: Canonical `LocaleFontProfile` for card typography.
        accent_color: Hex border and title accent color (default `"#38BDF8"`).
        cols: Optional column count for 2D grid placement (`1` in 9:16, `2` for >= 4
            cards in 16:9, or horizontal row for < 4 cards when `None`).
        palette: Optional `LucidiaPalette` or preset name styling card colors.

    Returns:
        Manim `Group` of non-overlapping cards arranged in a safe 2D grid or stack.

    Raises:
        RenderError: If `manim` is unavailable, `cards` is empty, or any title is blank.
        ValueError: If `cols` is bool or `< 1`.
    """
    if not cards:
        raise RenderError("feature_cards requires at least one card.")
    if cols is not None and (isinstance(cols, bool) or not isinstance(cols, int) or cols < 1):
        raise ValueError(f"cols must be an integer >= 1, got {cols!r}.")
    eff_pal = palette if palette is not None else get_active_palette()
    pal = resolve_palette(eff_pal)
    stroke = (
        pal.accent_primary if (eff_pal is not None and accent_color == "#38BDF8") else accent_color
    )
    manim = _load_manim()
    # Map multi-card layouts onto 1 column (portrait) or 2+ columns (landscape 2D grid).
    if cols is not None:
        n_cols = min(cols, len(cards))
    elif layout.aspect_profile == AspectProfile.PORTRAIT_9X16:
        n_cols = 1
    else:
        n_cols = 2 if len(cards) >= 4 else len(cards)
    card_w_ratio = 0.84 if n_cols == 1 else min(0.44, round(0.84 / n_cols, 4))
    wrap_chars = 30 if n_cols == 1 else max(16, 42 // n_cols)

    built_cards: list[Any] = []
    card_sizes: list[tuple[float, float]] = []
    is_port = layout.aspect_profile == AspectProfile.PORTRAIT_9X16
    # Give 1-2 column landscape cards and 1-column portrait cards uniform editorial proportions.
    title_fs = 26.0 if is_port else 30.0
    body_fs = 20.0 if is_port else 22.0
    min_w = 3.2 if is_port else (3.4 if n_cols <= 2 else 1.8)
    min_h = 1.10 if is_port else (1.55 if n_cols <= 2 else 0.95)
    pad_w = 0.50 if is_port else 0.68
    pad_h = 0.45 if is_port else 0.58
    # Construct each card independently with bounded internal label wrapping.
    card_kw = {"stroke_color": stroke, "fill_color": pal.surface, "fill_opacity": 0.95}
    for title, body in cards:
        clean_title = normalize_unicode_nfc(title).strip()
        if not clean_title:
            raise RenderError("feature_cards requires non-blank card titles.")
        t_mob = _lbl(clean_title, layout, font_profile, title_fs, card_w_ratio, wrap_chars, stroke)
        t_w, t_h = _dim(t_mob, "width", 1.2), _dim(t_mob, "height", 0.4)
        children, inner_w, inner_h = [t_mob], t_w, t_h
        if body.strip():
            b_mob = _lbl(
                body, layout, font_profile, body_fs, card_w_ratio, wrap_chars, pal.text_secondary
            )
            b_w, b_h = _dim(b_mob, "width", 1.2), _dim(b_mob, "height", 0.4)
            inner_w, inner_h = max(t_w, b_w), t_h + 0.18 + b_h
            t_mob.move_to([0.0, inner_h / 2.0 - t_h / 2.0, 0.0])
            b_mob.move_to([0.0, -inner_h / 2.0 + b_h / 2.0, 0.0])
            children.append(b_mob)

        req_w, req_h = max(min_w, inner_w + pad_w), max(min_h, inner_h + pad_h)
        card_grp, actual = _framed_card(
            manim, children, req_w, req_h, f"card:{clean_title[:28]}", **card_kw
        )
        built_cards.append(card_grp)
        card_sizes.append(actual)

    _arrange_grid(built_cards, card_sizes, cols=n_cols, h_gap=0.45, v_gap=0.38)
    group = _fit_to_safe_zone(
        manim.Group(*built_cards), layout, max_width_ratio=0.94, max_height_ratio=0.76
    )
    # Tag card sub-parts for progressive CameraStage.present() staggered reveal.
    group._lucidia_progressive_parts = tuple(built_cards)
    return group


# Replace literal `_` / `\_` inside LaTeX `\text{...}` blocks with spaces via O(n) brace scan.
def _sanitize_tex_text_underscores(expr: str) -> str:
    r"""Scrub `\_` and raw `_` inside `\text{...}` prose without touching math subscripts."""
    if "\\text{" not in expr:
        return expr
    out: list[str] = []
    idx, length = 0, len(expr)
    while idx < length:
        if expr.startswith("\\text{", idx):
            out.append("\\text{")
            idx += 6
            depth, in_math = 1, False
            while idx < length and depth > 0:
                ch = expr[idx]
                nxt = expr[idx + 1] if idx + 1 < length else ""
                if ch == "\\" and nxt in ("{", "}", "$"):
                    out.append(ch + nxt)
                    idx += 2
                    continue
                if ch == "$":
                    in_math = not in_math
                    out.append(ch)
                    idx += 1
                    continue
                if ch == "{":
                    depth += 1
                    out.append(ch)
                    idx += 1
                    continue
                if ch == "}":
                    depth -= 1
                    out.append(ch)
                    idx += 1
                    continue
                if not in_math and ch == "\\" and nxt == "_":
                    out.append(" ")
                    idx += 2
                    continue
                if not in_math and ch == "_":
                    out.append(" ")
                    idx += 1
                    continue
                out.append(ch)
                idx += 1
            continue
        out.append(expr[idx])
        idx += 1
    return "".join(out)


# Vertical MathTex equation stack highlighting active step and dimming others.
def dim_and_reveal_tex(
    tex_lines: Sequence[str],
    active_index: int = 0,
    *,
    layout: CanvasLayout,
    dim_opacity: float = 0.30,
    palette: LucidiaPalette | str | None = None,
    font_profile: LocaleFontProfile | None = None,
) -> Any:
    """Build a vertical `MathTex` stack highlighting `active_index` and dimming siblings.

    Args:
        tex_lines: Non-empty sequence of LaTeX math expressions.
        active_index: Zero-based index of the highlighted expression.
        layout: Active `CanvasLayout` bounding the rendered `MathTex` group.
        dim_opacity: Opacity applied to non-active lines in `[0.0, 1.0]`.
        palette: Optional `LucidiaPalette` or preset name tinting equation ink color.
        font_profile: Optional `LocaleFontProfile` accepted for uniform kit call parity.

    Returns:
        Manim `Group` of vertically arranged `MathTex` mobjects.

    Raises:
        RenderError: If `manim` is unavailable, `tex_lines` is empty, or
            `active_index` is out of range.
        ValueError: If `dim_opacity` is outside `[0.0, 1.0]`.
    """
    del font_profile
    if not tex_lines:
        raise RenderError("dim_and_reveal_tex requires at least one TeX expression.")
    if not (0 <= active_index < len(tex_lines)):
        raise RenderError(f"active_index {active_index} out of range for {len(tex_lines)} lines.")
    if not (0.0 <= dim_opacity <= 1.0):
        raise ValueError(f"dim_opacity must be in [0.0, 1.0], got {dim_opacity!r}.")
    eff_pal = palette if palette is not None else get_active_palette()
    pal = resolve_palette(eff_pal) if eff_pal is not None else None
    manim = _load_manim()
    items: list[Any] = []
    # Stack MathTex equations vertically after scrubbing escaped underscores in \text{...}.
    for idx, raw_expr in enumerate(tex_lines):
        expr = _sanitize_tex_text_underscores(raw_expr)
        tex = (
            manim.MathTex(expr, color=pal.text_primary) if pal is not None else manim.MathTex(expr)
        )
        tex.set_opacity(1.0 if idx == active_index else dim_opacity)
        items.append(tex)
    group = manim.Group(*items)
    group.arrange(manim.DOWN, buff=0.35)
    return _fit_to_safe_zone(group, layout, max_width_ratio=0.92, max_height_ratio=0.85)


# Compact one attribution segment into `<Source> • CC-BY-4.0 • <domain>` when verbose.
def _compact_attribution_segment(segment: str) -> str:
    """Compact one attribution segment into `<Source> • CC-BY-4.0 • <domain>`."""
    cleaned = " ".join(segment.split())
    if not cleaned:
        return ""
    domain = ""
    if (url_match := _ATTR_URL_RE.search(cleaned)) is not None:
        domain = urlsplit(url_match.group(0).rstrip(").,]>;")).netloc.strip()
        cleaned = f"{cleaned[: url_match.start()]} {cleaned[url_match.end() :]}"
    has_src = _ATTR_SOURCE_PREFIX_RE.match(cleaned) is not None
    has_dash = "\u2014" in cleaned or "\u2013" in cleaned
    cc_match = _ATTR_CC_RE.search(cleaned)
    # Preserve already-compacted bullet strings or short non-URL labels verbatim.
    if not domain and not has_src and not has_dash and ("\u2022" in cleaned or len(cleaned) <= 28):
        return cleaned
    cc_tag = cc_match.group(1).upper() if cc_match is not None else ""
    if cc_match is not None:
        cleaned = f"{cleaned[: cc_match.start()]} {cleaned[cc_match.end() :]}"
    src = _ATTR_SOURCE_PREFIX_RE.sub("", cleaned).strip(" \t\r\n\u2014\u2013\u2022-,;|()")
    # Prefer human display name inside `snake_case_id (Display Name Attribution)` (balanced or not).
    paren_match = re.match(r"^([a-z0-9]+(?:_[a-z0-9]+)+)\s*\(([^()]+)\)?$", src, re.IGNORECASE)
    if paren_match is not None:
        src = paren_match.group(2).strip()
    src = re.sub(r"\s+attribution$", "", src, flags=re.IGNORECASE).strip()
    # Humanize bare snake_case source slugs when no display name was provided.
    if re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)+", src):
        src = " ".join(part.capitalize() for part in src.split("_"))
    src = src.replace("(", "").replace(")", "")
    src = " ".join(part for part in src.split("\u2022") if part.strip())
    parts = [p for p in (" ".join(src.split()), cc_tag, domain) if p]
    return " • ".join(parts) if parts else cleaned.strip()


# Compact verbose URL/Source attribution text before rendering the footer pill.
def _compact_attribution_text(raw: str) -> str:
    """Compact verbose CC-BY-4.0 URL attribution text for `attribution_footer`."""
    normalized = normalize_unicode_nfc(raw).strip()
    if not normalized:
        return ""
    if " | " in normalized:
        segs = (_compact_attribution_segment(s) for s in normalized.split(" | "))
        return " | ".join(p for p in segs if p)
    return _compact_attribution_segment(normalized)


# Mandatory CC-BY-4.0 source attribution footer pinned inside bottom safe margin.
def attribution_footer(
    attribution_text: str,
    *,
    layout: CanvasLayout,
    font_profile: LocaleFontProfile,
    font_size: float = 18.0,
    palette: LucidiaPalette | str | None = None,
) -> Any:
    """Build and pin the mandatory CC-BY-4.0 attribution footer inside bottom safe bounds.

    Args:
        attribution_text: Non-blank CC-BY-4.0 source attribution text.
        layout: Active `CanvasLayout` providing bottom safe-margin coordinates.
        font_profile: Canonical `LocaleFontProfile` for footer text rendering.
        font_size: Footer text size in points (default `18.0`).
        palette: Optional `LucidiaPalette` or preset name styling footer pill colors.

    Returns:
        Safe-zone-fitted Manim `Text` mobject positioned above `layout.y_min_safe`.

    Raises:
        RenderError: If `manim` is unavailable or `attribution_text` is blank.
    """
    pal = resolve_palette(palette if palette is not None else get_active_palette())
    compact = _compact_attribution_text(attribution_text)
    source_label = compact if compact.lower().startswith("source:") else f"Source: {compact}"
    is_rtl = getattr(font_profile, "direction", "LTR") == "RTL"
    # Match Remotion StageFrame baseline: Lucidia Lab inline-start, Source attribution inline-end.
    brand = _lbl(
        "Lucidia Lab",
        layout,
        font_profile,
        max(14.0, font_size - 1.0),
        0.26,
        None,
        pal.accent_primary,
    )
    source = _lbl(source_label, layout, font_profile, font_size, 0.62, None, pal.footer_text)
    manim = _load_manim()
    bar_w = round(layout.safe_width * 0.88, 6)
    bar_half = bar_w / 2.0
    bw, sw = _dim(brand, "width", 1.2), _dim(source, "width", 3.0)
    brand.move_to([bar_half - bw / 2.0 if is_rtl else -bar_half + bw / 2.0, 0.0, 0.0])
    source.move_to([-bar_half + sw / 2.0 if is_rtl else bar_half - sw / 2.0, 0.0, 0.0])
    req_h = max(_dim(brand, "height", 0.25), _dim(source, "height", 0.25)) + 0.10
    footer, _ = _framed_card(
        manim,
        (brand, source),
        bar_w,
        req_h,
        "footer:CC-BY-4.0",
        stroke_color=pal.background,
        fill_color=pal.background,
        stroke_width=0.0,
        fill_opacity=0.0,
        corner_radius=0.0,
    )
    _fit_to_safe_zone(footer, layout, max_width_ratio=0.92, max_height_ratio=0.12)
    # Pin center above y_min_safe so the bottom edge never clips the 4% safe margin.
    footer.move_to([0.0, layout.y_min_safe + _dim(footer, "height", 0.34) / 2.0 + 0.05, 0.0])
    return footer


# Thin re-exports for callers importing native ImageMobject builders from components.
def framed_media_card(
    image_path: str | Path,
    layout: CanvasLayout,
    palette: LucidiaPalette | str | None = None,
    *,
    width_ratio: float = 0.40,
    corner_radius: float = 0.14,
) -> Any:
    """Delegate to `lucidia_manim_kit.media.framed_media_card`."""
    from lucidia_manim_kit.media import framed_media_card as _impl

    return _impl(
        image_path,
        layout,
        palette,
        width_ratio=width_ratio,
        corner_radius=corner_radius,
    )


def media_backdrop_layer(
    image_path: str | Path,
    layout: CanvasLayout,
    palette: LucidiaPalette | str | None = None,
    *,
    opacity: float = 0.28,
) -> Any:
    """Delegate to `lucidia_manim_kit.media.media_backdrop_layer`."""
    from lucidia_manim_kit.media import media_backdrop_layer as _impl

    return _impl(image_path, layout, palette, opacity=opacity)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "architecture_dag",
    "attribution_footer",
    "code_card",
    "dim_and_reveal_tex",
    "feature_cards",
    "framed_media_card",
    "media_backdrop_layer",
    "safe_text",
]
