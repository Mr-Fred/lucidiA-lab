"""Native Manim `ImageMobject` media framing and workspace asset helpers.

Provides lazy-Manim builders (`framed_media_card`, `media_backdrop_layer`) and
sandbox-safe `scene_workspace.json` readers (`load_workspace_media_assets`,
`load_workspace_progress_range`) so Manim chapters render Track B FLUX visuals
natively without Cairo imports during CI or legacy FFmpeg top-right PiP stamps.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Literal

from lucidia_manim_kit.components import _fit_to_safe_zone, _load_manim, safe_text
from lucidia_manim_kit.layout import CanvasLayout
from lucidia_manim_kit.palettes import LucidiaPalette, get_active_palette, resolve_palette
from lucidia_manim_kit.telemetry import record_scene_snapshot
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

# Module-level active workspace metadata populated by load_scene_workspace().
_ACTIVE_MEDIA_ASSETS: dict[str, dict[str, Any]] = {}
_ACTIVE_PROGRESS_RANGE: tuple[float, float] | None = None
_ACTIVE_WORK_DIR: Path | None = None


# Reset and store active workspace media metadata for BeatStage/CameraStage lookup.
def set_active_workspace_context(
    *,
    media_assets: dict[str, dict[str, Any]] | None = None,
    episode_progress_range: tuple[float, float] | None = None,
    work_dir: Path | None = None,
) -> None:
    """Bind active workspace media and episode progress range for the current scene."""
    global _ACTIVE_MEDIA_ASSETS, _ACTIVE_PROGRESS_RANGE, _ACTIVE_WORK_DIR
    _ACTIVE_MEDIA_ASSETS = dict(media_assets or {})
    _ACTIVE_PROGRESS_RANGE = episode_progress_range
    _ACTIVE_WORK_DIR = work_dir


# Read active module-level workspace context bound by load_scene_workspace().
def get_active_workspace_context() -> tuple[
    dict[str, dict[str, Any]], tuple[float, float] | None, Path | None
]:
    """Return `(media_assets, episode_progress_range, work_dir)` for the active scene."""
    return (dict(_ACTIVE_MEDIA_ASSETS), _ACTIVE_PROGRESS_RANGE, _ACTIVE_WORK_DIR)


# Validate a positive finite numeric ratio strictly within (lo, hi].
def _validate_ratio(value: float, name: str, *, lo: float, hi: float) -> float:
    """Ensure `value` is a finite non-bool float inside `(lo, hi]`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RenderError(f"{name} must be a finite float, got {value!r}.")
    num = float(value)
    if num <= lo or num > hi:
        raise RenderError(f"{name} must be in ({lo}, {hi}], got {num!r}.")
    return num


# Validate optional `[start, end]` episode progress range normalized inside [0.0, 1.0].
def _parse_progress_range(raw: Any) -> tuple[float, float] | None:
    """Return validated `(start, end)` progress range or `None` when absent/invalid."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    a, b = raw[0], raw[1]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (a, b)):
        return None
    start, end = float(a), float(b)
    if not (math.isfinite(start) and math.isfinite(end) and 0.0 <= start < end <= 1.0):
        return None
    return (round(start, 6), round(end, 6))


# Load and containment-check scene_workspace.json once for all workspace readers.
def _read_workspace_payload(
    work_dir: Path | str | None = None,
    *,
    strict: bool = True,
) -> tuple[Path, dict[str, Any] | None]:
    """Return `(resolved_base, payload_dict_or_none)` from bounded `scene_workspace.json`."""
    base = Path(work_dir).resolve() if work_dir is not None else Path.cwd().resolve()
    ws_path = (base / "scene_workspace.json").resolve()
    if not ws_path.is_relative_to(base):
        if strict:
            raise RenderError(f"scene_workspace.json escapes workspace: {ws_path}")
        return base, None
    if not ws_path.is_file():
        return base, None
    try:
        payload = json.loads(ws_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        if strict:
            raise RenderError(f"Failed parsing scene_workspace.json: {err}") from err
        return base, None
    return (base, payload if isinstance(payload, dict) else None)


# Read optional Track B beat media manifest from scene_workspace.json inside work_dir.
def load_workspace_media_assets(work_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Load sandbox-contained Track B beat media assets from `scene_workspace.json`.

    Args:
        work_dir: Optional scene workspace root (defaults to current working directory).

    Returns:
        Mapping of `beat_id -> asset_dict` with resolved workspace-contained `src` paths,
        or `{}` cleanly when `scene_workspace.json` is absent.

    Raises:
        RenderError: If `scene_workspace.json` escapes `work_dir` or is malformed JSON.
    """
    base, payload = _read_workspace_payload(work_dir, strict=True)
    if payload is None:
        return {}
    raw_assets = payload.get("media_assets")
    if not isinstance(raw_assets, dict):
        return {}
    resolved: dict[str, dict[str, Any]] = {}
    for beat_id, entry in raw_assets.items():
        if not isinstance(beat_id, str) or not isinstance(entry, dict):
            continue
        raw_src = str(entry.get("src", "")).strip()
        if not raw_src or "\x00" in raw_src:
            continue
        # Reject symlinks and path traversal outside workspace root fail-closed.
        try:
            raw_cand = base / raw_src
            if raw_cand.is_symlink():
                continue
            candidate = raw_cand.resolve()
        except (OSError, ValueError):
            continue
        if not candidate.is_relative_to(base):
            continue
        norm_entry = dict(entry)
        norm_entry["src"] = str(candidate)
        norm_entry["rel_src"] = raw_src
        resolved[beat_id] = norm_entry
    return resolved


