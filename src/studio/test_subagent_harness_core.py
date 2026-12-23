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
        "        cards = feature_cards([('A', s.get('b1_body'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(cards, header=s.get('b1_title'))\n"
        "        cards.move_to(ORIGIN)\n"
        "        st.hold(clk.spend(clk.at('cache')))\n"
    )
    assert lint_scene_candidate(
        stage_ok, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("b1_title", "b1_body")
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
        "            [('A', s.get('b1_card'))], layout=lyt, font_profile=fnt, cols=2\n"
        "        )\n"
        "        st.present(cards, header=s.get('b1_title'))\n"
        "        vd = VDict([('a', Circle()), ('b', Square())])\n"
        "        self.play(Create(vd['a']), Write(vd['b']))\n"
        "        ptr = callout_pointer(vd['a'], s.get('b1_ptr'), layout=lyt, font_profile=fnt)\n"
        "        lbl = markup_highlight(s.get('b1_lbl'), layout=lyt, font_profile=fnt)\n"
        "        ico = lucide_icon('cpu')\n"
        "        st.step_reveal([ptr, lbl, ico], [0.2, 0.4, 0.6])\n"
        "        st.focus_zoom(vd['a'])\n"
        "        st.dock_and_zoom(cards, vd)\n"
        "        st.reveal_vdict_part(vd, 'a')\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        v28_ok,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_title", "b1_card", "b1_ptr", "b1_lbl"),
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
        "        c1 = feature_cards([('A', s.get('b1_card'))], layout=lyt, font_profile=fnt)\n"
        "        c2 = feature_cards([('B', s.get('b2_card'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(c1, header=s.get('b1_title'), cue_times=None)\n"
        "        st.hold(1.0)\n"
        "        st.present(c2, header=s.get('b2_title'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep_static_cam = lint_scene_candidate(
        static_cam,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_title", "b1_card", "b2_title", "b2_card"),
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
        "        c1 = feature_cards([('A', s.get('b1_card'))], layout=lyt, font_profile=fnt)\n"
        "        c2 = feature_cards([('B', s.get('b2_card'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(c1, header=s.get('b1_title'), cue_times=[0.4])\n"
        "        st.hold(1.0)\n"
        "        st.present(c2, header=s.get('b2_title'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        cued_cam,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_title", "b1_card", "b2_title", "b2_card"),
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


