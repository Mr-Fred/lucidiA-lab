"""Co-located hermetic tests for the native ADK 2.16.1 Studio graph (`src.studio.graph`).

Enforces zero real network sockets via a Windows-compatible `socketpair` guard,
verifies strict `P2-G1` ADK quarantine and zero hardcoded model literals, and
exercises `P2-EC-07` through `P2-EC-11`, `P2-EC-13`, native `RequestInput` HITL
routers (`clarify`, `gate2`, `rescue`), and cross-instance `SqliteSessionService`.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import re
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from google.adk.sessions import BaseSessionService, InMemorySessionService
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.adk.workflow import Edge
from pydantic import ValidationError

from src.adapters.agent_runtime.backends.google_adk.artifacts import open_adk_artifact_store
from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.fakes.fake_ports import FakeStorage
from src.adapters.fakes.fake_studio_ports import (
    FakeArtifactStorePort,
    FakeAudioTranscriptionPort,
    FakeRendererPort,
    FakeSceneCoderPort,
    FakeScriptSynthesisPort,
    FakeTtsPort,
    FakeVisionCriticPort,
    VisionCriticCall,
)
from src.curation.content_models import BudgetUsageEntry, ContentItem, ContentState, VideoFormat
from src.curation.exceptions import BudgetExceededError, LocaleError
from src.curation.locale_policy import resolve_locale_font_profile
from src.curation.synthesis_brief import (
    SynthesisBrief,
    build_synthesis_brief,
    verify_brief_integrity,
)
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.ports.studio_port import (
    AudioTranscriptionResult,
    RenderResult,
    StudioBudgetGuardPort,
    TtsSynthesisResult,
)
from src.studio import (
    AlignmentTrack,
    AspectProfile,
    BoundingBox,
    FrameTelemetry,
    LocalizedScriptPack,
    ModelRoutingProfile,
    NodeRole,
    PendingHitlInterrupt,
    RenderError,
    SceneArtifact,
    StudioError,
    StudioGraphOrchestrator,
    StudioGraphResult,
    StudioGraphStatus,
    VisualCritiqueVerdict,
    VisualStyle,
    WordTiming,
    build_studio_workflow,
    get_model_routing_profile,
    write_gate2_review_sheet,
)
from src.studio.exceptions import ClarificationRequestedError, HumanEscalationError
from src.studio.graph_state import (
    ClarificationResponse,
    Gate2Decision,
    LocaleSceneResult,
    RescueDecision,
    StudioRunState,
    hitl_kind_for_interrupt,
    load_run_state,
)
from src.studio.models import SceneBlueprint

# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

_STUDIO_DIR = Path(__file__).resolve().parent
_SRC_DIR = _STUDIO_DIR.parent
_STUDIO_PORT_PATH = _SRC_DIR / "ports" / "studio_port.py"
# Reject hardcoded Gemini, Gemma, or Piper model identifiers inside graph orchestration.
_MODEL_LITERAL_RE = re.compile(r"gemini-|gemma\d|fr_FR-siwis", re.IGNORECASE)
_CLEAN_MANIM_SOURCE = (
    "from __future__ import annotations\n"
    "from manim import Scene, Text\n\n"
    "class GeneratedScene(Scene):\n"
    "    def construct(self) -> None:\n"
    "        self.add(Text('Lucidia Graph Scene'))\n"
)


@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real network sockets while allowing `asyncio` event-loop self-pipes.

    Args:
        monkeypatch: Pytest monkeypatch fixture used to patch `socket` helpers.
    """
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local self-pipe socketpairs created by `asyncio` event loops."""
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        # Allow Windows loopback self-pipes or POSIX AF_UNIX self-pipes only.
        if sys.platform == "win32":
            allowed_win: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed_win.add(af_unix)
            if args and args[0] not in allowed_win:
                raise AssertionError("Non-loopback socketpair is forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-UNIX socketpair is forbidden in hermetic tests.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    class _GuardedSocket(_ORIG_SOCKET):
        """Socket subclass blocking direct construction outside event-loop `socketpair`."""

        def __new__(
            cls,
            family: int = socket.AF_INET,
            type_: int = socket.SOCK_STREAM,
            proto: int = 0,
            fileno: int | None = None,
        ) -> _GuardedSocket:
            # Reject direct AF_INET sockets outside the self-pipe guard.
            if (
                sys.platform == "win32"
                and in_self_pipe
                and family in {socket.AF_INET, socket.AF_INET6}
            ):
                return super().__new__(cls)
            if (
                sys.platform != "win32"
                and in_self_pipe
                and family == getattr(socket, "AF_UNIX", None)
                and fileno is not None
            ):
                return super().__new__(cls)
            raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _guarded_connect(self: socket.socket, address: Any) -> None:
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup."""
        # Only permit connect() during Windows asyncio self-pipe setup.
        if (
            sys.platform == "win32"
            and in_self_pipe
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in {"127.0.0.1", "::1"}
        ):
            _ORIG_CONNECT(self, address)
            return
        raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _forbid_net(*args: Any, **kwargs: Any) -> Any:
        """Reject DNS lookups and TCP connection helpers in hermetic tests."""
        raise AssertionError("Real DNS or network connections are forbidden in hermetic tests.")

    # Patch stdlib socket creation, connect, and DNS resolution across the test.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)


# Typed fake bundle keeping orchestrator tests strict under mypy.
@dataclasses.dataclass(frozen=True)
class _StudioBundle:
    """Bundled `StudioGraphOrchestrator` and typed in-memory Studio port fakes."""

    orchestrator: StudioGraphOrchestrator
    script: FakeScriptSynthesisPort
    tts: FakeTtsPort
    asr: FakeAudioTranscriptionPort
    coder: FakeSceneCoderPort
    renderer: FakeRendererPort
    vision: FakeVisionCriticPort


def _make_brief(
    target_locales: Sequence[str] = ("fr-FR",),
    *,
    brief_id: str = "brief-graph-01",
) -> SynthesisBrief:
    """Build a valid `SynthesisBrief` v1 handoff for Studio graph tests."""
    # Build approved ContentItem and TriageEvaluation fixtures before hashing brief.
    item = ContentItem(
        item_id="item-graph-01",
        source_id="chrome_blog",
        canonical_url="https://developer.chrome.com/blog/kv-cache",
        source_locale="en-US",
        title="KV-Cache Architecture",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="a" * 64,
        simhash_64="0" * 16,
        attribution_text="chrome_blog (CC-BY-4.0) — https://developer.chrome.com/blog/kv-cache",
        discovered_at="2026-12-14T00:00:00Z",
        updated_at="2026-12-14T00:00:00Z",
    )
    evaluation = TriageEvaluation(
        eval_id="eval-graph-01",
        item_id="item-graph-01",
        revision_id="rev-graph-01",
        audience_profile_id="francophone_africa_v1",
        scores=TriageScores(
            conceptual_depth=88,
            visual_explainability=90,
            learner_relevance=86,
            language_gap=82,
            hook_strength=84,
        ),
        weighted_score=87.0,
        recommended_format=VideoFormat.DUAL_FUNNEL,
        next_state=ContentState.APPROVED_FOR_SYNTHESIS,
        learner_angles_by_locale={
            "fr-FR": "Comprendre le KV-Cache",
            "en-US": "How KV-Cache reduces latency",
            "pt-BR": "Como o KV-Cache reduz latencia",
            "ar-MA": "فهم ذاكرة KV-Cache",
        },
        rationale="Clear visual execution plan.",
        model_name="gemini-3.8-flash",
        evaluated_at="2026-12-14T00:00:00Z",
    )
    return build_synthesis_brief(
        brief_id=brief_id,
        primary_item=item,
        evaluation=evaluation,
        clustered_items=(),
        target_locales=target_locales,
        target_format=VideoFormat.DUAL_FUNNEL,
        merged_source_markdown="# KV-Cache\n\nDetailed explainer.",
        preserved_tech_terms=("KV-Cache", "WebGPU"),
    )


def _make_alignment(locale: str, tokens: Sequence[str]) -> AlignmentTrack:
    """Build a monotonic `AlignmentTrack` matching `FakeRendererPort` timing."""
    # Space words evenly at 0.5s intervals to match FakeRendererPort timing.
    words = tuple(
        WordTiming(word=tok, start=float(idx) * 0.5, end=float(idx + 1) * 0.5)
        for idx, tok in enumerate(tokens)
    )
    return AlignmentTrack(
        locale=locale,
        words=words,
        total_duration_seconds=max(1.0, float(len(words)) * 0.5),
    )


def _make_render_result(
    locale: str,
    *,
    clipped: bool = False,
    duration: float = 1.0,
    scene_id: str = "brief-graph-01-scene-1",
) -> RenderResult:
    """Build a deterministic `RenderResult` passing or failing Gate A clipping."""
    artifact = SceneArtifact(
        scene_id=scene_id,
        locale=locale,
        visual_style=VisualStyle.MANIM_TECHNICAL,
        source_code=_CLEAN_MANIM_SOURCE,
        preview_path=f"renders/{locale}/{scene_id}_preview.mp4",
        contact_sheet_path=f"renders/{locale}/{scene_id}_sheet.png",
        final_mp4_path=f"renders/{locale}/{scene_id}.mp4",
    )
    # Use x_min=0.01 inside the 0.04 safe margin to trigger Gate A clipping.
    box = (
        BoundingBox(x_min=0.01, y_min=0.1, x_max=0.5, y_max=0.5, label="clipped")
        if clipped
        else BoundingBox(x_min=0.1, y_min=0.1, x_max=0.9, y_max=0.9, label="main")
    )
    frame = FrameTelemetry(
        frame_index=0,
        timestamp_seconds=0.0,
        boxes=(box,),
        is_blank=False,
        frame_hash=f"hash-{locale}",
        active_pixel_ratio=0.25,
    )
    return RenderResult(
        artifact=artifact, frame_telemetry=(frame,), scene_duration_seconds=duration
    )