# Read optional episode_progress_range from scene_workspace.json inside work_dir.
def load_workspace_progress_range(work_dir: Path | str | None = None) -> tuple[float, float] | None:
    """Return optional `(start, end)` episode progress range from `scene_workspace.json`."""
    _base, payload = _read_workspace_payload(work_dir, strict=False)
    if payload is None:
        return None
    return _parse_progress_range(payload.get("episode_progress_range"))


# Read and fail-closed validate optional palette preset from scene_workspace.json.
def load_workspace_palette(work_dir: Path | str | None = None) -> str | None:
    """Return canonical palette name from `scene_workspace.json`, or `None` when absent.

    Raises:
        RenderError: If `palette` is present and non-null, yet not a valid palette name.
    """
    _base, payload = _read_workspace_payload(work_dir, strict=True)
    if payload is None or "palette" not in payload or payload["palette"] is None:
        return None
    raw_palette = payload["palette"]
    if not isinstance(raw_palette, str) or not raw_palette.strip():
        raise RenderError(
            f"scene_workspace.json palette must be a non-blank string, got {raw_palette!r}."
        )
    return resolve_palette(raw_palette).name


# Read positive mobject dimensions safely across real and mocked Manim mobjects.
def _dim(mob: Any, attr: str, default: float) -> float:
    """Return positive float dimension for `mob` or fallback `default`."""
    val = getattr(mob, attr, default)
    if callable(val):
        val = val()
    return float(val) if isinstance(val, (int, float)) and val > 0 else float(default)


# Scale a mobject uniformly to preserve exact aspect ratio inside (max_w, max_h).
def _fit_preserve_aspect(mob: Any, max_w: float, max_h: float) -> tuple[float, float]:
    """Scale `mob` uniformly to fit within `(max_w, max_h)` without stretching."""
    cur_w = max(1e-4, _dim(mob, "width", 4.0))
    cur_h = max(1e-4, _dim(mob, "height", 2.25))
    factor = min(max_w / cur_w, max_h / cur_h)
    if callable(getattr(mob, "scale", None)):
        mob.scale(factor)
    return (cur_w * factor, cur_h * factor)


# Validate a candidate image path against symlinks, null bytes, and optional workspace root.
def _validated_image_file(candidate: Path, *, bound_base: Path | None) -> Path | None:
    """Return resolved existing file `Path` when non-symlink and within `bound_base`."""
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return None
    if bound_base is not None and not resolved.is_relative_to(bound_base):
        return None
    return resolved if resolved.is_file() else None


