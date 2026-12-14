"""Co-located hermetic tests for the ADK 2.0 Studio graph (`src.studio.graph`).

Enforces zero real network sockets via a Windows-compatible `socketpair` guard,
verifies strict `P2-G1` ADK quarantine and zero hardcoded model literals, and
exercises `P2-EC-07` through `P2-EC-11` and `P2-EC-13` using `asyncio.run(...)`.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import re
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.fakes.fake_ports import FakeStorage
from src.adapters.fakes.fake_studio_ports import (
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
from src.curation.synthesis_brief import SynthesisBrief, build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.ports.studio_port import AudioTranscriptionResult, RenderResult, StudioBudgetGuardPort
from src.studio import (
    AlignmentTrack,
    BoundingBox,
    FrameTelemetry,
    ModelRoutingProfile,
    NodeRole,
    RenderError,
    SceneArtifact,
    StudioError,
    StudioGraphOrchestrator,
    StudioRunStatus,
    VisualCritiqueVerdict,
    VisualStyle,
    WordTiming,
    build_studio_workflow,
    get_model_routing_profile,
    write_gate2_review_sheet,
)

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
        """Allow only local self-pipe socketpairs created by `asyncio` event loops.

        Args:
            *args: Positional arguments passed to `socket.socketpair`.
            **kwargs: Keyword arguments passed to `socket.socketpair`.

        Returns:
            Connected local socket pair for event-loop wakeup pipes.

        Raises:
            AssertionError: If a disallowed socketpair family is requested.
        """
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed_win: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed_win.add(af_unix)
            # On Windows, `asyncio` calls `socketpair()` with no args (defaulting to AF_INET).
            if args and args[0] not in allowed_win:
                raise AssertionError("Non-loopback socketpair is forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            # Block AF_INET/AF_INET6 socketpair calls on POSIX before setting the bypass flag.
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
            """Allocate a socket strictly while `_guarded_socketpair` is active.

            Args:
                family: Socket address family.
                type_: Socket type constant.
                proto: Protocol number.
                fileno: Optional pre-existing file descriptor from `socketpair`.

            Returns:
                Self-pipe socket created strictly during `_guarded_socketpair`.

            Raises:
                AssertionError: On any direct socket construction attempt.
            """
            # Permit AF_INET/AF_INET6 creation on Windows or AF_UNIX FD wrapping on POSIX.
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
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup.

        Args:
            self: Socket instance on which `connect` was invoked.
            address: Target address tuple or filesystem socket path.

        Raises:
            AssertionError: On any non-loopback or non-self-pipe connect attempt.
        """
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
        """Reject DNS lookups and TCP connection helpers in hermetic tests.

        Args:
            *args: Positional arguments (ignored).
            **kwargs: Keyword arguments (ignored).

        Returns:
            Never returns; always raises `AssertionError`.

        Raises:
            AssertionError: Always, because real network I/O is forbidden.
        """
        raise AssertionError("Real DNS or network connections are forbidden in hermetic tests.")

    # Guard socket creation, connect, DNS resolution, and high-level connection helpers.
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


# Build a checksum-verified Context A -> Context B brief for graph tests.
def _make_brief(
    target_locales: Sequence[str] = ("fr-FR",),
    *,
    brief_id: str = "brief-graph-01",
) -> SynthesisBrief:
    """Build a valid `SynthesisBrief` v1 handoff for Studio graph tests.

    Args:
        target_locales: Non-empty BCP-47 target locales for native fan-out.
        brief_id: Safe brief identifier slug.

    Returns:
        Checksum-verified immutable `SynthesisBrief`.
    """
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


# Build a monotonic word alignment track matching FakeRendererPort defaults.
def _make_alignment(locale: str, tokens: Sequence[str]) -> AlignmentTrack:
    """Build a monotonic `AlignmentTrack` matching `FakeRendererPort` timing.

    Args:
        locale: Canonical BCP-47 locale tag.
        tokens: Spoken words mapped to 0.5s intervals.

    Returns:
        Frozen `AlignmentTrack` with duration >= 1.0s.
    """
    words = tuple(
        WordTiming(word=tok, start=float(idx) * 0.5, end=float(idx + 1) * 0.5)
        for idx, tok in enumerate(tokens)
    )
    return AlignmentTrack(
        locale=locale,
        words=words,
        total_duration_seconds=max(1.0, float(len(words)) * 0.5),
    )