def _make_orchestrator(
    ordered_locales: Sequence[str],
    *,
    profile_id: str = "hybrid_ultra_v1",
    routing_override: ModelRoutingProfile | None = None,
    blueprint_outcomes: Sequence[SceneBlueprint | Exception] | None = None,
    locale_pack_outcomes: Sequence[LocalizedScriptPack | Exception] | None = None,
    asr_outcomes_override: Sequence[AudioTranscriptionResult | Exception] | None = None,
    coder_outcomes: Sequence[str | Exception] | None = None,
    renderer_outcomes: Sequence[RenderResult | Exception] | None = None,
    vision_outcomes: Sequence[VisualCritiqueVerdict | Exception] | None = None,
    budget_guard: StudioBudgetGuardPort | None = None,
    billing_month: str = "2026-12",
    allow_soft_override: bool = False,
    session_service: BaseSessionService | None = None,
) -> _StudioBundle:
    """Assemble a hermetic `StudioGraphOrchestrator` with aligned Stage B ASR fakes."""
    # Seed ASR alignment outcomes matching FakeScriptSynthesisPort beats.
    asr_outcomes: Sequence[AudioTranscriptionResult | Exception] = asr_outcomes_override or [
        AudioTranscriptionResult(
            locale=loc,
            transcript=f"[{loc}] Explain",
            alignment=_make_alignment(loc, (loc, "Explain")),
        )
        for loc in ordered_locales
    ]
    script = FakeScriptSynthesisPort(
        blueprint_outcomes=blueprint_outcomes, locale_pack_outcomes=locale_pack_outcomes
    )
    tts = FakeTtsPort()
    asr = FakeAudioTranscriptionPort(outcomes=asr_outcomes)
    coder = FakeSceneCoderPort(outcomes=coder_outcomes)
    renderer = FakeRendererPort(outcomes=renderer_outcomes)
    vision = FakeVisionCriticPort(outcomes=vision_outcomes)
    orch = StudioGraphOrchestrator(
        routing=routing_override or get_model_routing_profile(profile_id),
        script_port=script,
        tts_port=tts,
        transcription_port=asr,
        coder_port=coder,
        renderer_port=renderer,
        vision_port=vision,
        budget_guard=budget_guard,
        billing_month_fn=lambda: billing_month,
        allow_soft_override=allow_soft_override,
        session_service=session_service,
    )
    return _StudioBundle(
        orchestrator=orch,
        script=script,
        tts=tts,
        asr=asr,
        coder=coder,
        renderer=renderer,
        vision=vision,
    )


def _approve(bundle: _StudioBundle, brief: SynthesisBrief, reviews_dir: Path) -> StudioGraphResult:
    """Run `start()` -> assert `AWAITING_HITL_GATE2` -> `resume(approve)`."""

    # Drive start() through Gate 2 pause, then resume with human approval.
    async def _go() -> StudioGraphResult:
        paused = await bundle.orchestrator.start(brief=brief, reviews_dir=reviews_dir)
        assert paused.status is StudioGraphStatus.AWAITING_HITL_GATE2
        assert paused.pending_interrupt is not None
        return await bundle.orchestrator.resume(
            session_id=paused.session_id,
            interrupt_id=paused.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )

    return asyncio.run(_go())