# Verify barrier_split/mini_bar_chart Group recognition, helper tracing, and R3 repair hints.
def test_living_beat_group_builders_helper_tracing_and_r3_fix_hints() -> None:
    """Confirm `scene_linter` handles new kit builders and `check_scene_source` emits R3 hints."""
    from src.adapters.agents.scene_coder.tools import check_scene_source

    # 1. barrier_split and mini_bar_chart are recognized as _GROUP_BUILDERS (rejected by Create).
    # Passing either builder directly to Create(...) must trigger VMobject lint rejection.
    group_trap = (
        "from __future__ import annotations\n"
        "from manim import Create, MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, barrier_split, load_scene_workspace, mini_bar_chart,\n"
        ")\n"
        "class GroupTrap(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        sp = barrier_split(\n"
        "            s.get('l_t'), [s.get('l_i')], s.get('r_t'), [s.get('r_i')],\n"
        "            layout=lyt, font_profile=fnt,\n"
        "        )\n"
        "        ch = mini_bar_chart([(s.get('b_l'), 4.0)], layout=lyt, font_profile=fnt)\n"
        "        self.play(Create(sp))\n"
        "        self.play(Create(ch))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep_grp = lint_scene_candidate(
        group_trap,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("l_t", "l_i", "r_t", "r_i", "b_l"),
    )
    assert not rep_grp.passed
    assert "\n".join(rep_grp.issues).count("only works on VMobjects; use FadeIn(...)") == 2

    # 2. Clean multi-beat Living Beat scene using helper methods and new kit primitives passes.
    # Helper _run_split returns `sp` so Beat 2 can morph_beat(sp, ch) and dock_and_zoom(ch, dag).
    clean_living = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, architecture_dag, barrier_split, load_scene_workspace,\n"
        "    mini_bar_chart, resolve_cue_times,\n"
        ")\n"
        "class LivingScene(MovingCameraScene):\n"
        "    def _run_split(self, st, lyt, fnt, s, clk) -> object:\n"
        "        sp = barrier_split(\n"
        "            s.get('b1_lt'), [s.get('b1_li')], s.get('b1_rt'), [s.get('b1_ri')],\n"
        "            layout=lyt, font_profile=fnt,\n"
        "        )\n"
        "        st.present(sp, header=s.get('b1_t'))\n"
        "        st.spotlight_sequence(sp, cue_times=resolve_cue_times(2, start_time=0.2))\n"
        "        st.hold_until(clk.beat_end('b1'))\n"
        "        return sp\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        sp = self._run_split(st, lyt, fnt, s, clk)\n"
        "        ch = mini_bar_chart([(s.get('b2_b1'), 3.0), (s.get('b2_b2'), 8.0)],\n"
        "                            layout=lyt, font_profile=fnt)\n"
        "        st.morph_beat(sp, ch, header=s.get('b2_t'))\n"
        "        dag = architecture_dag(\n"
        "            [('n1', s.get('b2_n1'))], [], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        st.dock_and_zoom(ch, dag)\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    living_keys = (
        "b1_t",
        "b1_lt",
        "b1_li",
        "b1_rt",
        "b1_ri",
        "b2_t",
        "b2_b1",
        "b2_b2",
        "b2_n1",
    )
    assert lint_scene_candidate(
        clean_living, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=living_keys
    ).passed

    # 3. check_scene_source emits R3 repair fix_hints and missing layout/font hints.
    # Duplicate header+body in Beat 1 and recycled Beat 1 key in Beat 2 trigger distinct-key hint.
    dup_src = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class DupHint(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c1 = feature_cards(\n"
        "            [(s.get('b1_t'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        st.present(c1, header=s.get('b1_t'), cue_times=[0.2])\n"
        "        c2 = feature_cards(\n"
        "            [(s.get('b2_h'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        st.present(c2, header=s.get('b2_t'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    chk = check_scene_source(dup_src, VisualStyle.MANIM_TECHNICAL, ("b1_t", "b1_b", "b2_t", "b2_h"))
    assert chk["ok"] is False and chk["error_type"] == "LINT_FAILED"
    assert any("Duplicate header-vs-body" in iss for iss in chk["issues"])
    assert any("Recycled text" in iss for iss in chk["issues"])
    assert any(
        "Use distinct string_keys for each beat's header and body" in h for h in chk["fix_hints"]
    )

    # Missing layout=layout and font_profile=font on barrier_split triggers kit kwarg fix_hint.
    missing_kw_barrier = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, barrier_split, load_scene_workspace\n"
        "class MissingKw(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        sp = barrier_split(s.get('lt'), [s.get('li')], s.get('rt'), [s.get('ri')])\n"
        "        st.present(sp, header=s.get('ht'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    chk_kw = check_scene_source(
        missing_kw_barrier, VisualStyle.MANIM_TECHNICAL, ("lt", "li", "rt", "ri", "ht")
    )
    assert chk_kw["ok"] is False
    assert any("BOTH layout=layout and font_profile=font" in h for h in chk_kw["fix_hints"])


# Regression test: assigned stage.present/morph_beat/dock_and_zoom must still trigger R3 checks.
def test_gate2_assigned_stage_calls_r3_duplication_and_recycling() -> None:
    """Ensure R3 checks fire when `present`, `morph_beat`, or `dock_and_zoom` are assigned."""
    # 1. `prev = st.present(...)` + `active = st.morph_beat(prev, ...)` (per animation_patterns).
    assigned_morph = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class AssignedMorphDup(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c1 = feature_cards(\n"
        "            [(s.get('b1_t'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        prev = st.present(c1, header=s.get('b1_t'), cue_times=[0.2])\n"
        "        c2 = feature_cards(\n"
        "            [(s.get('b2_c'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        active = st.morph_beat(prev, c2, header=s.get('b1_t'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep1 = lint_scene_candidate(
        assigned_morph,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_t", "b1_b", "b2_c"),
    )
    assert not rep1.passed
    assert any("Duplicate header-vs-body" in iss for iss in rep1.issues)
    assert any("Recycled text" in iss for iss in rep1.issues)

    # 2. Assigned standalone `b2 = morph_beat(...)` and `res = st.dock_and_zoom(...)`.
    assigned_standalone_and_dock = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, feature_cards, load_scene_workspace, morph_beat, safe_text,\n"
        ")\n"
        "class AssignedStandaloneDock(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c1 = feature_cards(\n"
        "            [(s.get('b1_c'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        b1 = st.present(c1, header=s.get('b1_h'), cue_times=[0.2])\n"
        "        c2 = feature_cards(\n"
        "            [(s.get('b2_c'), s.get('b2_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        b2 = morph_beat(st, b1, c2, header=s.get('b2_h'))\n"
        "        det = safe_text(s.get('b1_b'), layout=lyt, font_profile=fnt)\n"
        "        res = st.dock_and_zoom(b2, det)\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep2 = lint_scene_candidate(
        assigned_standalone_and_dock,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_c", "b1_b", "b1_h", "b2_c", "b2_b", "b2_h"),
    )
    assert not rep2.passed
    assert any("Recycled text (strings.get('b1_b'))" in iss for iss in rep2.issues)


# Verify barrier_split icon lint, DAG helper bans, step_reveal parity & prose-var detection.
def test_scene_contract_lint_icons_dag_methods_step_len_and_prose_vars() -> None:
    """Catch invalid barrier icons, .get_node/.get_edge_center, cue mismatch, and prose vars."""
    bad_contracts = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, architecture_dag, barrier_split, load_scene_workspace, safe_text,\n"
        ")\n"
        "class BadContracts(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        left_title = 'Traditional Eval'\n"
        "        sp = barrier_split(\n"
        "            left_title, [s.get('li')], s.get('rt'), [s.get('ri')],\n"
        "            layout=lyt, font_profile=fnt,\n"
        "            left_icon='message-square', right_icon='eye-off',\n"
        "        )\n"
        "        dag = architecture_dag([('a', s.get('n1'))], [], layout=lyt, font_profile=fnt)\n"
        "        _ = dag.get_node('a')\n"
        "        _ = dag.get_edge_center('a', 'b')\n"
        "        items = [sp, dag, sp, dag]\n"
        "        cues = [0.5, 1.0, 1.5]\n"
        "        st.step_reveal(items, cues)\n"
        "        hdr = 'Hardcoded Header'\n"
        "        st.present(sp, header=hdr)\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep = lint_scene_candidate(
        bad_contracts,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("li", "rt", "ri", "n1"),
    )
    assert not rep.passed
    joined = "\n".join(rep.issues)
    assert "Unknown Lucide icon 'message-square' in barrier_split(left_icon=...)" in joined
    assert "Unknown Lucide icon 'eye-off' in barrier_split(right_icon=...)" in joined
    assert "Do NOT call .get_node()" in joined
    assert "Do NOT call .get_edge_center()" in joined
    assert "step_reveal items count (4) does not match cue_times count (3)" in joined
    assert "Hardcoded UI string via variable 'left_title'" in joined
    assert "Hardcoded UI string via variable 'hdr'" in joined

    # Clean barrier_split with valid Lucide icons and matched step_reveal passes cleanly.
    ok_contracts = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, barrier_split, load_scene_workspace\n"
        "class OkContracts(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        sp = barrier_split(\n"
        "            s.get('lt'), [s.get('li')], s.get('rt'), [s.get('ri')],\n"
        "            layout=lyt, font_profile=fnt,\n"
        "            left_icon='code', right_icon='alert',\n"
        "        )\n"
        "        st.present(sp, header=s.get('ht'))\n"
        "        st.step_reveal([sp, sp], [0.5, 1.5])\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        ok_contracts,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("lt", "li", "rt", "ri", "ht"),
    ).passed