# Resolve image path string from direct path or active workspace beat_id lookup.
def _resolve_image_path(
    image_path: str | Path | None,
    media_assets: dict[str, dict[str, Any]] | None = None,
    work_dir: Path | None = None,
) -> Path | None:
    """Resolve an explicit image path or `beat_id` key into a concrete existing file `Path`."""
    if image_path is None:
        return None
    raw = str(image_path).strip()
    if not raw or "\x00" in raw:
        return None
    bound_raw = work_dir if work_dir is not None else _ACTIVE_WORK_DIR
    bound_base = bound_raw.resolve() if bound_raw is not None else None
    # Allow callers to pass a beat_id key (e.g. "b2_core") directly from workspace media_assets.
    assets = media_assets if media_assets is not None else _ACTIVE_MEDIA_ASSETS
    if raw in assets and isinstance(assets[raw], dict):
        src_val = str(assets[raw].get("src", "")).strip()
        if not src_val or "\x00" in src_val:
            return None
        p_src = Path(src_val)
        cand = p_src if (p_src.is_absolute() or bound_base is None) else (bound_base / p_src)
        return _validated_image_file(cand, bound_base=bound_base)
    p_raw = Path(raw)
    if bound_base is not None:
        # Enforce strict workspace containment when a workspace root is bound.
        cand = p_raw if p_raw.is_absolute() else (bound_base / p_raw)
        return _validated_image_file(cand, bound_base=bound_base)
    return _validated_image_file(p_raw, bound_base=None)


# Build a clean aspect-preserving framed ImageMobject card with border and drop-shadow plate.
def framed_media_card(
    image_path: str | Path,
    layout: CanvasLayout,
    palette: LucidiaPalette | str | None = None,
    *,
    width_ratio: float = 0.40,
    corner_radius: float = 0.14,
) -> Any:
    """Build an aspect-preserving `ImageMobject` card inside the safe-zone column.

    Never stretches the image: scales uniformly to fit within `width_ratio * safe_width`
    and `0.72 * safe_height`, wraps it in a palette-matched `RoundedRectangle` border
    plus soft drop-shadow plate, and returns a `manim.Group` ready for `FadeIn` +
    gentle Ken Burns `scale(1.04)` drift.

    Args:
        image_path: Local filesystem path (or workspace `beat_id` key) to an image.
        layout: Active `CanvasLayout` governing safe-zone dimensions.
        palette: Optional `LucidiaPalette` or preset name (`"editorial_light"` / `"studio_dark"`).
        width_ratio: Maximum fraction of `layout.safe_width` (`(0.1, 0.95]`, default `0.40`).
        corner_radius: Border corner radius in Manim units (`>= 0.0`, default `0.14`).

    Returns:
        `manim.Group` containing `(shadow_plate, image_mobject, border_frame)`.

    Raises:
        RenderError: If parameters are out of bounds, image is missing, or Manim fails.
    """
    ratio = _validate_ratio(width_ratio, "width_ratio", lo=0.1, hi=0.95)
    if isinstance(corner_radius, bool) or not isinstance(corner_radius, (int, float)):
        raise RenderError(f"corner_radius must be a non-negative float, got {corner_radius!r}.")
    radius = float(corner_radius)
    if not math.isfinite(radius) or radius < 0.0:
        raise RenderError(f"corner_radius must be >= 0.0, got {corner_radius!r}.")

    resolved = _resolve_image_path(image_path)
    if resolved is None:
        raise RenderError(f"framed_media_card image not found: {image_path!r}")

    pal = resolve_palette(palette if palette is not None else get_active_palette())
    manim = _load_manim()
    img = manim.ImageMobject(str(resolved))
    max_w = layout.safe_width * ratio
    max_h = layout.safe_height * 0.72
    fit_w, fit_h = _fit_preserve_aspect(img, max_w, max_h)
    img.move_to([0.0, 0.0, 0.0])

    # Wrap raster ImageMobject in a crisp border frame + offset soft drop-shadow plate.
    pad = 0.08
    border = manim.RoundedRectangle(
        width=fit_w + pad,
        height=fit_h + pad,
        corner_radius=radius,
        stroke_color=pal.border,
        stroke_width=2.2,
        fill_opacity=0.0,
    )
    border.move_to([0.0, 0.0, 0.0])
    shadow_color = "#020617" if pal.name == "studio_dark" else "#0F172A"
    shadow_alpha = 0.34 if pal.name == "studio_dark" else 0.16
    shadow = manim.RoundedRectangle(
        width=fit_w + pad,
        height=fit_h + pad,
        corner_radius=radius,
        fill_color=shadow_color,
        fill_opacity=shadow_alpha,
        stroke_width=0.0,
    )
    shadow.move_to([0.07, -0.07, 0.0])
    # Use Group (never VGroup) and mark atomic so Gate A never collides shadow/img/border.
    card = manim.Group(shadow, img, border)
    card._lucidia_atomic_box = True
    card._lucidia_label = f"media_card:{resolved.stem[:24]}"
    card._lucidia_media_card = True
    return card