# P2-G1: Enforce ADK 2.16.1 quarantine and zero hardcoded models.
def test_adk_quarantine_and_zero_hardcoded_models() -> None:
    """Verify non-test `google.adk` quarantine, zero model literals, and 18-node Workflow."""
    non_test_py = sorted(p for p in _SRC_DIR.rglob("*.py") if not p.name.startswith("test_"))
    adk_importers: list[str] = []
    studio_adapter_hits: list[str] = []

    # Walk AST imports across all non-test modules under src/.
    for py_file in non_test_py:
        rel_path = py_file.relative_to(_SRC_DIR).as_posix()
        is_non_test_studio = py_file.parent == _STUDIO_DIR
        is_studio_or_port = is_non_test_studio or py_file == _STUDIO_PORT_PATH
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        targets: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod and not (rel_path == "studio/graph.py" and mod == "google"):
                    targets.append(mod)
                for alias in node.names:
                    targets.append(f"{mod}.{alias.name}" if mod else alias.name)
        for target in targets:
            if target == "google.adk" or target.startswith("google.adk."):
                adk_importers.append(rel_path)
            elif is_studio_or_port and (target == "google" or target.startswith("google.")):
                studio_adapter_hits.append(f"{rel_path}: {target}")
            if is_studio_or_port and (
                target == "src.adapters" or target.startswith("src.adapters.")
            ):
                studio_adapter_hits.append(f"{rel_path}: {target}")

    adk_backend_importers = {
        p for p in adk_importers if p.startswith("adapters/agent_runtime/backends/google_adk/")
    }
    assert set(adk_importers) - adk_backend_importers == {
        "studio/graph.py",
        "adapters/studio_cli_runner.py",
    }
    assert adk_backend_importers
    assert studio_adapter_hits == []

    # Verify studio_cli_runner.py contains zero top-level google.adk imports.
    runner_tree = ast.parse((_SRC_DIR / "adapters" / "studio_cli_runner.py").read_text("utf-8"))
    for stmt in runner_tree.body:
        if isinstance(stmt, ast.Import):
            assert all(not a.name.startswith("google.adk") for a in stmt.names)
        elif isinstance(stmt, ast.ImportFrom):
            assert not (stmt.module or "").startswith("google.adk")

    # Verify zero hardcoded model strings appear across graph orchestration modules.
    for mod_name in ("graph.py", "graph_steps.py", "graph_hitl.py", "graph_artifacts.py"):
        mod_text = (_STUDIO_DIR / mod_name).read_text(encoding="utf-8")
        mod_tree = ast.parse(mod_text)
        for node in ast.walk(mod_tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert _MODEL_LITERAL_RE.search(node.value) is None, (
                    f"Hardcoded model literal found in {mod_name}: {node.value!r}"
                )

    # Verify graph_steps.py split keeps all 3 step/HITL/artifact modules <= 350 logical LOC.
    for split_mod in ("graph_steps.py", "graph_hitl.py", "graph_artifacts.py"):
        raw_text = (_STUDIO_DIR / split_mod).read_text(encoding="utf-8")
        split_tree = ast.parse(raw_text)
        doc_lines: set[int] = set()
        for node in ast.walk(split_tree):
            if (
                isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.body
                and isinstance(expr := node.body[0], ast.Expr)
                and isinstance(expr.value, ast.Constant)
                and isinstance(expr.value.value, str)
            ):
                doc_lines.update(range(expr.lineno, (expr.end_lineno or expr.lineno) + 1))
        logical_loc = sum(
            1
            for i, ln in enumerate(raw_text.splitlines(), 1)
            if ln.strip() and not ln.lstrip().startswith("#") and i not in doc_lines
        )
        assert logical_loc <= 350, f"{split_mod} logical LOC {logical_loc} > 350"

    # Preserve backward-compatible _bound_repair_feedback re-export in graph_steps.py.
    from src.studio.graph_hitl import bound_repair_feedback
    from src.studio.graph_steps import _bound_repair_feedback

    assert _bound_repair_feedback is bound_repair_feedback

    # Confirm build_studio_workflow produces the full 18-node ADK workflow graph.
    bundle = _make_orchestrator(("fr-FR",))
    workflow = build_studio_workflow(bundle.orchestrator)
    assert type(workflow).__name__ == "Workflow"
    assert workflow.name == "lucidia_studio_workflow"
    node_names = {
        n.name
        for e in workflow.edges
        if isinstance(e, Edge)
        for n in (e.to_node, e.from_node)
        if hasattr(n, "name") and n.name != "__START__"
    }
    assert node_names == {
        "stage_a",
        "stage_a_router",
        "hitl_clarify",
        "clarify_router",
        "hitl_gate2",
        "gate2_router",
        "stage_b",
        "stage_b_router",
        "dispatch",
        "scene_coder",
        "static_guard",
        "render",
        "gate_a",
        "gate_b",
        "stage_c_router",
        "hitl_rescue",
        "rescue_router",
        "finalize",
    }


# P2-EC-07: Bounded static -> render -> Gate A repair loop (cap = 3, zero Vision) -> Rescue.
def test_p2_ec07_bounded_compile_ast_gate_a_retry_cap_zero_vision(tmp_path: Path) -> None:
    """Verify static -> render -> Gate A caps at 3 compile tries with 0 Vision calls -> rescue."""
    brief = _make_brief(("fr-FR",))
    # Attempt 1 fails static guard; Attempt 2 fails render; Attempt 3 fails Gate A clipping.
    bundle = _make_orchestrator(
        ("fr-FR",),
        coder_outcomes=["import os\nos.system('bad')", _CLEAN_MANIM_SOURCE, _CLEAN_MANIM_SOURCE],
        renderer_outcomes=[
            RenderError("manim crash"),
            _make_render_result("fr-FR", clipped=True),
        ],
    )
    rescue = _approve(bundle, brief, tmp_path / "reviews")
    assert rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert rescue.pending_interrupt is not None
    assert rescue.pending_interrupt.kind == "rescue"
    assert rescue.pending_interrupt.payload["compile_tries"] == 3
    assert rescue.pending_interrupt.payload["visual_tries"] == 0
    assert bundle.coder.call_count == 3
    assert bundle.renderer.call_count == 2
    assert bundle.vision.call_count == 0

    # Aborting at rescue freezes locale outcome with preserved compile_tries and reasons.
    aborted = asyncio.run(
        bundle.orchestrator.resume(
            session_id=rescue.session_id,
            interrupt_id=rescue.pending_interrupt.interrupt_id,
            response={"decision": "abort", "guidance": ""},
        )
    )
    assert aborted.status is StudioGraphStatus.ABORTED_AT_RESCUE
    fr_res = aborted.locale_results["fr-FR"]
    assert fr_res.status == "ABORTED_AT_RESCUE"
    assert fr_res.compile_tries == 3
    assert len(fr_res.rescue_reasons) >= 3


# P2-EC-08: Zero-History Gate B isolation, REVISE repair, and 3-REVISE cap.
def test_p2_ec08_zero_history_gate_b_isolation_and_visual_retry_cap(tmp_path: Path) -> None:
    """Verify 4-arg Zero-History Gate B isolation, `REVISE` -> `APPROVE`, and 3-`REVISE` cap."""
    brief = _make_brief(("fr-FR",))
    revise = VisualCritiqueVerdict(
        verdict="REVISE",
        issues=("Caption overlaps axis",),
        suggested_fixes=("Raise caption y-offset",),
        confidence=0.81,
    )

    # 1. Single REVISE feeds visual critique back to SceneCoder and passes on Attempt 2.
    bundle_ok = _make_orchestrator(("fr-FR",), vision_outcomes=[revise])
    res_ok = _approve(bundle_ok, brief, tmp_path / "reviews_ok")
    assert res_ok.status is StudioGraphStatus.COMPLETED
    fr_ok = res_ok.locale_results["fr-FR"]
    assert fr_ok.status == "APPROVED"
    assert fr_ok.visual_tries == 1
    assert fr_ok.compile_tries == 0
    assert bundle_ok.vision.call_count == 2
    assert bundle_ok.coder.call_count == 2
    assert bundle_ok.coder.calls[1].repair_feedback == (
        "Caption overlaps axis",
        "Raise caption y-offset",
    )

    # Check strict 4-argument Zero-History isolation across every VisionCriticCall.
    assert [f.name for f in dataclasses.fields(VisionCriticCall)] == [
        "contact_sheet_path",
        "blueprint",
        "font_profile",
        "endpoint",
    ]
    expected_fp = resolve_locale_font_profile("fr-FR")
    for call in bundle_ok.vision.calls:
        assert isinstance(call, VisionCriticCall)
        assert not hasattr(call, "prior_source")
        assert not hasattr(call, "repair_feedback")
        assert call.font_profile == expected_fp

    # 2. Three consecutive REVISE verdicts exhaust visual_tries=3 and escalate Attempt 3.
    bundle_cap = _make_orchestrator(("fr-FR",), vision_outcomes=[revise, revise, revise])
    res_cap = _approve(bundle_cap, brief, tmp_path / "reviews_cap")
    assert res_cap.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert res_cap.pending_interrupt is not None
    assert res_cap.pending_interrupt.payload["visual_tries"] == 3
    assert res_cap.pending_interrupt.payload["compile_tries"] == 0
    assert bundle_cap.vision.call_count == 3
    assert bundle_cap.coder.call_count == 3
    assert [(c.endpoint.provider, c.endpoint.model_name) for c in bundle_cap.coder.calls] == [
        ("ollama", "gemma4:26b"),
        ("ollama", "gemma4:26b"),
        ("gemini", "gemini-3.8-flash"),
    ]


# P2-EC-09: French-first ordering, zero-LLM reuse, and RTL override + Vision skip.
def test_p2_ec09_french_first_zero_llm_fanout_and_rtl_override(tmp_path: Path) -> None:
    """Verify French-first ordering, zero-LLM `en-US`/`pt-BR` reuse, and `ar-MA` override."""
    brief = _make_brief(("en-US", "fr-FR", "pt-BR", "ar-MA"))
    ordered = ("fr-FR", "en-US", "pt-BR", "ar-MA")
    # fr-FR renders first; en-US/pt-BR reuse master; ar-MA triggers RTL override + spot-check.
    bundle = _make_orchestrator(
        ordered,
        renderer_outcomes=[
            _make_render_result("fr-FR"),
            _make_render_result("en-US"),
            _make_render_result("pt-BR"),
            _make_render_result("ar-MA", clipped=True),
        ],
    )
    res = _approve(bundle, brief, tmp_path / "reviews")
    assert res.status is StudioGraphStatus.COMPLETED
    assert tuple(res.locale_results.keys()) == ordered
    assert [call.locale for call in bundle.coder.calls] == ["fr-FR", "ar-MA"]
    assert bundle.coder.call_count == 2
    assert res.locale_results["fr-FR"].reused_master_code is False
    assert res.locale_results["en-US"].reused_master_code is True
    assert res.locale_results["pt-BR"].reused_master_code is True
    assert res.locale_results["ar-MA"].reused_master_code is False
    assert res.locale_results["ar-MA"].compile_tries == 0
    assert res.locale_results["ar-MA"].needs_human_visual_spot_check is True
    assert [call.font_profile.locale for call in bundle.vision.calls] == [
        "fr-FR",
        "en-US",
        "pt-BR",
    ]
    assert bundle.renderer.call_count == 5


# P2-EC-10: Budget guard halts paid cloud/hybrid edges while permitting local GPU.
def test_p2_ec10_budget_guard_blocks_paid_edges_but_allows_zero_cost_local(tmp_path: Path) -> None:
    """Verify `MonthlyBudgetGuard` blocks paid edges while allowing `local_ollama_gpu_v1`."""
    storage = FakeStorage()
    storage.record_budget_usage(
        BudgetUsageEntry("b-soft", "2026-12", "gemini", "triage", 25.0, "2026-12-01T00:00:00Z")
    )
    guard = MonthlyBudgetGuard(storage)
    brief = _make_brief(("fr-FR",))

    # 1. Soft stop ($25) blocks fresh paid cloud/hybrid runs before ScriptSynthesisPort.
    for profile_id in ("cloud_gemini_v1", "hybrid_ultra_v1"):
        blocked = _make_orchestrator(("fr-FR",), profile_id=profile_id, budget_guard=guard)
        with pytest.raises(BudgetExceededError):
            asyncio.run(blocked.orchestrator.start(brief=brief, reviews_dir=tmp_path / profile_id))
        assert blocked.script.call_count == 0

    # Seed paused Gate 2 session with zero-cost local profile, then block at SceneCoder.
    local_profile = get_model_routing_profile("local_ollama_gpu_v1")
    local_tts = local_profile.resolve(NodeRole.TTS_NARRATOR_FINAL)
    local_coder = local_profile.resolve(NodeRole.SCENE_CODER_INITIAL)

    coder_svc = InMemorySessionService()
    seed1 = _make_orchestrator(
        ("fr-FR",), profile_id="local_ollama_gpu_v1", session_service=coder_svc
    )
    paused1 = asyncio.run(seed1.orchestrator.start(brief=brief, reviews_dir=tmp_path / "r_seed1"))
    assert paused1.pending_interrupt is not None
    coder_blocked = _make_orchestrator(
        ("fr-FR",),
        routing_override=get_model_routing_profile(
            "cloud_gemini_v1", overrides={NodeRole.TTS_NARRATOR_FINAL: local_tts}
        ),
        budget_guard=guard,
        session_service=coder_svc,
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            coder_blocked.orchestrator.resume(
                session_id=paused1.session_id,
                interrupt_id=paused1.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        )
    assert coder_blocked.coder.call_count == 0

    # Seed second Gate 2 session, then block at paid Vision critic edge.
    vision_svc = InMemorySessionService()
    seed2 = _make_orchestrator(
        ("fr-FR",), profile_id="local_ollama_gpu_v1", session_service=vision_svc
    )
    paused2 = asyncio.run(seed2.orchestrator.start(brief=brief, reviews_dir=tmp_path / "r_seed2"))
    assert paused2.pending_interrupt is not None
    vision_blocked = _make_orchestrator(
        ("fr-FR",),
        routing_override=get_model_routing_profile(
            "cloud_gemini_v1",
            overrides={
                NodeRole.TTS_NARRATOR_FINAL: local_tts,
                NodeRole.SCENE_CODER_INITIAL: local_coder,
            },
        ),
        budget_guard=guard,
        session_service=vision_svc,
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            vision_blocked.orchestrator.resume(
                session_id=paused2.session_id,
                interrupt_id=paused2.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        )
    assert vision_blocked.vision.call_count == 0

    # 2. Soft override permits execution below USD 30 hard cap; >= 30 hard cap blocks.
    override_bundle = _make_orchestrator(
        ("fr-FR",), profile_id="cloud_gemini_v1", budget_guard=guard, allow_soft_override=True
    )
    over_res = _approve(override_bundle, brief, tmp_path / "r_over")
    assert over_res.status is StudioGraphStatus.COMPLETED

    storage.record_budget_usage(
        BudgetUsageEntry("b-hard", "2026-12", "gemini", "triage", 5.0, "2026-12-02T00:00:00Z")
    )
    hard_blocked = _make_orchestrator(
        ("fr-FR",), profile_id="cloud_gemini_v1", budget_guard=guard, allow_soft_override=True
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(hard_blocked.orchestrator.start(brief=brief, reviews_dir=tmp_path / "r_hard"))

    # 3. Zero-cost local profiles succeed even after hitting the USD 30 hard cap.
    for local_profile_id in (
        "local_ollama_gpu_v1",
        "local_a100_v2",
        "local_l4_v2",
        "local_t4_v2",
    ):
        local_bundle = _make_orchestrator(
            ("fr-FR",), profile_id=local_profile_id, budget_guard=guard
        )
        res = _approve(local_bundle, brief, tmp_path / f"r_{local_profile_id}")
        assert res.status is StudioGraphStatus.COMPLETED


# P2-EC-11: Traversal guard, Stage A HITL Gate 2 pause, and cross-instance Sqlite resume.
def test_p2_ec11_hitl_gate2_pause_export_and_cross_instance_sqlite_resume(tmp_path: Path) -> None:
    """Verify traversal guard, Gate 2 pause, cross-instance Sqlite resume, and checks."""
    # Verify path-traversal slugs and invalid locales fail before touching disk.
    reviews_dir = tmp_path / "reviews"
    with pytest.raises(ValueError, match="Unsafe"):
        write_gate2_review_sheet(reviews_dir, "../escape", "fr-FR", "# Traversal")
    with pytest.raises(LocaleError):
        write_gate2_review_sheet(reviews_dir, "brief-graph-01", "../fr", "# Traversal")

    brief = _make_brief(("en-US", "fr-FR"))
    db_path = str(tmp_path / "adk.db")

    # Initial start() exports Gate 2 sheets atomically and makes zero downstream calls.
    svc1 = SqliteSessionService(db_path=db_path)
    b1 = _make_orchestrator(("fr-FR", "en-US"), session_service=svc1)
    paused = asyncio.run(b1.orchestrator.start(brief=brief, reviews_dir=reviews_dir))
    assert paused.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert paused.locale_results == {}
    assert paused.pending_interrupt is not None
    assert paused.pending_interrupt.interrupt_id == f"gate2:{brief.brief_id}:r1"
    assert tuple(paused.review_paths.keys()) == ("fr-FR", "en-US")
    for path_str in paused.review_paths.values():
        sheet = Path(path_str)
        assert sheet.is_file() and sheet.resolve().is_relative_to(reviews_dir.resolve())
    assert list(reviews_dir.glob(".tmp-*")) == []
    assert b1.script.call_count == 3
    assert b1.tts.call_count == 0 and b1.coder.call_count == 0 and b1.vision.call_count == 0

    # Brand-new orchestrator on a fresh SqliteSessionService resumes with 0 duplicate Stage A calls.
    svc2 = SqliteSessionService(db_path=db_path)
    b2 = _make_orchestrator(("fr-FR", "en-US"), session_service=svc2)

    # Reject duplicate session_id, wrong interrupt_id, unknown session, and invalid schema.
    with pytest.raises(StudioError, match="already exists"):
        asyncio.run(
            b2.orchestrator.start(
                brief=brief, reviews_dir=reviews_dir, session_id=paused.session_id
            )
        )
    with pytest.raises(StudioError, match="Interrupt ID mismatch"):
        asyncio.run(
            b2.orchestrator.resume(
                session_id=paused.session_id,
                interrupt_id="gate2:wrong:r1",
                response={"decision": "approve", "human_notes": ""},
            )
        )
    with pytest.raises(StudioError, match="Unknown Studio session"):
        asyncio.run(
            b2.orchestrator.resume(
                session_id="missing-session",
                interrupt_id=paused.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        )
    with pytest.raises(StudioError, match="Invalid gate2 response"):
        asyncio.run(
            b2.orchestrator.resume(
                session_id=paused.session_id,
                interrupt_id=paused.pending_interrupt.interrupt_id,
                response={"decision": "retry_with_guidance", "guidance": "nope"},
            )
        )

    # Valid Gate 2 approval resumes Stage B/C with zero duplicate Stage A calls.
    resumed = asyncio.run(
        b2.orchestrator.resume(
            session_id=paused.session_id,
            interrupt_id=paused.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )
    )
    assert resumed.status is StudioGraphStatus.COMPLETED
    assert b2.script.call_count == 0
    assert b2.tts.call_count == 2
    assert b2.coder.call_count == 1
    assert b2.renderer.call_count == 2
    assert b2.vision.call_count == 2

    # Resuming an already-finished session fails closed with StudioError.
    with pytest.raises(StudioError, match="already finished"):
        asyncio.run(
            b2.orchestrator.resume(
                session_id=paused.session_id,
                interrupt_id=paused.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        )


# Gate 2 router: revise loop regenerates Stage A sheets with notes; reject exits cleanly.
def test_gate2_revise_loop_and_reject(tmp_path: Path) -> None:
    """Verify `gate2_router` `revise` loops back to Stage A and `reject` exits with 0 Stage B/C."""
    brief = _make_brief(("fr-FR",))
    # 1. Revise decision loops back to Stage A, bumps revision, and appends reviewer notes.
    b_rev = _make_orchestrator(("fr-FR",))
    p1 = asyncio.run(b_rev.orchestrator.start(brief=brief, reviews_dir=tmp_path / "rev"))
    assert p1.pending_interrupt is not None and p1.revision == 1
    assert b_rev.script.call_count == 2

    p2 = asyncio.run(
        b_rev.orchestrator.resume(
            session_id=p1.session_id,
            interrupt_id=p1.pending_interrupt.interrupt_id,
            response={"decision": "revise", "human_notes": "Clarify KV-Cache cache line size"},
        )
    )
    assert p2.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert p2.revision == 2
    assert p2.pending_interrupt is not None
    assert p2.pending_interrupt.interrupt_id.endswith(":r2")
    assert b_rev.script.call_count == 4
    sheet_text = Path(p2.review_paths["fr-FR"]).read_text(encoding="utf-8")
    assert "Clarify KV-Cache cache line size" in sheet_text

    done = asyncio.run(
        b_rev.orchestrator.resume(
            session_id=p2.session_id,
            interrupt_id=p2.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )
    )
    assert done.status is StudioGraphStatus.COMPLETED

    # 2. Reject decision exits at Gate 2 with REJECTED_AT_GATE2 and zero Stage B/C calls.
    b_rej = _make_orchestrator(("fr-FR",))
    p_rej = asyncio.run(b_rej.orchestrator.start(brief=brief, reviews_dir=tmp_path / "rej"))
    assert p_rej.pending_interrupt is not None
    rejected = asyncio.run(
        b_rej.orchestrator.resume(
            session_id=p_rej.session_id,
            interrupt_id=p_rej.pending_interrupt.interrupt_id,
            response={"decision": "reject", "human_notes": "Out of scope"},
        )
    )
    assert rejected.status is StudioGraphStatus.REJECTED_AT_GATE2
    assert rejected.locale_results == {} and rejected.pending_interrupt is None
    assert b_rej.tts.call_count == 0 and b_rej.coder.call_count == 0
    assert b_rej.renderer.call_count == 0 and b_rej.vision.call_count == 0


# HITL Rescue router: Stage C retry_with_guidance (0 Stage A/B calls) and Stage B audio rescue.
def test_hitl_rescue_retry_with_guidance_and_audio_rescue(tmp_path: Path) -> None:
    """Verify Stage C `retry_with_guidance` (0 Stage A/B calls) and Stage B audio rescue."""
    brief = _make_brief(("fr-FR",))
    # 1. Three Stage C SceneCoder failures route to hitl_rescue with phase="scene".
    bundle = _make_orchestrator(
        ("fr-FR",),
        coder_outcomes=[StudioError("c1"), StudioError("c2"), StudioError("c3")],
    )
    rescue = _approve(bundle, brief, tmp_path / "rescue_scene")
    assert rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert rescue.pending_interrupt is not None
    assert rescue.pending_interrupt.interrupt_id == f"rescue:{brief.brief_id}:fr-FR:r1"
    assert rescue.pending_interrupt.payload["phase"] == "scene"

    # Guided retry resets counters and injects human guidance with 0 Stage A/B calls.
    completed = asyncio.run(
        bundle.orchestrator.resume(
            session_id=rescue.session_id,
            interrupt_id=rescue.pending_interrupt.interrupt_id,
            response={"decision": "retry_with_guidance", "guidance": "Use Text sparingly"},
        )
    )
    assert completed.status is StudioGraphStatus.COMPLETED
    assert bundle.coder.call_count == 4
    assert "Human guidance: Use Text sparingly" in bundle.coder.calls[3].repair_feedback
    assert bundle.script.call_count == 2
    assert bundle.tts.call_count == 1

    # 2. Three Stage B audio failures route to rescue; abort exits ABORTED_AT_RESCUE.
    bad_asr = [
        AudioTranscriptionResult(
            locale="fr-FR",
            transcript="completely unrelated audio",
            alignment=_make_alignment("fr-FR", ("completely", "unrelated", "audio")),
        )
        for _ in range(3)
    ]
    audio_bundle = _make_orchestrator(("fr-FR",), asr_outcomes_override=bad_asr)
    audio_rescue = _approve(audio_bundle, brief, tmp_path / "rescue_audio")
    assert audio_rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert audio_rescue.pending_interrupt is not None
    assert audio_rescue.pending_interrupt.payload["phase"] == "audio"
    assert audio_bundle.coder.call_count == 0

    aborted = asyncio.run(
        audio_bundle.orchestrator.resume(
            session_id=audio_rescue.session_id,
            interrupt_id=audio_rescue.pending_interrupt.interrupt_id,
            response={"decision": "abort", "guidance": ""},
        )
    )
    assert aborted.status is StudioGraphStatus.ABORTED_AT_RESCUE
    assert aborted.locale_results["fr-FR"].audio_tries == 3
    assert audio_bundle.coder.call_count == 0


# HITL Clarification router: skip unclear items -> Gate 2, or answer -> Stage A redraft.
def test_hitl_clarification_skip_and_answer_redraft(tmp_path: Path) -> None:
    """Verify `hitl_clarify` triggers on coverage gaps and handles skip vs answer redraft."""
    # Construct a pack missing beat-1 narration to trigger Stage A clarification.
    brief = _make_brief(("fr-FR",))
    fp = resolve_locale_font_profile("fr-FR")
    gap_pack = LocalizedScriptPack(
        brief_id=brief.brief_id,
        locale="fr-FR",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"beat.1": "[fr-FR] beat.1"},
        narration_beats={"other-beat": "placeholder"},
        phonetic_glossary=(),
        title="Gap title",
        description="Gap desc",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="CC-BY-4.0",
    )

    # 1. Skip unclear items -> proceeds directly to Gate 2 with 0 extra Stage A calls.
    b_skip = _make_orchestrator(("fr-FR",), locale_pack_outcomes=[gap_pack])
    p_clar = asyncio.run(b_skip.orchestrator.start(brief=brief, reviews_dir=tmp_path / "c_skip"))
    assert p_clar.status is StudioGraphStatus.AWAITING_HITL_CLARIFICATION
    assert p_clar.pending_interrupt is not None
    assert p_clar.pending_interrupt.interrupt_id == f"clarify:{brief.brief_id}:r1"
    assert p_clar.pending_interrupt.payload["unclear_items"]
    assert b_skip.script.call_count == 2

    p_gate2 = asyncio.run(
        b_skip.orchestrator.resume(
            session_id=p_clar.session_id,
            interrupt_id=p_clar.pending_interrupt.interrupt_id,
            response={"answer": "", "skip_unclear_items": True},
        )
    )
    assert p_gate2.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert b_skip.script.call_count == 2

    # 2. Answer clarification -> redrafts Stage A cleanly and advances to Gate 2.
    b_ans = _make_orchestrator(("fr-FR",), locale_pack_outcomes=[gap_pack])
    p_clar2 = asyncio.run(b_ans.orchestrator.start(brief=brief, reviews_dir=tmp_path / "c_ans"))
    assert p_clar2.pending_interrupt is not None
    p_gate2_ans = asyncio.run(
        b_ans.orchestrator.resume(
            session_id=p_clar2.session_id,
            interrupt_id=p_clar2.pending_interrupt.interrupt_id,
            response={"answer": "Explain eviction first", "skip_unclear_items": False},
        )
    )
    assert p_gate2_ans.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert p_gate2_ans.revision == 2
    assert b_ans.script.call_count == 4
    assert "Explain eviction first" in Path(p_gate2_ans.review_paths["fr-FR"]).read_text("utf-8")


# P2-EC-13: Hybrid profile Attempt-3 escalation and cross-family Gate B critic.
def test_p2_ec13_hybrid_profile_attempt3_escalation_and_cross_family_critic(tmp_path: Path) -> None:
    """Verify `hybrid_ultra_v1` escalates Attempt 3 coding and keeps Gate B cross-family."""
    brief = _make_brief(("fr-FR",))
    # Attempts 1 and 2 clip Gate A margin; Attempt 3 escalates to Gemini and passes.
    bundle = _make_orchestrator(
        ("fr-FR",),
        profile_id="hybrid_ultra_v1",
        renderer_outcomes=[
            _make_render_result("fr-FR", clipped=True),
            _make_render_result("fr-FR", clipped=True),
        ],
    )
    res = _approve(bundle, brief, tmp_path / "reviews")
    assert res.status is StudioGraphStatus.COMPLETED
    assert res.locale_results["fr-FR"].compile_tries == 2
    assert bundle.coder.call_count == 3

    ep1, ep2, ep3 = (c.endpoint for c in bundle.coder.calls)
    assert (ep1.provider, ep1.model_name, ep1.zero_cost_local) == ("ollama", "gemma4:26b", True)
    assert (ep2.provider, ep2.model_name, ep2.zero_cost_local) == ("ollama", "gemma4:26b", True)
    assert (ep3.provider, ep3.model_name, ep3.zero_cost_local) == (
        "gemini",
        "gemini-3.8-flash",
        False,
    )
    assert bundle.vision.call_count == 1
    assert bundle.vision.calls[0].endpoint.provider != ep1.provider


# Pure `graph_state.py` unit contracts and JSON roundtrip verification.
def test_graph_state_contracts_and_json_roundtrip() -> None:
    """Verify strict HITL contracts, `StudioGraphResult` invariants, and `StudioRunState` JSON."""
    # Verify extra="forbid", StrictBool, Literal checks, and JSON state roundtrip.
    with pytest.raises(ValidationError):
        Gate2Decision.model_validate({"decision": "approve", "extra_field": 1})
    # Verify extra="forbid", StrictBool, Literal checks, and JSON state roundtrip.
    with pytest.raises(ValidationError):
        ClarificationResponse.model_validate({"skip_unclear_items": 1})
    # Verify extra="forbid", StrictBool, Literal checks, and JSON state roundtrip.
    with pytest.raises(ValidationError):
        RescueDecision.model_validate({"decision": "invalid_choice"})
    assert RescueDecision.model_validate({"decision": "approve"}).decision == "approve"

    assert hitl_kind_for_interrupt("clarify:b1:r1") == "clarification"
    assert hitl_kind_for_interrupt("gate2:b1:r1") == "gate2"
    assert hitl_kind_for_interrupt("rescue:b1:fr-FR:r1") == "rescue"
    with pytest.raises(StudioError, match="Unrecognized"):
        hitl_kind_for_interrupt("unknown:b1")

    pending = PendingHitlInterrupt(
        kind="gate2", interrupt_id="gate2:b1:r1", session_id="s1", message="Check"
    )
    # Verify extra="forbid", StrictBool, Literal checks, and JSON state roundtrip.
    with pytest.raises(ValidationError):
        StudioGraphResult(
            status=StudioGraphStatus.AWAITING_HITL_RESCUE,
            session_id="s1",
            brief_id="b1",
            pending_interrupt=pending,
        )
    # Verify extra="forbid", StrictBool, Literal checks, and JSON state roundtrip.
    with pytest.raises(ValidationError):
        StudioGraphResult(
            status=StudioGraphStatus.REJECTED_AT_GATE2,
            session_id="s1",
            brief_id="b1",
            locale_results={"fr-FR": LocaleSceneResult(locale="fr-FR", status="ABORTED_AT_RESCUE")},
        )

    brief = _make_brief(("fr-FR",))
    state = StudioRunState(
        session_id="s-json",
        brief=brief,
        reviews_dir="/tmp/reviews",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        profile_id="hybrid_ultra_v1",
        billing_month="2026-12",
    )
    reloaded = load_run_state(json.loads(json.dumps(state.model_dump(mode="json"))))
    assert reloaded.session_id == "s-json"
    assert verify_brief_integrity(reloaded.brief)


# Dynamic agent clarification, incomplete-draft skip guard, and voluntary escalation routing.
def test_dynamic_clarification_skip_incomplete_redraft_and_voluntary_escalation(
    tmp_path: Path,
) -> None:
    """Verify clarification redrafts, skip without blueprint, and voluntary escalation."""
    brief = _make_brief(("fr-FR",))

    # 1. Architect requests clarification -> human answers -> redraft receives human_notes.
    b_clar = _make_orchestrator(
        ("fr-FR",),
        blueprint_outcomes=[ClarificationRequestedError(["Which GPU?"], "need hw")],
    )
    p1 = asyncio.run(b_clar.orchestrator.start(brief=brief, reviews_dir=tmp_path / "clar_ans"))
    assert p1.status is StudioGraphStatus.AWAITING_HITL_CLARIFICATION
    assert p1.pending_interrupt is not None
    assert p1.pending_interrupt.payload["unclear_items"] == ["Which GPU?"]
    assert len(b_clar.script.blueprint_calls) == 1

    p2 = asyncio.run(
        b_clar.orchestrator.resume(
            session_id=p1.session_id,
            interrupt_id=p1.pending_interrupt.interrupt_id,
            response={"answer": "RTX 4090", "skip_unclear_items": False},
        )
    )
    assert p2.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert len(b_clar.script.blueprint_calls) == 2
    assert any("RTX 4090" in note for note in b_clar.script.blueprint_calls[1].human_notes)

    # 2. skip_unclear_items=True when blueprint is None must still redraft under fresh revision.
    b_skip = _make_orchestrator(
        ("fr-FR",),
        blueprint_outcomes=[ClarificationRequestedError(["Which GPU?"], "need hw")],
    )
    p_skip1 = asyncio.run(
        b_skip.orchestrator.start(brief=brief, reviews_dir=tmp_path / "clar_skip")
    )
    assert p_skip1.pending_interrupt is not None
    p_skip2 = asyncio.run(
        b_skip.orchestrator.resume(
            session_id=p_skip1.session_id,
            interrupt_id=p_skip1.pending_interrupt.interrupt_id,
            response={"answer": "", "skip_unclear_items": True},
        )
    )
    assert p_skip2.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert p_skip2.revision >= 2
    assert len(b_skip.script.blueprint_calls) == 2
    assert b_skip.tts.call_count == 0

    # 3. Voluntary HumanEscalationError in SceneCoder routes straight to rescue on attempt 1.
    b_esc = _make_orchestrator(
        ("fr-FR",),
        coder_outcomes=[HumanEscalationError("stuck", ["fix1"])],
    )
    p_g2 = asyncio.run(b_esc.orchestrator.start(brief=brief, reviews_dir=tmp_path / "esc"))
    assert p_g2.pending_interrupt is not None
    p_rescue = asyncio.run(
        b_esc.orchestrator.resume(
            session_id=p_g2.session_id,
            interrupt_id=p_g2.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )
    )
    assert p_rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert p_rescue.pending_interrupt is not None
    assert b_esc.coder.call_count == 1
    assert p_rescue.pending_interrupt.payload["compile_tries"] == 1


# Verify StudioSteps.scene_coder preserves StaticGuardError.candidate_source for retries.
def test_scene_coder_retry_preserves_candidate_source_from_static_guard_error(
    tmp_path: Path,
) -> None:
    """Confirm compile try 2 receives candidate_source preserved from StaticGuardError."""
    from src.studio.exceptions import StaticGuardError

    draft_src = "from manim import Scene\nclass S(Scene):\n    pass\n"
    brief = _make_brief(("fr-FR",))
    bundle = _make_orchestrator(
        ("fr-FR",),
        coder_outcomes=[
            StaticGuardError("...[L4] Bad key...", candidate_source=draft_src),
        ],
    )
    res = _approve(bundle, brief, tmp_path / "keep_src")
    assert res.status is StudioGraphStatus.COMPLETED
    assert bundle.coder.call_count == 2
    assert bundle.coder.calls[0].prior_source is None
    assert bundle.coder.calls[1].prior_source == draft_src


# Two-pass -ql -> -qh promotion renders preview for Gate A/B then 1080p after approval.
def test_two_pass_ql_to_qh_promotion_and_render_error_recovery(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `promote_final=True` runs `-ql` then `-qh` and falls back to `-ql` on error."""
    brief = _make_brief(("fr-FR", "ar-MA"))
    ordered = ("fr-FR", "ar-MA")
    asr_outcomes = [
        AudioTranscriptionResult(
            locale=loc,
            transcript=f"[{loc}] Explain",
            alignment=_make_alignment(loc, (loc, "Explain")),
        )
        for loc in ordered
    ]
    script = FakeScriptSynthesisPort()
    tts = FakeTtsPort()
    asr = FakeAudioTranscriptionPort(outcomes=asr_outcomes)
    coder = FakeSceneCoderPort()
    renderer = FakeRendererPort(
        outcomes=[
            _make_render_result("fr-FR", scene_id="fr-ql"),
            _make_render_result("fr-FR", scene_id="fr-qh"),
            _make_render_result("ar-MA", scene_id="ar-ql"),
            _make_render_result("ar-MA", scene_id="ar-qh"),
        ]
    )
    vision = FakeVisionCriticPort()
    orch = StudioGraphOrchestrator(
        routing=get_model_routing_profile("hybrid_ultra_v1"),
        script_port=script,
        tts_port=tts,
        transcription_port=asr,
        coder_port=coder,
        renderer_port=renderer,
        vision_port=vision,
        promote_final=True,
    )
    bundle = _StudioBundle(orch, script, tts, asr, coder, renderer, vision)
    res = _approve(bundle, brief, tmp_path / "promote_ok")
    assert res.status is StudioGraphStatus.COMPLETED
    # fr-FR uses -ql then -qh; ar-MA skips Vision (not visual_qa_supported) then promotes -qh.
    assert [(c.locale, c.preview_quality) for c in renderer.calls] == [
        ("fr-FR", True),
        ("fr-FR", False),
        ("ar-MA", True),
        ("ar-MA", False),
    ]
    fr_art = res.locale_results["fr-FR"].artifact
    ar_art = res.locale_results["ar-MA"].artifact
    assert fr_art is not None and fr_art.scene_id == "fr-qh"
    assert ar_art is not None and ar_art.scene_id == "ar-qh"
    assert res.locale_results["ar-MA"].needs_human_visual_spot_check is True

    # Verify -qh RenderError during promotion warns and approves the verified -ql artifact.
    brief_fr = _make_brief(("fr-FR",))
    asr_fr = FakeAudioTranscriptionPort(
        outcomes=[
            AudioTranscriptionResult(
                locale="fr-FR",
                transcript="[fr-FR] Explain",
                alignment=_make_alignment("fr-FR", ("fr-FR", "Explain")),
            )
        ]
    )
    ren_err = FakeRendererPort(
        outcomes=[
            _make_render_result("fr-FR", scene_id="fr-ql-1"),
            RenderError("1080p OOM"),
        ]
    )
    coder_err = FakeSceneCoderPort()
    orch_err = StudioGraphOrchestrator(
        routing=get_model_routing_profile("hybrid_ultra_v1"),
        script_port=FakeScriptSynthesisPort(),
        tts_port=FakeTtsPort(),
        transcription_port=asr_fr,
        coder_port=coder_err,
        renderer_port=ren_err,
        vision_port=FakeVisionCriticPort(),
        promote_final=True,
    )
    with caplog.at_level("WARNING", logger="src.studio.graph_steps"):
        err_res = _approve(
            _StudioBundle(
                orch_err,
                FakeScriptSynthesisPort(),
                FakeTtsPort(),
                asr_fr,
                coder_err,
                ren_err,
                FakeVisionCriticPort(),
            ),
            brief_fr,
            tmp_path / "promote_fallback",
        )
    assert err_res.status is StudioGraphStatus.COMPLETED
    fr_fallback = err_res.locale_results["fr-FR"]
    assert fr_fallback.status == "APPROVED"
    assert fr_fallback.compile_tries == 0
    assert fr_fallback.artifact is not None and fr_fallback.artifact.scene_id == "fr-ql-1"
    assert [c.preview_quality for c in ren_err.calls] == [True, False]
    assert coder_err.call_count == 1
    assert any("1080p OOM" in r.getMessage() and "-ql" in r.getMessage() for r in caplog.records)

    # Without an existing verified -ql artifact, -qh RenderError records failure and returns False.
    from src.studio import graph_state as gs

    script_no_ql = FakeScriptSynthesisPort()
    ep_no_ql = get_model_routing_profile("hybrid_ultra_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    bp_direct = asyncio.run(
        script_no_ql.synthesize_blueprint(
            brief_fr, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9, ep_no_ql
        )
    )
    pack_fr = asyncio.run(
        script_no_ql.localize_script(
            brief_fr, bp_direct, resolve_locale_font_profile("fr-FR"), ep_no_ql
        )
    )
    empty_buf = gs.LocaleBuffer(
        locale="fr-FR",
        current_source=_CLEAN_MANIM_SOURCE,
        alignment=_make_alignment("fr-FR", ("fr-FR", "Explain")),
        audio_path=str(tmp_path / "dummy.wav"),
    )
    run_no_ql = gs.StudioRunState(
        session_id="s-no-ql",
        brief=brief_fr,
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        profile_id="hybrid_ultra_v1",
        output_dir=str(tmp_path / "no_ql"),
        reviews_dir=str(tmp_path / "no_ql_reviews"),
        billing_month="2026-12",
        blueprint=bp_direct,
        locale_packs={"fr-FR": pack_fr},
        active=empty_buf,
    )
    no_ql_ren = FakeRendererPort(outcomes=[RenderError("1080p OOM no ql")])
    steps_no_ql = orch_err._steps
    orig_ren = steps_no_ql._renderer_port
    steps_no_ql._renderer_port = no_ql_ren
    try:
        ok_no_ql = asyncio.run(steps_no_ql._promote_and_approve(run_no_ql, empty_buf))
    finally:
        steps_no_ql._renderer_port = orig_ren
    assert ok_no_ql is False
    assert empty_buf.compile_tries == 1
    assert "1080p OOM no ql" in empty_buf.repair_feedback


# Verify R3: prior_source HumanEscalationError advances to Attempt 3, str fixes, bounded feedback.
def test_r3_prior_source_escalation_no_short_circuit_and_bounded_feedback(tmp_path: Path) -> None:
    """Verify R3: `prior_source` escalation advances to Attempt 3 and feedback stays bounded."""
    from src.studio.exceptions import StaticGuardError
    from src.studio.graph_steps import _bound_repair_feedback

    draft_src = "from manim import Scene\nclass S(Scene):\n    pass\n"
    brief = _make_brief(("fr-FR",))

    # 1. Attempt 1 populates prior_source; Attempt 2 HumanEscalationError advances to Attempt 3.
    bundle_ok = _make_orchestrator(
        ("fr-FR",),
        profile_id="hybrid_ultra_v1",
        coder_outcomes=[
            StaticGuardError("[L3] Bad key", candidate_source=draft_src),
            HumanEscalationError("Premature bail", "tried moving card"),
            _CLEAN_MANIM_SOURCE,
        ],
    )
    res_ok = _approve(bundle_ok, brief, tmp_path / "r3_advance")
    assert res_ok.status is StudioGraphStatus.COMPLETED
    assert bundle_ok.coder.call_count == 3
    assert bundle_ok.coder.calls[1].prior_source == draft_src
    assert bundle_ok.coder.calls[2].endpoint.model_name == "gemini-3.8-flash"
    assert "tried moving card" in bundle_ok.coder.calls[2].repair_feedback

    # 2. If Attempt 3 also escalates with raw str attempted_fixes, reasons keep full string.
    bundle_esc = _make_orchestrator(
        ("fr-FR",),
        profile_id="hybrid_ultra_v1",
        coder_outcomes=[
            StaticGuardError("[L3] Bad key", candidate_source=draft_src),
            HumanEscalationError("Draft 2 bail", "single str fix"),
            HumanEscalationError("Draft 3 bail", "final str fix"),
        ],
    )
    rescue = _approve(bundle_esc, brief, tmp_path / "r3_rescue")
    assert rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert rescue.pending_interrupt is not None
    reasons = rescue.pending_interrupt.payload["reasons"]
    assert "single str fix" in reasons
    assert "final str fix" in reasons
    assert "s" not in reasons and "f" not in reasons

    # 3. _bound_repair_feedback drops stale [L<n>]/Offending lines, keeps guidance & new [L<n>].
    existing = [
        "Human guidance: keep cards centered",
        "[L12] Stale lint error",
        "Offending lines: old_line()",
        *[f"Prior issue #{i} " + ("x" * 450) for i in range(12)],
    ]
    bounded = _bound_repair_feedback(existing, ["[L99] New line issue", "Gate A overlap"])
    assert len(bounded) <= 10
    assert sum(len(item) for item in bounded) <= 3200
    assert "Human guidance: keep cards centered" in bounded
    assert "[L12] Stale lint error" not in bounded
    assert not any(item.startswith("Offending lines:") for item in bounded)
    assert "[L99] New line issue" in bounded
    assert "Gate A overlap" in bounded
    assert all(
        len(item) <= (1200 if item.startswith("Human guidance:") else 400) for item in bounded
    )


# Verify visual-only rescue approve promotes straight to -qh and fails closed on audio/compile.
def test_rescue_visual_approve_promotes_and_fails_closed(tmp_path: Path) -> None:
    """Allow --decision approve on visual-only Stage C rescue; reject audio/compile rescues."""
    brief = _make_brief(("fr-FR",))
    fp_asr = [
        AudioTranscriptionResult(
            locale="fr-FR",
            transcript="[fr-FR] Explain",
            alignment=_make_alignment("fr-FR", ("fr-FR", "Explain")),
        )
    ]
    revise = VisualCritiqueVerdict(
        verdict="REVISE",
        issues=("nitpick",),
        suggested_fixes=("tweak padding",),
        confidence=0.9,
    )
    renderer = FakeRendererPort(
        outcomes=[
            _make_render_result("fr-FR", scene_id="ql-1"),
            _make_render_result("fr-FR", scene_id="ql-2"),
            _make_render_result("fr-FR", scene_id="ql-3"),
            _make_render_result("fr-FR", scene_id="qh-approved"),
        ]
    )
    orch = StudioGraphOrchestrator(
        routing=get_model_routing_profile("hybrid_ultra_v1"),
        script_port=FakeScriptSynthesisPort(),
        tts_port=FakeTtsPort(),
        transcription_port=FakeAudioTranscriptionPort(outcomes=fp_asr),
        coder_port=FakeSceneCoderPort(),
        renderer_port=renderer,
        vision_port=FakeVisionCriticPort(outcomes=[revise, revise, revise]),
        promote_final=True,
    )
    bundle = _StudioBundle(
        orch,
        FakeScriptSynthesisPort(),
        FakeTtsPort(),
        FakeAudioTranscriptionPort(outcomes=fp_asr),
        FakeSceneCoderPort(),
        renderer,
        FakeVisionCriticPort(outcomes=[revise, revise, revise]),
    )
    rescue = _approve(bundle, brief, tmp_path / "vis_rescue")
    assert rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert rescue.pending_interrupt is not None
    assert rescue.pending_interrupt.payload["compile_tries"] == 0
    assert rescue.pending_interrupt.payload["visual_tries"] == 3
    assert rescue.pending_interrupt.payload["can_approve_visual"] is True

    # Human visual approval promotes straight to -qh without invoking SceneCoder again.
    approved = asyncio.run(
        orch.resume(
            session_id=rescue.session_id,
            interrupt_id=rescue.pending_interrupt.interrupt_id,
            response={"decision": "approve", "guidance": "2x4 sheet looks clean"},
        )
    )
    assert approved.status is StudioGraphStatus.COMPLETED
    assert approved.locale_results["fr-FR"].status == "APPROVED"
    assert approved.locale_results["fr-FR"].artifact is not None
    assert approved.locale_results["fr-FR"].artifact.scene_id == "qh-approved"
    assert [(c.locale, c.preview_quality) for c in renderer.calls] == [
        ("fr-FR", True),
        ("fr-FR", True),
        ("fr-FR", True),
        ("fr-FR", False),
    ]

    # Compile-failure rescue (compile_tries > 0) must fail closed on decision="approve".
    comp_bundle = _make_orchestrator(
        ("fr-FR",), coder_outcomes=[StudioError("c1"), StudioError("c2"), StudioError("c3")]
    )
    comp_rescue = _approve(comp_bundle, brief, tmp_path / "comp_rescue")
    assert comp_rescue.pending_interrupt is not None
    assert comp_rescue.pending_interrupt.payload.get("can_approve_visual") is None
    with pytest.raises(StudioError, match="visual-only Stage C"):
        asyncio.run(
            comp_bundle.orchestrator.resume(
                session_id=comp_rescue.session_id,
                interrupt_id=comp_rescue.pending_interrupt.interrupt_id,
                response={"decision": "approve", "guidance": ""},
            )
        )

    # Audio rescue (phase="audio") must also fail closed on decision="approve".
    bad_asr = [
        AudioTranscriptionResult(
            locale="fr-FR",
            transcript="unrelated garbage audio",
            alignment=_make_alignment("fr-FR", ("unrelated", "garbage", "audio")),
        )
        for _ in range(3)
    ]
    aud_bundle = _make_orchestrator(("fr-FR",), asr_outcomes_override=bad_asr)
    aud_rescue = _approve(aud_bundle, brief, tmp_path / "aud_rescue")
    assert aud_rescue.pending_interrupt is not None
    with pytest.raises(StudioError, match="visual-only Stage C"):
        asyncio.run(
            aud_bundle.orchestrator.resume(
                session_id=aud_rescue.session_id,
                interrupt_id=aud_rescue.pending_interrupt.interrupt_id,
                response={"decision": "approve", "guidance": ""},
            )
        )


# Verify last Gate-A-clean render_artifact survives failed post-Gate-B repair tries.
def test_rescue_preserves_last_clean_artifact_across_failed_repair(tmp_path: Path) -> None:
    """Keep can_approve_visual=True when visual=3 fails compile after visual=2 passed Gate A."""
    brief = _make_brief(("fr-FR",))
    fp_asr = [
        AudioTranscriptionResult(
            locale="fr-FR",
            transcript="[fr-FR] Explain",
            alignment=_make_alignment("fr-FR", ("fr-FR", "Explain")),
        )
    ]
    revise = VisualCritiqueVerdict(
        verdict="REVISE",
        issues=("minor spacing",),
        suggested_fixes=("adjust padding",),
        confidence=0.85,
    )
    good_v2_source = _CLEAN_MANIM_SOURCE.replace("Clean", "CleanV2")
    renderer = FakeRendererPort(
        outcomes=[
            _make_render_result("fr-FR", scene_id="ql-v1"),
            _make_render_result("fr-FR", scene_id="ql-v2-clean"),
            _make_render_result("fr-FR", scene_id="qh-restored-v2"),
        ]
    )
    coder = FakeSceneCoderPort(
        outcomes=[
            _CLEAN_MANIM_SOURCE,
            good_v2_source,
            StudioError("visual=3 compile syntax error"),
            StudioError("compile retry 2"),
            StudioError("compile retry 3"),
        ]
    )
    vision = FakeVisionCriticPort(outcomes=[revise, revise])
    orch = StudioGraphOrchestrator(
        routing=get_model_routing_profile("hybrid_ultra_v1"),
        script_port=FakeScriptSynthesisPort(),
        tts_port=FakeTtsPort(),
        transcription_port=FakeAudioTranscriptionPort(outcomes=fp_asr),
        coder_port=coder,
        renderer_port=renderer,
        vision_port=vision,
        promote_final=True,
    )
    bundle = _StudioBundle(
        orch,
        FakeScriptSynthesisPort(),
        FakeTtsPort(),
        FakeAudioTranscriptionPort(outcomes=fp_asr),
        coder,
        renderer,
        vision,
    )
    rescue = _approve(bundle, brief, tmp_path / "saved_clean_rescue")
    assert rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert rescue.pending_interrupt is not None
    assert rescue.pending_interrupt.payload["compile_tries"] == 3
    assert rescue.pending_interrupt.payload["visual_tries"] == 2
    assert rescue.pending_interrupt.payload["can_approve_visual"] is True

    # Approving restores ql-v2-clean's exact verified source and promotes straight to -qh.
    approved = asyncio.run(
        orch.resume(
            session_id=rescue.session_id,
            interrupt_id=rescue.pending_interrupt.interrupt_id,
            response={"decision": "approve", "guidance": "v2 preview is crisp"},
        )
    )
    assert approved.status is StudioGraphStatus.COMPLETED
    assert approved.locale_results["fr-FR"].status == "APPROVED"
    assert approved.locale_results["fr-FR"].artifact is not None
    assert approved.locale_results["fr-FR"].artifact.scene_id == "qh-restored-v2"
    assert renderer.calls[-1].preview_quality is False
    assert renderer.calls[-1].source_code == good_v2_source


# Verify versioned ArtifactStorePort persists Stage A revisions, Stage B audio, and Stage C drafts.
def test_artifact_store_versions_full_studio_lifecycle(tmp_path: Path) -> None:
    """Persist `blueprint.json` v0/v1, `scene.py` v0/v1/v2, audio, captions, sheet, and MP4."""
    brief = _make_brief(("fr-FR",))
    # Create real dummy media files on disk so _save_artifact_file snapshots them into ADK.
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    wav_path = media_dir / "narration.wav"
    wav_path.write_bytes(b"RIFFdemoWAV")
    sheet_path = media_dir / "sheet.png"
    sheet_path.write_bytes(b"\x89PNGsheet")
    srt_path = media_dir / "captions.srt"
    srt_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nExplain\n", encoding="utf-8")
    prev_mp4 = media_dir / "preview.mp4"
    prev_mp4.write_bytes(b"mp4-preview-ql")
    final_mp4 = media_dir / "final.mp4"
    final_mp4.write_bytes(b"mp4-final-qh")

    def _file_render(scene_id: str, mp4: Path) -> RenderResult:
        """Build a Gate-A-passing RenderResult pointing at real temporary media files."""
        art = SceneArtifact(
            scene_id=scene_id,
            locale="fr-FR",
            visual_style=VisualStyle.MANIM_TECHNICAL,
            source_code=_CLEAN_MANIM_SOURCE,
            preview_path=str(prev_mp4),
            contact_sheet_path=str(sheet_path),
            final_mp4_path=str(mp4),
        )
        box = BoundingBox(x_min=0.1, y_min=0.1, x_max=0.9, y_max=0.9, label="main")
        frame = FrameTelemetry(
            frame_index=0,
            timestamp_seconds=0.0,
            boxes=(box,),
            is_blank=False,
            frame_hash="frame-0",
            active_pixel_ratio=0.25,
        )
        return RenderResult(art, (frame,), 1.0)

    # Script 2 REVISE verdicts followed by APPROVE so scene.py records versions 0, 1, and 2.
    drafts = [
        _CLEAN_MANIM_SOURCE.replace("Scene", "SceneV0"),
        _CLEAN_MANIM_SOURCE.replace("Scene", "SceneV1"),
        _CLEAN_MANIM_SOURCE.replace("Scene", "SceneV2"),
    ]
    revise = VisualCritiqueVerdict(
        verdict="REVISE", issues=("pad",), suggested_fixes=("fix",), confidence=0.8
    )
    approve = VisualCritiqueVerdict(
        verdict="APPROVE", issues=(), suggested_fixes=(), confidence=0.95
    )
    fp_asr = [
        AudioTranscriptionResult(
            locale="fr-FR",
            transcript="[fr-FR] Explain",
            alignment=_make_alignment("fr-FR", ("fr-FR", "Explain")),
        )
    ]
    # Drive with real FileArtifactService-backed AdkArtifactStoreAdapter to verify Runner + disk.
    store = open_adk_artifact_store(tmp_path / "artifacts")
    orch = StudioGraphOrchestrator(
        routing=get_model_routing_profile("hybrid_ultra_v1"),
        script_port=FakeScriptSynthesisPort(),
        tts_port=FakeTtsPort(
            outcomes=[
                TtsSynthesisResult(
                    audio_path=str(wav_path),
                    alignment=_make_alignment("fr-FR", ("fr-FR", "Explain")),
                )
            ]
        ),
        transcription_port=FakeAudioTranscriptionPort(outcomes=fp_asr),
        coder_port=FakeSceneCoderPort(outcomes=drafts),
        renderer_port=FakeRendererPort(
            outcomes=[
                _file_render("ql-0", prev_mp4),
                _file_render("ql-1", prev_mp4),
                _file_render("ql-2", prev_mp4),
                _file_render("qh-final", final_mp4),
            ]
        ),
        vision_port=FakeVisionCriticPort(outcomes=[revise, revise, approve]),
        promote_final=True,
        artifact_store=store,
    )

    # Start Stage A -> revise once at Gate 2 -> approve to complete Stage B + C.
    d0 = asyncio.run(orch.start(brief=brief, reviews_dir=tmp_path / "reviews"))
    assert d0.pending_interrupt is not None
    d1 = asyncio.run(
        orch.resume(
            session_id=d0.session_id,
            interrupt_id=d0.pending_interrupt.interrupt_id,
            response={"decision": "revise", "human_notes": "tighten intro"},
        )
    )
    assert d1.pending_interrupt is not None
    done = asyncio.run(
        orch.resume(
            session_id=d1.session_id,
            interrupt_id=d1.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )
    )
    assert done.status is StudioGraphStatus.COMPLETED
    # Stage A saved v0 and v1 for both blueprint.json and fr-FR/locale_pack.json.
    bp_vers = [r.version for r in done.stage_a_artifacts if r.filename == "blueprint.json"]
    assert bp_vers == [0, 1]
    loc_refs = done.locale_results["fr-FR"].artifact_refs
    scene_refs = [r for r in loc_refs if r.filename == "fr-FR/scene.py"]
    assert [r.version for r in scene_refs] == [0, 1, 2]
    # Reload each historical draft directly from FileArtifactService on disk.
    for idx, expected_src in enumerate(drafts):
        loaded = asyncio.run(
            store.load_bytes(session_id=done.session_id, filename="fr-FR/scene.py", version=idx)
        )
        assert loaded == (expected_src.encode("utf-8"), "text/x-python")
    # Confirm narration, alignment, contact sheet, preview, captions, and promoted final MP4 exist.
    saved_keys = set(asyncio.run(store.list_artifacts(session_id=done.session_id)))
    assert {
        "blueprint.json",
        "fr-FR/locale_pack.json",
        "fr-FR/alignment.json",
        "fr-FR/narration.wav",
        "fr-FR/scene.py",
        "fr-FR/contact_sheet.png",
        "fr-FR/captions.srt",
        "fr-FR/preview.mp4",
        "fr-FR/final.mp4",
    } <= saved_keys
    assert asyncio.run(
        store.load_bytes(session_id=done.session_id, filename="fr-FR/final.mp4")
    ) == (b"mp4-final-qh", "video/mp4")
    assert isinstance(FakeArtifactStorePort(), object)


# PR #54 Slice 3: parallel stage_a locale overlap, French-first ordering, and exception precedence.
def test_pr54_stage_a_concurrent_locales_order_and_budget_precedence(tmp_path: Path) -> None:
    """Verify stage_a overlaps locales, preserves French-first order, and prefers budget err."""
    from src.adapters.fakes.fake_studio_ports import (
        FakeAudioTranscriptionPort,
        FakeRendererPort,
        FakeSceneCoderPort,
        FakeScriptSynthesisPort,
        FakeTtsPort,
        FakeVisionCriticPort,
    )
    from src.curation.exceptions import BudgetExceededError
    from src.studio import graph_state as gs
    from src.studio.exceptions import ClarificationRequestedError
    from src.studio.graph_steps import StudioStageSteps
    from src.studio.model_routing import get_model_routing_profile
    from src.studio.models import AspectProfile, VisualStyle

    routing = get_model_routing_profile("hybrid_ultra_v1")
    # Invalid max_llm_concurrency values fail closed.
    for bad in (0, 5, True):
        with pytest.raises(ValueError, match="max_llm_concurrency"):
            StudioStageSteps(
                routing=routing,
                script_port=FakeScriptSynthesisPort(),
                tts_port=FakeTtsPort(),
                transcription_port=FakeAudioTranscriptionPort(),
                coder_port=FakeSceneCoderPort(),
                renderer_port=FakeRendererPort(),
                vision_port=FakeVisionCriticPort(),
                max_llm_concurrency=bad,
            )

    # Track real overlap across fr-FR and en-US where en-US finishes faster than fr-FR.
    active = 0
    peak = 0
    base_fake = FakeScriptSynthesisPort()

    class _OverlappingScriptPort(FakeScriptSynthesisPort):
        async def localize_script(
            self,
            brief: Any,
            blueprint: Any,
            font_profile: Any,
            endpoint: Any,
            *,
            human_notes: Any = (),
        ) -> Any:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.06 if font_profile.locale == "fr-FR" else 0.01)
                return await base_fake.localize_script(
                    brief, blueprint, font_profile, endpoint, human_notes=human_notes
                )
            finally:
                active -= 1

    steps = StudioStageSteps(
        routing=routing,
        script_port=_OverlappingScriptPort(),
        tts_port=FakeTtsPort(),
        transcription_port=FakeAudioTranscriptionPort(),
        coder_port=FakeSceneCoderPort(),
        renderer_port=FakeRendererPort(),
        vision_port=FakeVisionCriticPort(),
        max_llm_concurrency=2,
    )
    brief = _make_brief(target_locales=("en-US", "fr-FR"))
    run = gs.StudioRunState(
        session_id="sess-par",
        profile_id="hybrid_ultra_v1",
        brief=brief,
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        reviews_dir=str(tmp_path / "reviews"),
        output_dir=str(tmp_path / "renders"),
        billing_month="2026-12",
    )
    asyncio.run(steps.stage_a(run))
    assert peak == 2
    assert list(run.locale_packs.keys()) == ["fr-FR", "en-US"]
    assert list(run.review_paths.keys()) == ["fr-FR", "en-US"]

    # Concurrent BudgetExceededError beats ClarificationRequestedError (bare, no group).
    class _BudgetAndClarifyScriptPort(FakeScriptSynthesisPort):
        async def localize_script(
            self,
            brief: Any,
            blueprint: Any,
            font_profile: Any,
            endpoint: Any,
            *,
            human_notes: Any = (),
        ) -> Any:
            del brief, blueprint, endpoint, human_notes
            if font_profile.locale == "fr-FR":
                raise ClarificationRequestedError(["Unclear term?"])
            raise BudgetExceededError("Hard cap reached.")

    steps_err = StudioStageSteps(
        routing=routing,
        script_port=_BudgetAndClarifyScriptPort(),
        tts_port=FakeTtsPort(),
        transcription_port=FakeAudioTranscriptionPort(),
        coder_port=FakeSceneCoderPort(),
        renderer_port=FakeRendererPort(),
        vision_port=FakeVisionCriticPort(),
        max_llm_concurrency=2,
    )
    run_err = gs.StudioRunState(
        session_id="sess-err",
        profile_id="hybrid_ultra_v1",
        brief=brief,
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        reviews_dir=str(tmp_path / "reviews2"),
        output_dir=str(tmp_path / "renders2"),
        billing_month="2026-12",
    )
    with pytest.raises(BudgetExceededError, match="Hard cap"):
        asyncio.run(steps_err.stage_a(run_err))


# Verify outer cancellation of localize_locales_bounded cancels spawned sibling tasks cleanly.
def test_pr54_localize_locales_bounded_outer_cancellation_cleans_siblings() -> None:
    """Confirm cancelling the outer `localize_locales_bounded` task cancels all child tasks."""
    from src.studio.graph_hitl import localize_locales_bounded

    cancelled: list[str] = []

    async def _slow_loc(loc: str) -> Any:
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.append(loc)
            raise

    async def _run() -> None:
        task = asyncio.create_task(localize_locales_bounded(("fr-FR", "en-US"), 2, _slow_loc))
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert sorted(cancelled) == ["en-US", "fr-FR"]