# Verify self.* tracking, transitive helper role propagation, zero bare leakage, and traps.
def test_self_attrs_helper_propagation_chained_group_subscript_and_richness() -> None:
    """Verify `self.*` tracking, transitive helper roles, chained Group, subscript, richness."""
    # 1. Clean self.* scene across setup()/construct()/helper() passes without false positives.
    self_clean = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene, ORIGIN\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class SelfClean(MovingCameraScene):\n"
        "    def _render_beat(self) -> None:\n"
        "        cards = feature_cards(\n"
        "            [(self.strings.get('b1_c'), self.strings.get('b1_b'))],\n"
        "            layout=self.layout, font_profile=self.font,\n"
        "        )\n"
        "        cards.move_to(ORIGIN)\n"
        "        self.stage.present(cards, header=self.strings.get('b1_h'), cue_times=[0.2])\n"
        "    def construct(self) -> None:\n"
        "        self.layout, self.clock, self.strings, self.font = load_scene_workspace(\n"
        "            aspect='LANDSCAPE_16X9'\n"
        "        )\n"
        "        self.stage = CameraStage(self, layout=self.layout, font_profile=self.font)\n"
        "        self._render_beat()\n"
        "        self.stage.hold_until(self.clock.total_duration)\n"
    )
    assert lint_scene_candidate(
        self_clean,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_c", "b1_b", "b1_h"),
    ).passed

    # 2. self.* defects across construct() and helper() are caught accurately.
    self_bad = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class SelfBad(MovingCameraScene):\n"
        "    def _helper(self) -> None:\n"
        "        c = feature_cards(\n"
        "            [(self.strings.get('bad.key'), self.strings.get('k1'))],\n"
        "            layout=self.layout, font_profile=self.font,\n"
        "        )\n"
        "        c.move_to(self.layout.center)\n"
        "        with self.stage.present(c, header=self.strings.get('k2')):\n"
        "            self.wait(self.clock.spend('word'))\n"
        "    def construct(self) -> None:\n"
        "        self.layout, self.clock, self.strings, self.font = load_scene_workspace(\n"
        "            aspect='LANDSCAPE_16X9'\n"
        "        )\n"
        "        self.stage = CameraStage(self, layout=self.layout, font_profile=self.font)\n"
        "        self._helper()\n"
        "        self.stage.clear_beat()\n"
    )
    # Verify multi-attribute self.* diagnostics across helper and construct methods.
    rep_self = lint_scene_candidate(
        self_bad, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2")
    )
    j_self = "\n".join(rep_self.issues)
    assert not rep_self.passed
    assert "Bad key 'bad.key'" in j_self
    assert "Invalid layout attr '.center'" in j_self
    assert "BeatClock.spend(t) needs float" in j_self
    assert "Do NOT use 'with stage.present(...)'" in j_self
    assert "Do NOT call stage.clear_beat()" in j_self

    # 3. Transitive helper role propagation (construct -> _beat -> _sub) defined BEFORE construct.
    helper_bad = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class HelperProp(MovingCameraScene):\n"
        "    def _sub(self, st_sub, ly_sub, ck_sub, str_sub) -> None:\n"
        "        c = feature_cards(\n"
        "            [(str_sub.get('sub.bad'), str_sub.get('k1'))],\n"
        "            layout=ly_sub, font_profile=self.font,\n"
        "        )\n"
        "        c.move_to(ly_sub.center)\n"
        "        with st_sub.present(c, header=str_sub.get('k2')):\n"
        "            self.wait(ck_sub.spend('oops'))\n"
        "    def _beat(self, st_b, ly_b, ck_b, str_b) -> None:\n"
        "        self._sub(st_b, ly_b, ck_b, str_b)\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, self.font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        stg = CameraStage(self, layout=lyt, font_profile=self.font)\n"
        "        self._beat(stg, lyt, clk, s)\n"
        "        stg.hold_until(clk.total_duration)\n"
    )
    # _sub sits before construct() in AST order; BFS propagation must still bind all 4 roles.
    rep_helper = lint_scene_candidate(
        helper_bad, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2")
    )
    j_helper = "\n".join(rep_helper.issues)
    assert not rep_helper.passed
    assert "Bad key 'sub.bad'" in j_helper
    assert "Invalid layout attr '.center'" in j_helper
    assert "BeatClock.spend(t) needs float" in j_helper
    assert "Do NOT use 'with stage.present(...)'" in j_helper

    # 4. Zero bare-name leakage from construct() into an unrelated module function.
    no_leak = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class MainScene(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        stg = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        c = feature_cards([(s.get('k1'), s.get('k2'))], layout=lyt, font_profile=fnt)\n"
        "        stg.present(c, header=s.get('k3'), cue_times=[0.2])\n"
        "        stg.hold_until(clk.total_duration)\n"
        "def unrelated_fn(s, clk, lyt) -> object:\n"
        "    _ = s.get('any_dict_key')\n"
        "    _ = clk.spend('not_a_beat_clock')\n"
        "    return lyt.center\n"
    )
    # Plain helper function parameters s/clk/lyt must not inherit construct() local roles.
    assert lint_scene_candidate(
        no_leak, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2", "k3")
    ).passed

    # 5. Chained Create(Group(...).arrange(DOWN)) and subscript bad keys are rejected.
    chained_and_sub = (
        "from __future__ import annotations\n"
        "from manim import Create, DOWN, Group, MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace, safe_text\n"
        "class ChainedSub(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, strings, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        self.strings = strings\n"
        "        stg = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        # Exercise both bare strings['bad.key'] and self.strings['bad.key'] subscripts.\n"
        "        t1 = safe_text(strings['bad.key'], layout=lyt, font_profile=fnt)\n"
        "        t2 = safe_text(self.strings['self.bad.key'], layout=lyt, font_profile=fnt)\n"
        "        self.play(Create(Group(t1, t2).arrange(DOWN)))\n"
        "        stg.hold_until(clk.total_duration)\n"
    )
    rep_cs = lint_scene_candidate(
        chained_and_sub, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",)
    )
    j_cs = "\n".join(rep_cs.issues)
    assert not rep_cs.passed
    assert "Bad key 'bad.key'" in j_cs
    assert "Bad key 'self.bad.key'" in j_cs
    assert "only works on VMobjects" in j_cs

    # 6. SurroundingRectangle Beat 2+ richness & multi-level helper motion pass cleanly.
    rich_multi_helper = (
        "from __future__ import annotations\n"
        "from manim import Group, MovingCameraScene, SurroundingRectangle\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, feature_cards, load_scene_workspace, safe_text,\n"
        ")\n"
        "class RichHelperScene(MovingCameraScene):\n"
        "    def _sub_focus(self, stg, mob) -> None:\n"
        "        stg.focus_zoom(mob)\n"
        "    def _beat_two(self, stg, lyt, fnt, s) -> None:\n"
        "        txt = safe_text(s.get('b2_body'), layout=lyt, font_profile=fnt)\n"
        "        framed = Group(SurroundingRectangle(txt), txt)\n"
        "        stg.present(framed, header=s.get('b2_hdr'))\n"
        "        self._sub_focus(stg, framed)\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        stg = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        b1 = feature_cards(\n"
        "            [(s.get('b1_c'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        stg.present(b1, header=s.get('b1_hdr'), cue_times=[0.2])\n"
        "        self._beat_two(stg, lyt, fnt, s)\n"
        "        b3 = feature_cards(\n"
        "            [(s.get('b3_c'), s.get('b3_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        stg.present(b3, header=s.get('b3_hdr'))\n"
        "        stg.spotlight_sequence(b3, cue_times=[1.0])\n"
        "        stg.hold_until(clk.total_duration)\n"
    )
    rep_rich = lint_scene_candidate(
        rich_multi_helper,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=(
            "b1_c",
            "b1_b",
            "b1_hdr",
            "b2_body",
            "b2_hdr",
            "b3_c",
            "b3_b",
            "b3_hdr",
        ),
    )
    assert rep_rich.passed, f"Unexpected lint failures: {rep_rich.issues}"

    # 7. Regression: transitive helper role propagation when helper is also called earlier.
    recheck_helper = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace, safe_text\n"
        "class OrderScene(MovingCameraScene):\n"
        "    def _sub(self, tbl):\n"
        "        return tbl.get('nonexistent_key')\n"
        "    def _beat1(self, tbl):\n"
        "        return self._sub(tbl)\n"
        "    def construct(self) -> None:\n"
        "        lay, clk, s, fp = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        stg = CameraStage(self, layout=lay, font_profile=fp)\n"
        "        d = {'nonexistent_key': 'ok'}\n"
        "        _ = self._sub(d)\n"
        "        _ = self._beat1(s)\n"
        "        mob = safe_text(s.get('k_title'), layout=lay, font_profile=fp)\n"
        "        stg.present(mob, header=s.get('k_hdr'), cue_times=[0.2])\n"
        "        stg.hold_until(clk.total_duration)\n"
    )
    # _beat1(s) -> _sub(tbl) must still validate tbl.get('nonexistent_key') despite earlier _sub(d).
    rep_recheck = lint_scene_candidate(
        recheck_helper, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k_title", "k_hdr")
    )
    assert not rep_recheck.passed
    assert any("Bad key 'nonexistent_key'" in iss for iss in rep_recheck.issues)