# Build a full-frame aspect-fill ImageMobject backdrop with WCAG >= 4.5:1 palette scrim.
def media_backdrop_layer(
    image_path: str | Path,
    layout: CanvasLayout,
    palette: LucidiaPalette | str | None = None,
    *,
    opacity: float = 0.28,
) -> Any:
    """Build a full-frame aspect-fill `ImageMobject` behind Beat 1 with palette scrim.

    Scales the image uniformly until both dimensions cover the full Manim canvas
    (preserving aspect ratio without stretching) and overlays a warm ivory
    (`editorial_light`) or obsidian (`studio_dark`) scrim guaranteeing readable
    foreground headlines.

    Args:
        image_path: Local filesystem path (or workspace `beat_id` key) to an image.
        layout: Active `CanvasLayout` providing full canvas width and height.
        palette: Optional `LucidiaPalette` or preset name.
        opacity: Effective visual image weight in `(0.0, 1.0]` (default `0.28`).

    Returns:
        `manim.Group` containing `(image_mobject, scrim_rectangle)` flagged to bypass
        Gate A foreground overlap penalties.

    Raises:
        RenderError: If `opacity` is out of range or `image_path` does not exist.
    """
    alpha = _validate_ratio(opacity, "opacity", lo=0.0, hi=1.0)
    resolved = _resolve_image_path(image_path)
    if resolved is None:
        raise RenderError(f"media_backdrop_layer image not found: {image_path!r}")

    pal = resolve_palette(palette if palette is not None else get_active_palette())
    manim = _load_manim()
    img = manim.ImageMobject(str(resolved))
    cur_w = max(1e-4, _dim(img, "width", 4.0))
    cur_h = max(1e-4, _dim(img, "height", 2.25))
    # Aspect-fill uniformly so the image covers the full frame without distortion.
    fill_scale = max(layout.frame_width / cur_w, layout.frame_height / cur_h)
    if callable(getattr(img, "scale", None)):
        img.scale(fill_scale)
    img.move_to([0.0, 0.0, 0.0])
    if callable(getattr(img, "set_opacity", None)):
        img.set_opacity(alpha)

    # Overlay palette-matched scrim keeping foreground typography WCAG >= 4.5:1.
    scrim_opacity = min(0.88, max(0.54, 1.0 - alpha))
    scrim = manim.Rectangle(
        width=layout.frame_width + 0.2,
        height=layout.frame_height + 0.2,
        fill_color=pal.background,
        fill_opacity=scrim_opacity,
        stroke_width=0.0,
    )
    scrim.move_to([0.0, 0.0, 0.0])
    layer = manim.Group(img, scrim)
    layer._lucidia_ignore_telemetry = True
    layer._lucidia_backdrop_layer = True
    return layer


