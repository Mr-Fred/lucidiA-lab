"""Kit-owned `MovingCameraScene` director (`CameraStage`) with synced motion.

Encapsulates all camera framing, `focus_zoom`, word-timed `step_reveal`,
split-zone `dock_and_zoom`, `VDict` sub-part reveals, camera-pinned HUD chrome,
and strictly monotonic progress tracking inside `lucidia_manim_kit`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Literal

from lucidia_manim_kit.components import _load_manim, safe_text
from lucidia_manim_kit.layout import CanvasLayout
from lucidia_manim_kit.palettes import LucidiaPalette
from lucidia_manim_kit.stage import BeatStage, _mob_dim
from lucidia_manim_kit.telemetry import record_scene_snapshot
from src.curation.locale_policy import LocaleFontProfile
from src.studio.exceptions import RenderError

# Leaf Manim text/tex/code classes whose glyph submobjects must never be split apart.
_LEAF_TEXT_CLASSES = frozenset(
    {
        "Brace",
        "Code",
        "MarkupText",
        "MathTex",
        "Paragraph",
        "SingleStringMathTex",
        "Tex",
        "Text",
        "Title",
    }
)
_COMPOSITE_GROUP_CLASSES = frozenset({"Group", "VGroup", "_GeoGroup"})


# Return child mobjects from either Manim (`submobjects`) or test doubles (`children`).
def _children_of(mob: Any) -> list[Any]:
    """Return immediate child mobjects for composite containers."""
    raw = getattr(mob, "submobjects", None)
    if raw is None:
        raw = getattr(mob, "children", None)
    return list(raw) if raw else []


# Return progressive child items for DAGs, feature_cards, or untagged composite Groups.
def _progressive_subitems(mob: Any, manim: Any | None = None) -> tuple[Any, ...]:
    """Return progressive sub-items when `mob` is a DAG, card group, or composite Group."""
    dag_nodes = tuple(getattr(mob, "_lucidia_dag_nodes", ()) or ())
    dag_edges = tuple(getattr(mob, "_lucidia_dag_edges", ()) or ())
    if dag_nodes and (dag_edges or len(dag_nodes) >= 2):
        return (*dag_nodes, *dag_edges)
    prog_parts = getattr(mob, "_lucidia_progressive_parts", None)
    if prog_parts is not None:
        return tuple(prog_parts)
    cls_name = type(mob).__name__
    if cls_name in _LEAF_TEXT_CLASSES or cls_name == "VDict":
        return ()
    group_types = (
        tuple(
            cls
            for cls in (getattr(manim, "Group", None), getattr(manim, "VGroup", None))
            if isinstance(cls, type)
        )
        if manim is not None
        else ()
    )
    is_composite = cls_name in _COMPOSITE_GROUP_CLASSES or (
        bool(group_types) and isinstance(mob, group_types)
    )
    # Restrict untagged fallback to composite Group/VGroup (never leaf Text/MathTex glyphs).
    if is_composite and not getattr(mob, "_lucidia_atomic_box", False):
        children = _children_of(mob)
        if len(children) >= 2:
            return tuple(children)
    return ()


# Build one reveal animation with safe FadeIn fallback for Groups or missing classes.
def _build_item_anim(manim: Any, item: Any, anim_name: str) -> Any | None:
    """Instantiate `anim_name(item)` falling back to `FadeIn(item)` when unsupported."""
    fade_cls = getattr(manim, "FadeIn", None)
    anim_cls = getattr(manim, anim_name, None)
    if anim_name in {"Create", "Write"} and type(item).__name__ == "Group" and callable(fade_cls):
        return fade_cls(item)
    if callable(anim_cls):
        try:
            return anim_cls(item)
        except TypeError:
            if callable(fade_cls):
                return fade_cls(item)
            return None
    if callable(fade_cls):
        return fade_cls(item)
    return None


# Read center `(x, y)` and compute/apply uniform safe-box scaling cleanly.
def _center_xy(mob: Any) -> tuple[float, float]:
    """Return `(cx, cy)` center coordinates for `mob`."""
    center_fn = getattr(mob, "get_center", None)
    pos = center_fn() if callable(center_fn) else getattr(mob, "pos", [0.0, 0.0, 0.0])
    return (float(pos[0]), float(pos[1]))


def _fit_scale(mob: Any, max_w: float, max_h: float) -> float:
    """Return uniform downscale multiplier `<= 1.0` for `(max_w, max_h)`."""
    w, h = max(0.01, _mob_dim(mob, "width", 1.0)), max(0.01, _mob_dim(mob, "height", 0.5))
    return min(1.0, max_w / w, max_h / h)


def _apply_geom(mob: Any, scale: float, pos: list[float]) -> None:
    """Apply `scale` and `move_to(pos)` cleanly on a mobject or camera frame."""
    if scale != 1.0 and callable(scale_fn := getattr(mob, "scale", None)):
        scale_fn(scale)
    if callable(move_fn := getattr(mob, "move_to", None)):
        move_fn(pos)


# Build safe reveal animations for single VMobjects, VDicts, or composite Groups.
def _build_reveal_anims(manim: Any, item: Any, style: str) -> list[Any]:
    """Create Manim reveal animation(s) avoiding `Create(Group(...))` TypeError."""
    fade_cls = getattr(manim, "FadeIn", None)
    anim_cls = getattr(
        manim,
        {"fade": "FadeIn", "create": "Create", "write": "Write"}.get(style, "FadeIn"),
        fade_cls,
    )
    if not callable(anim_cls):
        return []
    cls_name = type(item).__name__
    # Unwrap VDict sub-parts cleanly; fall back to FadeIn for bare Group under Create/Write.
    if cls_name == "VDict":
        sub = getattr(item, "submob_dict", None)
        raw_parts = sub.values() if isinstance(sub, dict) else getattr(item, "submobjects", ())
        parts = list(raw_parts or getattr(item, "children", ()) or ())
        if parts:
            return [anim_cls(part) for part in parts]
    if cls_name == "Group" and style in {"create", "write"} and callable(fade_cls):
        return [fade_cls(item)]
    return [anim_cls(item)]


# Kit-owned camera + synchronization stage wrapping BeatStage for MovingCameraScene.
class CameraStage(BeatStage):
    """Stateful `MovingCameraScene` director keeping all camera/sync math in the kit."""

    def __init__(
        self,
        scene: Any,
        *,
        layout: CanvasLayout,
        font_profile: LocaleFontProfile,
        attribution_text: str = "",
        total_duration: float | None = None,
        accent_color: str = "#38BDF8",
        palette: LucidiaPalette | str | None = None,
    ) -> None:
        """Initialize `CameraStage`, camera-pinned HUD chrome, and monotonic progress bar.

        Args:
            scene: Active `MovingCameraScene` (or plain `Scene` / test double).
            layout: Active `CanvasLayout` governing safe-zone placement.
            font_profile: Canonical `LocaleFontProfile` for headers and footer copy.
            attribution_text: Optional CC-BY-4.0 source attribution text.
            total_duration: Optional narration duration in seconds.
            accent_color: Hex accent color for headers and progress bar fill.
            palette: Optional `LucidiaPalette` or preset name governing canvas colors.
        """
        kw: dict[str, Any] = {
            "layout": layout,
            "font_profile": font_profile,
            "attribution_text": attribution_text,
            "total_duration": total_duration,
            "accent_color": accent_color,
            "palette": palette,
        }
        super().__init__(scene, **kw)
        frame = self._camera_frame()
        dcx, dcy = _center_xy(frame) if frame is not None else (0.0, 0.0)
        self._default_cam_center = (dcx, dcy)
        self._default_cam_width = (
            float(getattr(frame, "width", 0.0) or layout.frame_width)
            if frame is not None
            else layout.frame_width
        )
        # Pin footer and progress bar chrome to camera viewport when camera.frame exists.
        self._hud_base: list[tuple[Any, tuple[float, float], float]] = []
        hud = [m for m in (self._footer_mob, self._track_mob, self._progress_fill) if m is not None]
        for mob in hud:
            mob._lucidia_camera_hud, mob._lucidia_hud_world_locked = True, frame is not None
            mx, my = _center_xy(mob)
            self._hud_base.append((mob, (mx - dcx, my - dcy), _mob_dim(mob, "width", 1.0)))
        if (
            frame is not None
            and hud
            and callable(fg := getattr(scene, "add_foreground_mobjects", None))
        ):
            fg(*hud)

    def _camera_frame(self) -> Any:
        """Return `scene.camera.frame` when `scene` exposes a `MovingCamera` frame."""
        return getattr(getattr(self._scene, "camera", None), "frame", None)

    def _bar_coords(self) -> tuple[float, float, float]:
        """Return camera-frame-scaled `(bar_left, bar_y, bar_width)` for HUD pinning."""
        if (frame := self._camera_frame()) is None:
            return super()._bar_coords()
        cx, cy = _center_xy(frame)
        s = float(
            getattr(frame, "width", self._default_cam_width) or self._default_cam_width
        ) / max(0.01, self._default_cam_width)
        return (cx + self._bar_left * s, cy + self._bar_y * s, self._bar_width * s)

    def _move_camera(self, target_cx: float, target_cy: float, target_w: float, dt: float) -> None:
        """Animate or snap `camera.frame` and pinned HUD chrome to target framing."""
        if (frame := self._camera_frame()) is None:
            return
        cur_w = float(getattr(frame, "width", self._default_cam_width) or self._default_cam_width)
        rel_frame, hud_ratio = (
            target_w / max(0.01, cur_w),
            target_w / max(0.01, self._default_cam_width),
        )
        # Compute paired target scale and position for each camera-pinned HUD item.
        hud_targets: list[tuple[Any, float, list[float]]] = []
        for mob, (ox, oy), base_w in self._hud_base:
            if mob is self._progress_fill:
                # Recompute bar width from current monotonic fraction during camera zooms.
                fw = max(0.08, self._bar_width * self._max_progress_frac) * hud_ratio
                bx = target_cx + self._bar_left * hud_ratio + fw / 2.0
                pos, rel = (
                    [bx, target_cy + self._bar_y * hud_ratio, 0.0],
                    fw / max(0.01, _mob_dim(mob, "width", fw)),
                )
            else:
                rel = (base_w * hud_ratio) / max(0.01, _mob_dim(mob, "width", base_w))
                pos = [target_cx + ox * hud_ratio, target_cy + oy * hud_ratio, 0.0]
            hud_targets.append((mob, rel, pos))

        # Animate camera.frame + HUD simultaneously or mutate stub geometry directly.
        if hasattr(frame, "animate") and callable(play_fn := getattr(self._scene, "play", None)):
            anims = [frame.animate.scale(rel_frame).move_to([target_cx, target_cy, 0.0])]
            anims.extend(
                mob.animate.scale(r).move_to(p)
                for mob, r, p in hud_targets
                if hasattr(mob, "animate")
            )
            play_fn(*anims, run_time=dt)
        else:
            _apply_geom(frame, rel_frame, [target_cx, target_cy, 0.0])
            for mob, rel, pos in hud_targets:
                _apply_geom(mob, rel, pos)
            if callable(wait_fn := getattr(self._scene, "wait", None)):
                wait_fn(dt)
        self._elapsed += dt
        record_scene_snapshot(self._scene, self._layout)

    def _play_reveal(self, anims: list[Any], fallback_mob: Any, dt: float) -> None:
        """Play reveal animations or add fallback mobject and snapshot telemetry."""
        if anims and callable(play_fn := getattr(self._scene, "play", None)):
            play_fn(*anims, run_time=dt)
        elif callable(add_fn := getattr(self._scene, "add", None)):
            add_fn(fallback_mob)
        self._elapsed += dt
        record_scene_snapshot(self._scene, self._layout)

    def _play_staggered(
        self,
        manim: Any,
        items: Sequence[Any],
        anim_name: str,
        dt: float,
    ) -> float:
        """Animate `items` progressively via `LaggedStart` or staggered sequential plays."""
        valid_items = [item for item in items if item is not None]
        if not valid_items:
            return 0.0
        anims = [
            anim
            for item in valid_items
            if (anim := _build_item_anim(manim, item, anim_name)) is not None
        ]
        play_fn = getattr(self._scene, "play", None)
        lagged_cls = getattr(manim, "LaggedStart", None)
        if anims and callable(play_fn):
            if callable(lagged_cls):
                play_fn(lagged_cls(*anims, lag_ratio=0.28), run_time=dt)
                return dt
            # Sequential staggered fallback when Manim mock does not expose LaggedStart.
            per_dt = max(0.08, dt / len(anims))
            for anim in anims:
                play_fn(anim, run_time=per_dt)
            return per_dt * len(anims)
        if callable(add_fn := getattr(self._scene, "add", None)):
            add_fn(*valid_items)
            return dt
        return 0.0

    def _register_active(self, items: Sequence[Any]) -> None:
        """Register non-persistent beat items in `self._active_beat` once."""
        for item in items:
            if (
                item is not None
                and item not in self._active_beat
                and id(item) not in self._persistent_ids
            ):
                self._active_beat.append(item)

    def _consolidate_progressive(self, content: Any, sub_items: Sequence[Any]) -> None:
        """Consolidate individually animated `sub_items` into parent `content` for stage ops."""
        sub_ids = {id(item) for item in sub_items if item is not None}
        if sub_ids:
            self._active_beat = [m for m in self._active_beat if id(m) not in sub_ids]
            remove_fn = getattr(self._scene, "remove", None)
            if callable(remove_fn):
                to_remove = [
                    item for item in sub_items if item is not None and id(item) != id(content)
                ]
                if to_remove:
                    remove_fn(*to_remove)
        self._register_active((content,))
        scene_mobs = getattr(self._scene, "mobjects", ())
        if content not in scene_mobs and callable(add_fn := getattr(self._scene, "add", None)):
            add_fn(content)

    def _build_header_mob(self, header: str | None, top_limit: float) -> tuple[Any | None, float]:
        """Build and position optional beat header below `top_limit`, returning `(hdr, top)`."""
        if header is None or not header.strip():
            return None, top_limit
        hdr = safe_text(
            header,
            layout=self._layout,
            font_profile=self._font_profile,
            font_size=30.0,
            max_width_ratio=0.92,
            wrap_chars=52,
            color=self._accent_color,
        )
        hdr_h = _mob_dim(hdr, "height", 0.45)
        hdr_y = top_limit - hdr_h / 2.0
        hdr.move_to([0.0, hdr_y, 0.0])
        return hdr, hdr_y - hdr_h / 2.0 - 0.18

    def present(
        self,
        content: Any,
        *,
        header: str | None = None,
        enter_time: float = 0.4,
        cue_times: Sequence[float] | None = None,
        progressive: bool = True,
    ) -> Any:
        """Clear the previous beat, frame `content`, and animate multi-part beats progressively.

        Args:
            content: Built mobject or `Group` representing the active beat visual.
            header: Optional short section headline pinned above `content`.
            enter_time: Entry animation duration in seconds (`> 0.0`).
            cue_times: Optional cumulative word timestamps synced 1-to-1 with progressive parts.
            progressive: When True, stagger DAG nodes/edges, `feature_cards`, or composite
                non-atomic `Group` children instead of popping the whole group at once.

        Returns:
            The positioned `content` mobject added to the active scene beat.

        Raises:
            RenderError: If `cue_times` length mismatches progressive sub-parts or DAG nodes.
        """
        dt = max(0.15, float(enter_time))
        manim = _load_manim()
        dag_nodes = tuple(getattr(content, "_lucidia_dag_nodes", ()) or ())
        dag_edges = tuple(getattr(content, "_lucidia_dag_edges", ()) or ())
        is_dag = bool(progressive and dag_nodes and (dag_edges or len(dag_nodes) >= 2))
        parts: tuple[Any, ...] = (
            _progressive_subitems(content, manim) if (progressive and not is_dag) else ()
        )

        # Fail closed on cue_times length mismatch before mutating stage state or clearing beats.
        if is_dag and cue_times is not None and len(cue_times) != len(dag_nodes):
            raise RenderError(
                f"present cue_times ({len(cue_times)}) != DAG nodes ({len(dag_nodes)})."
            )
        if not is_dag and parts and cue_times is not None and len(cue_times) != len(parts):
            raise RenderError(
                f"present cue_times ({len(cue_times)}) != progressive parts ({len(parts)})."
            )

        self.clear_beat(fade_time=min(0.22, max(0.10, float(enter_time) * 0.5)))
        # Keep top_limit aligned with BeatStage.present so drawtext badges never overlap headers.
        top_limit = self._layout.y_max_safe - 0.26
        bottom_limit = self._content_y_min + 0.18
        hdr, top_limit = self._build_header_mob(header, top_limit)
        self._fit_content(content, top_limit, bottom_limit)
        fade_in = getattr(manim, "FadeIn", None)

        # 1. Progressive architecture_dag: stagger nodes (or step_reveal), then Create edges.
        if is_dag:
            if cue_times is not None:
                if hdr is not None:
                    self._register_active((hdr,))
                    hdr_anims = [fade_in(hdr)] if callable(fade_in) else []
                    self._play_reveal(hdr_anims, hdr, min(0.25, dt))
                self.step_reveal(dag_nodes, cue_times, reveal_style="fade")
            else:
                self._register_active((*([] if hdr is None else [hdr]), *dag_nodes))
                if hdr is not None:
                    hdr_anims = [fade_in(hdr)] if callable(fade_in) else []
                    self._play_reveal(hdr_anims, hdr, max(0.15, dt * 0.45))
                self._elapsed += self._play_staggered(manim, dag_nodes, "FadeIn", dt)
            if dag_edges:
                self._register_active(dag_edges)
                # Use Create (with FadeIn fallback) to avoid Manim CE v0.20+ CurvedArrow issues.
                self._elapsed += self._play_staggered(
                    manim, dag_edges, "Create", max(0.20, dt * 0.7)
                )
            # Consolidate sub-items into `content` so dock_and_zoom/spotlight see live `content`.
            self._consolidate_progressive(content, (*dag_nodes, *dag_edges))
            record_scene_snapshot(self._scene, self._layout)
            return content

        # 2. Progressive feature_cards or untagged non-atomic composite Group.
        if parts:
            if cue_times is not None:
                if hdr is not None:
                    self._register_active((hdr,))
                    hdr_anims = [fade_in(hdr)] if callable(fade_in) else []
                    self._play_reveal(hdr_anims, hdr, min(0.25, dt))
                self.step_reveal(parts, cue_times, reveal_style="fade")
            else:
                self._register_active((*([] if hdr is None else [hdr]), *parts))
                if hdr is not None:
                    hdr_anims = [fade_in(hdr)] if callable(fade_in) else []
                    self._play_reveal(hdr_anims, hdr, max(0.15, dt * 0.45))
                self._elapsed += self._play_staggered(manim, parts, "FadeIn", dt)
            # Consolidate sub-items into `content` so dock_and_zoom/spotlight see live `content`.
            self._consolidate_progressive(content, parts)
            record_scene_snapshot(self._scene, self._layout)
            return content

        # 3. Single mobject, atomic card, or progressive=False: standard beat FadeIn fallback.
        new_items = [hdr, content] if hdr is not None else [content]
        self._register_active(new_items)
        if callable(fade_in) and callable(getattr(self._scene, "play", None)):
            self._scene.play(*[fade_in(mob) for mob in new_items], run_time=dt)
        elif callable(getattr(self._scene, "add", None)):
            self._scene.add(*new_items)
        self._elapsed += dt
        record_scene_snapshot(self._scene, self._layout)
        return content

    def focus_zoom(
        self,
        target: Any,
        *,
        scale_factor: float = 0.65,
        duration: float = 0.8,
        hold_duration: float = 0.0,
        restore: bool = True,
    ) -> None:
        """Smoothly zoom `camera.frame` onto `target` (or `spotlight` fallback on plain `Scene`).

        Args:
            target: Target mobject to frame in closeup.
            scale_factor: Camera width multiplier relative to default frame (`> 0.0`).
            duration: Total camera motion duration in seconds (`> 0.02`).
            hold_duration: Optional hold time in seconds at peak zoom before restoring.
            restore: When True, smoothly restores default camera framing after zoom.

        Raises:
            ValueError: If `scale_factor` is non-finite, bool, or `<= 0.0`.
        """
        # Validate scale factor before resolving target center and zoom timing.
        bad_sf = isinstance(scale_factor, bool) or not isinstance(scale_factor, (int, float))
        if bad_sf or not math.isfinite(scale_factor) or scale_factor <= 0.0:
            raise ValueError(f"scale_factor must be > 0.0, got {scale_factor!r}.")
        if target is None or float(duration) <= 0.02:
            return
        if self._camera_frame() is None:
            # Fall back to gentle scale pulse when running on a standard Scene.
            self.spotlight(target, duration=duration, scale_factor=1.06)
            if float(hold_duration) > 0.02:
                self.hold(float(hold_duration))
            return
        tx, ty = _center_xy(target)
        move_dt = max(0.10, float(duration) / 2.0 if restore else float(duration))
        self._move_camera(tx, ty, self._default_cam_width * float(scale_factor), move_dt)
        if float(hold_duration) > 0.02:
            self.hold(float(hold_duration))
        # Restore original framing cleanly when requested.
        if restore:
            self._move_camera(*self._default_cam_center, self._default_cam_width, move_dt)

    def step_reveal(
        self,
        items: Sequence[Any],
        cue_times: Sequence[float],
        *,
        reveal_style: Literal["fade", "create", "write"] = "fade",
        run_time: float = 0.35,
    ) -> None:
        """Reveal `items` sequentially at `cue_times` synced via `hold_until()`.

        Args:
            items: Mobjects (or `VDict` sub-parts) to reveal in order.
            cue_times: Cumulative timestamps matching `items` 1-to-1.
            reveal_style: Animation style (`"fade"`, `"create"`, or `"write"`).
            run_time: Per-item reveal duration in seconds (`> 0.0`).

        Raises:
            RenderError: If `len(items) != len(cue_times)`.
            ValueError: If `reveal_style` is unsupported.
        """
        if len(items) != len(cue_times):
            raise RenderError(f"step_reveal items ({len(items)}) != cue_times ({len(cue_times)}).")
        if reveal_style not in {"fade", "create", "write"}:
            raise ValueError(f"Unsupported reveal_style {reveal_style!r}.")
        if not items:
            return
        manim, dt = _load_manim(), max(0.10, float(run_time))
        # Hold until each spoken word cue before revealing its paired visual item.
        for item, cue_t in zip(items, cue_times, strict=True):
            self.hold_until(float(cue_t))
            if item is None:
                continue
            if item not in self._active_beat and id(item) not in self._persistent_ids:
                self._active_beat.append(item)
            self._play_reveal(_build_reveal_anims(manim, item, reveal_style), item, dt)

    def dock_and_zoom(
        self,
        primary: Any,
        detail: Any,
        *,
        dock_side: Literal["left", "top"] = "left",
        dock_scale: float = 0.55,
        enter_time: float = 0.45,
    ) -> Any:
        """Dock `primary` into a side/top zone and frame `detail` in focus.

        Args:
            primary: Existing or incoming primary mobject to dock.
            detail: Detail mobject framed in the complementary focus zone.
            dock_side: Edge zone (`"left"` or `"top"`).
            dock_scale: Docked zone fraction in `[0.1, 0.9]`.
            enter_time: Transition duration in seconds (`> 0.0`).

        Returns:
            Positioned `detail` mobject inside `CanvasLayout` safe bounds.

        Raises:
            RenderError: If `primary` or `detail` is `None`.
            ValueError: If `dock_side` or `dock_scale` is invalid.
        """
        # Validate dock_side and dock_scale before partitioning safe zone.
        if primary is None or detail is None:
            raise RenderError("dock_and_zoom requires non-None primary and detail mobjects.")
        if dock_side not in {"left", "top"}:
            raise ValueError(f"dock_side must be 'left' or 'top', got {dock_side!r}.")
        bad_scale = isinstance(dock_scale, bool) or not isinstance(dock_scale, (int, float))
        if bad_scale or not (0.1 <= dock_scale <= 0.9):
            raise ValueError(f"dock_scale must be in [0.1, 0.9], got {dock_scale!r}.")
        # Reuse already-live primary mobjects (or their progressive sub-items) without clearing.
        manim = _load_manim()
        sub_items = _progressive_subitems(primary, manim)
        scene_mobs = getattr(self._scene, "mobjects", ())
        live_primary = primary in self._active_beat or primary in scene_mobs
        live_subs = any(it in self._active_beat or it in scene_mobs for it in sub_items)
        live = live_primary or live_subs
        dt = max(0.15, float(enter_time))
        if not live:
            self.clear_beat(fade_time=min(0.22, max(0.10, dt * 0.5)))
        elif live_subs and not live_primary:
            self._consolidate_progressive(primary, sub_items)

        top, bot = self._layout.y_max_safe - 0.10, self._content_y_min + 0.18
        avail_h, cy, safe_w, gap = (
            max(0.8, top - bot),
            (top + bot) / 2.0,
            self._layout.safe_width * 0.94,
            0.36,
        )
        # Partition safe content area into disjoint dock and focus rectangles.
        if dock_side == "left":
            dw = max(1.2, safe_w * (float(dock_scale) * 0.72))
            fw = max(1.2, safe_w - dw - gap)
            dock_pos, focus_pos = (
                [-safe_w / 2.0 + dw / 2.0, cy, 0.0],
                [safe_w / 2.0 - fw / 2.0, cy, 0.0],
            )
            d_box, f_box = (dw, avail_h * 0.85), (fw, avail_h * 0.92)
        else:
            dh = max(0.8, avail_h * (float(dock_scale) * 0.62))
            fh = max(0.8, avail_h - dh - gap)
            dock_pos, focus_pos = [0.0, top - dh / 2.0, 0.0], [0.0, bot + fh / 2.0, 0.0]
            d_box, f_box = (safe_w * 0.90, dh), (safe_w * 0.94, fh)

        # Fit and place detail in focus zone, then dock primary cleanly.
        _apply_geom(detail, min(1.0, _fit_scale(detail, *f_box)), focus_pos)
        for mob in (primary, detail):
            if mob not in self._active_beat:
                self._active_beat.append(mob)
        fade_in = getattr(_load_manim(), "FadeIn", None)
        p_scale, play_fn = _fit_scale(primary, *d_box), getattr(self._scene, "play", None)
        # Animate primary docking smoothly when already live, otherwise fade both in.
        if live and hasattr(primary, "animate") and callable(fade_in) and callable(play_fn):
            play_fn(primary.animate.scale(p_scale).move_to(dock_pos), fade_in(detail), run_time=dt)
        else:
            _apply_geom(primary, min(1.0, p_scale), dock_pos)
            if callable(fade_in) and callable(play_fn):
                anims = [fade_in(detail)] if live else [fade_in(primary), fade_in(detail)]
                play_fn(*anims, run_time=dt)
            elif callable(add_fn := getattr(self._scene, "add", None)):
                add_fn(primary, detail)
        self._elapsed += dt
        record_scene_snapshot(self._scene, self._layout)
        return detail

    def reveal_vdict_part(
        self,
        vdict: Any,
        key: str,
        *,
        anim: Literal["create", "write", "fade"] = "create",
        run_time: float = 0.4,
    ) -> None:
        """Animate one named `VDict` sub-part without `Create(Group(...))` errors.

        Args:
            vdict: Manim `VDict` (or dict-indexed mobject container).
            key: Named sub-part key inside `vdict`.
            anim: Reveal style (`"create"`, `"write"`, or `"fade"`).
            run_time: Animation duration in seconds (`> 0.0`).

        Raises:
            RenderError: If `vdict` is `None` or `key` is missing.
            ValueError: If `anim` is unsupported.
        """
        # Validate anim mode and resolve named VDict child safely.
        if anim not in {"create", "write", "fade"}:
            raise ValueError(f"Unsupported anim {anim!r}; expected 'create', 'write', or 'fade'.")
        if vdict is None:
            raise RenderError("reveal_vdict_part requires a non-None VDict.")
        try:
            part = vdict[key]
        except (KeyError, IndexError, TypeError) as err:
            raise RenderError(f"Unknown VDict part key {key!r}: {err}") from err
        # Reveal only the named VDict child while tracking the parent VDict for beat cleanup.
        if callable(getattr(part, "set_opacity", None)):
            part.set_opacity(1.0)
        if vdict not in self._active_beat and id(vdict) not in self._persistent_ids:
            self._active_beat.append(vdict)
        # Play selected reveal animation on the isolated child mobject.
        dt = max(0.10, float(run_time))
        self._play_reveal(_build_reveal_anims(_load_manim(), part, anim), part, dt)


__all__ = ["CameraStage"]