# Build Gate-A-passing or clipped RenderResult fixtures for Stage C queues.
def _make_render_result(
    locale: str,
    *,
    clipped: bool = False,
    duration: float = 1.0,
    scene_id: str = "brief-graph-01-scene-1",
) -> RenderResult:
    """Build a deterministic `RenderResult` passing or failing Gate A clipping.

    Args:
        locale: Canonical BCP-47 locale tag.
        clipped: When True, emit a box violating the 4% safe border margin.
        duration: Rendered scene duration in seconds.
        scene_id: Storyboard scene identifier matching `SceneBlueprint.scene_id`.

    Returns:
        Frozen `RenderResult` for `FakeRendererPort` scripted queues.
    """
    artifact = SceneArtifact(
        scene_id=scene_id,
        locale=locale,
        visual_style=VisualStyle.MANIM_TECHNICAL,
        source_code=_CLEAN_MANIM_SOURCE,
        preview_path=f"renders/{locale}/{scene_id}_preview.mp4",
        contact_sheet_path=f"renders/{locale}/{scene_id}_sheet.png",
        final_mp4_path=f"renders/{locale}/{scene_id}.mp4",
    )
    # Place x_min=0.01 inside the 0.04 margin when simulating a Gate A clipping defect.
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


# Construct a hermetic StudioGraphOrchestrator wired to 6 stateful fakes.
def _make_orchestrator(
    ordered_locales: Sequence[str],
    *,
    profile_id: str = "hybrid_ultra_v1",
    routing_override: ModelRoutingProfile | None = None,
    coder_outcomes: Sequence[str | Exception] | None = None,
    renderer_outcomes: Sequence[RenderResult | Exception] | None = None,
    vision_outcomes: Sequence[VisualCritiqueVerdict | Exception] | None = None,
    budget_guard: StudioBudgetGuardPort | None = None,
    billing_month: str = "2026-12",
    allow_soft_override: bool = False,
) -> _StudioBundle:
    """Assemble a hermetic `StudioGraphOrchestrator` with aligned Stage B ASR fakes.

    Args:
        ordered_locales: Ordered BCP-47 locales matching Stage B execution order.
        profile_id: Built-in `ModelRoutingProfile` preset identifier.
        routing_override: Optional pre-built `ModelRoutingProfile` overriding `profile_id`.
        coder_outcomes: Optional scripted outcomes/errors for `FakeSceneCoderPort`.
        renderer_outcomes: Optional scripted outcomes/errors for `FakeRendererPort`.
        vision_outcomes: Optional scripted verdicts/errors for `FakeVisionCriticPort`.
        budget_guard: Optional `StudioBudgetGuardPort` spend guard.
        billing_month: Fixed `YYYY-MM` period returned by `billing_month_fn`.
        allow_soft_override: Whether paid calls may exceed soft stop up to hard cap.

    Returns:
        `_StudioBundle` exposing the orchestrator and all 6 stateful fakes.
    """
    # Seed ASR outcomes matching FakeScriptSynthesisPort's `[loc] Explain` narration beats.
    asr_outcomes = [
        AudioTranscriptionResult(
            locale=loc,
            transcript=f"[{loc}] Explain",
            alignment=_make_alignment(loc, (loc, "Explain")),
        )
        for loc in ordered_locales
    ]
    script = FakeScriptSynthesisPort()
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