# Regression test: setup() self.* R3 tracking and strings['k'] subscript parity.
def test_setup_self_r3_and_subscript_duplication_raw_present() -> None:
    """Catch setup()-initialized R3 duplication/recycling and strings['k'] lint traps."""
    # 1. setup(self) binds self.stage/self.strings plus a local `tmp` that must not leak.
    setup_r3_scene = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class SetupR3Scene(MovingCameraScene):\n"
        "    def setup(self) -> None:\n"
        "        super().setup()\n"
        "        self.layout, self.clock, self.strings, self.font = load_scene_workspace(\n"
        "            aspect='LANDSCAPE_16X9'\n"
        "        )\n"
        "        self.stage = CameraStage(self, layout=self.layout, font_profile=self.font)\n"
        "        tmp = self.strings.get('b1_b')\n"
        "        _ = tmp\n"
        "    def construct(self) -> None:\n"
        "        tmp = self.strings.get('b2_h')\n"
        "        c1 = feature_cards(\n"
        "            [(self.strings.get('b1_t'), self.strings.get('b1_b'))],\n"
        "            layout=self.layout, font_profile=self.font,\n"
        "        )\n"
        "        self.stage.present(c1, header=self.strings.get('b1_t'), cue_times=[0.2])\n"
        "        c2 = feature_cards(\n"
        "            [(tmp, self.strings.get('b1_b'))],\n"
        "            layout=self.layout, font_profile=self.font,\n"
        "        )\n"
        "        self.stage.present(c2, header=self.strings.get('b2_t'))\n"
        "        self.stage.hold_until(self.clock.total_duration)\n"
    )
    # R3 must flag Beat 1 header/body duplication and Beat 2 recycling from setup()-bound self.*.
    rep_setup = lint_scene_candidate(
        setup_r3_scene,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1_t", "b1_b", "b2_h", "b2_t"),
    )
    j_setup = "\n".join(rep_setup.issues)
    assert not rep_setup.passed
    assert "Duplicate header-vs-body text (strings.get('b1_t'))" in j_setup
    assert "Recycled text (strings.get('b1_b')) in Beat 2" in j_setup
    assert "b2_h" not in j_setup

    # 2. strings['k'] subscript triggers both R3 duplication and raw-string present() rejection.
    subscript_scene = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace\n"
        "class SubscriptParityScene(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, strings, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        stage = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        "        cards = feature_cards(\n"
        "            [(strings['k1'], strings['k2'])], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        stage.present(cards, header=strings['k1'], cue_times=[0.2])\n"
        "        stage.present(strings['k3'], header=strings['k4'])\n"
        "        stage.hold_until(clk.total_duration)\n"
    )
    # Verify both subscript R3 header/body check and raw content rejection fire together.
    rep_sub = lint_scene_candidate(
        subscript_scene,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("k1", "k2", "k3", "k4"),
    )
    j_sub = "\n".join(rep_sub.issues)
    assert not rep_sub.passed
    assert "Duplicate header-vs-body text (strings.get('k1'))" in j_sub
    assert "stage.present(content) requires a Manim mobject" in j_sub
