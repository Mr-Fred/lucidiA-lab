"""Co-located hermetic unit tests for `lucidia_manim_kit` layout and components.

Verifies `CanvasLayout` 16:9/9:16 safe-zone math, monotonic `BeatClock`,
fail-closed `LocaleStringTable`, French NFC and Arabic RTL `wrap_localized_text`,
`.srt` caption formatting, and lazy `manim` loading in `components.py`.
"""

from __future__ import annotations

import ast
import importlib
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from lucidia_manim_kit import (
    EDITORIAL_LIGHT,
    STUDIO_DARK,
    BeatClock,
    BeatStage,
    CameraStage,
    CanvasLayout,
    LocaleStringTable,
    LucidiaPalette,
    animate_flow,
    architecture_dag,
    attribution_footer,
    barrier_split,
    callout_pointer,
    code_card,
    dim_and_reveal_tex,
    feature_cards,
    highlight_code_lines,
    load_scene_workspace,
    lucide_icon,
    markup_highlight,
    mini_bar_chart,
    morph_beat,
    resolve_cue_times,
    resolve_palette,
    safe_text,
    spotlight_sequence,
    srt_from_alignment,
    wrap_localized_text,
)
from lucidia_manim_kit.telemetry import extract_scene_bounding_boxes
from src.curation.exceptions import LocaleError
from src.curation.locale_policy import resolve_locale_font_profile
from src.studio.exceptions import AudioQaError, RenderError, StudioError
from src.studio.models import AlignmentTrack, AspectProfile, WordTiming
from src.studio.pixel_qa import FrameTelemetry, evaluate_gate_a
from src.studio.static_guard import validate_manim_source

_KIT_DIR = Path(__file__).resolve().parent


# Build a deterministic 9-word monotonic AlignmentTrack for kit tests.
def _make_alignment(locale: str = "fr-FR") -> AlignmentTrack:
    """Build a deterministic 9-word monotonic `AlignmentTrack` for kit tests.

    Args:
        locale: Canonical BCP-47 locale tag.

    Returns:
        Frozen `AlignmentTrack` spanning `5.0` seconds.
    """
    words = (
        WordTiming(word="Bonjour", start=0.0, end=0.5),
        WordTiming(word="le", start=0.5, end=0.8),
        WordTiming(word="cache", start=0.8, end=1.3),
        WordTiming(word="accélère", start=1.3, end=1.9),
        WordTiming(word="chaque", start=1.9, end=2.4),
        WordTiming(word="requête", start=2.4, end=3.0),
        WordTiming(word="avec", start=3.0, end=3.4),
        WordTiming(word="précision", start=3.4, end=4.1),
        WordTiming(word="finale", start=4.1, end=4.8),
    )
    return AlignmentTrack(locale=locale, words=words, total_duration_seconds=5.0)


# Verify layout.py stays 100% pure Python and clamps 16:9/9:16 safe bounds.
def test_layout_pure_python_and_safe_zone_clamping() -> None:
    """Verify `layout.py` has zero `manim` import and clamps `16:9`/`9:16` boxes safely."""
    # Parse layout.py AST to ensure zero top-level or lazy manim imports.
    layout_tree = ast.parse((_KIT_DIR / "layout.py").read_text(encoding="utf-8"))
    for node in ast.walk(layout_tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "manim" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "manim"

    # Check canonical 16:9 landscape and 9:16 portrait dimensions and 4% safe zones.
    land = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    port = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)
    assert (land.pixel_width, land.pixel_height) == (1920, 1080)
    assert (land.frame_width, land.frame_height) == (14.222, 8.0)
    assert (port.pixel_width, port.pixel_height) == (1080, 1920)
    assert (port.frame_width, port.frame_height) == (4.5, 8.0)
    assert land.safe_width == pytest.approx(14.222 * 0.92, abs=1e-5)
    assert port.safe_width == pytest.approx(4.5 * 0.92, abs=1e-5)

    # Oversized and out-of-bounds boxes shrink uniformly and clamp inside safe bounds.
    cx, cy, w, h = port.clamp_box(10.0, -10.0, 9.0, 4.0)
    assert w <= port.safe_width + 1e-6
    assert h <= port.safe_height + 1e-6
    assert cx - w / 2.0 >= port.x_min_safe - 1e-6
    assert cx + w / 2.0 <= port.x_max_safe + 1e-6
    assert cy - h / 2.0 >= port.y_min_safe - 1e-6
    assert cy + h / 2.0 <= port.y_max_safe + 1e-6


# Verify BeatClock resolves word cues and returns non-negative monotonic waits.
def test_beat_clock_monotonic_non_negative_spend_and_remaining() -> None:
    """Verify `BeatClock.at()`, monotonic `spend()`, and `remaining()` calculations."""
    # Advance clock to "cache" then verify backward timestamp returns 0.0 delta.
    clock = BeatClock(_make_alignment("fr-FR"))
    t_cache = clock.at("cache")
    t_req = clock.at("requête")
    assert t_cache == 0.8
    assert t_req == 2.4

    assert clock.spend(t_cache) == 0.8
    assert clock.cursor == 0.8
    # Calling spend with an earlier timestamp never rewinds or yields negative wait.
    assert clock.spend(0.2) == 0.0
    assert clock.cursor == 0.8
    assert clock.spend(t_req) == pytest.approx(1.6, abs=1e-6)
    assert clock.remaining() == pytest.approx(2.6, abs=1e-6)

    # Clamping past total_duration spends only remaining time and caps cursor at total_duration.
    assert clock.spend(99.0) == pytest.approx(2.6, abs=1e-6)
    assert clock.cursor == 5.0
    assert clock.remaining() == 0.0
    assert clock.spend(100.0) == 0.0

    # Reject negative wait targets fail-closed with AudioQaError.
    with pytest.raises(AudioQaError):
        clock.spend(-0.1)


# Verify LocaleStringTable fail-closed behavior, NFC/RTL wrapping, and SRT cues.
def test_locale_string_table_wrap_and_srt_formatting(tmp_path: Path) -> None:
    """Verify fail-closed `LocaleStringTable`, French/Arabic wrapping, and `.srt` cues.

    Args:
        tmp_path: Pytest temporary directory for locale JSON bundles.
    """
    bundle_path = tmp_path / "fr-FR.json"
    # Decomposed NFD input normalizes cleanly to NFC without losing accents.
    nfd_title = "E\u0301crire du code c\u0327a œuvré"
    bundle_path.write_text(
        json.dumps({"locale": "fr-fr", "strings": {"hook.title": nfd_title}}, ensure_ascii=False),
        encoding="utf-8",
    )
    table = LocaleStringTable.from_json_file(bundle_path)
    assert table.locale == "fr-FR"
    assert table.get("hook.title") == "Écrire du code ça œuvré"
    with pytest.raises(StudioError):
        table.get("missing.key")

    # Verify wrapped French diacritics and RTL Arabic text preserve Unicode NFC.
    wrapped_fr = wrap_localized_text("Écrire élève cœur façade", 12, direction="LTR")
    assert wrapped_fr == "Écrire élève\ncœur façade"
    wrapped_ar = wrap_localized_text("شرح ذاكرة التخزين المؤقت", 10, direction="RTL")
    assert all(len(line) <= 10 for line in wrapped_ar.splitlines())
    assert "التخزين" in wrapped_ar

    # Emit 7-word SRT subtitle cues with millisecond precision.
    srt_text = srt_from_alignment(_make_alignment("fr-FR"), words_per_cue=7)
    assert (
        "1\n00:00:00,000 --> 00:00:03,400\nBonjour le cache accélère chaque requête avec\n"
        in srt_text
    )
    assert "2\n00:00:03,400 --> 00:00:04,800\nprécision finale\n" in srt_text


# Verify components.py lazy manim loading and safe-zone scaling with fake mobjects.
def test_components_lazy_manim_builders_and_safe_zone_fitting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `components.py` lazy `manim` loading, error handling, and builder contracts.

    Args:
        monkeypatch: Pytest monkeypatch fixture for stubbing `importlib` and `manim`.
    """

    class _FakeMob:
        """Minimal fake Manim mobject recording scale/position/opacity mutations."""

        def __init__(self, **kwargs: Any) -> None:
            """Store initial geometry and keyword metadata.

            Args:
                **kwargs: Arbitrary mock mobject constructor parameters.
            """
            self.kwargs = kwargs
            self.width = float(kwargs.pop("_width", 20.0))
            self.height = float(kwargs.pop("_height", 2.0))
            self.pos = [0.0, 0.0, 0.0]
            self.opacity = 1.0

        def scale(self, factor: float) -> _FakeMob:
            """Scale tracked width and height uniformly.

            Args:
                factor: Uniform scale multiplier.

            Returns:
                Self for chained Manim calls.
            """
            self.width *= factor
            self.height *= factor
            return self

        def move_to(self, pos: list[float]) -> _FakeMob:
            """Record new center position.

            Args:
                pos: Target `[x, y, z]` coordinate list.

            Returns:
                Self for chained Manim calls.
            """
            self.pos = list(pos)
            return self

        def set_opacity(self, value: float) -> _FakeMob:
            """Record opacity assignment.

            Args:
                value: Target opacity in `[0.0, 1.0]`.

            Returns:
                Self for chained Manim calls.
            """
            self.opacity = value
            return self

        def arrange(self, *args: Any, **kwargs: Any) -> _FakeMob:
            """No-op group arrangement preserving mock dimensions.

            Args:
                *args: Positional layout arguments (ignored).
                **kwargs: Keyword layout arguments (ignored).

            Returns:
                Self for chained Manim calls.
            """
            del args, kwargs
            return self

        def get_right(self) -> list[float]:
            """Return right anchor coordinate.

            Returns:
                Three-element `[x, y, z]` right edge anchor.
            """
            return [self.pos[0] + self.width / 2.0, self.pos[1], 0.0]

        def get_left(self) -> list[float]:
            """Return left anchor coordinate.

            Returns:
                Three-element `[x, y, z]` left edge anchor.
            """
            return [self.pos[0] - self.width / 2.0, self.pos[1], 0.0]

    class _FakeGroup(_FakeMob):
        """Minimal fake Manim `Group` retaining child mobjects."""

        def __init__(self, *children: Any) -> None:
            """Capture children and set bounded aggregate geometry.

            Args:
                *children: Child mock mobjects placed inside the group.
            """
            super().__init__(_width=16.0, _height=4.0)
            self.children = children

    fake_manim = types.ModuleType("manim")
    fake_manim.DOWN = [0.0, -1.0, 0.0]  # type: ignore[attr-defined]
    fake_manim.Text = lambda *a, **kw: _FakeMob(text=a[0], **kw)  # type: ignore[attr-defined]
    fake_manim.Code = lambda **kw: _FakeMob(_width=8.0, _height=3.0, **kw)  # type: ignore[attr-defined]
    fake_manim.RoundedRectangle = lambda **kw: _FakeMob(_width=2.0, _height=1.0, **kw)  # type: ignore[attr-defined]
    fake_manim.Arrow = lambda *a, **kw: _FakeMob(_width=1.0, _height=0.2, **kw)  # type: ignore[attr-defined]
    fake_manim.MathTex = lambda expr, **kw: _FakeMob(expr=expr, _width=4.0, _height=0.8, **kw)  # type: ignore[attr-defined]
    fake_manim.Group = _FakeGroup  # type: ignore[attr-defined]

    # Missing manim package fails closed with RenderError only when builder runs.
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: (_ for _ in ()).throw(ImportError("no manim")) if name == "manim" else None,
    )
    layout = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)
    fr_profile = resolve_locale_font_profile("fr-FR")
    with pytest.raises(RenderError):
        safe_text("Bonjour", layout=layout, font_profile=fr_profile)

    # Exercise all 5 clean-room component builders against the fake manim module.
    monkeypatch.setitem(sys.modules, "manim", fake_manim)
    monkeypatch.setattr(importlib, "import_module", lambda name: fake_manim)

    txt = safe_text("Écrire du code", layout=layout, font_profile=fr_profile)
    assert txt.width <= layout.safe_width + 1e-6
    assert txt.kwargs["font"] == "Noto Sans"

    card = code_card("x = 1", layout=layout, font_profile=fr_profile)
    assert card.width <= layout.safe_width + 1e-6

    dag = architecture_dag(
        [("a", "Entrée"), ("b", "Sortie")], [("a", "b")], layout=layout, font_profile=fr_profile
    )
    assert dag.width <= layout.safe_width + 1e-6

    tex_grp = dim_and_reveal_tex(["a^2", "b^2"], active_index=1, layout=layout, dim_opacity=0.25)
    assert tex_grp.children[0].opacity == 0.25
    assert tex_grp.children[1].opacity == 1.0
    # Positional active_index + palette/font_profile parity sets ink color on light backdrops.
    light_tex = dim_and_reveal_tex(
        ["x + y", "z"],
        0,
        layout=layout,
        palette=EDITORIAL_LIGHT,
        font_profile=fr_profile,
    )
    assert light_tex.children[0].opacity == 1.0
    assert light_tex.children[0].kwargs["color"] == EDITORIAL_LIGHT.text_primary

    footer = attribution_footer("Source (CC-BY-4.0)", layout=layout, font_profile=fr_profile)
    assert footer.pos[1] - footer.height / 2.0 >= layout.y_min_safe - 1e-6


# Verify BeatClock.from_json_file, load_scene_workspace, and fail-closed rejections.
def test_beat_clock_from_json_and_load_scene_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `BeatClock.from_json_file` and `load_scene_workspace` contracts."""
    fr, en = tmp_path / "fr", tmp_path / "en"
    for root, loc, title in ((fr, "fr-FR", "Cache KV rapide"), (en, "en-US", "Fast KV Cache")):
        (root / "locales").mkdir(parents=True)
        (root / "alignment.json").write_text(_make_alignment(loc).model_dump_json())
        (root / "locales" / f"{loc}.json").write_text(
            json.dumps({"locale": loc, "strings": {"hook.title": title}})
        )
    # Valid, default cwd, missing, and corrupt alignment.json checks.
    assert BeatClock.from_json_file(fr / "alignment.json").locale == "fr-FR"
    monkeypatch.chdir(fr)
    assert BeatClock.from_json_file().total_duration == 5.0
    (tmp_path / "bad.json").write_text("{bad")
    for bad_path in (tmp_path / "missing.json", tmp_path / "bad.json"):
        with pytest.raises(AudioQaError):
            BeatClock.from_json_file(bad_path)
    # Explicit fr-FR + aspect aliases and locale=None master reuse on en-US.
    land, port = AspectProfile.LANDSCAPE_16X9, AspectProfile.PORTRAIT_9X16
    l1, c1, s1, f1 = load_scene_workspace(locale="fr-fr", aspect="LANDSCAPE_16X9", work_dir=fr)
    assert l1.aspect_profile == land and c1.locale == "fr-FR" and f1.font_family == "Noto Sans"
    assert s1.get("hook.title") == "Cache KV rapide"
    assert load_scene_workspace(aspect="9:16", work_dir=fr)[0].aspect_profile == port
    monkeypatch.chdir(en)
    l2, c2, s2, f2 = load_scene_workspace(aspect=" 16:9 ")
    assert l2.aspect_profile == land and c2.locale == s2.locale == f2.locale == "en-US"
    assert s2.get("hook.title") == "Fast KV Cache"
    assert load_scene_workspace(aspect="PORTRAIT_9X16", work_dir=en)[0].aspect_profile == port
    # Fail-closed rejections: traversal locale, invalid aspect, missing bundle/alignment.
    with pytest.raises(LocaleError):
        load_scene_workspace(locale="../etc", work_dir=fr)
    for bad_kw in ({"locale": "fr-FR", "aspect": "SQUARE"}, {"locale": "es-ES"}):
        with pytest.raises(RenderError):
            load_scene_workspace(work_dir=fr, **bad_kw)
    with pytest.raises(AudioQaError):
        load_scene_workspace(aspect="16:9", work_dir=tmp_path)


# Verify a realistic Manim Scene script using lucidia_manim_kit passes static_guard.
def test_realistic_manim_scene_passes_static_guard() -> None:
    """Verify realistic Manim `Scene` source using `lucidia_manim_kit` passes AST guard."""
    # Confirm validate_manim_source completes without raising StaticGuardError.
    validate_manim_source(
        "from manim import DOWN, FadeIn, Group, Scene\n"
        "from lucidia_manim_kit import (architecture_dag, attribution_footer, code_card,\n"
        "    dim_and_reveal_tex, load_scene_workspace, safe_text)\n"
        "class S(Scene):\n"
        "    def construct(self) -> None:\n"
        "        ly, ck, st, fp = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        t = safe_text(st.get('hook.title'), layout=ly, font_profile=fp)\n"
        "        c = code_card('x = 1', layout=ly, font_profile=fp)\n"
        "        d = architecture_dag([('a', st.get('k'))], [], layout=ly, font_profile=fp)\n"
        "        e = dim_and_reveal_tex(['a^2'], active_index=0, layout=ly)\n"
        "        f = attribution_footer('CC-BY-4.0', layout=ly, font_profile=fp)\n"
        "        self.play(FadeIn(Group(t, c, d, e).arrange(DOWN)), FadeIn(f))\n"
        "        self.wait(ck.spend(ck.at('cache')))\n"
        "        if ck.remaining() > 0.05: self.wait(ck.remaining())\n"
    )
    passed = True
    assert passed