# Execute CameraStage.present_with_media split-stage or backdrop composition cleanly.
def present_with_media_on_stage(
    stage: Any,
    primary_mobject: Any,
    image_path: str | Path | None,
    *,
    mode: Literal["split_right", "backdrop"] = "split_right",
    header: str | None = None,
    duration: float = 1.0,
    width_ratio: float = 0.40,
    backdrop_opacity: float = 0.28,
    media_cue: Any = None,
) -> Any:
    """Present `primary_mobject` alongside a native `ImageMobject` card or backdrop.

    Falls back cleanly to `stage.present(...)` when `image_path` is `None` or missing
    so scenes remain 100% functional whether Track B enrichment is enabled or off.
    """
    del media_cue
    if mode not in {"split_right", "backdrop"}:
        raise ValueError(f"Unsupported media mode {mode!r}; expected 'split_right' or 'backdrop'.")
    resolved = _resolve_image_path(
        image_path,
        getattr(stage, "_media_assets", None),
        getattr(stage, "_work_dir", None),
    )
    if resolved is None:
        return stage.present(
            primary_mobject, header=header, enter_time=min(0.6, max(0.2, duration))
        )

    enter_dt = min(0.65, max(0.2, float(duration) * 0.55))
    stage.clear_beat(fade_time=min(0.22, max(0.10, enter_dt * 0.4)))
    layout = stage._layout
    is_port = layout.aspect_profile == AspectProfile.PORTRAIT_9X16
    top_limit = layout.y_max_safe - 0.26
    bottom_limit = stage._content_y_min + (0.65 if is_port else 0.18)
    new_items: list[Any] = []

    if header is not None:
        hdr: Any = None
        if isinstance(header, str):
            if header.strip():
                hdr = safe_text(
                    header,
                    layout=layout,
                    font_profile=stage._font_profile,
                    font_size=26.0 if is_port else 30.0,
                    max_width_ratio=0.92,
                    wrap_chars=24 if is_port else 52,
                    color=stage._accent_color,
                )
        else:
            # Accept pre-built Manim mobject headers gracefully without failing on .strip().
            hdr = _fit_to_safe_zone(header, layout, max_width_ratio=0.92, max_height_ratio=0.14)
        if hdr is not None:
            hdr_h = _dim(hdr, "height", 0.45)
            hdr_y = top_limit - hdr_h / 2.0
            hdr.move_to([0.0, hdr_y, 0.0])
            top_limit = hdr_y - hdr_h / 2.0 - 0.18
            new_items.append(hdr)

    manim = _load_manim()
    fade_in = getattr(manim, "FadeIn", None)
    play_fn = getattr(stage._scene, "play", None)
    drift_target: Any = None

    if mode == "backdrop":
        backdrop = media_backdrop_layer(resolved, layout, stage._palette, opacity=backdrop_opacity)
        stage._fit_content(primary_mobject, top_limit, bottom_limit)
        # Render backdrop behind foreground header and primary content.
        ordered = [backdrop, *new_items, primary_mobject]
        stage._active_beat.extend(ordered)
        if callable(fade_in) and callable(play_fn):
            play_fn(*[fade_in(mob) for mob in ordered], run_time=enter_dt)
        elif callable(getattr(stage._scene, "add", None)):
            stage._scene.add(*ordered)
    else:
        avail_h = max(0.8, top_limit - bottom_limit)
        cy = (top_limit + bottom_limit) / 2.0
        safe_w = layout.safe_width * 0.94
        gap = 0.34
        card = framed_media_card(
            resolved,
            layout,
            stage._palette,
            width_ratio=0.84 if is_port else width_ratio,
        )
        if is_port:
            # Stack primary content above framed media card on vertical 9:16 canvas.
            top_h = avail_h * 0.52
            bot_h = max(0.8, avail_h - top_h - gap)
            _fit_to_safe_zone(
                primary_mobject,
                layout,
                max_width_ratio=0.92,
                max_height_ratio=min(0.92, top_h / layout.safe_height),
            )
            primary_mobject.move_to([0.0, top_limit - top_h / 2.0, 0.0])
            _fit_preserve_aspect(card, safe_w * 0.88, bot_h * 0.94)
            card.move_to([0.0, bottom_limit + bot_h / 2.0, 0.0])
        else:
            # Split 16:9 canvas into disjoint left primary and right framed-media columns.
            card_w = safe_w * min(0.46, max(0.28, width_ratio))
            prim_w = max(1.4, safe_w - card_w - gap)
            _fit_to_safe_zone(
                primary_mobject,
                layout,
                max_width_ratio=min(0.94, prim_w / layout.safe_width),
                max_height_ratio=min(0.92, avail_h / layout.safe_height),
            )
            primary_mobject.move_to([-safe_w / 2.0 + prim_w / 2.0, cy, 0.0])
            _fit_preserve_aspect(card, card_w, avail_h * 0.90)
            card.move_to([safe_w / 2.0 - card_w / 2.0, cy, 0.0])
        drift_target = card
        ordered = [*new_items, primary_mobject, card]
        stage._active_beat.extend(ordered)
        if callable(fade_in) and callable(play_fn):
            play_fn(*[fade_in(mob) for mob in ordered], run_time=enter_dt)
        elif callable(getattr(stage._scene, "add", None)):
            stage._scene.add(*ordered)

    stage._elapsed += enter_dt
    # Optional gentle Ken Burns scale(1.04) drift when remaining duration allows.
    drift_dt = max(0.0, float(duration) - enter_dt)
    if (
        drift_target is not None
        and drift_dt > 0.15
        and hasattr(drift_target, "animate")
        and callable(play_fn)
    ):
        play_fn(drift_target.animate.scale(1.04), run_time=drift_dt)
        stage._elapsed += drift_dt
    record_scene_snapshot(stage._scene, layout)
    return primary_mobject


__all__ = [
    "framed_media_card",
    "get_active_workspace_context",
    "load_workspace_media_assets",
    "load_workspace_palette",
    "load_workspace_progress_range",
    "media_backdrop_layer",
    "present_with_media_on_stage",
    "set_active_workspace_context",
]
