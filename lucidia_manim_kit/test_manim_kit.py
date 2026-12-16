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
    BeatClock,
    CanvasLayout,
    LocaleStringTable,
    architecture_dag,
    attribution_footer,
    code_card,
    dim_and_reveal_tex,
    load_scene_workspace,
    safe_text,
    srt_from_alignment,
    wrap_localized_text,
)
from src.curation.exceptions import LocaleError
from src.curation.locale_policy import resolve_locale_font_profile
from src.studio.exceptions import AudioQaError, RenderError, StudioError
from src.studio.models import AlignmentTrack, AspectProfile, WordTiming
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
    fake_manim.MathTex = lambda expr: _FakeMob(expr=expr, _width=4.0, _height=0.8)  # type: ignore[attr-defined]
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