# Geometry-accurate fake Manim stubs testing non-overlap, BeatStage, and telemetry hooks.
def _install_geo_manim(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Install a geometry-accurate stub `manim` module inside `sys.modules`."""

    class _GeoMob:
        """Fake Manim mobject accurately tracking center, dimensions, and group transforms."""

        def __init__(self, width: float = 1.6, height: float = 0.6, **kwargs: Any) -> None:
            self.width = float(width)
            self.height = float(height)
            self.pos = [0.0, 0.0, 0.0]
            self.opacity = 1.0
            self.kwargs = kwargs

        @property
        def animate(self) -> Any:
            """Return an animate proxy forwarding `.scale` to mutate geometry in place."""
            mob = self

            class _AnimProxy:
                def scale(self, factor: float) -> _GeoMob:
                    return mob.scale(factor)

            return _AnimProxy()

        def scale(self, factor: float) -> _GeoMob:
            self.width *= factor
            self.height *= factor
            return self

        def move_to(self, pos: list[float]) -> _GeoMob:
            self.pos = [float(pos[0]), float(pos[1]), float(pos[2]) if len(pos) > 2 else 0.0]
            return self

        def set_opacity(self, value: float) -> _GeoMob:
            self.opacity = float(value)
            return self

        def get_center(self) -> list[float]:
            return list(self.pos)

        def get_left(self) -> list[float]:
            return [self.pos[0] - self.width / 2.0, self.pos[1], 0.0]

        def get_right(self) -> list[float]:
            return [self.pos[0] + self.width / 2.0, self.pos[1], 0.0]

        def get_bottom(self) -> list[float]:
            return [self.pos[0], self.pos[1] - self.height / 2.0, 0.0]

        def get_top(self) -> list[float]:
            return [self.pos[0], self.pos[1] + self.height / 2.0, 0.0]

    class _GeoGroup(_GeoMob):
        """Composite `Group` tracking children bounds and propagating shifts/scales."""

        def __init__(self, *children: Any) -> None:
            self.children = list(children)
            super().__init__(width=1.0, height=0.5)
            self._recompute_bounds()

        def _recompute_bounds(self) -> None:
            if not self.children:
                return
            min_x = min(c.get_left()[0] for c in self.children)
            max_x = max(c.get_right()[0] for c in self.children)
            min_y = min(c.get_bottom()[1] for c in self.children)
            max_y = max(c.get_top()[1] for c in self.children)
            self.pos = [(min_x + max_x) / 2.0, (min_y + max_y) / 2.0, 0.0]
            self.width = max(0.01, max_x - min_x)
            self.height = max(0.01, max_y - min_y)

        def move_to(self, pos: list[float]) -> _GeoGroup:
            dx = float(pos[0]) - self.pos[0]
            dy = float(pos[1]) - self.pos[1]
            for ch in self.children:
                ch.move_to([ch.pos[0] + dx, ch.pos[1] + dy, 0.0])
            self._recompute_bounds()
            return self

        def scale(self, factor: float) -> _GeoGroup:
            cx, cy = self.pos[0], self.pos[1]
            for ch in self.children:
                ch.scale(factor)
                ch.move_to([cx + (ch.pos[0] - cx) * factor, cy + (ch.pos[1] - cy) * factor, 0.0])
            self._recompute_bounds()
            return self

    class _Text(_GeoMob):
        def __init__(self, text: str, **kwargs: Any) -> None:
            lines = text.splitlines() or [text]
            w = max(0.4, max(len(ln) for ln in lines) * 0.22)
            super().__init__(width=w, height=0.45 * len(lines), text=text, **kwargs)

    class _RoundedRectangle(_GeoMob):
        def __init__(self, **kwargs: Any) -> None:
            w = float(kwargs.pop("width", 2.0))
            h = float(kwargs.pop("height", 1.0))
            super().__init__(width=w, height=h, **kwargs)

    class _Arrow(_GeoMob):
        def __init__(self, start: list[float], end: list[float], **kwargs: Any) -> None:
            w = max(0.2, abs(float(end[0]) - float(start[0])))
            h = max(0.2, abs(float(end[1]) - float(start[1])))
            super().__init__(width=w, height=h, **kwargs)
            self.move_to([(start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0, 0.0])

    class _CurvedArrow(_Arrow):
        pass

    class _Line(_Arrow):
        pass

    class _Anim:
        def __init__(self, target: Any, *extra: Any, **kwargs: Any) -> None:
            self.target = target
            self.extra = extra
            self.kwargs = kwargs

    class _FadeIn(_Anim):
        pass

    class _FadeOut(_Anim):
        pass

    class _Transform(_Anim):
        pass

    # Align class names with Manim connector exclusion lists in telemetry.py.
    _Text.__name__ = "Text"
    _Arrow.__name__ = "Arrow"
    _CurvedArrow.__name__ = "CurvedArrow"
    _Line.__name__ = "Line"

    class _Scene:
        """Fake Manim `Scene` maintaining live `.mobjects`, `.renderer.time`, and hooks."""

        def __init__(self) -> None:
            self.mobjects: list[Any] = []
            self.foreground_mobjects: list[Any] = []
            self.camera = types.SimpleNamespace(background_color="#000000")
            self.renderer = types.SimpleNamespace(time=0.0)
            self.plays: list[Any] = []

        def add(self, *mobs: Any) -> None:
            for mob in mobs:
                if mob not in self.mobjects:
                    self.mobjects.append(mob)

        def remove(self, *mobs: Any) -> None:
            self.mobjects = [m for m in self.mobjects if m not in mobs]

        def play(self, *anims: Any, **kwargs: Any) -> None:
            dt = float(kwargs.get("run_time", 1.0))
            self.renderer.time += dt
            for anim in anims:
                if isinstance(anim, _FadeIn) and anim.target not in self.mobjects:
                    self.mobjects.append(anim.target)
                elif isinstance(anim, _FadeOut) and anim.target in self.mobjects:
                    self.mobjects.remove(anim.target)
            self.plays.append((anims, kwargs))

        def wait(self, duration: float = 1.0) -> None:
            self.renderer.time += float(duration)

        def tear_down(self) -> None:
            pass

    mod = types.ModuleType("manim")
    mod.DOWN = [0.0, -1.0, 0.0]  # type: ignore[attr-defined]
    mod.ORIGIN = [0.0, 0.0, 0.0]  # type: ignore[attr-defined]
    mod.Group = _GeoGroup  # type: ignore[attr-defined]
    mod.Text = _Text  # type: ignore[attr-defined]
    mod.RoundedRectangle = _RoundedRectangle  # type: ignore[attr-defined]
    mod.Arrow = _Arrow  # type: ignore[attr-defined]
    mod.CurvedArrow = _CurvedArrow  # type: ignore[attr-defined]
    mod.Line = _Line  # type: ignore[attr-defined]
    mod.FadeIn = _FadeIn  # type: ignore[attr-defined]
    mod.FadeOut = _FadeOut  # type: ignore[attr-defined]
    mod.Transform = _Transform  # type: ignore[attr-defined]
    mod.Scene = _Scene  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "manim", mod)
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: mod if name == "manim" else importlib.__import__(name),
    )
    return mod


# Verify DAG/cards never collide on 16:9 or 9:16 and curved edges exclude telemetry.
def test_architecture_dag_and_feature_cards_no_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify `architecture_dag` and `feature_cards` prevent overlap across 16:9 and 9:16."""
    mod = _install_geo_manim(monkeypatch)
    fr = resolve_locale_font_profile("en-US")

    # Exercise 3 wide-label nodes plus skip (0->2) and feedback (2->0) edges across aspects.
    for aspect in (AspectProfile.LANDSCAPE_16X9, AspectProfile.PORTRAIT_9X16):
        ly = CanvasLayout.for_aspect(aspect)
        scene = mod.Scene()
        dag = architecture_dag(
            [
                ("e1", "Event Jumping (Short-term)"),
                ("e2", "Virtual Clock Sync"),
                ("e3", "Targeted Log Pull"),
            ],
            [("e1", "e2"), ("e2", "e3"), ("e1", "e3"), ("e3", "e1")],
            layout=ly,
            font_profile=fr,
        )
        scene.add(dag)
        boxes = extract_scene_bounding_boxes(scene, ly)
        # Only the 3 node cards appear (4 Arrow/CurvedArrow connectors are excluded).
        assert len(boxes) == 3
        assert all(not box.clips_margin(ly.safe_margin) for box in boxes)
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                assert boxes[i].iou(boxes[j]) == 0.0
        curved = [c for c in dag.children if type(c).__name__ == "CurvedArrow"]
        assert len(curved) == 2 and all(c._lucidia_ignore_telemetry for c in curved)

    # Verify feature_cards prevents overlap for 2-column horizontal and 4-card portrait stacks.
    for aspect, cards in (
        (AspectProfile.LANDSCAPE_16X9, [("Week 1", "Baseline metric"), ("Week N", "Rolling sync")]),
        (
            AspectProfile.PORTRAIT_9X16,
            [("Step 1", "Read"), ("Step 2", "Plan"), ("Step 3", "Code"), ("Step 4", "Verify")],
        ),
    ):
        ly = CanvasLayout.for_aspect(aspect)
        scene = mod.Scene()
        scene.add(feature_cards(cards, layout=ly, font_profile=fr))
        boxes = extract_scene_bounding_boxes(scene, ly)
        assert len(boxes) == len(cards)
        assert all(not box.clips_margin(ly.safe_margin) for box in boxes)
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                assert boxes[i].iou(boxes[j]) == 0.0


# Verify BeatStage clearing, motion, offscreen clamping, and workspace telemetry hook restore.
def test_beat_stage_auto_clear_motion_and_telemetry_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `BeatStage` clears ghost mobjects, keeps footer, and flushes/restores hooks."""
    mod = _install_geo_manim(monkeypatch)
    orig_play, orig_wait, orig_td = mod.Scene.play, mod.Scene.wait, mod.Scene.tear_down

    # Prepare workspace so load_scene_workspace installs the Manim telemetry hook.
    (tmp_path / "locales").mkdir()
    (tmp_path / "alignment.json").write_text(_make_alignment("en-US").model_dump_json())
    (tmp_path / "locales" / "en-US.json").write_text(
        json.dumps({"locale": "en-US", "strings": {"b1": "Beat 1", "b2": "Beat 2"}})
    )
    ly, ck, st, fp = load_scene_workspace(aspect="16:9", work_dir=tmp_path)
    assert getattr(mod.Scene, "_lucidia_telemetry_hooked", False) is True

    scene = mod.Scene()
    stage = BeatStage(
        scene,
        layout=ly,
        font_profile=fp,
        attribution_text="CC-BY-4.0 Example",
        total_duration=ck.total_duration,
    )
    assert scene.camera.background_color == "#FAF7F2"

    # Present Beat 1 alongside a stray mobject and verify spotlight keeps scale exact 1.0x.
    stray = mod.Text("ghost overlay")
    scene.add(stray)
    c1 = feature_cards([("Week 1", "Single Grade")], layout=ly, font_profile=fp)
    stage.present(c1, header=st.get("b1"), enter_time=0.4)
    w_before = c1.width
    stage.spotlight(c1, duration=0.8, scale_factor=1.05)
    assert c1.width == pytest.approx(w_before, rel=1e-6)
    stage.hold(1.2)

    # Beat 2 must evict both c1 and stray ghost text while preserving persistent footer pill.
    c2 = feature_cards([("Week N", "Rolling Window")], layout=ly, font_profile=fp)
    stage.present(c2, header=st.get("b2"), enter_time=0.4)
    assert stray not in scene.mobjects and c1 not in scene.mobjects and c2 in scene.mobjects
    footer_labels = [
        b.label for b in extract_scene_bounding_boxes(scene, ly) if "footer" in b.label
    ]
    assert footer_labels == ["footer:CC-BY-4.0"]
    assert any(isinstance(anim, mod.Transform) for anims, _ in scene.plays for anim in anims)

    # Offscreen mobjects clamp safely into [0, 1] slivers without error; backdrops ignored.
    off_left = mod.Text("left offscreen").move_to([-25.0, 0.0, 0.0])
    off_right = mod.Text("right offscreen").move_to([25.0, 0.0, 0.0])
    backdrop = mod.RoundedRectangle(width=ly.frame_width, height=ly.frame_height)
    scene.add(off_left, off_right, backdrop)
    off_boxes = extract_scene_bounding_boxes(scene, ly)
    left_box = next(b for b in off_boxes if "left offscreen" in b.label)
    right_box = next(b for b in off_boxes if "right offscreen" in b.label)
    assert (left_box.x_min, left_box.x_max) == (0.0, 0.0001)
    assert (right_box.x_min, right_box.x_max) == (0.9999, 1.0)
    assert left_box.clips_margin(0.04) and right_box.clips_margin(0.04)
    assert all("RoundedRectangle" not in b.label for b in off_boxes)

    # Verify Gate A flags offscreen slivers by exact label without raising ValidationError.
    report = evaluate_gate_a(
        [FrameTelemetry(frame_index=0, timestamp_seconds=0.0, boxes=off_boxes, frame_hash="h0")],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert report.passed is False
    assert "text:left offscreen" in "\n".join(report.violations)
    assert "text:right offscreen" in "\n".join(report.violations)

    # Flush atomic JSON on tear_down and restore original Scene methods cleanly.
    scene.tear_down()
    assert mod.Scene.play is orig_play
    assert mod.Scene.wait is orig_wait
    assert mod.Scene.tear_down is orig_td
    assert getattr(mod.Scene, "_lucidia_telemetry_hooked", False) is False
    mob_json = json.loads((tmp_path / "mobject_telemetry.json").read_text(encoding="utf-8"))
    assert len(mob_json["snapshots"]) >= 3


# Verify Text glyph submobjects, Group.get_top footer anchor, and feature_cards lint hint.
def test_audit_text_submobjects_footer_get_top_and_feature_cards_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify leaf Text glyph submobjects merge, footer uses `get_top()`, and hint fires."""
    from src.adapters.agents.manim_coder.tools import check_scene_source
    from src.studio.models import VisualStyle

    mod = _install_geo_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    # 1. Untagged Group(RoundedRectangle, Text) where Text has nested glyph submobjects -> 1 card.
    glyph_text = mod.Text("Card Title")
    glyph_text.submobjects = [mod.RoundedRectangle(width=0.3, height=0.3)]
    untagged_card = mod.Group(mod.RoundedRectangle(width=4.0, height=1.4), glyph_text)
    scene1 = mod.Scene()
    scene1.add(untagged_card)
    boxes = extract_scene_bounding_boxes(scene1, ly)
    assert len(boxes) == 1
    assert boxes[0].label == "card:Card Title"

    # 2. Manim-like Group footer implementing get_top() without `.pos` pins progress bar via top.
    class _FooterStub:
        """Minimal footer stub exposing `get_top()` without any `.pos` attribute."""

        _lucidia_atomic_box = True
        _lucidia_label = "footer:CC-BY-4.0"

        def get_top(self) -> list[float]:
            """Return top anchor Y coordinate `-3.10` in Manim world coordinates."""
            return [0.0, -3.10, 0.0]

    footer_stub = _FooterStub()
    assert not hasattr(footer_stub, "pos")
    monkeypatch.setattr("lucidia_manim_kit.stage.attribution_footer", lambda *a, **kw: footer_stub)
    scene2 = mod.Scene()
    stage = BeatStage(scene2, layout=ly, font_profile=en, attribution_text="CC-BY-4.0")
    assert stage._bar_y == pytest.approx(-3.10 + 0.14, abs=1e-6)

    # 3. Invalid feature_cards kwarg surfaces `feature_cards` inside fix_hints.
    bad_src = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import feature_cards\n"
        "class S(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(feature_cards([('A', 'B')], bogus=1))\n"
    )
    res = check_scene_source(bad_src, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert res["ok"] is False
    assert any("feature_cards" in hint for hint in res["fix_hints"])


# Verify atomic Manim Groups raising AttributeError on opacity stay visible until children fade.
def test_atomic_group_opacity_attribute_error_and_faded_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure `Group.__getattr__` opacity errors never crash and faded children hide cards."""
    mod = _install_geo_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)

    class _ChildVMob:
        """Minimal child VMobject reporting explicit fill and stroke opacity."""

        def __init__(self, fill_op: float, stroke_op: float) -> None:
            self.pos = [0.0, 0.0, 0.0]
            self.width = 2.0
            self.height = 1.0
            self.fill_opacity = fill_op
            self.stroke_opacity = stroke_op

    class _ManimLikeGroup:
        """Atomic Group mimicking Manim CE `Group.__getattr__` raising `AttributeError`."""

        _lucidia_atomic_box = True
        _lucidia_label = "card:FadeTest"

        def __init__(self, children: list[Any]) -> None:
            self.submobjects = children
            self.pos = [0.0, 0.0, 0.0]
            self.width = 3.0
            self.height = 1.5

        def get_fill_opacity(self) -> float:
            """Raise `AttributeError` like Manim CE `Group.__getattr__`."""
            raise AttributeError("'Group' object has no attribute 'fill_opacity'")

        def get_stroke_opacity(self) -> float:
            """Raise `AttributeError` like Manim CE `Group.__getattr__`."""
            raise AttributeError("'Group' object has no attribute 'stroke_opacity'")

    # Visible child keeps the atomic card box emitted without crashing.
    scene_vis = mod.Scene()
    scene_vis.add(_ManimLikeGroup([_ChildVMob(0.9, 1.0)]))
    vis_boxes = extract_scene_bounding_boxes(scene_vis, ly)
    assert len(vis_boxes) == 1
    assert vis_boxes[0].label == "card:FadeTest"

    # All children faded to <= 0.02 hides the atomic card (FadeOut without scene.remove).
    scene_faded = mod.Scene()
    scene_faded.add(_ManimLikeGroup([_ChildVMob(0.0, 0.0), _ChildVMob(0.0, 0.01)]))
    assert extract_scene_bounding_boxes(scene_faded, ly) == ()


# Verify BeatClock beat-boundary API and code_card centering before framing.
def test_beat_clock_spans_and_code_card_centering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirm `BeatClock` beat helpers stay monotonic and `code_card` centers `Code`."""
    from src.studio.models import BeatSpan

    # 1. BeatClock raises on empty beat_spans and unknown beat_id, advances monotonically otherwise.
    empty_clk = BeatClock(AlignmentTrack(locale="en-US", words=(), total_duration_seconds=5.0))
    with pytest.raises(AudioQaError, match="no beat_spans"):
        empty_clk.beat_end("b1")

    clk = BeatClock(
        AlignmentTrack(
            locale="en-US",
            words=(),
            total_duration_seconds=10.0,
            beat_spans=(
                BeatSpan(beat_id="b1", start_seconds=0.0, end_seconds=4.0),
                BeatSpan(beat_id="b2", start_seconds=4.0, end_seconds=10.0),
            ),
        )
    )
    assert clk.beat_start("b1") == 0.0 and clk.beat_end("b1") == 4.0
    assert clk.spend_beat("b1") == 4.0
    assert clk.spend_remaining() == 6.0
    assert clk.cursor == 10.0
    with pytest.raises(AudioQaError, match="Unknown beat_id"):
        clk.spend_beat("missing")

    # 2. code_card recenters an off-center Manim Code mobject at ORIGIN before _framed_card.
    mod = _install_geo_manim(monkeypatch)
    seen_moves: list[list[float]] = []

    seen_code_kwargs: dict[str, Any] = {}

    class _OffCenterCode:
        """Minimal Manim Code stub starting off-center to verify centering & background_config."""

        def __init__(self, **kwargs: Any) -> None:
            seen_code_kwargs.update(kwargs)
            self.width = 4.0
            self.height = 1.5
            self.pos = [2.2, -1.3, 0.0]
            self.kwargs = kwargs

        def move_to(self, target: list[float]) -> _OffCenterCode:
            """Record target coordinates and update stub center."""
            seen_moves.append(list(target))
            self.pos = list(target)
            return self

        def get_left(self) -> list[float]:
            """Return left edge coordinates."""
            return [self.pos[0] - self.width / 2.0, self.pos[1], 0.0]

        def get_right(self) -> list[float]:
            """Return right edge coordinates."""
            return [self.pos[0] + self.width / 2.0, self.pos[1], 0.0]

        def get_top(self) -> list[float]:
            """Return top edge coordinates."""
            return [self.pos[0], self.pos[1] + self.height / 2.0, 0.0]

        def get_bottom(self) -> list[float]:
            """Return bottom edge coordinates."""
            return [self.pos[0], self.pos[1] - self.height / 2.0, 0.0]

    setattr(mod, "Code", _OffCenterCode)  # noqa: B010
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    card = code_card("print('hi')", layout=ly, font_profile=en)
    assert seen_moves == [[0.0, 0.0, 0.0]]
    assert seen_code_kwargs["formatter_style"] == "monokai"
    assert seen_code_kwargs["background"] == "rectangle"
    assert seen_code_kwargs["background_config"]["stroke_color"] == "#2563EB"
    assert len(card.children) == 1
    assert getattr(card, "_lucidia_atomic_box", False) is True
    assert getattr(card, "_lucidia_label", "") == "code_card"

    # 3. BeatStage.hold_until deducts present/clear_beat/renderer.time to match audio target.
    tscene = mod.Scene()
    recorded_runs: list[float] = []
    orig_play = tscene.play

    def _tracked_play(*anims: Any, run_time: float = 0.0, **kwargs: Any) -> None:
        recorded_runs.append(float(run_time))
        orig_play(*anims, run_time=run_time, **kwargs)

    tscene.play = _tracked_play
    stage = BeatStage(tscene, layout=ly, font_profile=en, total_duration=10.0)
    stage.present(mod.Text("Beat 1"), enter_time=0.4)
    # Simulate a mid-beat play pushing renderer time to 1.2s before hold_until(4.0).
    tscene.renderer.time = 1.2
    stage.hold_until(4.0)
    assert tscene.renderer.time == pytest.approx(4.0, abs=1e-6)
    assert recorded_runs[-1] == pytest.approx(2.8, abs=1e-6)


# Verify enclosed-frame collapse passes clean cards while preserving overlaps & overflow.
def test_framed_card_collapse_preserves_overlaps_and_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirm `_collapse_enclosing_frames` hides no real Gate A overlap or overflow."""
    from src.studio.pixel_qa import FrameTelemetry, evaluate_gate_a

    mod = _install_geo_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)

    def _gate_a(scene: Any) -> Any:
        boxes = extract_scene_bounding_boxes(scene, ly)
        frame = FrameTelemetry(frame_index=0, timestamp_seconds=0.5, boxes=boxes)
        return boxes, evaluate_gate_a(
            (frame,), scene_duration_seconds=1.0, alignment_duration_seconds=1.0
        )

    def _frame(w: float, h: float) -> Any:
        rect = mod.RoundedRectangle(width=w, height=h).move_to([0.0, 0.0, 0.0])
        # Match real Manim CE class name (`RoundedRectangle` vs `_RoundedRectangle` stub).
        rect.__class__ = type("RoundedRectangle", (rect.__class__,), {})
        return rect

    # (a) Clean card enclosing text + non-overlapping small vector Circle -> 1 card box, PASS.
    s_clean = mod.Scene()
    card = _frame(5.0, 2.2)
    label = mod.Text("Single-Turn Limitation").move_to([0.0, 0.3, 0.0])
    icon = mod.RoundedRectangle(width=0.3, height=0.3).move_to([0.0, -0.6, 0.0])
    icon.__class__ = type("Circle", (icon.__class__,), {})
    s_clean.add(card, label, icon)
    boxes_ok, rep_ok = _gate_a(s_clean)
    assert len(boxes_ok) == 1 and boxes_ok[0].label == "card:Single-Turn Limitation"
    assert rep_ok.passed is True

    # (b) Two overlapping texts inside frame (IoU > 0.15) -> NOT collapsed, FAIL.
    s_ov = mod.Scene()
    s_ov.add(
        _frame(5.0, 2.2),
        mod.Text("Alpha").move_to([0.0, 0.0, 0.0]),
        mod.Text("Beta").move_to([0.05, 0.0, 0.0]),
    )
    boxes_ov, rep_ov = _gate_a(s_ov)
    assert len(boxes_ov) == 3 and rep_ov.passed is False

    # (c) Text overflowing outside frame right edge -> NOT collapsed, FAIL.
    s_esc = mod.Scene()
    t_out = mod.Text("Overflowing Label")
    t_out.width = 4.0
    t_out.height = 1.2
    t_out.move_to([1.2, 0.0, 0.0])
    s_esc.add(_frame(3.0, 2.0), t_out)
    boxes_esc, rep_esc = _gate_a(s_esc)
    assert len(boxes_esc) == 2 and rep_esc.passed is False


# Verify attribution compaction, monokai code_card, Group blind spots, and divider telemetry.
def test_m26_2_attribution_compaction_group_blind_spots_and_dividers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify M26.2 attribution compaction, `Group` blind-spot checks, and `divider:*` boxes."""
    from lucidia_manim_kit.components import _compact_attribution_text

    # 1. Verbose URL/Source attributions compact cleanly while short labels remain intact.
    assert (
        _compact_attribution_text(
            "Source: Example Org (CC-BY-4.0) — https://developer.chrome.com/blog/how-we-built-it"
        )
        == "Example Org • CC-BY-4.0 • developer.chrome.com"
    )
    assert _compact_attribution_text("Source: Example Org (CC-BY-4.0)") == "Example Org • CC-BY-4.0"
    assert _compact_attribution_text("CC-BY-4.0") == "CC-BY-4.0"
    assert _compact_attribution_text("Source (CC-BY-4.0)") == "Source (CC-BY-4.0)"
    # Already-compacted bullet strings > 28 chars must stay idempotent without "• •".
    already_compact = "Example Org • CC-BY-4.0 • example.com"
    assert len(already_compact) > 28
    assert _compact_attribution_text(already_compact) == already_compact
    compacted = _compact_attribution_text(
        "Source: Example Org (CC-BY-4.0) — https://developer.chrome.com/blog/how-we-built-it"
    )
    assert _compact_attribution_text(compacted) == compacted
    assert "• •" not in _compact_attribution_text(
        "Source: Example Org • CC-BY-4.0 — https://example.com/post"
    )
    # Humanize snake_case source IDs with balanced or unbalanced parenthesized display names.
    assert (
        _compact_attribution_text(
            "Source: google_developers_blog (Google Developers Blog Attribution) "
            "— https://developers.googleblog.com/en/test (CC-BY-4.0)"
        )
        == "Google Developers Blog • CC-BY-4.0 • developers.googleblog.com"
    )
    assert (
        _compact_attribution_text(
            "google_developers_blog (Google Developers Blog Attribution "
            "— https://developers.googleblog.com/en/test"
        )
        == "Google Developers Blog • developers.googleblog.com"
    )
    assert (
        _compact_attribution_text(
            "Source: google_developers_blog — https://developers.googleblog.com/en/x (CC-BY-4.0)"
        )
        == "Google Developers Blog • CC-BY-4.0 • developers.googleblog.com"
    )

    mod = _install_geo_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    footer = attribution_footer(
        "Source: Example Org (CC-BY-4.0) — https://developer.chrome.com/blog/kv-cache",
        layout=ly,
        font_profile=en,
    )
    footer_texts = [ch for ch in footer.children if type(ch).__name__ == "Text"]
    assert [t.kwargs["text"] for t in footer_texts] == [
        "Lucidia Lab",
        "Source: Example Org • CC-BY-4.0 • developer.chrome.com",
    ]

    def _frame(w: float, h: float) -> Any:
        rect = mod.RoundedRectangle(width=w, height=h).move_to([0.0, 0.0, 0.0])
        rect.__class__ = type("RoundedRectangle", (rect.__class__,), {})
        return rect

    class _SliverLine:
        """Line stub with zero vertical thickness to test horizontal/vertical sliver clamping."""

        def __init__(self, w: float, h: float, pos: list[float], cls_name: str = "Line") -> None:
            self.width = w
            self.height = h
            self.pos = list(pos)
            self.opacity = 1.0
            self.__class__ = type(cls_name, (_SliverLine,), {})

        def get_left(self) -> list[float]:
            return [self.pos[0] - self.width / 2.0, self.pos[1], 0.0]

        def get_right(self) -> list[float]:
            return [self.pos[0] + self.width / 2.0, self.pos[1], 0.0]

        def get_bottom(self) -> list[float]:
            return [self.pos[0], self.pos[1] - self.height / 2.0, 0.0]

        def get_top(self) -> list[float]:
            return [self.pos[0], self.pos[1] + self.height / 2.0, 0.0]

        def move_to(self, pos: list[float]) -> _SliverLine:
            self.pos = [float(pos[0]), float(pos[1]), 0.0]
            return self

        def scale(self, factor: float) -> _SliverLine:
            self.width *= factor
            self.height *= factor
            return self

    # 2. Intra-Group center-inside-frame edge overflow -> NOT collapsed.
    t_wide = mod.Text("Wide Overflow").move_to([0.4, 0.0, 0.0])
    t_wide.width = 4.0
    t_wide.height = 0.6
    s_edge = mod.Scene()
    s_edge.add(mod.Group(_frame(3.0, 2.0), t_wide))
    edge_boxes = extract_scene_bounding_boxes(s_edge, ly)
    assert len(edge_boxes) == 2
    assert {b.label for b in edge_boxes} == {"RoundedRectangle", "text:Wide Overflow"}

    # 3. Intra-Group smaller text buried inside larger text (containment > 0.35) -> NOT collapsed.
    t_big = mod.Text("Big Background Header").move_to([0.0, 0.0, 0.0])
    t_big.width = 4.0
    t_big.height = 1.5
    t_small = mod.Text("Tiny").move_to([0.0, 0.0, 0.0])
    t_small.width = 0.6
    t_small.height = 0.3
    s_buried = mod.Scene()
    s_buried.add(mod.Group(_frame(5.0, 2.4), t_big, t_small))
    buried_boxes = extract_scene_bounding_boxes(s_buried, ly)
    assert len(buried_boxes) == 3
    assert any(b.label == "text:Tiny" for b in buried_boxes)

    # 4. Empty container frame is emitted directly without collapsing.
    s_empty = mod.Scene()
    s_empty.add(_frame(3.0, 1.8))
    empty_boxes = extract_scene_bounding_boxes(s_empty, ly)
    assert len(empty_boxes) == 1 and empty_boxes[0].label == "RoundedRectangle"

    # 5. Horizontal/vertical Line & DashedLine emit `divider:*`; ignored lines stay excluded.
    h_line = _SliverLine(4.0, 0.0, [0.0, 0.0, 0.0], "Line")
    v_dash = _SliverLine(0.0, 2.0, [2.0, 0.0, 0.0], "DashedLine")
    ignored = _SliverLine(3.0, 0.0, [0.0, -1.0, 0.0], "Line")
    ignored._lucidia_ignore_telemetry = True  # type: ignore[attr-defined]
    s_lines = mod.Scene()
    s_lines.add(h_line, v_dash, ignored)
    line_boxes = extract_scene_bounding_boxes(s_lines, ly)
    assert [b.label for b in line_boxes] == ["divider:Line", "divider:DashedLine"]

    # 6. Divider crossing text inside Group blocks collapse; clean separator stays unswallowed.
    t_cross = mod.Text("Crossed Label").move_to([0.0, 0.0, 0.0])
    t_cross.width = 2.4
    t_cross.height = 0.6
    s_hit = mod.Scene()
    s_hit.add(mod.Group(_frame(4.0, 2.0), t_cross, _SliverLine(3.0, 0.0, [0.0, 0.0, 0.0])))
    hit_boxes = extract_scene_bounding_boxes(s_hit, ly)
    assert {b.label for b in hit_boxes} == {
        "RoundedRectangle",
        "text:Crossed Label",
        "divider:Line",
    }

    t_top = mod.Text("Clean Header").move_to([0.0, 0.45, 0.0])
    t_top.width = 2.4
    t_top.height = 0.4
    sep = _SliverLine(3.0, 0.0, [0.0, -0.3, 0.0], "Line")
    s_sep = mod.Scene()
    s_sep.add(_frame(4.0, 2.0), t_top, sep)
    sep_boxes = extract_scene_bounding_boxes(s_sep, ly)
    assert {b.label for b in sep_boxes} == {"card:Clean Header", "divider:Line"}


# Verify punctuation-aware and char-bounded SRT cues from lucidia_manim_kit.captions.
def test_punctuation_aware_and_char_bounded_srt_captions() -> None:
    """Verify `srt_from_alignment` splits on punctuation, commas >= 3, and max_chars."""
    from lucidia_manim_kit.captions import srt_from_alignment as captions_srt

    assert captions_srt is srt_from_alignment

    # 1. Terminal punctuation and comma >= 3 words flush cleanly; early comma stays buffered.
    punct_words = (
        WordTiming(word="Hi,", start=0.0, end=0.3),
        WordTiming(word="watch", start=0.3, end=0.6),
        WordTiming(word="this.", start=0.6, end=1.0),
        WordTiming(word="First,", start=1.0, end=1.3),
        WordTiming(word="check", start=1.3, end=1.6),
        WordTiming(word="the", start=1.6, end=1.9),
        WordTiming(word="cache,", start=1.9, end=2.3),
        WordTiming(word="then", start=2.3, end=2.6),
        WordTiming(word="run!", start=2.6, end=3.0),
    )
    punct_track = AlignmentTrack(locale="en-US", words=punct_words, total_duration_seconds=3.0)
    punct_srt = srt_from_alignment(punct_track, words_per_cue=7, max_chars_per_cue=56)
    assert punct_srt == (
        "1\n00:00:00,000 --> 00:00:01,000\nHi, watch this.\n\n"
        "2\n00:00:01,000 --> 00:00:02,300\nFirst, check the cache,\n\n"
        "3\n00:00:02,300 --> 00:00:03,000\nthen run!\n"
    )

    # 2. Arabic/Hindi punctuation breaks and max_chars_per_cue cap without splitting words.
    char_words = (
        WordTiming(word="Architecture", start=0.0, end=0.5),
        WordTiming(word="overview", start=0.5, end=1.0),
        WordTiming(word="demonstration", start=1.0, end=1.5),
        WordTiming(word="مرحبا،", start=1.5, end=2.0),
        WordTiming(word="كيف؟", start=2.0, end=2.5),
        WordTiming(word="नमस्ते।", start=2.5, end=3.0),
    )
    char_track = AlignmentTrack(locale="ar-MA", words=char_words, total_duration_seconds=3.0)
    char_srt = srt_from_alignment(char_track, words_per_cue=7, max_chars_per_cue=22)
    cues = [block.splitlines()[2] for block in char_srt.strip().split("\n\n")]
    assert cues == ["Architecture overview", "demonstration مرحبا،", "كيف؟", "नमस्ते।"]

    # 3. Invalid max_chars_per_cue fails closed with ValueError.
    with pytest.raises(ValueError, match="max_chars_per_cue"):
        srt_from_alignment(punct_track, max_chars_per_cue=0)
    with pytest.raises(ValueError, match="max_chars_per_cue"):
        srt_from_alignment(punct_track, max_chars_per_cue=True)


# Install extended Manim stubs supporting MovingCameraScene, MarkupText, VDict, and Create/Write.
def _install_camera_manim(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Install geometry-accurate `MovingCameraScene` and rich-component Manim stubs."""
    mod = _install_geo_manim(monkeypatch)
    base_mob = mod.Text("x").__class__.__mro__[1]
    base_group = mod.Group
    base_scene = mod.Scene
    base_anim = mod.FadeIn(None).__class__.__mro__[1]

    class _ChainAnim:
        def __init__(self, mob: Any) -> None:
            self._mob = mob

        def scale(self, factor: float) -> _ChainAnim:
            self._mob.scale(factor)
            return self

        def move_to(self, pos: list[float]) -> _ChainAnim:
            self._mob.move_to(pos)
            return self

    # Upgrade _GeoMob.animate so `.scale(...).move_to(...)` chains work seamlessly.
    base_mob.animate = property(lambda self: _ChainAnim(self))

    class _Code(base_mob):  # type: ignore[misc,valid-type]
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(width=4.0, height=1.5, **kwargs)

    class _MarkupText(base_mob):  # type: ignore[misc,valid-type]
        def __init__(self, text: str, **kwargs: Any) -> None:
            w = max(0.6, len(text) * 0.14)
            super().__init__(width=w, height=0.45, text=text, **kwargs)

    class _Circle(base_mob):  # type: ignore[misc,valid-type]
        def __init__(self, radius: float = 0.2, **kwargs: Any) -> None:
            super().__init__(width=radius * 2.0, height=radius * 2.0, **kwargs)

    class _Rectangle(base_mob):  # type: ignore[misc,valid-type]
        def __init__(self, width: float = 1.0, height: float = 0.5, **kwargs: Any) -> None:
            super().__init__(width=width, height=height, **kwargs)

    class _VGroup(base_group):  # type: ignore[misc,valid-type]
        pass

    class _VDict(base_group):  # type: ignore[misc,valid-type]
        def __init__(self, mapping: dict[str, Any] | None = None) -> None:
            self.submob_dict = dict(mapping or {})
            super().__init__(*self.submob_dict.values())

        def __getitem__(self, key: str) -> Any:
            return self.submob_dict[key]

    class _Create(base_anim):  # type: ignore[misc,valid-type]
        def __init__(self, target: Any, *extra: Any, **kwargs: Any) -> None:
            if type(target).__name__ == "Group":
                raise TypeError("Create(Group(...)) is unsupported in Manim CE.")
            super().__init__(target, *extra, **kwargs)

    class _Write(base_anim):  # type: ignore[misc,valid-type]
        def __init__(self, target: Any, *extra: Any, **kwargs: Any) -> None:
            if type(target).__name__ == "Group":
                raise TypeError("Write(Group(...)) is unsupported in Manim CE.")
            super().__init__(target, *extra, **kwargs)

    class _LaggedStart(base_anim):  # type: ignore[misc,valid-type]
        def __init__(self, *anims: Any, **kwargs: Any) -> None:
            self.animations = anims
            super().__init__(anims[0].target if anims else None, **kwargs)

    class _MovingCameraScene(base_scene):  # type: ignore[misc,valid-type]
        def __init__(self, layout: CanvasLayout) -> None:
            super().__init__()
            frame = _Rectangle(width=layout.frame_width, height=layout.frame_height)
            self.camera = types.SimpleNamespace(background_color="#000000", frame=frame)

        def add_foreground_mobjects(self, *mobs: Any) -> None:
            for mob in mobs:
                if mob not in self.foreground_mobjects:
                    self.foreground_mobjects.append(mob)

        def play(self, *anims: Any, **kwargs: Any) -> None:
            dt = float(kwargs.get("run_time", 1.0))
            self.renderer.time += dt

            def _apply_anim(anim: Any) -> None:
                if isinstance(anim, _LaggedStart):
                    for sub in anim.animations:
                        _apply_anim(sub)
                elif isinstance(anim, (_Create, _Write, mod.FadeIn)):
                    if anim.target is not None and anim.target not in self.mobjects:
                        self.mobjects.append(anim.target)
                elif isinstance(anim, mod.FadeOut) and anim.target in self.mobjects:
                    self.mobjects.remove(anim.target)

            for anim in anims:
                _apply_anim(anim)
            self.plays.append((anims, kwargs))

    _Code.__name__ = "Code"
    _MarkupText.__name__ = "MarkupText"
    _Circle.__name__ = "Circle"
    _Rectangle.__name__ = "Rectangle"
    _VGroup.__name__ = "VGroup"
    _VDict.__name__ = "VDict"
    _Create.__name__ = "Create"
    _Write.__name__ = "Write"
    _LaggedStart.__name__ = "LaggedStart"
    mod.RoundedRectangle.__name__ = "RoundedRectangle"
    mod.Code = _Code  # type: ignore[attr-defined]
    mod.MarkupText = _MarkupText  # type: ignore[attr-defined]
    mod.Circle = _Circle  # type: ignore[attr-defined]
    mod.Rectangle = _Rectangle  # type: ignore[attr-defined]
    mod.VGroup = _VGroup  # type: ignore[attr-defined]
    mod.VDict = _VDict  # type: ignore[attr-defined]
    mod.Create = _Create  # type: ignore[attr-defined]
    mod.Write = _Write  # type: ignore[attr-defined]
    mod.LaggedStart = _LaggedStart  # type: ignore[attr-defined]
    mod.MovingCameraScene = _MovingCameraScene  # type: ignore[attr-defined]
    return mod


# Verify palettes, clean-room Lucide glyphs, and zero top-level manim imports.
def test_m28_1_palettes_lucide_icons_and_lazy_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify `EDITORIAL_LIGHT`, `STUDIO_DARK`, `resolve_palette`, and `lucide_icon`."""
    # Ensure new kit modules contain zero top-level or module-level manim imports.
    for fname in ("palettes.py", "camera_stage.py", "diagrams.py"):
        tree = ast.parse((_KIT_DIR / fname).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "manim" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "manim"

    assert isinstance(EDITORIAL_LIGHT, LucidiaPalette)
    assert EDITORIAL_LIGHT.background == "#FAF7F2"
    assert EDITORIAL_LIGHT.text_primary == "#1E293B"
    assert EDITORIAL_LIGHT.accent_primary == "#2563EB"
    assert EDITORIAL_LIGHT.code_formatter_style == "monokai"
    assert STUDIO_DARK.background == "#0B1120"
    assert resolve_palette(None) is EDITORIAL_LIGHT
    assert resolve_palette("light") is EDITORIAL_LIGHT
    assert resolve_palette("editorial_light") is EDITORIAL_LIGHT
    assert resolve_palette("dark") is STUDIO_DARK
    assert resolve_palette(EDITORIAL_LIGHT) is EDITORIAL_LIGHT
    assert EDITORIAL_LIGHT.accent_1 == EDITORIAL_LIGHT.accent_primary
    assert EDITORIAL_LIGHT.accent_2 == EDITORIAL_LIGHT.accent_secondary
    assert EDITORIAL_LIGHT["accent_1"] == EDITORIAL_LIGHT.accent_primary
    assert EDITORIAL_LIGHT["accent_2"] == EDITORIAL_LIGHT.accent_secondary
    with pytest.raises(RenderError, match="Unknown palette"):
        resolve_palette("neon")

    mod = _install_camera_manim(monkeypatch)
    icon_names = ("cpu", "database", "arrow_right", "check", "alert", "clock", "layers", "code")
    scene = mod.Scene()
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    for idx, name in enumerate(icon_names):
        icon = lucide_icon(name, color=EDITORIAL_LIGHT.accent_primary, size=0.40)
        assert getattr(icon, "_lucidia_atomic_box", False) is True
        assert getattr(icon, "_lucidia_label", "") == f"icon:{name}"
        assert max(icon.width, icon.height) == pytest.approx(0.40, abs=1e-4)
        icon.move_to([-4.0 + idx * 1.1, 0.0, 0.0])
        scene.add(icon)
    boxes = extract_scene_bounding_boxes(scene, ly)
    assert len(boxes) == len(icon_names)
    assert {b.label for b in boxes} == {f"icon:{n}" for n in icon_names}

    with pytest.raises(ValueError, match="size"):
        lucide_icon("cpu", size=0.0)
    with pytest.raises(RenderError, match="Unknown Lucide icon"):
        lucide_icon("rocket")


# Verify 2D feature_cards grid, palette builders, markup_highlight, and callout_pointer.
def test_m28_1_2d_feature_cards_markup_highlight_and_callout_pointer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 2D `feature_cards`, `EDITORIAL_LIGHT` styling, `markup_highlight`, and callouts."""
    mod = _install_camera_manim(monkeypatch)
    ly_16 = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    ly_9 = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)
    en = resolve_locale_font_profile("en-US")

    # 1. 4 cards in 16:9 default to a 2x2 grid with zero pairwise overlap and light styling.
    cards_4 = [("One", "First"), ("Two", "Second"), ("Three", "Third"), ("Four", "Fourth")]
    grid = feature_cards(cards_4, layout=ly_16, font_profile=en, palette="light")
    scene = mod.Scene()
    scene.add(grid)
    boxes = extract_scene_bounding_boxes(scene, ly_16)
    assert len(boxes) == 4
    assert all(not b.clips_margin(ly_16.safe_margin) for b in boxes)
    for i in range(4):
        for j in range(i + 1, 4):
            assert boxes[i].iou(boxes[j]) == 0.0
    # Verify 2x2 arrangement has distinct top/bottom rows and left/right columns.
    ys = sorted({round(b.y_min, 2) for b in boxes})
    xs = sorted({round(b.x_min, 2) for b in boxes})
    assert len(ys) == 2 and len(xs) == 2
    assert grid.children[0].children[0].kwargs["stroke_color"] == EDITORIAL_LIGHT.accent_primary
    assert grid.children[0].children[0].kwargs["fill_color"] == EDITORIAL_LIGHT.surface

    # Explicit cols=3 and 9:16 single-column fallback stay overlap-free.
    scene_p = mod.Scene()
    scene_p.add(feature_cards(cards_4, layout=ly_9, font_profile=en, cols=None))
    p_boxes = extract_scene_bounding_boxes(scene_p, ly_9)
    assert len(p_boxes) == 4
    assert all(not b.clips_margin(ly_9.safe_margin) for b in p_boxes)

    # Palette-enabled code_card, architecture_dag, safe_text, and attribution_footer.
    dag = architecture_dag(
        [("a", "In"), ("b", "Out")], [("a", "b")], layout=ly_16, font_profile=en, palette="light"
    )
    assert dag.children[0].children[0].kwargs["fill_color"] == EDITORIAL_LIGHT.surface_alt
    cc = code_card("x = 1", layout=ly_16, font_profile=en, palette=EDITORIAL_LIGHT)
    cfg = cc.children[0].kwargs["background_config"]
    assert cfg["stroke_color"] == EDITORIAL_LIGHT.accent_primary
    stxt = safe_text("Hello", layout=ly_16, font_profile=en, palette="light")
    assert stxt.kwargs["color"] == EDITORIAL_LIGHT.text_primary

    # 2. markup_highlight resolves role colors, escapes bare `&`, and rejects malformed XML.
    mk = markup_highlight(
        'Fast & <span foreground="accent_primary">clean</span> '
        '<span foreground="warning">alert</span>',
        layout=ly_16,
        font_profile=en,
        palette=EDITORIAL_LIGHT,
    )
    assert EDITORIAL_LIGHT.accent_primary in mk.kwargs["text"]
    assert EDITORIAL_LIGHT.accent_warning in mk.kwargs["text"]
    assert "&amp;" in mk.kwargs["text"]
    assert mk.kwargs["color"] == EDITORIAL_LIGHT.text_primary
    with pytest.raises(RenderError, match="Invalid Pango XML"):
        markup_highlight("<span>unclosed", layout=ly_16, font_profile=en)

    # 3. callout_pointer clamps pills inside CanvasLayout and ignores arrow telemetry.
    edge_target = mod.RoundedRectangle(width=2.0, height=1.0).move_to([6.2, 3.2, 0.0])
    for direction in ("up", "down", "left", "right"):
        cp = callout_pointer(
            edge_target,
            "Hot path",
            layout=ly_16,
            font_profile=en,
            direction=direction,
            palette=EDITORIAL_LIGHT,
        )
        pill, arrow = cp.children
        assert getattr(pill, "_lucidia_atomic_box", False) is True
        assert getattr(arrow, "_lucidia_ignore_telemetry", False) is True
        sc = mod.Scene()
        sc.add(cp)
        cboxes = extract_scene_bounding_boxes(sc, ly_16)
        assert len(cboxes) == 1
        assert cboxes[0].label == "callout:Hot path"
        assert not cboxes[0].clips_margin(ly_16.safe_margin)


# Verify BeatStage monotonicity, CameraStage methods, HUD pinning, and zoomed telemetry.
def test_m28_1_camera_stage_and_zoomed_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify monotonic progress bar, `CameraStage` framing/sync, and zoomed telemetry."""
    mod = _install_camera_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    align = _make_alignment("en-US")

    # 1. BeatStage enforces strictly monotonic _max_progress_frac and EDITORIAL_LIGHT palette.
    plain_scene = mod.Scene()
    bstage = BeatStage(
        plain_scene, layout=ly, font_profile=en, total_duration=4.0, palette=EDITORIAL_LIGHT
    )
    assert plain_scene.camera.background_color == "#FAF7F2"
    bstage.hold(2.0)
    peak_frac = bstage._max_progress_frac
    assert peak_frac >= 0.5
    bstage.hold(0.5, total_duration=200.0)
    assert bstage._max_progress_frac == peak_frac

    # 2. CameraStage pins HUD to MovingCameraScene and drives focus_zoom + restore.
    mscene = mod.MovingCameraScene(ly)
    # Mirror real Manim CE MovingCameraScene where camera.frame lives inside scene.mobjects.
    mscene.camera.frame.__class__ = type("ScreenRectangle", (mscene.camera.frame.__class__,), {})
    mscene.mobjects.append(mscene.camera.frame)
    cstage = CameraStage(
        mscene,
        layout=ly,
        font_profile=en,
        attribution_text="CC-BY-4.0 Example",
        total_duration=align.total_duration_seconds,
        palette="light",
    )
    assert getattr(cstage._footer_mob, "_lucidia_camera_hud", False) is True
    assert cstage._footer_mob in mscene.foreground_mobjects

    node_a = mod.RoundedRectangle(width=2.0, height=1.2).move_to([-3.2, 0.8, 0.0])
    node_b = mod.RoundedRectangle(width=2.0, height=1.2).move_to([3.5, 0.8, 0.0])
    cstage.present(mod.Group(node_a, node_b), enter_time=0.3)

    # Zoom onto node_a without restoring first to verify zoomed telemetry & R1 camera.frame skip.
    expected_x = node_a.get_center()[0]
    cstage.focus_zoom(node_a, scale_factor=0.5, duration=0.4, hold_duration=0.2, restore=False)
    assert mscene.camera.frame.get_center()[0] == pytest.approx(expected_x, abs=1e-4)
    assert mscene.camera.frame.width == pytest.approx(ly.frame_width * 0.5, abs=1e-4)
    zoom_boxes = extract_scene_bounding_boxes(mscene, ly)
    # Shrunk camera.frame (< 0.85 * frame_width) emits zero ScreenRectangle boxes.
    assert not any(b.label == "ScreenRectangle" for b in zoom_boxes)
    # node_b at +3.5 is completely outside zoomed viewport [-6.75, 0.35], so skipped!
    assert len([b for b in zoom_boxes if b.label == "RoundedRectangle"]) == 1
    footer_zoom = next(b for b in zoom_boxes if b.label == "footer:CC-BY-4.0")
    assert not footer_zoom.clips_margin(ly.safe_margin)

    # R1 Gate A pass check: MovingCameraScene with camera.frame in mobjects & focus_zoom(<0.85).
    r1_scene = mod.MovingCameraScene(ly)
    r1_scene.camera.frame.__class__ = type(
        "ScreenRectangle", (r1_scene.camera.frame.__class__,), {}
    )
    r1_scene.mobjects.append(r1_scene.camera.frame)
    r1_stage = CameraStage(
        r1_scene, layout=ly, font_profile=en, attribution_text="CC-BY-4.0 Example"
    )
    r1_cards = feature_cards([("Focus", "Target card")], layout=ly, font_profile=en)
    r1_stage.present(r1_cards, enter_time=0.2)
    r1_stage.focus_zoom(r1_cards, scale_factor=0.5, duration=0.4, restore=False)
    r1_boxes = extract_scene_bounding_boxes(r1_scene, ly)
    assert not any(b.label == "ScreenRectangle" for b in r1_boxes)
    r1_frame = FrameTelemetry(frame_index=0, timestamp_seconds=0.5, boxes=r1_boxes, frame_hash="r1")
    assert (
        evaluate_gate_a(
            (r1_frame,),
            scene_duration_seconds=1.0,
            alignment_duration_seconds=1.0,
        ).passed
        is True
    )

    # Invisible/unstroked small ScreenRectangle is also skipped via R1 defense-in-depth.
    inv_scene = mod.Scene()
    inv_rect = mod.Rectangle(width=2.0, height=1.2)
    inv_rect.__class__ = type("ScreenRectangle", (inv_rect.__class__,), {})
    inv_rect.stroke_width = 0.0
    inv_rect.fill_opacity = 0.0
    inv_scene.add(inv_rect)
    assert extract_scene_bounding_boxes(inv_scene, ly) == ()

    # Verify standalone screen-pinned HUD (_lucidia_hud_world_locked=False) never false-clips.
    hud_scene = mod.MovingCameraScene(ly)
    hud_scene.camera.frame.scale(0.5).move_to([3.0, 2.0, 0.0])
    screen_hud = mod.Text("Pinned HUD").move_to([0.0, -3.40, 0.0])
    screen_hud._lucidia_camera_hud = True
    hud_scene.add(screen_hud)
    hud_boxes = extract_scene_bounding_boxes(hud_scene, ly)
    assert len(hud_boxes) == 1 and not hud_boxes[0].clips_margin(ly.safe_margin)

    # Restoring zoom returns camera.frame cleanly to origin & full width.
    cstage.focus_zoom(node_a, scale_factor=0.5, duration=0.4, restore=True)
    assert mscene.camera.frame.get_center()[0] == pytest.approx(0.0, abs=1e-4)
    assert mscene.camera.frame.width == pytest.approx(ly.frame_width, abs=1e-4)

    # 3. step_reveal syncs via alignment word cues & avoids Create(Group) TypeError.
    t1, t2 = mod.Text("Step A"), mod.Group(mod.RoundedRectangle(width=1.5, height=0.8))
    cstage.step_reveal(
        [t1, t2], [align.at_word("requête"), align.at_word("finale")], reveal_style="create"
    )
    assert cstage._elapsed >= align.at_word("finale")

    # 4. dock_and_zoom separates primary and detail cleanly for left and top docking.
    for side in ("left", "top"):
        p_mob = mod.RoundedRectangle(width=5.0, height=3.0)
        d_mob = mod.RoundedRectangle(width=5.0, height=3.0)
        cstage.present(p_mob, enter_time=0.2)
        cstage.dock_and_zoom(p_mob, d_mob, dock_side=side, dock_scale=0.5)
        dboxes = [
            b for b in extract_scene_bounding_boxes(mscene, ly) if b.label == "RoundedRectangle"
        ]
        assert len(dboxes) == 2 and dboxes[0].iou(dboxes[1]) == 0.0
        assert all(not b.clips_margin(ly.safe_margin) for b in dboxes)

    # 5. reveal_vdict_part reveals named VDict child and fails closed on missing key.
    vd = mod.VDict({"head": mod.Text("Header"), "body": mod.Text("Detail")})
    cstage.reveal_vdict_part(vd, "head", anim="write")
    assert vd["head"] in mscene.mobjects
    with pytest.raises(RenderError, match="Unknown VDict"):
        cstage.reveal_vdict_part(vd, "missing")

    # 6. Plain Scene focus_zoom falls back safely to BeatStage.spotlight.
    cstage_plain = CameraStage(plain_scene, layout=ly, font_profile=en)
    box_plain = mod.RoundedRectangle(width=2.0, height=1.0)
    cstage_plain.focus_zoom(box_plain, duration=0.4)
    assert box_plain.width == pytest.approx(2.0, abs=1e-6)


# Verify R4 BeatStage header separation and R6 progressive CameraStage.present().
def test_phase2b_beat_header_band_and_progressive_camera_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `BeatStage` `y_max_safe - 0.26` header band and progressive `CameraStage`."""
    mod = _install_camera_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    # R4: BeatStage header sits below y_max_safe - 0.26, clear of top-left drawtext badge.
    plain_scene = mod.Scene()
    bstage = BeatStage(plain_scene, layout=ly, font_profile=en, total_duration=6.0)
    bstage.present(mod.RoundedRectangle(width=2.0, height=1.0), header="Intro Title")
    hdr_mob = next(
        m
        for m in plain_scene.mobjects
        if type(m).__name__ == "Text" and m.kwargs.get("text") == "Intro Title"
    )
    assert hdr_mob.get_top()[1] <= ly.y_max_safe - 0.26 + 1e-6

    # R6: architecture_dag (nodes + edges) animates nodes then edges via LaggedStart.
    mscene = mod.MovingCameraScene(ly)
    cstage = CameraStage(mscene, layout=ly, font_profile=en, total_duration=10.0)
    dag = architecture_dag(
        [("n1", "Ingest"), ("n2", "Encode"), ("n3", "Serve")],
        [("n1", "n2"), ("n2", "n3")],
        layout=ly,
        font_profile=en,
    )
    assert len(getattr(dag, "_lucidia_dag_nodes", ())) == 3
    assert len(getattr(dag, "_lucidia_dag_edges", ())) == 2
    mscene.plays.clear()
    t0 = cstage._elapsed
    cstage.present(dag, header="Pipeline", enter_time=0.4)
    assert any(isinstance(a, mod.LaggedStart) for anims, _ in mscene.plays for a in anims)
    assert any(
        isinstance(sub, mod.Create)
        for anims, _ in mscene.plays
        for a in anims
        if isinstance(a, mod.LaggedStart)
        for sub in a.animations
    )
    assert cstage._elapsed > t0 + 0.4

    # R6: Edge-less multi-node DAG animates nodes progressively without crashing on empty edges.
    dag_no_edges = architecture_dag([("a", "Left"), ("b", "Right")], [], layout=ly, font_profile=en)
    mscene.plays.clear()
    cstage.present(dag_no_edges, enter_time=0.4)
    assert any(isinstance(a, mod.LaggedStart) for anims, _ in mscene.plays for a in anims)

    # R6: feature_cards progressive reveal (default LaggedStart and word-timed cue_times).
    cards = feature_cards(
        [("One", "First"), ("Two", "Second"), ("Three", "Third")],
        layout=ly,
        font_profile=en,
    )
    assert len(getattr(cards, "_lucidia_progressive_parts", ())) == 3
    mscene.plays.clear()
    cstage.present(cards, header="Cards", enter_time=0.4)
    assert any(isinstance(a, mod.LaggedStart) for anims, _ in mscene.plays for a in anims)

    # Word-timed cue_times reveals parts sequentially; mismatched length raises RenderError.
    cards_timed = feature_cards([("A", "Alpha"), ("B", "Beta")], layout=ly, font_profile=en)
    t_before_cues = cstage._elapsed
    cstage.present(
        cards_timed, header="Timed", cue_times=[t_before_cues + 0.5, t_before_cues + 1.0]
    )
    assert cstage._elapsed >= t_before_cues + 1.0
    with pytest.raises(RenderError):
        cstage.present(cards_timed, cue_times=[1.0])
    with pytest.raises(RenderError):
        cstage.present(dag, cue_times=[1.0, 2.0])

    # R6: Untagged composite Group animates progressively; progressive=False uses single FadeIn.
    grp = mod.Group(mod.Text("Left"), mod.Text("Right"))
    mscene.plays.clear()
    cstage.present(grp, enter_time=0.4)
    assert any(isinstance(a, mod.LaggedStart) for anims, _ in mscene.plays for a in anims)

    mscene.plays.clear()
    cstage.present(grp, enter_time=0.4, progressive=False)
    assert not any(isinstance(a, mod.LaggedStart) for anims, _ in mscene.plays for a in anims)
    assert any(isinstance(a, mod.FadeIn) for anims, _ in mscene.plays for a in anims)


# Verify Gate 2 Shard 1 regressions: leaf Text/MarkupText glyphs, dock/spotlight, seen_ids dedup.
def test_phase2b_leaf_text_submobjects_dock_spotlight_and_seen_ids_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify leaf text glyph `.submobjects` stay unsplit, dock/spotlight keep header, and dedup."""
    mod = _install_camera_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    # 1. Text & MarkupText with glyph submobjects (len >= 2) must NOT split via LaggedStart.
    for text_mob in (
        mod.Text("Leaf Headline"),
        mod.MarkupText("Leaf Markup"),
    ):
        text_mob.submobjects = [
            mod.RoundedRectangle(width=0.2, height=0.2),
            mod.RoundedRectangle(width=0.2, height=0.2),
        ]
        t_scene = mod.MovingCameraScene(ly)
        t_stage = CameraStage(t_scene, layout=ly, font_profile=en, total_duration=6.0)
        t_scene.plays.clear()
        t_stage.present(text_mob, enter_time=0.4)
        assert not any(isinstance(a, mod.LaggedStart) for anims, _ in t_scene.plays for a in anims)
        assert any(
            isinstance(a, mod.FadeIn) and a.target is text_mob
            for anims, _ in t_scene.plays
            for a in anims
        )
        t_boxes = extract_scene_bounding_boxes(t_scene, ly)
        text_boxes = [b for b in t_boxes if b.label.startswith("text:")]
        assert len(text_boxes) == 1

    # 2. Progressive present() -> spotlight() & dock_and_zoom() preserve header & avoid IoU=1.0.
    d_scene = mod.MovingCameraScene(ly)
    d_stage = CameraStage(
        d_scene,
        layout=ly,
        font_profile=en,
        attribution_text="CC-BY-4.0 Example",
        total_duration=10.0,
    )
    cards = feature_cards(
        [("One", "First card"), ("Two", "Second card")], layout=ly, font_profile=en
    )
    d_stage.present(cards, header="Cards", enter_time=0.4)
    d_stage.spotlight(cards, duration=0.3)
    assert any(
        type(m).__name__ == "Text" and m.kwargs.get("text") == "Cards" for m in d_scene.mobjects
    )
    spot_boxes = extract_scene_bounding_boxes(d_scene, ly)
    spot_frame = FrameTelemetry(
        frame_index=0, timestamp_seconds=0.5, boxes=spot_boxes, frame_hash="s0"
    )
    assert (
        evaluate_gate_a(
            (spot_frame,),
            scene_duration_seconds=1.0,
            alignment_duration_seconds=1.0,
        ).passed
        is True
    )

    detail = feature_cards([("Detail", "Focused pane")], layout=ly, font_profile=en)
    d_stage.dock_and_zoom(cards, detail, dock_side="left", dock_scale=0.5)
    assert any(
        type(m).__name__ == "Text" and m.kwargs.get("text") == "Cards" for m in d_scene.mobjects
    )
    dock_boxes = extract_scene_bounding_boxes(d_scene, ly)
    for i in range(len(dock_boxes)):
        for j in range(i + 1, len(dock_boxes)):
            assert dock_boxes[i].iou(dock_boxes[j]) < 1.0
    dock_frame = FrameTelemetry(
        frame_index=0, timestamp_seconds=1.0, boxes=dock_boxes, frame_hash="d0"
    )
    assert (
        evaluate_gate_a(
            (dock_frame,),
            scene_duration_seconds=1.0,
            alignment_duration_seconds=1.0,
        ).passed
        is True
    )

    # 3. extract_scene_bounding_boxes deduplicates via seen_ids when child & Group both live.
    dup_scene = mod.Scene()
    shared_child = mod.Text("Shared Child").move_to([-2.0, 0.0, 0.0])
    sibling = mod.Text("Sibling").move_to([2.0, 0.0, 0.0])
    parent_grp = mod.Group(shared_child, sibling)
    dup_scene.add(shared_child, parent_grp)
    dup_boxes = extract_scene_bounding_boxes(dup_scene, ly)
    assert [b.label for b in dup_boxes].count("text:Shared Child") == 1
    assert [b.label for b in dup_boxes].count("text:Sibling") == 1


# Verify safe_text inherits active stage palette ink and resets cleanly on workspace load.
def test_safe_text_inherits_active_stage_palette_and_resets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ensure safe_text defaults to EDITORIAL_LIGHT ink after CameraStage and resets cleanly."""
    from lucidia_manim_kit.palettes import EDITORIAL_LIGHT, set_active_palette

    mod = _install_camera_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    set_active_palette(None)
    # Without an active stage palette, safe_text defaults to EDITORIAL_LIGHT.text_primary.
    light_def_txt = safe_text("Light Default", layout=ly, font_profile=en)
    assert light_def_txt.kwargs["color"] == EDITORIAL_LIGHT.text_primary

    # Initializing CameraStage(palette=EDITORIAL_LIGHT) sets light-mode ink automatically.
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(
        scene, layout=ly, font_profile=en, palette=EDITORIAL_LIGHT, total_duration=4.0
    )
    light_txt = safe_text("Editorial Ink", layout=ly, font_profile=en)
    assert light_txt.kwargs["color"] == EDITORIAL_LIGHT.text_primary
    # markup_highlight and architecture_dag inherit active EDITORIAL_LIGHT ink & card surfaces.
    light_mk = markup_highlight("Editorial Headline", layout=ly, font_profile=en)
    assert light_mk.kwargs["color"] == EDITORIAL_LIGHT.text_primary
    light_dag = architecture_dag(["Stage A", "Stage B"], layout=ly, font_profile=en)
    node_bg = light_dag._lucidia_dag_nodes[0].children[0]
    assert node_bg.kwargs["fill_color"] == EDITORIAL_LIGHT.surface_alt
    # present_with_media gracefully accepts optional media_cue hints without raising TypeError.
    stage.present_with_media(light_mk, None, mode="backdrop", media_cue={"mode": "backdrop"})
    # stage.play delegates cleanly to scene.play and advances elapsed time.
    prev_elapsed = stage._elapsed
    stage.play(mod.FadeIn(light_mk), run_time=0.5)
    assert stage._elapsed == pytest.approx(prev_elapsed + 0.5)

    # Explicit color override still wins over the active stage palette.
    override_txt = safe_text("Custom", layout=ly, font_profile=en, color="#DC2626")
    assert override_txt.kwargs["color"] == "#DC2626"

    # load_scene_workspace resets the active palette so the next scene starts clean.
    (tmp_path / "locales").mkdir()
    (tmp_path / "alignment.json").write_text(
        json.dumps(
            {
                "locale": "en-US",
                "total_duration_seconds": 2.0,
                "words": [{"word": "Hi", "start": 0.0, "end": 0.5}],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "locales" / "en-US.json").write_text(json.dumps({"k1": "Hi"}), encoding="utf-8")
    load_scene_workspace(aspect="LANDSCAPE_16X9", work_dir=tmp_path)
    reset_txt = safe_text("Reset", layout=ly, font_profile=en)
    assert reset_txt.kwargs["color"] == EDITORIAL_LIGHT.text_primary


# Install Living Beat Manim stubs supporting Dot, DashedLine, GrowFromEdge, ReplacementTransform.
def _install_living_manim(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Extend `_install_camera_manim` with Living Beat motion/diagram stubs."""
    mod = _install_camera_manim(monkeypatch)
    base_mob = mod.Text("x").__class__.__mro__[1]
    base_anim = mod.FadeIn(None).__class__.__mro__[1]
    base_circle: Any = mod.Circle
    base_line: Any = mod.Line

    class _LivingChainAnim:
        def __init__(self, mob: Any) -> None:
            self._mob = mob

        def scale(self, factor: float) -> _LivingChainAnim:
            self._mob.scale(factor)
            return self

        def move_to(self, pos: list[float]) -> _LivingChainAnim:
            self._mob.move_to(pos)
            return self

        def set_opacity(self, value: float) -> _LivingChainAnim:
            self._mob.set_opacity(value)
            return self

    base_mob.animate = property(lambda self: _LivingChainAnim(self))

    class _Dot(base_circle):  # type: ignore[misc]
        pass

    class _DashedLine(base_line):  # type: ignore[misc]
        pass

    class _MoveAlongPath(base_anim):  # type: ignore[misc,valid-type]
        pass

    class _GrowFromEdge(base_anim):  # type: ignore[misc,valid-type]
        pass

    class _ReplacementTransform(base_anim):  # type: ignore[misc,valid-type]
        pass

    _Dot.__name__ = "Dot"
    _DashedLine.__name__ = "DashedLine"
    _MoveAlongPath.__name__ = "MoveAlongPath"
    _GrowFromEdge.__name__ = "GrowFromEdge"
    _ReplacementTransform.__name__ = "ReplacementTransform"
    mod.Dot = _Dot  # type: ignore[attr-defined]
    mod.DashedLine = _DashedLine  # type: ignore[attr-defined]
    mod.MoveAlongPath = _MoveAlongPath  # type: ignore[attr-defined]
    mod.GrowFromEdge = _GrowFromEdge  # type: ignore[attr-defined]
    mod.ReplacementTransform = _ReplacementTransform  # type: ignore[attr-defined]

    orig_play = mod.MovingCameraScene.play

    def _living_play(self: Any, *anims: Any, **kwargs: Any) -> None:
        orig_play(self, *anims, **kwargs)
        for anim in anims:
            if isinstance(anim, _GrowFromEdge) and anim.target is not None:
                if anim.target not in self.mobjects:
                    self.mobjects.append(anim.target)
            elif isinstance(anim, _ReplacementTransform):
                if anim.target in self.mobjects:
                    self.mobjects.remove(anim.target)
                if anim.extra and anim.extra[0] not in self.mobjects:
                    self.mobjects.append(anim.extra[0])

    mod.MovingCameraScene.play = _living_play
    return mod


# Verify resolve_cue_times across full, sparse, word_timings, beat_span, and invalid inputs.
def test_m1_resolve_cue_times_contracts() -> None:
    """Verify `resolve_cue_times` handles full/sparse/word_timings/beat_span and errors."""
    assert resolve_cue_times(0) == ()
    assert resolve_cue_times(3, cue_times=[], word_timings=[], beat_span=(1.0, 4.0)) == (
        1.0,
        2.0,
        3.0,
    )
    # Full cue_times clamps monotonically to start_time and slices to item_count.
    assert resolve_cue_times(2, cue_times=[0.2, 0.1, 2.5], start_time=0.5) == pytest.approx(
        (0.5, 0.5)
    )
    # Sparse cue_times anchors initial points and evenly fills missing tail.
    sparse = resolve_cue_times(4, cue_times=[1.0, 2.0], beat_span=(0.0, 5.0))
    assert sparse == pytest.approx((1.0, 2.0, 3.5, 5.0))
    # word_timings accepts Mapping, .start attribute objects, and raw numeric timestamps.
    wt_map = [{"start": 0.4}, {"start": 1.0}, {"start": 2.2}, {"start": 3.4}]
    wt_obj = [WordTiming(word="a", start=0.5, end=0.8), types.SimpleNamespace(start=2.5)]
    wt_num = [0.2, 0.9, 1.8, 3.0]
    for wt in (wt_map, wt_obj, wt_num):
        res = resolve_cue_times(3, word_timings=wt, beat_span=(0.0, 4.0))
        assert len(res) == 3 and all(res[i] <= res[i + 1] for i in range(2))
    # Empty window filter falls back to all extracted word_timings starts and clamps to win_start.
    assert resolve_cue_times(2, word_timings=[0.1, 0.2], beat_span=(5.0, 6.0)) == pytest.approx(
        (5.0, 5.0)
    )
    assert resolve_cue_times(3, word_timings=[0.1, 0.2], beat_span=(0.0, 2.0)) == pytest.approx(
        (0.1, 0.2, 2.0)
    )
    # Degenerate beat_span (end == start) steps monotonically by min_step.
    assert resolve_cue_times(3, beat_span=(2.0, 2.0), min_step=0.4) == pytest.approx(
        (2.0, 2.4, 2.8)
    )
    # Validation errors fail closed with ValueError.
    for bad_call in (
        lambda: resolve_cue_times(-1),
        lambda: resolve_cue_times(True),
        lambda: resolve_cue_times(2, min_step=0.0),
        lambda: resolve_cue_times(2, beat_span=(3.0, 1.0)),
        lambda: resolve_cue_times(2, beat_span=(1.0,)),  # type: ignore[arg-type]
        lambda: resolve_cue_times(2, start_time=float("nan")),
        lambda: resolve_cue_times(2, word_timings=["bad"]),
        lambda: resolve_cue_times(2, word_timings=[-0.1]),
    ):
        with pytest.raises(ValueError):
            bad_call()  # type: ignore[no-untyped-call]


# Verify animate_flow DAG edges, node pulse restoration, packet cleanup, and error cases.
def test_m1_animate_flow_packets_pulse_cleanup_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `animate_flow` edge resolution, node scale restoration, and packet cleanup."""
    mod = _install_living_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(scene, layout=ly, font_profile=en, total_duration=12.0)

    dag = architecture_dag(
        [("n1", "Ingest"), ("n2", "Encode"), ("n3", "Serve")],
        [("n1", "n2"), ("n2", "n3")],
        layout=ly,
        font_profile=en,
    )
    assert getattr(dag, "_lucidia_dag_edge_pairs", None) == ((0, 1), (1, 2))
    stage.present(dag, header="Pipeline")
    nodes = dag._lucidia_dag_nodes
    orig_ws = [n.width for n in nodes]

    # Animate explicit edge subset + full DAG with Circle fallback when Dot is absent.
    t_before = stage._elapsed
    stage.animate_flow(dag, edges=[(0, 2)], cue_times=[t_before + 0.2], run_time=0.4)
    assert [n.width for n in nodes] == pytest.approx(orig_ws, rel=1e-6)
    assert not any(type(m).__name__ in {"Dot", "Circle"} for m in scene.mobjects)
    assert any(isinstance(a, mod.MoveAlongPath) for anims, _ in scene.plays for a in anims) is False

    delattr(mod, "Dot")
    animate_flow(stage, dag, beat_span=(stage._elapsed, stage._elapsed + 2.0), run_time=0.5)
    assert [n.width for n in nodes] == pytest.approx(orig_ws, rel=1e-6)
    assert not any(type(m).__name__ in {"Dot", "Circle"} for m in scene.mobjects)
    assert any(isinstance(a, mod.MoveAlongPath) for anims, _ in scene.plays for a in anims)

    # Zero-edge DAG returns gracefully without error; hand-built DAG without pairs uses fallback.
    empty_dag = architecture_dag([("a", "One"), ("b", "Two")], [], layout=ly, font_profile=en)
    animate_flow(stage, empty_dag)

    hand_edge = mod.Arrow([-1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
    hand_edge.get_start_and_end = lambda: ([-1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
    hand_dag = types.SimpleNamespace(
        _lucidia_dag_nodes=(nodes[0], nodes[1]), _lucidia_dag_edges=(hand_edge,)
    )
    animate_flow(stage, hand_dag, run_time=0.3)

    # Invalid DAG, out-of-range edge index, and bad run_time/pulse_scale raise expected errors.
    with pytest.raises(RenderError):
        animate_flow(stage, None)
    with pytest.raises(RenderError):
        animate_flow(stage, dag, edges=[(0, 99)])
    with pytest.raises(ValueError):
        animate_flow(stage, dag, run_time=0.0)
    with pytest.raises(ValueError):
        animate_flow(stage, dag, pulse_scale=0.0)


# Verify highlight_code_lines geometry (.code_lines & code_string), cue sync, and cleanup.
def test_m1_highlight_code_lines_geometry_sync_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `highlight_code_lines` full-width bar geometry, cue sync, and finally cleanup."""
    mod = _install_living_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    # 1. code_card wrapping inner Code with .code_lines (short line still gets full card width).
    base_code: Any = mod.Code

    class _LineCode(base_code):  # type: ignore[misc]
        def __init__(self, **kw: Any) -> None:
            super().__init__(**kw)
            self.width = 6.0
            self.height = 2.0
            self.pos = [0.2, -0.1, 0.0]
            self.code_lines = [
                mod.Text("def f(x):").move_to([0.2, 0.5, 0.0]),
                mod.Text("    return x").move_to([-2.0, -0.3, 0.0]),
            ]
            for ln in self.code_lines:
                ln.width = 0.8
                ln.height = 0.3

    setattr(mod, "Code", _LineCode)  # noqa: B010
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(scene, layout=ly, font_profile=en, total_duration=10.0)
    card = code_card("def f(x):\n    return x", layout=ly, font_profile=en)
    stage.present(card, header="Code")
    scene.plays.clear()
    stage.highlight_code_lines(card, [(1, 1), (2, 2)], beat_span=(stage._elapsed, 4.0))

    # Highlight bar spans full inner width (width - 0.16) centered on inner card, never line width.
    fade_bars = [
        a.target
        for anims, _ in scene.plays
        for a in anims
        if isinstance(a, mod.FadeIn) and getattr(a.target, "_lucidia_ignore_telemetry", False)
    ]
    assert len(fade_bars) == 1
    bar = fade_bars[0]
    inner = card.children[0]
    assert bar.width == pytest.approx(inner.width - 0.16, abs=1e-5)
    assert bar.pos[0] == pytest.approx(inner.pos[0], abs=1e-5)
    # Bar is faded out and removed after highlight finishes.
    assert bar not in scene.mobjects
    assert any(isinstance(a, mod.Transform) for anims, _ in scene.plays for a in anims)

    # 2. Fallback code_string subdivision when .code_lines is absent + cleanup on mid-step error.
    fallback_code = mod.Text("a\nb\nc\nd")
    fallback_code.width = 5.0
    fallback_code.height = 2.4
    fallback_code.kwargs["code_string"] = "a\nb\nc\nd"
    highlight_code_lines(stage, fallback_code, [(1, 2), (3, 4)], hold_per_step=0.1)
    highlight_code_lines(stage, fallback_code, [])

    orig_play = scene.play

    def _boom_on_transform(*anims: Any, **kwargs: Any) -> None:
        if any(isinstance(a, mod.Transform) for a in anims):
            raise RuntimeError("mid-glide failure")
        orig_play(*anims, **kwargs)

    scene.plays.clear()
    scene.play = _boom_on_transform
    with pytest.raises(RuntimeError, match="mid-glide failure"):
        highlight_code_lines(stage, fallback_code, [(1, 1), (2, 2)])
    err_bars = [
        a.target
        for anims, _ in scene.plays
        for a in anims
        if isinstance(a, mod.FadeIn) and getattr(a.target, "_lucidia_ignore_telemetry", False)
    ]
    assert len(err_bars) == 1 and err_bars[0] not in scene.mobjects

    # Validation errors.
    with pytest.raises(RenderError):
        highlight_code_lines(stage, None, [(1, 1)])
    for bad_r in ([(0, 1)], [(3, 2)], [(True, 2)]):
        with pytest.raises(ValueError):
            highlight_code_lines(stage, fallback_code, bad_r)
    with pytest.raises(ValueError):
        highlight_code_lines(stage, fallback_code, [(1, 1)], run_time=0.0)


# Verify spotlight_sequence unwrapping, barrier divider exclusion, Group stroke guard, and restore.
def test_m1_spotlight_sequence_composite_and_stroke_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `spotlight_sequence` handles composites, barrier dividers, and strict Groups."""
    mod = _install_living_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(scene, layout=ly, font_profile=en, total_duration=12.0)

    # 1. Strict Manim-like Group lacking set_opacity/stroke methods while children expose them.
    base_rrect: Any = mod.RoundedRectangle

    class _StrictFrame(base_rrect):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__(width=2.0, height=1.0, stroke_color="#2563EB")
            self.stroke_color = "#2563EB"

        def get_stroke_color(self) -> str:
            return str(self.stroke_color)

        def set_stroke(self, color: str | None = None) -> None:
            if color is not None:
                self.stroke_color = color

    _StrictFrame.__name__ = "RoundedRectangle"

    class _StrictGroupAnim:
        def __init__(self, grp: Any) -> None:
            self._grp = grp

        def scale(self, factor: float) -> _StrictGroupAnim:
            self._grp.scale(factor)
            return self

        def move_to(self, pos: list[float]) -> _StrictGroupAnim:
            self._grp.move_to(pos)
            return self

    class _StrictGroup:
        """Strict Manim CE v0.20+ Group double without `set_opacity` or stroke methods."""

        def __init__(self, *children: Any) -> None:
            self.submobjects = list(children)
            self.children = self.submobjects
            self.pos = [0.0, 0.0, 0.0]
            self.width = max((c.width for c in self.submobjects), default=1.0)
            self.height = max((c.height for c in self.submobjects), default=0.5)

        @property
        def animate(self) -> _StrictGroupAnim:
            return _StrictGroupAnim(self)

        def scale(self, factor: float) -> _StrictGroup:
            self.width *= factor
            self.height *= factor
            for ch in self.submobjects:
                ch.scale(factor)
            return self

        def move_to(self, pos: list[float]) -> _StrictGroup:
            self.pos = list(pos)
            return self

    item1 = _StrictGroup(_StrictFrame(), mod.Text("First"))
    item2 = _StrictGroup(_StrictFrame(), mod.Text("Second"))
    assert not hasattr(item1, "set_opacity") and not hasattr(item1.animate, "set_opacity")
    assert not hasattr(item1, "get_stroke_color") and not hasattr(item1, "set_stroke")
    w1_orig, w2_orig = item1.width, item2.width

    # Dim inactive Group children even when outer Group exposes no set_opacity().
    stage.spotlight_sequence(
        [item1, item2],
        cue_times=[0.2, 0.8],
        dim_opacity=0.25,
        active_scale=1.08,
        accent_color="#F59E0B",
        restore=False,
    )
    assert all(ch.opacity == 0.25 for ch in item1.submobjects)
    assert all(ch.opacity == 1.0 for ch in item2.submobjects)

    # Restoring restores all children to 1.0 opacity, 1.0x scale, and original frame stroke.
    stage.spotlight_sequence(
        [item1, item2],
        cue_times=[1.4, 2.0],
        dim_opacity=0.25,
        active_scale=1.08,
        accent_color="#F59E0B",
        restore=True,
    )
    assert all(ch.opacity == 1.0 for it in (item1, item2) for ch in it.submobjects)
    assert item1.width == pytest.approx(w1_orig, rel=1e-6)
    assert item2.width == pytest.approx(w2_orig, rel=1e-6)
    assert item1.submobjects[0].get_stroke_color() == "#2563EB"
    assert item2.submobjects[0].get_stroke_color() == "#2563EB"

    # 2. barrier_split unwraps _lucidia_barrier_zones so divider is NEVER dimmed or scaled.
    split = barrier_split("Visible", ["Rule A"], "Hidden", ["Rule B"], layout=ly, font_profile=en)
    div = split._lucidia_barrier_divider
    div_h_before = div.height
    spotlight_sequence(stage, split, dim_opacity=0.28, active_scale=1.05, restore=False)
    assert div.opacity == 1.0 and div.height == pytest.approx(div_h_before, rel=1e-6)
    # With restore=False, last zone remains active (1.0) and first zone remains dimmed (0.28).
    z_left, z_right = split._lucidia_barrier_zones
    assert z_left.opacity == 0.28 and z_right.opacity == 1.0

    # 3. feature_cards, architecture_dag, empty list, and invalid parameter checks.
    cards = feature_cards([("A", "One"), ("B", "Two")], layout=ly, font_profile=en)
    spotlight_sequence(stage, cards)
    assert all(c.opacity == 1.0 for c in cards._lucidia_progressive_parts)
    spotlight_sequence(stage, [])
    with pytest.raises(ValueError):
        spotlight_sequence(stage, [item1], dim_opacity=0.01)
    with pytest.raises(ValueError):
        spotlight_sequence(stage, [item1], active_scale=0.0)


# Verify barrier_split 16:9/9:16 layout, mini_bar_chart zero-clamping/GrowFromEdge, and morph_beat.
def test_m1_barrier_split_mini_bar_chart_and_morph_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `barrier_split`, `mini_bar_chart`, `morph_beat`, and `step_reveal` contracts."""
    mod = _install_living_manim(monkeypatch)
    en = resolve_locale_font_profile("en-US")

    # 1. barrier_split across both 16:9 and 9:16: zero overlap, zero clipping, divider in gap.
    for aspect in (AspectProfile.LANDSCAPE_16X9, AspectProfile.PORTRAIT_9X16):
        ly = CanvasLayout.for_aspect(aspect)
        scene = mod.MovingCameraScene(ly)
        stage = CameraStage(scene, layout=ly, font_profile=en, total_duration=10.0)
        split = barrier_split(
            "Visible State",
            ["Current token", "Prompt text"],
            "Hidden State",
            ["Latent KV", "Cached head"],
            layout=ly,
            font_profile=en,
            left_icon="check",
            right_icon="alert",
            palette="light",
        )
        stage.present(split, header="Isolation")
        assert any(isinstance(a, mod.Create) for anims, _ in scene.plays for a in anims)
        lz, rz = split._lucidia_barrier_zones
        div = split._lucidia_barrier_divider
        if aspect == AspectProfile.LANDSCAPE_16X9:
            assert lz.get_right()[0] < div.get_center()[0] < rz.get_left()[0]
        else:
            assert rz.get_top()[1] < div.get_center()[1] < lz.get_bottom()[1]
        boxes = extract_scene_bounding_boxes(scene, ly)
        assert all(not b.clips_margin(ly.safe_margin) for b in boxes)
        frame = FrameTelemetry(frame_index=0, timestamp_seconds=1.0, boxes=boxes, frame_hash="bs")
        assert (
            evaluate_gate_a(
                (frame,), scene_duration_seconds=2.0, alignment_duration_seconds=2.0
            ).passed
            is True
        )

    with pytest.raises(RenderError):
        barrier_split("  ", ["a"], "Right", ["b"], layout=ly, font_profile=en)
    with pytest.raises(RenderError):
        barrier_split("Left", [], "Right", ["b"], layout=ly, font_profile=en)

    # 2. mini_bar_chart: 0.0 bar clamped >= 0.08, _lucidia_atomic_box=True, GrowFromEdge + Gate A.
    ly16 = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    c_scene = mod.MovingCameraScene(ly16)
    c_stage = CameraStage(c_scene, layout=ly16, font_profile=en, total_duration=10.0)
    chart = mini_bar_chart(
        [("Zero", 0.0), ("Mid", 4.5), ("Peak", 9.0)], layout=ly16, font_profile=en
    )
    assert getattr(chart, "_lucidia_bar_chart", False) is True
    assert all(getattr(g, "_lucidia_atomic_box", False) for g in chart._lucidia_progressive_parts)
    assert chart._lucidia_bar_rects[0].height >= 0.08
    c_stage.present(chart, header="Metrics")
    assert any(isinstance(a, mod.GrowFromEdge) for anims, _ in c_scene.plays for a in anims)
    ch_boxes = extract_scene_bounding_boxes(c_scene, ly16)
    assert all("empty_container" not in b.label for b in ch_boxes)
    ch_frame = FrameTelemetry(frame_index=0, timestamp_seconds=1.0, boxes=ch_boxes, frame_hash="mc")
    assert (
        evaluate_gate_a(
            (ch_frame,), scene_duration_seconds=2.0, alignment_duration_seconds=2.0
        ).passed
        is True
    )

    with pytest.raises(RenderError):
        mini_bar_chart([], layout=ly16, font_profile=en)
    with pytest.raises(ValueError):
        mini_bar_chart([("Neg", -1.0)], layout=ly16, font_profile=en)

    # 3. morph_beat: single VMobject ReplacementTransform + composite Group FadeOut+FadeIn.
    vm_a = mod.RoundedRectangle(width=2.0, height=1.0)
    vm_b = mod.RoundedRectangle(width=3.0, height=1.5)
    c_stage.present(vm_a, header="Old Header")
    c_scene.plays.clear()
    ret = c_stage.morph_beat(vm_a, vm_b, header="Morphed Header")
    assert ret is vm_b
    assert any(isinstance(a, mod.ReplacementTransform) for anims, _ in c_scene.plays for a in anims)
    assert vm_a not in c_scene.mobjects and vm_b in c_scene.mobjects
    # Stale "Old Header" must be cleaned up when morphing to the new beat.
    assert not any(
        type(m).__name__ == "Text" and m.kwargs.get("text") == "Old Header"
        for m in c_scene.mobjects
    )

    # Composite Group fallback on BeatStage uses FadeOut + FadeIn.
    plain_scene = mod.Scene()
    b_stage = BeatStage(plain_scene, layout=ly16, font_profile=en, total_duration=12.0)
    g1 = feature_cards([("A", "1")], layout=ly16, font_profile=en)
    g2 = feature_cards([("B", "2")], layout=ly16, font_profile=en)
    b_stage.present(g1, header="Beat 1")
    plain_scene.plays.clear()
    morph_beat(b_stage, g1, g2, header="Beat 2")
    assert any(isinstance(a, mod.FadeOut) for anims, _ in plain_scene.plays for a in anims)
    assert any(isinstance(a, mod.FadeIn) for anims, _ in plain_scene.plays for a in anims)
    assert g1 not in plain_scene.mobjects and g2 in plain_scene.mobjects
    with pytest.raises(RenderError):
        morph_beat(b_stage, g2, None)

    # 4. CameraStage.step_reveal(cue_times=None) spreads over beat window, never _total_duration.
    sr_scene = mod.MovingCameraScene(ly16)
    sr_stage = CameraStage(sr_scene, layout=ly16, font_profile=en, total_duration=60.0)
    sr_items = [mod.Text("One"), mod.Text("Two"), mod.Text("Three")]
    sr_stage.step_reveal(sr_items, cue_times=None, beat_span=(0.0, 2.4))
    assert sr_stage._elapsed < 10.0
    with pytest.raises(RenderError):
        sr_stage.step_reveal(sr_items, cue_times=[0.5])


# Verify zero top-level manim imports across lucidia_manim_kit/*.py and banned symbols absent.
def test_m1_kit_lazy_manim_imports_and_banned_exports() -> None:
    """Confirm every non-test kit module avoids top-level `manim` imports and banned exports."""
    import lucidia_manim_kit as kit

    for py_file in sorted(_KIT_DIR.glob("*.py")):
        if py_file.name.startswith("test_"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "manim" for alias in node.names), (
                    f"{py_file.name} imports manim"
                )
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "manim", (
                    f"{py_file.name} imports from manim"
                )

    for banned in ("ThreeDScene", "MultiCamera", "always_redraw"):
        assert banned not in kit.__all__
        assert not hasattr(kit, banned)


# Regression test: mini_bar_chart GrowFromEdge on 9:16 must not trigger empty_container Gate A.
def test_gate2_mini_bar_chart_portrait_grow_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure `mini_bar_chart` intermediate `GrowFromEdge` frames pass Gate A on 9:16."""
    from lucidia_manim_kit.telemetry import (
        install_manim_telemetry_hook,
        uninstall_manim_telemetry_hook,
    )

    mod = _install_living_manim(monkeypatch)
    # Mirror real Manim MovingCameraScene inheriting Scene.play so telemetry hook fires per play().
    mod.Scene.play = mod.MovingCameraScene.play
    delattr(mod.MovingCameraScene, "play")
    ly9 = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)
    en = resolve_locale_font_profile("en-US")
    install_manim_telemetry_hook(layout=ly9, work_dir=tmp_path)
    try:
        scene = mod.MovingCameraScene(ly9)
        stage = CameraStage(scene, layout=ly9, font_profile=en, total_duration=5.0)
        chart = mini_bar_chart(
            [("Alpha", 0.0), ("Beta", 5.0), ("Gamma", 10.0)],
            layout=ly9,
            font_profile=en,
        )
        stage.present(chart, header="Metrics")
        stage.hold_until(3.0)
        snaps = getattr(scene, "_lucidia_snapshots", [])
        frames = [
            FrameTelemetry(
                frame_index=i,
                timestamp_seconds=float(s["timestamp_seconds"]),
                boxes=tuple(s["boxes"]),
                frame_hash=f"h{i}",
            )
            for i, s in enumerate(snaps)
        ]
        report = evaluate_gate_a(frames, scene_duration_seconds=3.0, alignment_duration_seconds=3.0)
        assert report.passed is True, f"Gate A failed on 9:16 mini_bar_chart: {report.violations}"
    finally:
        uninstall_manim_telemetry_hook()


# Verify CameraStage resets zoomed/panned camera.frame automatically on present() and morph_beat().
def test_camera_stage_auto_resets_camera_on_present_and_morph_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure `focus_zoom(..., restore=False)` resets before `present()` and `morph_beat()`."""
    mod = _install_living_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(
        scene,
        layout=ly,
        font_profile=en,
        attribution_text="CC-BY-4.0 Example",
        total_duration=10.0,
    )

    target = mod.RoundedRectangle(width=2.0, height=1.2).move_to([3.0, 1.0, 0.0])
    other = mod.RoundedRectangle(width=2.0, height=1.2).move_to([-3.0, 1.0, 0.0])
    stage.present(mod.Group(other, target), enter_time=0.2)
    expected_x = target.get_center()[0]
    assert abs(expected_x) > 0.5
    stage.focus_zoom(target, scale_factor=0.5, duration=0.4, restore=False)
    assert scene.camera.frame.get_center()[0] == pytest.approx(expected_x, abs=1e-4)
    assert scene.camera.frame.width == pytest.approx(ly.frame_width * 0.5, abs=1e-4)

    next_mob = mod.RoundedRectangle(width=2.4, height=1.4)
    stage.present(next_mob, enter_time=0.2)
    assert scene.camera.frame.get_center()[0] == pytest.approx(0.0, abs=1e-4)
    assert scene.camera.frame.get_center()[1] == pytest.approx(0.0, abs=1e-4)
    assert scene.camera.frame.width == pytest.approx(ly.frame_width, abs=1e-4)

    stage.focus_zoom(target, scale_factor=0.6, duration=0.4, restore=False)
    assert scene.camera.frame.width == pytest.approx(ly.frame_width * 0.6, abs=1e-4)

    third_mob = mod.RoundedRectangle(width=2.4, height=1.4)
    stage.morph_beat(next_mob, third_mob, header="Beat 3")
    assert scene.camera.frame.get_center()[0] == pytest.approx(0.0, abs=1e-4)
    assert scene.camera.frame.get_center()[1] == pytest.approx(0.0, abs=1e-4)
    assert scene.camera.frame.width == pytest.approx(ly.frame_width, abs=1e-4)


# Verify CameraStage hides world-space beat header during clipping focus_zoom and restores it.
def test_camera_stage_focus_zoom_hides_clipping_header_and_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent Gate A border clipping when `focus_zoom` zooms in on a headed beat."""
    mod = _install_living_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(
        scene, layout=ly, font_profile=en, attribution_text="CC-BY-4.0 Example", total_duration=10.0
    )
    card = feature_cards([("Focus", "Target card")], layout=ly, font_profile=en)
    stage.present(card, header=safe_text("Mob Hdr", layout=ly, font_profile=en), enter_time=0.2)
    assert any(b.label == "text:Mob Hdr" for b in extract_scene_bounding_boxes(scene, ly))
    stage.present(card, header="Key Benefits", enter_time=0.2)
    assert any(b.label == "text:Key Benefits" for b in extract_scene_bounding_boxes(scene, ly))
    # Zooming to 0.8 clips the header past y_max_safe, so CameraStage hides it for Gate A.
    stage.focus_zoom(card, scale_factor=0.8, duration=0.4, restore=False)
    zoom_boxes = extract_scene_bounding_boxes(scene, ly)
    assert not any(b.label == "text:Key Benefits" for b in zoom_boxes)
    frame = FrameTelemetry(frame_index=0, timestamp_seconds=0.6, boxes=zoom_boxes, frame_hash="z1")
    report = evaluate_gate_a((frame,), scene_duration_seconds=1.0, alignment_duration_seconds=1.0)
    assert report.passed is True, f"Unexpected Gate A failure: {report.violations}"
    # Restoring camera framing brings the beat header back inside safe margins.
    stage.focus_zoom(card, scale_factor=0.8, duration=0.4, restore=True)
    hdr_box = next(
        b for b in extract_scene_bounding_boxes(scene, ly) if b.label == "text:Key Benefits"
    )
    assert not hdr_box.clips_margin(ly.safe_margin)
    # Stacked Group callout_pointer avoids sibling and header collisions automatically.
    ms = [
        safe_text(t, layout=ly, font_profile=en).move_to([0, y, 0])
        for t, y in (("T", 1), ("M", 0), ("B", -1))
    ]
    stage.present(mod.Group(*ms), header="Beat Header", enter_time=0.2)
    scene.add(callout_pointer(ms[1], "Callout", layout=ly, font_profile=en, direction="down"))
    sb = extract_scene_bounding_boxes(scene, ly)
    assert all(sb[i].iou(sb[j]) == 0.0 for i in range(len(sb)) for j in range(i + 1, len(sb)))
    # Top-corner callout_pointer(direction="up") flips away from target instead of clamping on it.
    ps, cr = mod.Scene(), mod.RoundedRectangle(width=2.0, height=1.0).move_to([6.2, 3.2, 0.0])
    ps.add(cr, callout_pointer(cr, "Edge Tip", layout=ly, font_profile=en, direction="up"))
    assert len(cb := extract_scene_bounding_boxes(ps, ly)) == 2 and cb[0].iou(cb[1]) == 0.0
    assert LocaleStringTable("fr-FR", {"k": "Bonjour"})["k"] == "Bonjour"
    assert EDITORIAL_LIGHT["accent_primary"] == EDITORIAL_LIGHT.accent_primary


# Verify 9:16 portrait caption reserve, header wrapping, top/bottom dock_and_zoom, and cards.
def test_portrait_9x16_caption_band_header_wrap_and_auto_top_dock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure 9:16 portrait reserves bottom caption space, wraps headers, and stacks cleanly."""
    mod = _install_living_manim(monkeypatch)
    ly9 = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)
    fr = resolve_locale_font_profile("fr-FR")
    scene = mod.MovingCameraScene(ly9)
    stage = CameraStage(
        scene,
        layout=ly9,
        font_profile=fr,
        attribution_text="CC-BY-4.0 Example",
        total_duration=10.0,
    )

    # Long French header wraps cleanly across lines on portrait without clipping.
    cards = feature_cards(
        [("Un", "Premier point"), ("Deux", "Second point")], layout=ly9, font_profile=fr
    )
    assert all(getattr(c, "width", 0.0) >= 3.0 for c in cards._lucidia_progressive_parts)
    long_hdr = "Comprendre le cache distribué sur mobile"
    stage.present(cards, header=long_hdr, enter_time=0.2)
    assert stage._active_hdr is not None
    assert "\n" in stage._active_hdr.kwargs["text"]
    # Content clears the reserved 0.65 Shorts bottom caption band above the progress bar.
    assert cards.get_bottom()[1] >= stage._content_y_min + 0.64

    # BeatStage.present also wraps portrait headers and preserves the caption band.
    b_scene = mod.Scene()
    b_stage = BeatStage(
        b_scene,
        layout=ly9,
        font_profile=fr,
        attribution_text="CC-BY-4.0 Example",
        total_duration=10.0,
    )
    b_cards = feature_cards([("A", "Alpha")], layout=ly9, font_profile=fr)
    b_stage.present(b_cards, header=long_hdr, enter_time=0.2)
    assert b_cards.get_bottom()[1] >= b_stage._content_y_min + 0.64

    # dock_and_zoom(dock_side="left") auto-switches to top/bottom stacking in 9:16 portrait.
    primary = feature_cards([("Source", "Bloc haut")], layout=ly9, font_profile=fr)
    detail = feature_cards([("Focus", "Bloc bas")], layout=ly9, font_profile=fr)
    stage.dock_and_zoom(primary, detail, dock_side="left", dock_scale=0.5, enter_time=0.2)
    assert detail.get_top()[1] < primary.get_bottom()[1]
    assert detail.get_bottom()[1] >= stage._content_y_min + 0.64
    boxes = extract_scene_bounding_boxes(scene, ly9)
    frame = FrameTelemetry(frame_index=0, timestamp_seconds=1.0, boxes=boxes, frame_hash="p916")
    assert (
        evaluate_gate_a((frame,), scene_duration_seconds=2.0, alignment_duration_seconds=2.0).passed
        is True
    )

    # Standalone portrait MovingCameraScene starting at 14.222 width is rescaled to 4.5.
    standalone_scene = mod.MovingCameraScene(CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9))
    assert standalone_scene.camera.frame.width == pytest.approx(14.222, abs=1e-2)
    standalone_stage = CameraStage(
        standalone_scene,
        layout=ly9,
        font_profile=fr,
        attribution_text="CC-BY-4.0 Example",
        total_duration=10.0,
    )
    assert standalone_scene.camera.frame.width == pytest.approx(4.5, abs=1e-3)
    assert standalone_stage._default_cam_width == pytest.approx(4.5, abs=1e-3)


# Verify 9:16 code_card line wrapping, validation, deep indent, and highlight line remapping.
def test_portrait_code_card_wrapping_and_highlight_remap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 9:16 `code_card` wraps safely, validates bounds, and remaps `highlight_code_lines`."""
    mod = _install_living_manim(monkeypatch)
    ly9 = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)
    ly16 = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    # 1. Portrait 9:16 wraps long lines preserving indentation, keeps short/blank lines intact.
    sample = (
        "def run():\n"
        "\n"
        "    result = compute_attention_scores(query_tensor, key_tensor, value_tensor)\n"
        "    return result"
    )
    card_9 = code_card(sample, layout=ly9, font_profile=en)
    wrapped_str = card_9.children[0].kwargs["code_string"]
    wrapped_lines = wrapped_str.splitlines()
    assert wrapped_lines[0] == "def run():"
    assert wrapped_lines[1] == ""
    assert all(len(ln) <= 40 for ln in wrapped_lines)
    # Continuation lines retain indentation and never lose tokens from the long line.
    assert len(wrapped_lines) > 4
    assert wrapped_lines[2].startswith("    ")
    assert wrapped_lines[-1] == "    return result"
    expected_map = (
        (1, 1),
        (2, 2),
        (3, len(wrapped_lines) - 1),
        (len(wrapped_lines), len(wrapped_lines)),
    )
    assert card_9._lucidia_code_line_map == expected_map
    assert card_9.children[0]._lucidia_code_line_map == expected_map

    # 2. Landscape 16:9 stays unwrapped by default, while explicit max_line_chars wraps it.
    card_16_default = code_card(sample, layout=ly16, font_profile=en)
    assert card_16_default.children[0].kwargs["code_string"] == sample
    assert card_16_default._lucidia_code_line_map == ((1, 1), (2, 2), (3, 3), (4, 4))

    card_16_explicit = code_card(sample, layout=ly16, font_profile=en, max_line_chars=32)
    assert all(
        len(ln) <= 32 for ln in card_16_explicit.children[0].kwargs["code_string"].splitlines()
    )
    assert len(card_16_explicit._lucidia_code_line_map) == 4
    assert card_16_explicit._lucidia_code_line_map[2][1] > 3

    # 3. Validation rejects bool and <= 0; deep-indent and max_line_chars=1 terminate cleanly.
    for bad_limit in (True, False, 0, -5):
        with pytest.raises(ValueError, match="max_line_chars"):
            code_card("x = 1", layout=ly9, font_profile=en, max_line_chars=bad_limit)

    deep_line = (" " * 20) + "alpha_beta_gamma_delta"
    deep_card = code_card(deep_line, layout=ly9, font_profile=en, max_line_chars=12)
    deep_out = deep_card.children[0].kwargs["code_string"].splitlines()
    assert len(deep_out) >= 2 and all(len(ln) <= 12 for ln in deep_out)
    assert "".join(ln.strip() for ln in deep_out) == "alpha_beta_gamma_delta"

    tiny_card = code_card("  abc", layout=ly9, font_profile=en, max_line_chars=1)
    assert tiny_card.children[0].kwargs["code_string"].splitlines() == ["a", "b", "c"]

    # 4. highlight_code_lines remaps logical lines onto wrapped physical .code_lines bands.
    base_code: Any = mod.Code

    class _WrappedLineCode(base_code):  # type: ignore[misc]
        """Fake Code mobject laying out each physical wrapped line at y = 2.0 - 0.5 * idx."""

        def __init__(self, **kw: Any) -> None:
            super().__init__(**kw)
            self.width = 3.8
            phys = kw["code_string"].splitlines()
            self.height = max(0.5, 0.5 * len(phys))
            self.pos = [0.0, 0.0, 0.0]
            self.code_lines = []
            for idx, ln in enumerate(phys):
                mob = mod.Text(ln or " ").move_to([0.0, 2.0 - 0.5 * idx, 0.0])
                mob.height = 0.3
                self.code_lines.append(mob)

    setattr(mod, "Code", _WrappedLineCode)  # noqa: B010
    scene = mod.MovingCameraScene(ly9)
    stage = CameraStage(scene, layout=ly9, font_profile=en, total_duration=10.0)
    two_line_src = "first = very_long_call(arg_one, arg_two, arg_three)\nsecond = 42"
    wrapped_card = code_card(two_line_src, layout=ly9, font_profile=en, max_line_chars=24)
    phys_lines = wrapped_card.children[0].kwargs["code_string"].splitlines()
    # Logical line 1 wrapped across >= 2 physical lines; logical line 2 shifted to last physical.
    l1_start, l1_end = wrapped_card._lucidia_code_line_map[0]
    l2_start, l2_end = wrapped_card._lucidia_code_line_map[1]
    assert l1_start == 1 and l1_end >= 2
    assert l2_start == l2_end == len(phys_lines)

    stage.present(wrapped_card, header="Wrapped")
    scene.plays.clear()
    stage.highlight_code_lines(wrapped_card, [(1, 1), (2, 2)], hold_per_step=0.1)

    # First highlight bar spans full multi-line wrapped range; Transform moves to shifted line 2.
    fade_bars = [
        a.target
        for anims, _ in scene.plays
        for a in anims
        if isinstance(a, mod.FadeIn) and getattr(a.target, "_lucidia_ignore_telemetry", False)
    ]
    assert len(fade_bars) == 1
    bar_l1 = fade_bars[0]
    tf_targets = [
        a.extra[0]
        for anims, _ in scene.plays
        for a in anims
        if isinstance(a, mod.Transform) and a.target is bar_l1 and a.extra
    ]
    assert len(tf_targets) == 1
    bar_l2 = tf_targets[0]
    phys_mobs = wrapped_card.children[0].code_lines
    l1_top = phys_mobs[l1_start - 1].pos[1] + 0.15
    l1_bot = phys_mobs[l1_end - 1].pos[1] - 0.15
    assert bar_l1.height == pytest.approx((l1_top - l1_bot) + 0.08, abs=1e-5)
    assert bar_l1.pos[1] == pytest.approx((l1_top + l1_bot) / 2.0, abs=1e-5)
    assert bar_l2.pos[1] == pytest.approx(phys_mobs[l2_start - 1].pos[1], abs=1e-5)


# PR #46 Slice S1: Native ImageMobject framing, SceneWorkspace metadata, and episode progress bar.
def test_pr46_native_image_mobject_framing_workspace_and_progress_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify framed_media_card, media_backdrop_layer, present_with_media, and progress scaling."""
    from lucidia_manim_kit import (
        EDITORIAL_LIGHT,
        STUDIO_DARK,
        CameraStage,
        SceneWorkspace,
        framed_media_card,
        load_scene_workspace,
        load_workspace_media_assets,
        media_backdrop_layer,
    )

    mod = _install_living_manim(monkeypatch)
    base_mob: Any = type(mod.Text("x")).__bases__[0]

    class _FakeImageMobject(base_mob):  # type: ignore[misc]
        """Fake raster ImageMobject with 16:9 native aspect ratio (4.0 x 2.25)."""

        def __init__(self, filename: str, **kw: Any) -> None:
            super().__init__(text=filename, width=4.0, height=2.25, **kw)
            self.filename = filename
            self.opacity = 1.0

        def set_opacity(self, alpha: float) -> Any:
            self.opacity = float(alpha)
            return self

    setattr(mod, "ImageMobject", _FakeImageMobject)  # noqa: B010

    # 1. Workspace without scene_workspace.json unpacks as 4-tuple with empty media_assets.
    ws_empty = tmp_path / "empty_ws"
    (ws_empty / "locales").mkdir(parents=True)
    (ws_empty / "alignment.json").write_text(_make_alignment("en-US").model_dump_json())
    (ws_empty / "locales" / "en-US.json").write_text(
        json.dumps({"locale": "en-US", "strings": {"k1": "Title"}})
    )
    ws0 = load_scene_workspace(aspect="16:9", work_dir=ws_empty)
    assert isinstance(ws0, SceneWorkspace) and isinstance(ws0, tuple) and len(ws0) == 4
    ly0, clk0, str0, fp0 = ws0
    assert ws0.media_assets == {} and ws0.episode_progress_range is None
    assert (
        ly0 is ws0.layout and clk0 is ws0.clock and str0 is ws0.strings and fp0 is ws0.font_profile
    )

    # 2. Workspace with scene_workspace.json loads contained media_assets & rejects traversal.
    ws_dir = tmp_path / "media_ws"
    (ws_dir / "locales").mkdir(parents=True)
    (ws_dir / "media").mkdir(parents=True)
    img_b1 = ws_dir / "media" / "b1.png"
    img_b2 = ws_dir / "media" / "b2.png"
    img_b1.write_bytes(b"PNG_B1")
    img_b2.write_bytes(b"PNG_B2")
    (ws_dir / "alignment.json").write_text(_make_alignment("en-US").model_dump_json())
    (ws_dir / "locales" / "en-US.json").write_text(
        json.dumps({"locale": "en-US", "strings": {"k1": "Attention"}})
    )
    (ws_dir / "scene_workspace.json").write_text(
        json.dumps(
            {
                "episode_progress_range": [0.50, 0.75],
                "media_assets": {
                    "b1_hook": {"src": "media/b1.png", "mode": "backdrop"},
                    "b2_core": {"src": "media/b2.png", "mode": "pip_card"},
                    "b_bad": {"src": "../escape.png", "mode": "pip_card"},
                },
            }
        )
    )
    ws = load_scene_workspace(aspect="16:9", work_dir=ws_dir)
    assert set(ws.media_assets.keys()) == {"b1_hook", "b2_core"}
    assert ws.episode_progress_range == (0.5, 0.75)
    assert load_workspace_media_assets(ws_dir)["b2_core"]["src"] == str(img_b2.resolve())

    ly16 = ws.layout
    ly9 = CanvasLayout.for_aspect(AspectProfile.PORTRAIT_9X16)

    # 3. framed_media_card preserves exact 16:9 aspect ratio inside safe column & validates inputs.
    card = framed_media_card(img_b2, ly16, EDITORIAL_LIGHT, width_ratio=0.40, corner_radius=0.14)
    assert getattr(card, "_lucidia_media_card", False) is True
    shadow_mob, img_mob, border_mob = card.children
    assert img_mob.width <= ly16.safe_width * 0.40 + 1e-5
    assert (img_mob.width / img_mob.height) == pytest.approx(4.0 / 2.25, rel=1e-4)
    assert border_mob.kwargs["corner_radius"] == 0.14
    assert shadow_mob.pos[0] > 0.0 and shadow_mob.pos[1] < 0.0
    with pytest.raises(RenderError):
        framed_media_card(ws_dir / "missing.png", ly16, EDITORIAL_LIGHT)
    with pytest.raises(RenderError):
        framed_media_card(img_b2, ly16, EDITORIAL_LIGHT, width_ratio=1.5)

    # 4. media_backdrop_layer aspect-fills full frame with palette-matched scrim & telemetry flag.
    bd_light = media_backdrop_layer(img_b1, ly16, EDITORIAL_LIGHT, opacity=0.28)
    bd_dark = media_backdrop_layer(img_b1, ly16, STUDIO_DARK, opacity=0.25)
    assert getattr(bd_light, "_lucidia_ignore_telemetry", False) is True
    assert bd_light.children[0].width >= ly16.frame_width - 1e-4
    assert bd_light.children[0].height >= ly16.frame_height - 1e-4
    assert bd_light.children[0].opacity == pytest.approx(0.28)
    assert bd_light.children[1].kwargs["fill_color"] == EDITORIAL_LIGHT.background
    assert bd_dark.children[1].kwargs["fill_color"] == STUDIO_DARK.background

    # 5. BeatStage maps local progress cleanly into episode_progress_range [0.50..0.75].
    scene = mod.MovingCameraScene(ly16)
    stage = CameraStage(
        scene,
        layout=ly16,
        font_profile=ws.font_profile,
        total_duration=10.0,
        palette=EDITORIAL_LIGHT,
    )
    assert stage._max_progress_frac == pytest.approx(0.50)
    stage.hold(5.0)
    assert 0.60 <= stage._max_progress_frac <= 0.65
    stage.hold(5.0)
    assert stage._max_progress_frac == pytest.approx(0.75)

    # 6. CameraStage.present_with_media supports backdrop, split_right (beat_id & 9:16), and None.
    eq = mod.Text("softmax(QK^T / sqrt(d))")
    stage.present_with_media(eq, "b1_hook", mode="backdrop", duration=0.8)
    assert any(getattr(m, "_lucidia_backdrop_layer", False) for m in stage._active_beat)

    eq2 = mod.Text("O(log n)")
    stage.present_with_media(eq2, "b2_core", mode="split_right", header="Core Math", duration=1.2)
    media_cards = [m for m in stage._active_beat if getattr(m, "_lucidia_media_card", False)]
    assert len(media_cards) == 1
    # Left primary sits left of center while right framed card sits strictly right of center.
    assert eq2.pos[0] < 0.0 < media_cards[0].pos[0]

    # Portrait 9:16 stacks cleanly and image_path=None falls back to stage.present().
    scene9 = mod.MovingCameraScene(ly9)
    stage9 = CameraStage(scene9, layout=ly9, font_profile=ws.font_profile, palette=STUDIO_DARK)
    top_mob = mod.Text("Portrait Math")
    stage9.present_with_media(top_mob, img_b2, mode="split_right", duration=0.8)
    cards9 = [m for m in stage9._active_beat if getattr(m, "_lucidia_media_card", False)]
    assert len(cards9) == 1 and top_mob.pos[1] > cards9[0].pos[1]

    fallback_mob = mod.Text("Fallback")
    stage9.present_with_media(fallback_mob, None, mode="split_right", header="No Media")
    assert fallback_mob in stage9._active_beat
    # architecture_dag auto-chains adjacent nodes cleanly when edges is omitted.
    auto_dag = architecture_dag(
        [("a", "Prefill"), ("b", "Decode")], layout=ly16, font_profile=ws.font_profile
    )
    assert auto_dag._lucidia_dag_edge_pairs == ((0, 1),)
    # Pre-built mobject headers work gracefully on present_with_media without .strip() error.
    mob_hdr = mod.Text("Header Mobject")
    stage.present_with_media(mod.Text("Body"), "b2_core", mode="split_right", header=mob_hdr)
    assert mob_hdr in stage._active_beat
    # Confirm BeatStage.palette property, string/int architecture_dag, and markup_highlight color.
    assert stage.palette == EDITORIAL_LIGHT
    idx_dag = architecture_dag(
        ["Prefill", "Decode"], [(0, 1)], layout=ly16, font_profile=ws.font_profile
    )
    assert idx_dag._lucidia_dag_edge_pairs == ((0, 1),)
    mh_col = markup_highlight("Hi", layout=ly16, font_profile=ws.font_profile, color="#2563EB")
    assert mh_col.kwargs["color"] == "#2563EB"


# PR #46: Verify framed_media_card emits one atomic Gate A box (zero shadow/img/border IoU).
def test_pr46_framed_media_card_atomic_gate_a_and_dag_step_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirm framed_media_card passes Gate A without self-overlap and step_reveal unwraps DAG."""
    from lucidia_manim_kit import framed_media_card
    from lucidia_manim_kit.media import set_active_workspace_context

    set_active_workspace_context(media_assets={}, episode_progress_range=None, work_dir=None)

    mod = _install_living_manim(monkeypatch)
    base_mob: Any = type(mod.Text("x")).__bases__[0]

    class _FakeImg(base_mob):  # type: ignore[misc]
        """Fake raster ImageMobject for Gate A atomic-box verification."""

        def __init__(self, filename: str, **kw: Any) -> None:
            super().__init__(text=filename, width=4.0, height=2.25, **kw)

    setattr(mod, "ImageMobject", _FakeImg)  # noqa: B010
    img_path = tmp_path / "b2_chip.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(
        scene, layout=ly, font_profile=en, palette=EDITORIAL_LIGHT, total_duration=6.0
    )
    card = framed_media_card(img_path, ly, EDITORIAL_LIGHT)
    assert getattr(card, "_lucidia_atomic_box", False) is True
    assert str(getattr(card, "_lucidia_label", "")).startswith("media_card:")

    # Split-right presentation with primary DAG + framed_media_card must pass Gate A cleanly.
    dag = architecture_dag(["Prefill", "Decode"], layout=ly, font_profile=en)
    stage.present_with_media(dag, str(img_path), mode="split_right", header="Topology")
    boxes = extract_scene_bounding_boxes(scene, ly)
    assert any(b.label.startswith("media_card:") for b in boxes)
    gate_a = evaluate_gate_a(
        (FrameTelemetry(frame_index=0, timestamp_seconds=1.0, boxes=boxes),),
        scene_duration_seconds=6.0,
        alignment_duration_seconds=6.0,
        safe_margin=ly.safe_margin,
    )
    assert gate_a.passed, f"Gate A failed on split_right media card: {gate_a.violations}"

    # Passing a composite DAG Group to step_reveal unwraps its 2 logical nodes (ignoring arrow).
    stage.step_reveal(dag, cue_times=[2.0, 3.0])
    assert stage._elapsed >= 3.0
    # BeatClock.at resolves exact beat_id fallback while still failing closed on missing words.
    from src.studio.models import BeatSpan

    al_b = _make_alignment("en-US").model_copy(
        update={"beat_spans": (BeatSpan(beat_id="b1_hook", start_seconds=0.0, end_seconds=2.5),)}
    )
    clk_b = BeatClock(al_b)
    assert clk_b.at("b1_hook") == pytest.approx(0.0)
    with pytest.raises(AudioQaError):
        clk_b.at("nonexistent_token")


# PR #46 security: verify workspace containment, symlink rejection, and null-byte guards.
def test_pr46_media_path_containment_symlink_and_null_byte_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject traversal, symlinks, outside dict entries, and null bytes in media loading."""
    from lucidia_manim_kit.media import (
        _resolve_image_path,
        load_workspace_media_assets,
        set_active_workspace_context,
    )

    secret = tmp_path / "secret.png"
    secret.write_bytes(b"SECRET_PNG")
    ws = tmp_path / "workspace"
    (ws / "media").mkdir(parents=True)
    ok_img = ws / "media" / "ok.png"
    ok_img.write_bytes(b"OK_PNG")
    evil_link = ws / "evil_link.png"
    evil_link.symlink_to(secret)
    ws_json = ws / "scene_workspace.json"
    ws_json.write_text(
        json.dumps(
            {
                "media_assets": {
                    "ok": {"src": "media/ok.png", "mode": "pip_card"},
                    "escape": {"src": "../secret.png", "mode": "pip_card"},
                    "sym": {"src": "evil_link.png", "mode": "pip_card"},
                    "nul": {"src": "a\x00b.png", "mode": "pip_card"},
                }
            }
        ),
        encoding="utf-8",
    )
    # load_workspace_media_assets skips traversal, symlinks, and null bytes without crashing.
    loaded = load_workspace_media_assets(ws)
    assert list(loaded.keys()) == ["ok"]
    assert loaded["ok"]["src"] == str(ok_img.resolve())

    # _resolve_image_path enforces workspace containment even when CWD is workspace.
    monkeypatch.chdir(ws)
    try:
        set_active_workspace_context(media_assets={}, episode_progress_range=None, work_dir=None)
        assert _resolve_image_path(str(secret), media_assets={}, work_dir=ws) is None
        assert _resolve_image_path("../secret.png", media_assets={}, work_dir=ws) is None
        assert _resolve_image_path("evil_link.png", media_assets={}, work_dir=ws) is None
        assert (
            _resolve_image_path("b1", media_assets={"b1": {"src": str(secret)}}, work_dir=ws)
            is None
        )
        assert _resolve_image_path("a\x00b.png", media_assets={}, work_dir=ws) is None
        # Valid non-symlink image inside workspace resolves cleanly.
        assert _resolve_image_path("media/ok.png", media_assets={}, work_dir=ws) == ok_img.resolve()
        assert _resolve_image_path("ok", media_assets=loaded, work_dir=ws) == ok_img.resolve()
    finally:
        set_active_workspace_context(media_assets={}, episode_progress_range=None, work_dir=None)


# PR #49 Pillar D (Nits 4 & 6): Verify two-column Remotion-aligned footer & nested \text{} scrub.
def test_pr49_manim_two_column_footer_and_tex_underscore_scrub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r"""Verify LTR/RTL two-column footer alignment and nested \text{...\_...} scrubbing."""
    from lucidia_manim_kit.components import _sanitize_tex_text_underscores

    # 1. Nested \text{...} scrubbing handles escaped underscores, raw underscores & inner math.
    assert _sanitize_tex_text_underscores(r"\text{crossover\_point}") == r"\text{crossover point}"
    assert (
        _sanitize_tex_text_underscores(r"\text{outer \textbf{a\_b} c_d} + x_{i}")
        == r"\text{outer \textbf{a b} c d} + x_{i}"
    )
    assert (
        _sanitize_tex_text_underscores(r"\text{cost $a_1$ and \{ok\_tag\}}")
        == r"\text{cost $a_1$ and \{ok tag\}}"
    )
    assert _sanitize_tex_text_underscores(r"\sum_{i=1}^{n} x_i") == r"\sum_{i=1}^{n} x_i"

    # 2. dim_and_reveal_tex passes scrubbed expression to Manim MathTex cleanly.
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    ar = resolve_locale_font_profile("ar-SA")
    captured_tex: list[str] = []

    class _TexNode:
        def __init__(self, expr: str) -> None:
            self.width, self.height = 4.0, 0.8
            captured_tex.append(expr)

        def set_opacity(self, _op: float) -> _TexNode:
            return self

        def scale(self, _f: float) -> _TexNode:
            return self

    class _TexGroup:
        def __init__(self, *items: Any) -> None:
            self.children = items
            self.width, self.height = 4.0, 1.0

        def arrange(self, *_a: Any, **_kw: Any) -> _TexGroup:
            return self

        def scale(self, _f: float) -> _TexGroup:
            return self

    fake_tex_mod = types.SimpleNamespace(
        DOWN=[0.0, -1.0, 0.0],
        MathTex=lambda expr, **_kw: _TexNode(expr),
        Group=_TexGroup,
    )
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: fake_tex_mod if name == "manim" else importlib.import_module(name),
    )
    dim_and_reveal_tex([r"y = \text{crossover\_point} + x_{i}"], layout=ly, font_profile=en)
    assert captured_tex == [r"y = \text{crossover point} + x_{i}"]

    # 3. Two-column footer positions Lucidia Lab left and Source right (mirrored in RTL).
    mod = _install_geo_manim(monkeypatch)
    ltr_footer = attribution_footer("Google Developers Blog", layout=ly, font_profile=en)
    ltr_texts = [ch for ch in ltr_footer.children if type(ch).__name__ == "Text"]
    assert ltr_texts[0].kwargs["text"] == "Lucidia Lab"
    assert ltr_texts[1].kwargs["text"] == "Source: Google Developers Blog"
    assert ltr_texts[0].pos[0] < ltr_texts[1].pos[0]
    assert ltr_texts[0].pos[1] == pytest.approx(ltr_texts[1].pos[1], abs=1e-6)
    assert ltr_footer._lucidia_label == "footer:CC-BY-4.0"

    rtl_footer = attribution_footer("Google Developers Blog", layout=ly, font_profile=ar)
    rtl_texts = [ch for ch in rtl_footer.children if type(ch).__name__ == "Text"]
    assert rtl_texts[0].pos[0] > rtl_texts[1].pos[0]
    assert mod is not None