# P2-G1: Enforce ADK 2.0 quarantine in graph.py and zero hardcoded models.
def test_adk_quarantine_and_zero_hardcoded_models() -> None:
    """Enforce `google.adk` quarantine across all `src/**/*.py`, zero model literals, and DAG."""
    all_src_py = sorted(_SRC_DIR.rglob("*.py"))
    adk_importers: list[str] = []
    studio_adapter_hits: list[str] = []

    # AST-scan EVERY .py file under src/ to verify google.adk is imported ONLY in studio/graph.py.
    for py_file in all_src_py:
        rel_path = py_file.relative_to(_SRC_DIR).as_posix()
        is_non_test_studio = py_file.parent == _STUDIO_DIR and not py_file.name.startswith("test_")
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

    assert set(adk_importers) == {"studio/graph.py"}
    assert studio_adapter_hits == []

    # Verify zero hardcoded model strings appear anywhere in `src/studio/graph.py`.
    graph_tree = ast.parse((_STUDIO_DIR / "graph.py").read_text(encoding="utf-8"))
    for node in ast.walk(graph_tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert _MODEL_LITERAL_RE.search(node.value) is None, (
                f"Hardcoded model literal found in graph.py: {node.value!r}"
            )

    # Confirm build_studio_workflow returns a valid ADK 2.0 Workflow instance.
    bundle = _make_orchestrator(("fr-FR",))
    workflow = build_studio_workflow(bundle.orchestrator)
    assert type(workflow).__name__ == "Workflow"
    assert type(workflow).__module__.startswith("google.adk.")
    assert workflow.name == "lucidia_studio_workflow"


# P2-EC-07: Bounded static -> render -> Gate A repair loop (cap = 3, zero Vision).
def test_p2_ec07_bounded_compile_ast_gate_a_retry_cap_zero_vision(tmp_path: Path) -> None:
    """Verify static -> render -> Gate A failures cap at 3 compile tries with 0 Vision calls.

    Args:
        tmp_path: Pytest temporary directory for Gate 2 review sheets.
    """
    brief = _make_brief(("fr-FR",))
    # Attempt 1 fails static guard; Attempt 2 fails RenderError; Attempt 3 fails Gate A clipping.
    bundle = _make_orchestrator(
        ("fr-FR",),
        coder_outcomes=["import os\nos.system('bad')", _CLEAN_MANIM_SOURCE, _CLEAN_MANIM_SOURCE],
        renderer_outcomes=[
            RenderError("manim crash"),
            _make_render_result("fr-FR", clipped=True),
        ],
    )
    result = asyncio.run(
        bundle.orchestrator.run(brief=brief, reviews_dir=tmp_path / "reviews", gate2_approved=True)
    )
    assert result.status is StudioRunStatus.HITL_GATE2_RESCUE
    fr_res = result.locale_results["fr-FR"]
    assert fr_res.status == "HITL_GATE2_RESCUE"
    assert fr_res.compile_tries == 3
    assert fr_res.visual_tries == 0
    assert len(fr_res.rescue_reasons) >= 3
    assert bundle.coder.call_count == 3
    # Renderer is skipped on Attempt 1 (stopped at StaticGuardNode) -> 2 calls total.
    assert bundle.renderer.call_count == 2
    assert bundle.vision.call_count == 0


# P2-EC-08: Zero-History Gate B isolation, REVISE repair, and 3-REVISE cap.
def test_p2_ec08_zero_history_gate_b_isolation_and_visual_retry_cap(tmp_path: Path) -> None:
    """Verify 4-arg Zero-History Gate B isolation, `REVISE` -> `APPROVE`, and 3-`REVISE` cap.

    Args:
        tmp_path: Pytest temporary directory for Gate 2 review sheets.
    """
    brief = _make_brief(("fr-FR",))
    revise = VisualCritiqueVerdict(
        verdict="REVISE",
        issues=("Caption overlaps axis",),
        suggested_fixes=("Raise caption y-offset",),
        confidence=0.81,
    )

    # 1. Single REVISE feeds visual repair back to SceneCoder and succeeds on Attempt 2.
    bundle_ok = _make_orchestrator(("fr-FR",), vision_outcomes=[revise])
    res_ok = asyncio.run(
        bundle_ok.orchestrator.run(
            brief=brief, reviews_dir=tmp_path / "reviews_ok", gate2_approved=True
        )
    )
    assert res_ok.status is StudioRunStatus.COMPLETED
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

    # Confirm strict 4-argument Zero-History isolation on every VisionCriticCall.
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
        assert call.blueprint.brief_id == brief.brief_id

    # 2. Three consecutive REVISE verdicts cap visual_tries at 3 and escalate attempt 3.
    bundle_cap = _make_orchestrator(("fr-FR",), vision_outcomes=[revise, revise, revise])
    res_cap = asyncio.run(
        bundle_cap.orchestrator.run(
            brief=brief, reviews_dir=tmp_path / "reviews_cap", gate2_approved=True
        )
    )
    assert res_cap.status is StudioRunStatus.HITL_GATE2_RESCUE
    fr_cap = res_cap.locale_results["fr-FR"]
    assert fr_cap.status == "HITL_GATE2_RESCUE"
    assert fr_cap.visual_tries == 3
    assert fr_cap.compile_tries == 0
    assert bundle_cap.vision.call_count == 3
    assert bundle_cap.coder.call_count == 3
    assert [(c.endpoint.provider, c.endpoint.model_name) for c in bundle_cap.coder.calls] == [
        ("ollama", "gemma4:26b"),
        ("ollama", "gemma4:26b"),
        ("gemini", "gemini-3.8-flash"),
    ]


# P2-EC-09: French-first ordering, zero-LLM reuse, and RTL override + Vision skip.
def test_p2_ec09_french_first_zero_llm_fanout_and_rtl_override(tmp_path: Path) -> None:
    """Verify French-first ordering, zero-LLM `en-US`/`pt-BR` reuse, and `ar-MA` override.

    Args:
        tmp_path: Pytest temporary directory for Gate 2 review sheets.
    """
    brief = _make_brief(("en-US", "fr-FR", "pt-BR", "ar-MA"))
    ordered = ("fr-FR", "en-US", "pt-BR", "ar-MA")
    # Master template passes for fr-FR, en-US, pt-BR, then clips on ar-MA for RTL override.
    bundle = _make_orchestrator(
        ordered,
        renderer_outcomes=[
            _make_render_result("fr-FR"),
            _make_render_result("en-US"),
            _make_render_result("pt-BR"),
            _make_render_result("ar-MA", clipped=True),
        ],
    )
    res = asyncio.run(
        bundle.orchestrator.run(brief=brief, reviews_dir=tmp_path / "reviews", gate2_approved=True)
    )
    assert res.status is StudioRunStatus.COMPLETED
    assert tuple(res.checkpoint.locale_packs.keys()) == ordered
    # Zero SceneCoderPort calls for en-US & pt-BR; 1 master (fr-FR) + 1 RTL override (ar-MA).
    assert [call.locale for call in bundle.coder.calls] == ["fr-FR", "ar-MA"]
    assert bundle.coder.call_count == 2
    assert res.locale_results["fr-FR"].reused_master_code is False
    assert res.locale_results["en-US"].reused_master_code is True
    assert res.locale_results["pt-BR"].reused_master_code is True
    assert res.locale_results["ar-MA"].reused_master_code is False
    assert res.locale_results["ar-MA"].compile_tries == 0
    assert res.locale_results["ar-MA"].needs_human_visual_spot_check is True
    # Vision critic runs only for fr-FR, en-US, pt-BR; ar-MA skips Vision RPC cleanly.
    assert [call.font_profile.locale for call in bundle.vision.calls] == [
        "fr-FR",
        "en-US",
        "pt-BR",
    ]
    assert bundle.renderer.call_count == 5


# P2-EC-10: Budget guard halts paid cloud/hybrid edges while permitting local GPU.
def test_p2_ec10_budget_guard_blocks_paid_edges_but_allows_zero_cost_local(tmp_path: Path) -> None:
    """Verify `MonthlyBudgetGuard` blocks paid edges at caps while allowing `local_ollama_gpu_v1`.

    Args:
        tmp_path: Pytest temporary directory for Gate 2 review sheets.
    """
    storage = FakeStorage()
    storage.record_budget_usage(
        BudgetUsageEntry("b-soft", "2026-12", "gemini", "triage", 25.0, "2026-12-01T00:00:00Z")
    )
    guard = MonthlyBudgetGuard(storage)
    brief = _make_brief(("fr-FR",))

    # 1. Fresh cloud/hybrid runs block BEFORE ScriptSynthesisPort at USD 25.00.
    for profile_id in ("cloud_gemini_v1", "hybrid_ultra_v1"):
        blocked = _make_orchestrator(("fr-FR",), profile_id=profile_id, budget_guard=guard)
        with pytest.raises(BudgetExceededError):
            asyncio.run(
                blocked.orchestrator.run(
                    brief=brief, reviews_dir=tmp_path / f"r_{profile_id}", gate2_approved=True
                )
            )
        assert blocked.script.call_count == 0

    # Prepare an approved checkpoint using a zero-cost profile before testing Stage C edges.
    seed_bundle = _make_orchestrator(("fr-FR",), profile_id="local_ollama_gpu_v1")
    paused = asyncio.run(
        seed_bundle.orchestrator.run(
            brief=brief, reviews_dir=tmp_path / "r_seed", gate2_approved=False
        )
    )
    local_profile = get_model_routing_profile("local_ollama_gpu_v1")
    local_tts = local_profile.resolve(NodeRole.TTS_NARRATOR_FINAL)
    local_coder = local_profile.resolve(NodeRole.SCENE_CODER_INITIAL)

    # 2. Resume under paid SceneCoder blocks BEFORE SceneCoderPort (coder.call_count == 0).
    coder_blocked = _make_orchestrator(
        ("fr-FR",),
        routing_override=get_model_routing_profile(
            "cloud_gemini_v1", overrides={NodeRole.TTS_NARRATOR_FINAL: local_tts}
        ),
        budget_guard=guard,
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            coder_blocked.orchestrator.run(
                brief=brief,
                reviews_dir=tmp_path / "r_coder",
                checkpoint=paused.checkpoint,
                gate2_approved=True,
            )
        )
    assert coder_blocked.coder.call_count == 0

    # 3. Resume under local TTS/Coder + paid Gate B blocks BEFORE VisionCriticPort.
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
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            vision_blocked.orchestrator.run(
                brief=brief,
                reviews_dir=tmp_path / "r_vision",
                checkpoint=paused.checkpoint,
                gate2_approved=True,
            )
        )
    assert vision_blocked.vision.call_count == 0

    # 4. Explicit soft override succeeds below the USD 30.00 hard cap.
    override_bundle = _make_orchestrator(
        ("fr-FR",),
        profile_id="hybrid_ultra_v1",
        budget_guard=guard,
        allow_soft_override=True,
    )
    res_override = asyncio.run(
        override_bundle.orchestrator.run(
            brief=brief, reviews_dir=tmp_path / "r_override", gate2_approved=True
        )
    )
    assert res_override.status is StudioRunStatus.COMPLETED

    # 5. Reaching USD 30.00 blocks paid edges even when allow_soft_override=True.
    storage.record_budget_usage(
        BudgetUsageEntry("b-hard", "2026-12", "gemini", "tts", 5.0, "2026-12-02T00:00:00Z")
    )
    hard_blocked = _make_orchestrator(
        ("fr-FR",),
        profile_id="hybrid_ultra_v1",
        budget_guard=guard,
        allow_soft_override=True,
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            hard_blocked.orchestrator.run(
                brief=brief, reviews_dir=tmp_path / "r_hard", gate2_approved=True
            )
        )
    assert hard_blocked.script.call_count == 0

    # 6. Exact same exceeded guard still permits 100% zero_cost_local `local_ollama_gpu_v1`.
    local_bundle = _make_orchestrator(
        ("fr-FR",),
        profile_id="local_ollama_gpu_v1",
        budget_guard=guard,
        allow_soft_override=False,
    )
    res_local = asyncio.run(
        local_bundle.orchestrator.run(
            brief=brief, reviews_dir=tmp_path / "r_local", gate2_approved=True
        )
    )
    assert res_local.status is StudioRunStatus.COMPLETED
    assert res_local.locale_results["fr-FR"].status == "APPROVED"


