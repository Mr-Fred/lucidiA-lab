"""Stateful Manim `BeatStage` director preventing ghost text and static freezes.

Coordinates beat transitions (`clear_beat`, `present`, `hold`, `spotlight`) with
persistent dark-slate canvas chrome, pinned CC-BY-4.0 attribution footer pill, a
continuous timeline progress bar, and live Gate A mobject telemetry snapshots.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from lucidia_manim_kit.components import (
    _fit_to_safe_zone,
    _load_manim,
    attribution_footer,
    safe_text,
)
from lucidia_manim_kit.layout import CanvasLayout
from lucidia_manim_kit.palettes import (
    LucidiaPalette,
    get_active_palette,
    resolve_palette,
    set_active_palette,
)
from lucidia_manim_kit.telemetry import _scene_timestamp, record_scene_snapshot, set_active_scene
from src.curation.locale_policy import LocaleFontProfile
from src.studio.models import AspectProfile
from src.studio.pixel_qa import BoundingBox


# Record object IDs recursively so nested children stay protected as persistent chrome.
def _register_ids(mobjects: Iterable[Any], registry: set[int]) -> None:
    """Register `id(mob)` for each mobject and any nested child mobjects."""
    for mob in mobjects:
        if mob is None or id(mob) in registry:
            continue
        registry.add(id(mob))
        nested = getattr(mob, "submobjects", None) or getattr(mob, "children", None) or ()
        if nested:
            _register_ids(nested, registry)


# Safe positive dimension reader matching `components._dim` semantics.
def _mob_dim(mob: Any, attr: str, default: float) -> float:
    """Return positive float dimension for `mob` or fallback `default`."""
    return float(getattr(mob, attr, default) or default)


# Director managing persistent chrome, clean beat clearing, and continuous beat motion.
class BeatStage:
    """Stateful scene director eliminating stale beat overlays and static pauses."""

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
        episode_progress_range: tuple[float, float] | None = None,
    ) -> None:
        """Initialize persistent canvas chrome, footer pill, and progress bar.

        Args:
            scene: Active Manim `Scene` instance (or compatible mock scene).
            layout: Active `CanvasLayout` governing safe-zone placement.
            font_profile: Canonical `LocaleFontProfile` for headers and footer copy.
            attribution_text: Optional non-blank CC-BY-4.0 source attribution text.
            total_duration: Optional narration duration in seconds for progress scaling.
            accent_color: Hex accent color for headers and progress bar fill.
            palette: Optional `LucidiaPalette` or preset name governing canvas colors.
        """
        self._scene = scene
        self._layout = layout
        self._font_profile = font_profile
        self._palette = resolve_palette(palette if palette is not None else get_active_palette())
        set_active_palette(self._palette)
        # Register active scene weakly so callout_pointer avoids overlapping live mobjects.
        set_active_scene(scene)
        self._total_duration = (
            float(total_duration) if total_duration is not None and total_duration > 0 else None
        )
        # Map default cyan placeholder accent onto the active palette's primary accent.
        self._accent_color = (
            self._palette.accent_primary if accent_color == "#38BDF8" else accent_color
        )
        # Pick up optional workspace media assets and episode progress slice cleanly.
        from lucidia_manim_kit.media import get_active_workspace_context

        ws_media, ws_ep_range, ws_work_dir = get_active_workspace_context()
        self._media_assets: dict[str, dict[str, Any]] = ws_media
        self._work_dir = ws_work_dir
        self._episode_progress_range = (
            episode_progress_range if episode_progress_range is not None else ws_ep_range
        )
        self._elapsed = 0.0
        init_frac = (
            max(0.01, float(self._episode_progress_range[0]))
            if self._episode_progress_range is not None
            else 0.03
        )
        self._max_progress_frac = init_frac
        self._persistent_ids: set[int] = set()
        self._active_beat: list[Any] = []
        self._footer_mob: Any = None
        self._track_mob: Any = None

        # Set palette studio backdrop instead of pure black `#000000`.
        cam = getattr(scene, "camera", None)
        if cam is not None and hasattr(cam, "background_color"):
            cam.background_color = self._palette.background

        # Pin optional CC-BY attribution footer inside bottom safe margin chrome.
        footer_top = layout.y_min_safe
        if attribution_text.strip():
            footer = attribution_footer(
                attribution_text,
                layout=layout,
                font_profile=font_profile,
                palette=self._palette,
            )
            self._footer_mob = footer
            scene.add(footer)
            _register_ids((footer,), self._persistent_ids)
            get_top = getattr(footer, "get_top", None)
            if callable(get_top):
                footer_top = float(get_top()[1])
            else:
                footer_pos = getattr(footer, "pos", [0.0, layout.y_min_safe + 0.25, 0.0])
                footer_top = float(footer_pos[1]) + _mob_dim(footer, "height", 0.36) / 2.0

        # Add a thin persistent timeline progress bar directly above the footer pill.
        self._bar_y = footer_top + 0.14
        self._bar_width = round(layout.safe_width * 0.88, 6)
        self._bar_left = round(-self._bar_width / 2.0, 6)
        self._content_y_min = self._bar_y + 0.06
        self._progress_fill: Any = None
        track_color = (
            self._palette.surface_alt
            if self._palette.name == "studio_dark"
            else self._palette.border
        )
        manim = _load_manim()
        line_cls = getattr(manim, "Line", None)
        # Ignore static track and fill lines during Gate A overlap checks.
        if callable(line_cls):
            track = line_cls(
                [self._bar_left, self._bar_y, 0.0],
                [self._bar_left + self._bar_width, self._bar_y, 0.0],
                color=track_color,
                stroke_width=4.0,
            )
            init_fill_w = max(0.08, self._bar_width * self._max_progress_frac)
            fill = line_cls(
                [self._bar_left, self._bar_y, 0.0],
                [self._bar_left + init_fill_w, self._bar_y, 0.0],
                color=self._accent_color,
                stroke_width=4.0,
            )
            track._lucidia_ignore_telemetry = True
            fill._lucidia_ignore_telemetry = True
            scene.add(track, fill)
            _register_ids((track, fill), self._persistent_ids)
            self._track_mob = track
            self._progress_fill = fill

    def _fit_content(self, content: Any, top_limit: float, bottom_limit: float) -> Any:
        """Fit `content` strictly inside safe horizontal bounds and `[bottom, top]` band."""
        # Reserve vertical margin below header and above progress chrome.
        avail_h = max(0.8, top_limit - bottom_limit)
        height_ratio = min(0.95, avail_h / self._layout.safe_height)
        _fit_to_safe_zone(
            content, self._layout, max_width_ratio=0.94, max_height_ratio=height_ratio
        )
        content.move_to([0.0, (top_limit + bottom_limit) / 2.0, 0.0])
        return content

    def clear_beat(self, *, fade_time: float = 0.22) -> None:
        """Fade out and remove all non-persistent beat mobjects from the scene.

        Args:
            fade_time: Fade-out transition duration in seconds (`>= 0.0`).
        """
        stale: list[Any] = []
        seen: set[int] = set()
        # Sweep both tracked beat items and any stray non-persistent `scene.mobjects`.
        for mob in (*getattr(self._scene, "mobjects", ()), *self._active_beat):
            if mob is None or id(mob) in self._persistent_ids or id(mob) in seen:
                continue
            seen.add(id(mob))
            stale.append(mob)
        if not stale:
            self._active_beat.clear()
            return

        manim = _load_manim()
        # Fade out expired items first, then remove them cleanly from scene memory.
        fade_cls = getattr(manim, "FadeOut", None)
        if callable(fade_cls) and fade_time > 0.0 and callable(getattr(self._scene, "play", None)):
            dt = max(0.1, fade_time)
            self._scene.play(*[fade_cls(mob) for mob in stale], run_time=dt)
            self._elapsed += dt
        remove_fn = getattr(self._scene, "remove", None)
        if callable(remove_fn):
            remove_fn(*stale)
        self._active_beat.clear()

    def present(self, content: Any, *, header: str | None = None, enter_time: float = 0.4) -> Any:
        """Clear the previous beat, frame `content` in the safe zone, and animate it in.

        Args:
            content: Built mobject or `Group` representing the active beat visual.
            header: Optional short section headline pinned above `content`.
            enter_time: Entry animation duration in seconds (`> 0.0`).

        Returns:
            The positioned `content` mobject added to the active scene beat.
        """
        self.clear_beat(fade_time=min(0.22, max(0.10, float(enter_time) * 0.5)))
        # Shift header band below top drawtext badge and reserve Shorts bottom caption space.
        is_port = self._layout.aspect_profile == AspectProfile.PORTRAIT_9X16
        top_limit = self._layout.y_max_safe - 0.26
        bottom_limit = self._content_y_min + (0.65 if is_port else 0.18)
        new_items: list[Any] = []

        # Optionally anchor beat section headline (str or pre-built mobject) at top safe margin.
        if header is not None:
            hdr: Any = None
            if isinstance(header, str):
                if header.strip():
                    hdr = safe_text(
                        header,
                        layout=self._layout,
                        font_profile=self._font_profile,
                        font_size=26.0 if is_port else 30.0,
                        max_width_ratio=0.92,
                        wrap_chars=24 if is_port else 52,
                        color=self._accent_color,
                    )
            else:
                hdr = _fit_to_safe_zone(
                    header, self._layout, max_width_ratio=0.92, max_height_ratio=0.14
                )
            if hdr is not None:
                hdr_h = _mob_dim(hdr, "height", 0.45)
                hdr_y = top_limit - hdr_h / 2.0
                hdr.move_to([0.0, hdr_y, 0.0])
                top_limit = hdr_y - hdr_h / 2.0 - 0.18
                new_items.append(hdr)

        self._fit_content(content, top_limit, bottom_limit)
        new_items.append(content)
        self._active_beat.extend(new_items)

        manim = _load_manim()
        # Animate beat entry so text reaches full opacity promptly.
        fade_in = getattr(manim, "FadeIn", None)
        dt = max(0.15, float(enter_time))
        if callable(fade_in) and callable(getattr(self._scene, "play", None)):
            self._scene.play(*[fade_in(mob) for mob in new_items], run_time=dt)
        elif callable(getattr(self._scene, "add", None)):
            self._scene.add(*new_items)
        self._elapsed += dt
        record_scene_snapshot(self._scene, self._layout)
        return content

    @property
    def palette(self) -> LucidiaPalette:
        """Return the active resolved `LucidiaPalette` for this stage."""
        return self._palette

    def _bar_coords(self) -> tuple[float, float, float]:
        """Return `(bar_left, bar_y, bar_width)` for the timeline progress bar."""
        return (self._bar_left, self._bar_y, self._bar_width)

    def hold(self, duration: float, *, total_duration: float | None = None) -> None:
        """Advance beat timing with smooth progress-bar motion instead of static waits.

        Args:
            duration: Beat hold interval in seconds; values `<= 0.02` are ignored.
            total_duration: Optional total duration override in seconds for bar scaling.
        """
        dt = float(duration)
        if dt <= 0.02:
            return
        target_elapsed = self._elapsed + dt
        denom = (
            float(total_duration)
            if total_duration is not None and total_duration > 0
            else (self._total_duration or max(target_elapsed, 1.0))
        )
        local_frac = min(1.0, max(0.0, target_elapsed / max(0.1, denom)))
        if self._episode_progress_range is not None:
            ep_start, ep_end = self._episode_progress_range
            raw_frac = min(1.0, max(0.01, ep_start + local_frac * (ep_end - ep_start)))
        else:
            raw_frac = min(1.0, max(0.03, local_frac))
        # Enforce strictly non-decreasing progress bar fill across dynamic total_duration overrides.
        frac = max(self._max_progress_frac, raw_frac)
        self._max_progress_frac = frac
        manim = _load_manim()
        # Grow active timeline bar fill proportionally to keep frames non-frozen.
        transform_cls = getattr(manim, "Transform", None)
        line_cls = getattr(manim, "Line", None)
        if (
            self._progress_fill is not None
            and callable(transform_cls)
            and callable(line_cls)
            and callable(getattr(self._scene, "play", None))
        ):
            bar_left, bar_y, bar_w = self._bar_coords()
            target_bar = line_cls(
                [bar_left, bar_y, 0.0],
                [bar_left + bar_w * frac, bar_y, 0.0],
                color=self._accent_color,
                stroke_width=4.0,
            )
            # Ignore dynamic progress fill geometry in Gate A mobject telemetry.
            target_bar._lucidia_ignore_telemetry = True
            self._scene.play(transform_cls(self._progress_fill, target_bar), run_time=dt)
        elif callable(getattr(self._scene, "wait", None)):
            self._scene.wait(dt)
        self._elapsed = target_elapsed
        record_scene_snapshot(self._scene, self._layout)

    def hold_until(self, target_time: float) -> None:
        """Hold with smooth progress-bar motion until exact timeline timestamp `target_time`.

        Subtracts actual elapsed `renderer.time` (including `present`, `clear_beat`, and
        mid-beat animations) so raw Manim duration matches audio without `setpts` drift.

        Args:
            target_time: Target cumulative scene timestamp in seconds (e.g. `clock.beat_end(id)`).
        """
        # Sync to the greater of internal elapsed tracking and live Manim renderer clock.
        now = max(self._elapsed, _scene_timestamp(self._scene))
        self._elapsed = now
        dt = round(float(target_time) - now, 6)
        if dt > 0.02:
            self.hold(dt)

    def play(self, *animations: Any, **kwargs: Any) -> None:
        """Delegate custom Manim animations to the bound scene and track active mobjects.

        Args:
            *animations: Manim `Animation` objects to play on the scene.
            **kwargs: Optional Manim `Scene.play` keyword arguments (e.g., `run_time`).
        """
        if not animations:
            return
        play_fn = getattr(self._scene, "play", None)
        if callable(play_fn):
            play_fn(*animations, **kwargs)
        # Track newly animated mobjects in the active beat so the next beat clears them.
        for anim in animations:
            mob = getattr(anim, "mobject", None)
            if (
                mob is not None
                and mob not in self._active_beat
                and id(mob) not in self._persistent_ids
            ):
                self._active_beat.append(mob)
        run_time = kwargs.get("run_time", 1.0)
        if isinstance(run_time, (int, float)) and not isinstance(run_time, bool) and run_time > 0:
            self._elapsed += float(run_time)

    def spotlight(self, target: Any, *, duration: float = 0.8, scale_factor: float = 1.04) -> None:
        """Gently pulse `target` up and back to exact `1.0x` scale to maintain visual motion.

        Args:
            target: Target mobject inside the active beat.
            duration: Total pulse duration in seconds (`> 0.02`).
            scale_factor: Peak scale multiplier before restoring `1.0x` size.
        """
        dt_total = float(duration)
        if dt_total <= 0.02 or target is None:
            return
        half = max(0.10, dt_total / 2.0)
        factor = float(scale_factor) if scale_factor > 0.0 else 1.04
        # Pulse symmetrically so bounding boxes return to original dimensions after spotlight.
        if hasattr(target, "animate") and callable(getattr(self._scene, "play", None)):
            self._scene.play(target.animate.scale(factor), run_time=half)
            self._scene.play(target.animate.scale(1.0 / factor), run_time=half)
        else:
            if callable(getattr(target, "scale", None)):
                target.scale(factor)
            if callable(getattr(self._scene, "wait", None)):
                self._scene.wait(half)
            if callable(getattr(target, "scale", None)):
                target.scale(1.0 / factor)
            if callable(getattr(self._scene, "wait", None)):
                self._scene.wait(half)
        self._elapsed += dt_total
        record_scene_snapshot(self._scene, self._layout)

    def capture_snapshot(self) -> tuple[BoundingBox, ...]:
        """Record and return normalized Gate A mobject bounding boxes for the current beat.

        Returns:
            Tuple of normalized `BoundingBox` entries currently visible on stage.
        """
        return record_scene_snapshot(self._scene, self._layout)


__all__ = ["BeatStage"]