# PR #52 Slice 3: EDITORIAL_LIGHT default parity, workspace palette propagation & dark override.
def test_pr52_editorial_light_default_workspace_palette_and_components(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify EDITORIAL_LIGHT defaults, workspace palette inheritance, & fail-closed validation."""
    from lucidia_manim_kit.media import (
        framed_media_card,
        load_workspace_palette,
        media_backdrop_layer,
    )
    from lucidia_manim_kit.palettes import (
        EDITORIAL_LIGHT,
        STUDIO_DARK,
        get_active_palette,
        lucide_icon,
        resolve_palette,
        set_active_palette,
    )

    mod: Any = _install_camera_manim(monkeypatch)
    mod.MathTex = mod.Text
    mod.ImageMobject = lambda path: mod.Rectangle(width=4.0, height=2.25)
    mod.DOWN = [0.0, -1.0, 0.0]
    mod.Group.arrange = lambda self, *_a, **_kw: self
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")

    # 1. resolve_palette(None) defaults to EDITORIAL_LIGHT while studio_dark override stays exact.
    assert resolve_palette(None) is EDITORIAL_LIGHT
    assert resolve_palette("studio_dark") is STUDIO_DARK
    assert resolve_palette("dark") is STUDIO_DARK

    # 2. Standalone components default to EDITORIAL_LIGHT ink, surfaces, borders, and accents.
    set_active_palette(None)
    tex_grp = dim_and_reveal_tex([r"E = mc^2", r"F = ma"], layout=ly, active_index=0)
    assert tex_grp.children[0].kwargs["color"] == EDITORIAL_LIGHT.text_primary
    dag = architecture_dag(["In", "Out"], [("n0", "n1")], layout=ly, font_profile=en)
    assert dag._lucidia_dag_nodes[0].children[0].kwargs["fill_color"] == EDITORIAL_LIGHT.surface_alt
    assert dag._lucidia_dag_edges[0].kwargs["color"] == EDITORIAL_LIGHT.text_secondary
    cards = feature_cards([("Title", "Body")], layout=ly, font_profile=en)
    assert cards.children[0].children[0].kwargs["stroke_color"] == EDITORIAL_LIGHT.accent_primary
    icon = lucide_icon("cpu", size=0.4)
    assert icon.children[0].kwargs["color"] == EDITORIAL_LIGHT.accent_primary

    # 3. scene_workspace.json palette propagates into load_scene_workspace, BeatStage, and media.
    (tmp_path / "locales").mkdir()
    (tmp_path / "alignment.json").write_text(
        json.dumps(
            {
                "locale": "en-US",
                "total_duration_seconds": 4.0,
                "words": [{"word": "hello", "start": 0.0, "end": 0.5}],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "locales" / "en-US.json").write_text(json.dumps({"k": "hi"}), encoding="utf-8")
    img_p = tmp_path / "hero.png"
    img_p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    (tmp_path / "scene_workspace.json").write_text(
        json.dumps({"palette": "studio_dark"}), encoding="utf-8"
    )
    assert load_workspace_palette(tmp_path) == "studio_dark"
    load_scene_workspace(aspect="16:9", work_dir=tmp_path)
    assert get_active_palette() is STUDIO_DARK
    scene_d = mod.MovingCameraScene(ly)
    stage_d = CameraStage(scene_d, layout=ly, font_profile=en, total_duration=4.0)
    assert scene_d.camera.background_color == STUDIO_DARK.background
    assert stage_d._accent_color == STUDIO_DARK.accent_primary
    tex_d = dim_and_reveal_tex([r"a^2 + b^2 = c^2"], layout=ly, active_index=0)
    assert tex_d.children[0].kwargs["color"] == STUDIO_DARK.text_primary
    card_d = framed_media_card(img_p, layout=ly)
    assert card_d.children[2].kwargs["stroke_color"] == STUDIO_DARK.border
    bg_d = media_backdrop_layer(img_p, layout=ly)
    assert bg_d.children[1].kwargs["fill_color"] == STUDIO_DARK.background

    # 4. Invalid or non-string scene_workspace.json palette fails closed with RenderError.
    for bad_pal in ("neon_void", "", 42):
        (tmp_path / "scene_workspace.json").write_text(
            json.dumps({"palette": bad_pal}), encoding="utf-8"
        )
        with pytest.raises(RenderError):
            load_workspace_palette(tmp_path)
    # Absent or null palette returns None cleanly.
    (tmp_path / "scene_workspace.json").write_text(json.dumps({"palette": None}), encoding="utf-8")
    assert load_workspace_palette(tmp_path) is None
    set_active_palette(None)


# PR #52 Ratchet C: CameraStage.focus_zoom clamps zoom width so wide MathTex never clips 4% margins.
def test_pr52_focus_zoom_clamps_wide_target_inside_safe_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirm zooming onto a wide equation clamps camera width to avoid 4% safe-border clipping."""
    mod = _install_camera_manim(monkeypatch)
    ly = CanvasLayout.for_aspect(AspectProfile.LANDSCAPE_16X9)
    en = resolve_locale_font_profile("en-US")
    scene = mod.MovingCameraScene(ly)
    stage = CameraStage(scene, layout=ly, font_profile=en, total_duration=4.0)
    wide_eq = mod.Rectangle(width=11.4, height=1.2).move_to([0.0, 0.0, 0.0])
    stage.present(wide_eq, enter_time=0.2)
    stage.focus_zoom(wide_eq, scale_factor=0.65, duration=0.4, restore=False)
    # Clamped zoom width guarantees >= 6% side margin around wide_eq (never clips 4% Gate A border).
    assert scene.camera.frame.width >= wide_eq.width / 0.88 - 1e-4
    boxes = extract_scene_bounding_boxes(scene, ly)
    assert all(not b.clips_margin(ly.safe_margin) for b in boxes)