# P2-EC-11: Traversal guard, Stage A HITL Gate 2 pause, and checkpoint resume.
def test_p2_ec11_hitl_gate2_pause_export_and_resume(tmp_path: Path) -> None:
    """Verify traversal rejection, Stage A Gate 2 pause, atomic review sheets, and resume.

    Args:
        tmp_path: Pytest temporary directory for Gate 2 review sheets.
    """
    reviews_dir = tmp_path / "reviews"
    # Reject path-traversal slugs and unsafe locale tags before touching the filesystem.
    with pytest.raises(ValueError, match="Unsafe"):
        write_gate2_review_sheet(reviews_dir, "../escape", "fr-FR", "# Traversal")
    with pytest.raises(LocaleError):
        write_gate2_review_sheet(reviews_dir, "brief-graph-01", "../fr", "# Traversal")

    brief = _make_brief(("en-US", "fr-FR"))
    bundle = _make_orchestrator(("fr-FR", "en-US"))

    # Stage A pause exports review sheets atomically and makes zero downstream port calls.
    paused = asyncio.run(
        bundle.orchestrator.run(brief=brief, reviews_dir=reviews_dir, gate2_approved=False)
    )
    assert paused.status is StudioRunStatus.AWAITING_HITL_GATE2
    assert paused.locale_results == {}
    assert paused.checkpoint.gate2_approved is False
    assert paused.review_paths == paused.checkpoint.review_paths
    assert tuple(paused.checkpoint.locale_packs.keys()) == ("fr-FR", "en-US")
    for path_str in paused.review_paths.values():
        sheet = Path(path_str)
        assert sheet.is_file()
        assert sheet.resolve().is_relative_to(reviews_dir.resolve())
    assert list(reviews_dir.glob(".tmp-*")) == []
    assert bundle.script.call_count == 3
    assert bundle.tts.call_count == 0
    assert bundle.asr.call_count == 0
    assert bundle.coder.call_count == 0
    assert bundle.renderer.call_count == 0
    assert bundle.vision.call_count == 0

    # Resuming with approved checkpoint skips ScriptSynthesisPort completely (0 new calls).
    resumed = asyncio.run(
        bundle.orchestrator.run(
            brief=brief,
            reviews_dir=reviews_dir,
            checkpoint=paused.checkpoint,
            gate2_approved=True,
        )
    )
    assert resumed.status is StudioRunStatus.COMPLETED
    assert resumed.checkpoint.gate2_approved is True
    assert bundle.script.call_count == 3
    assert bundle.tts.call_count == 2
    assert bundle.coder.call_count == 1
    assert bundle.renderer.call_count == 2
    assert bundle.vision.call_count == 2

    # Resuming with a mismatched brief_id fails closed with StudioError.
    other_brief = _make_brief(("fr-FR",), brief_id="brief-mismatch-99")
    with pytest.raises(StudioError):
        asyncio.run(
            bundle.orchestrator.run(
                brief=other_brief,
                reviews_dir=reviews_dir,
                checkpoint=paused.checkpoint,
                gate2_approved=True,
            )
        )


