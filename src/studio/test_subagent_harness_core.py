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


# Verify PR #28.2: MovingCameraScene + CameraStage, VDict, forbidden 3D/always_redraw, num_ctx.
def test_scene_linter_moving_camera_vdict_forbidden_3d_and_routing_num_ctx() -> None:
    """Confirm PR #28.2 linter guardrails and GPU-tier model_routing `num_ctx` contracts."""
    import pytest
    from pydantic import ValidationError

    from src.studio.exceptions import ModelRoutingError
    from src.studio.model_routing import (
        ModelEndpointSpec,
        ModelTier,
        NodeRole,
        context_length_for_profile,
        get_model_routing_profile,
    )

    # 1. MovingCameraScene + CameraStage + VDict["part"] + new kit symbols pass cleanly.
    v28_ok = (
        "from __future__ import annotations\n"
        "from manim import Circle, Create, MovingCameraScene, Square, VDict, Write\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, EDITORIAL_LIGHT, STUDIO_DARK, callout_pointer,\n"
        "    feature_cards, load_scene_workspace, lucide_icon, markup_highlight, resolve_palette,\n"
        ")\n"
        "class MotionScene(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        pal = resolve_palette(EDITORIAL_LIGHT)\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt, palette=pal)\n"
        "        cards = feature_cards(\n"
        "            [('A', s.get('k1'))], layout=lyt, font_profile=fnt, cols=2\n"
        "        )\n"
        "        st.present(cards, header=s.get('k1'))\n"
        "        vd = VDict([('a', Circle()), ('b', Square())])\n"
        "        self.play(Create(vd['a']), Write(vd['b']))\n"
        "        ptr = callout_pointer(vd['a'], s.get('k1'), layout=lyt, font_profile=fnt)\n"
        "        lbl = markup_highlight(s.get('k1'), layout=lyt, font_profile=fnt)\n"
        "        ico = lucide_icon('cpu')\n"
        "        st.step_reveal([ptr, lbl, ico], [0.2, 0.4, 0.6])\n"
        "        st.focus_zoom(vd['a'])\n"
        "        st.dock_and_zoom(cards, vd)\n"
        "        st.reveal_vdict_part(vd, 'a')\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        v28_ok, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    ).passed

    # 2. ThreeDScene, MultiCamera, and always_redraw are strictly forbidden.
    for bad_src in (
        (
            "from manim import ThreeDScene\n"
            "class Bad3D(ThreeDScene):\n"
            "    def construct(self) -> None:\n"
            "        self.wait(0.2)\n"
        ),
        (
            "from manim import MultiCamera\n"
            "class BadMulti(MultiCamera):\n"
            "    def construct(self) -> None:\n"
            "        self.wait(0.2)\n"
        ),
        (
            "from manim import Circle, Scene, always_redraw\n"
            "class BadRedraw(Scene):\n"
            "    def construct(self) -> None:\n"
            "        self.add(always_redraw(lambda: Circle()))\n"
        ),
    ):
        rep = lint_scene_candidate(bad_src, VisualStyle.MANIM_TECHNICAL)
        joined = "\n".join(rep.issues)
        assert not rep.passed
        assert (
            "Raw ThreeDScene, MultiCamera, and freehand always_redraw lambdas are forbidden; "
            "use MovingCameraScene + CameraStage."
        ) in joined

    # 3. Trailing clear_beat after CameraStage focus_zoom / step_reveal is flagged cleanly.
    trailing_clear = (
        "from manim import Circle, MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace\n"
        "class TrailingClear(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c = Circle()\n"
        "        st.present(c, header=s.get('k1'))\n"
        "        st.focus_zoom(c)\n"
        "        st.clear_beat()\n"
    )
    trail_rep = lint_scene_candidate(
        trailing_clear, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    )
    assert not trail_rep.passed
    assert any("Do NOT call stage.clear_beat()" in iss for iss in trail_rep.issues)

    # 4. ModelEndpointSpec.num_ctx & context_length_for_profile scale strictly by GPU tier.
    assert context_length_for_profile("local_a100_v2") == 32768
    assert context_length_for_profile("local_l4_v2") == 24576
    assert context_length_for_profile("local_t4_v2") == 16384
    assert context_length_for_profile("local_ollama_gpu_v1") == 16384
    for pid, expected_ctx in (
        ("local_a100_v2", 32768),
        ("local_l4_v2", 24576),
        ("local_t4_v2", 16384),
    ):
        prof = get_model_routing_profile(pid)
        for ep in prof.routes.values():
            if ep.provider == "ollama":
                assert ep.num_ctx == expected_ctx
            else:
                assert ep.num_ctx is None
    for v1_pid in ("cloud_gemini_v1", "local_ollama_gpu_v1", "hybrid_ultra_v1"):
        prof = get_model_routing_profile(v1_pid)
        assert all(ep.num_ctx is None for ep in prof.routes.values())
    assert (
        get_model_routing_profile("local_l4_v2").resolve(NodeRole.SCENE_CODER_INITIAL).num_ctx
        == 24576
    )
    with pytest.raises(ValidationError):
        ModelEndpointSpec(
            provider="ollama",
            model_name="gemma4:12b",
            tier=ModelTier.LITE_FAST,
            zero_cost_local=True,
            num_ctx=512,
        )
    with pytest.raises(ModelRoutingError):
        context_length_for_profile("nonexistent_profile")

    # 5. R6 multi-beat motion lint rejects static CameraStage slides and accepts cue_times/motion.
    static_cam = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class StaticCam(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c1 = feature_cards([('A', s.get('k1'))], layout=lyt, font_profile=fnt)\n"
        "        c2 = feature_cards([('B', s.get('k1'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(c1, header=s.get('k1'), cue_times=None)\n"
        "        st.hold(1.0)\n"
        "        st.present(c2, header=s.get('k1'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep_static_cam = lint_scene_candidate(
        static_cam, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    )
    assert not rep_static_cam.passed
    assert any(
        iss.startswith("[L12]") and "static present() + hold/hold_until() slides" in iss
        for iss in rep_static_cam.issues
    )

    # Non-None cue_times on present() counts as real progressive motion and passes cleanly.
    cued_cam = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class CuedCam(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c1 = feature_cards([('A', s.get('k1'))], layout=lyt, font_profile=fnt)\n"
        "        c2 = feature_cards([('B', s.get('k1'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(c1, header=s.get('k1'), cue_times=[0.4])\n"
        "        st.hold(1.0)\n"
        "        st.present(c2, header=s.get('k1'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        cued_cam, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    ).passed


# Verify attribution_footer collision lint and static lucide_icon name validation.
def test_attribution_footer_collision_and_lucide_icon_lint() -> None:
    """Reject passing attribution_footer function object and invented Lucide icon names."""
    bad_scene = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage,\n"
        "    attribution_footer,\n"
        "    load_scene_workspace,\n"
        "    lucide_icon,\n"
        "    safe_text,\n"
        ")\n"
        "class BadFooterIcon(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(\n"
        "            self, layout=lyt, font_profile=fnt, attribution_text=attribution_footer\n"
        "        )\n"
        "        ic = lucide_icon('message-square')\n"
        "        st.present(ic, header=s.get('k1'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep = lint_scene_candidate(bad_scene, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",))
    assert not rep.passed
    assert any("attribution_footer function object" in iss for iss in rep.issues)
    assert any(
        "Unknown Lucide icon 'message-square'" in iss and "clock" in iss for iss in rep.issues
    )

    # Valid icon name and string attribution_text pass cleanly.
    ok_scene = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace, lucide_icon\n"
        "class GoodFooterIcon(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(\n"
        "            self, layout=lyt, font_profile=fnt, attribution_text='Blog • CC-BY-4.0'\n"
        "        )\n"
        "        ic = lucide_icon('clock')\n"
        "        st.present(ic, header=s.get('k1'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        ok_scene, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    ).passed
