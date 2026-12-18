"""Co-located hermetic unit tests for `src.studio.scene_linter`."""

from __future__ import annotations

from src.studio.models import VisualStyle
from src.studio.scene_linter import lint_scene_candidate


# Verify pre-Manim linter catches multiple defects in one pass and accepts valid scenes.
def test_scene_linter_passes_valid_and_catches_multi_error_scene() -> None:
    """Confirm `lint_scene_candidate` accepts clean kit scenes and flags all defects."""
    # Exercise a complete Manim kit workspace scene with approved locale string keys.
    good = (
        "from __future__ import annotations\n"
        "from manim import Create, Scene, FadeIn, Group, Rectangle\n"
        "from lucidia_manim_kit import load_scene_workspace, safe_text, attribution_footer\n"
        "class Demo(Scene):\n    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        self.add(attribution_footer('CC', layout=lyt, font_profile=fnt))\n"
        "        lbl = safe_text(s.get('hook.title'), layout=lyt, font_profile=fnt)\n"
        "        self.play(Create(Rectangle()), run_time=0.5)\n"
        "        self.play(FadeIn(Group(lbl)), run_time=0.5)\n"
        "        if self.mobjects: self.play(*[FadeIn(m) for m in self.mobjects])\n"
        "        if clk.remaining() > 0.05: self.wait(clk.remaining())\n"
    )
    keys = ("hook.title",)
    assert lint_scene_candidate(good, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=keys).passed

    # Inject bare echo lines, self.rectangle, BLUE, bad safe_text kwarg, raw Text, and bad key.
    bad = (
        "from manim import Create, Group, Scene, Text, FadeOut, Write\n"
        "from lucidia_manim_kit import architecture_dag, load_scene_workspace, safe_text\n"
        "typing = typing\n__future__ = __future__\nclass Bad(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        self.rectangle(width=3, color=BLUE)\n"
        "        safe_text(s.get('bad.key'), bogus=1)\n        self.add(Text('raw'))\n"
        "        g = Group()\n"
        "        dag = architecture_dag([('a', 'A')], [], layout=lyt, font_profile=fnt)\n"
        "        self.play(Create(Group()))\n"
        "        self.play(Create(g))\n        self.play(Write(dag))\n"
        "        self.play()\n        self.play(run_time=0.5)\n"
        "        self.play(..., run_time=0.5)\n        self.play(*[])\n"
        "        self.play(*[FadeOut(m) for m in self.mobjects])\n"
        "        self.wait(0)\n"
    )
    rep = lint_scene_candidate(bad, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=keys)
    j = "\n".join(rep.issues)
    assert not rep.passed and "Undefined name 'typing'" in j and "Undefined name '__future__'" in j
    assert "self.rectangle" in j and "Undefined name 'BLUE'" in j and "bad.key" in j
    assert "Invalid call to safe_text" in j and "Forbidden raw Text" in j
    assert j.count("only works on VMobjects") == 3
    assert "requires >=1 Animation" in j and "not literals/Ellipsis" in j
    assert "self.play(*[])" in j and "Unguarded self.play(*[...self.mobjects])" in j
    assert "requires duration > 0" in j
    assert "[PREFLIGHT_LINT_FAILED]" in rep.format_feedback(bad)


# Verify linter blocks clock.total_duration writes, FadeOut(self.mobjects), and 2-arg get.
def test_scene_linter_catches_clock_write_mobjects_list_and_strings_get_arity() -> None:
    """Confirm linter blocks read-only clock writes, FadeOut(self.mobjects), and 2-arg get."""
    # Construct synthetic scene exercising all three Manim runtime traps.
    bad = (
        "from __future__ import annotations\n"
        "from manim import FadeOut, Scene\n"
        "from lucidia_manim_kit import attribution_footer, load_scene_workspace, safe_text\n"
        "class RuntimeTrap(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        self.add(attribution_footer('CC', layout=lyt, font_profile=fnt))\n"
        "        clk.total_duration = 10.0\n"
        "        self.clock.total_duration = 10.0\n"
        "        txt = s.get('hook.title', 'fallback')\n"
        "        self.add(safe_text(txt, layout=lyt, font_profile=fnt))\n"
        "        self.play(FadeOut(self.mobjects))\n"
    )
    rep = lint_scene_candidate(
        bad, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("hook.title",)
    )
    joined = "\n".join(rep.issues)
    assert not rep.passed
    assert joined.count("total_duration is read-only") == 2
    assert "Invalid Scene attribute 'self.clock'" in joined
    assert "FadeOut(self.mobjects) is invalid" in joined
    assert "strictly 1 positional arg" in joined


# Verify BeatClock.spend/at literal traps, layout.center rejection, and BeatStage pass-path.
def test_scene_linter_catches_clock_string_layout_center_and_accepts_beat_stage() -> None:
    """Confirm linter blocks `clock.spend(str)`, `layout.center`, and accepts `BeatStage`."""
    # Valid BeatStage + feature_cards + ORIGIN scene must pass cleanly.
    stage_ok = (
        "from __future__ import annotations\n"
        "from manim import ORIGIN, Scene\n"
        "from lucidia_manim_kit import BeatStage, feature_cards, load_scene_workspace\n"
        "class CleanStageScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = BeatStage(self, layout=lyt, font_profile=fnt)\n"
        "        cards = feature_cards([('A', s.get('k1'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(cards, header=s.get('k1'))\n"
        "        cards.move_to(ORIGIN)\n"
        "        st.hold(clk.spend(clk.at('cache')))\n"
    )
    assert lint_scene_candidate(
        stage_ok, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    ).passed

    # Invalid clock.spend("word"), clock.at(1.5), lyt.center, and Create(feature_cards(...)).
    traps = (
        "from manim import Create, Scene\n"
        "from lucidia_manim_kit import feature_cards, load_scene_workspace\n"
        "class BadStage(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        cards = feature_cards([('A', s.get('k1'))], layout=lyt, font_profile=fnt)\n"
        "        cards.move_to(lyt.center)\n"
        "        self.play(Create(cards))\n"
        "        self.wait(clk.spend('cache'))\n"
        "        self.wait(clk.at(1.5))\n"
    )
    rep = lint_scene_candidate(traps, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",))
    joined = "\n".join(rep.issues)
    assert not rep.passed
    assert "Invalid layout attr '.center'" in joined
    assert "only works on VMobjects" in joined
    assert "BeatClock.spend(t) needs float" in joined
    assert "BeatClock.at(word) requires a spoken word string" in joined