# P2-EC-13: Hybrid profile Attempt-3 escalation and cross-family Gate B critic.
def test_p2_ec13_hybrid_profile_attempt3_escalation_and_cross_family_critic(tmp_path: Path) -> None:
    """Verify `hybrid_ultra_v1` escalates Attempt 3 coding and keeps Gate B cross-family.

    Args:
        tmp_path: Pytest temporary directory for Gate 2 review sheets.
    """
    brief = _make_brief(("fr-FR",))
    # Attempts 1 and 2 fail Gate A border clipping; Attempt 3 escalates and passes.
    bundle = _make_orchestrator(
        ("fr-FR",),
        profile_id="hybrid_ultra_v1",
        renderer_outcomes=[
            _make_render_result("fr-FR", clipped=True),
            _make_render_result("fr-FR", clipped=True),
        ],
    )
    res = asyncio.run(
        bundle.orchestrator.run(brief=brief, reviews_dir=tmp_path / "reviews", gate2_approved=True)
    )
    assert res.status is StudioRunStatus.COMPLETED
    assert res.locale_results["fr-FR"].compile_tries == 2
    assert bundle.coder.call_count == 3

    ep1 = bundle.coder.calls[0].endpoint
    ep2 = bundle.coder.calls[1].endpoint
    ep3 = bundle.coder.calls[2].endpoint
    assert (ep1.provider, ep1.model_name, ep1.zero_cost_local) == ("ollama", "gemma4:26b", True)
    assert (ep2.provider, ep2.model_name, ep2.zero_cost_local) == ("ollama", "gemma4:26b", True)
    assert (ep3.provider, ep3.model_name, ep3.zero_cost_local) == (
        "gemini",
        "gemini-3.8-flash",
        False,
    )

    assert bundle.vision.call_count == 1
    critic_ep = bundle.vision.calls[0].endpoint
    assert (critic_ep.provider, critic_ep.model_name) == ("gemini", "gemini-3.8-flash")
    assert critic_ep.provider != ep1.provider
