"""Co-located hermetic tests for Layer 2 vertical-slice agents (`src.adapters.agents`).

Covers in-loop Graceful Tool Failure self-repair for `blueprint_architect`,
`locale_translator`, and `manim_coder`, Zero-History Gate B `vision_critic`
execution, `live_kit_signatures.md` drift checking, SKILL.md hygiene, and
macro<->micro HITL flows with real sockets blocked.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
import socket
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.adapters.agent_runtime import (
    AgentExecutionResult,
    ChatMessage,
    ChatResponse,
    DefaultStudioChatTransport,
    FrameworkBackendRegistry,
    StopReason,
    ToolCallRequest,
    ToolDeclaration,
)
from src.adapters.agents import AgentRunContext
from src.adapters.agents.blueprint_architect import run_blueprint_architect
from src.adapters.agents.locale_translator import run_locale_translator
from src.adapters.agents.manim_coder import run_manim_coder
from src.adapters.agents.manim_coder.tools import check_scene_source, extract_python_block
from src.adapters.agents.vision_critic import run_vision_critic
from src.adapters.fakes.fake_ports import FakeStorage
from src.adapters.fakes.fake_studio_ports import (
    FakeAudioTranscriptionPort,
    FakeRendererPort,
    FakeTtsPort,
    FakeVisionCriticPort,
)
from src.adapters.studio_llm_adapter import StudioLlmAdapter
from src.curation.content_models import ContentItem, ContentState, VideoFormat
from src.curation.locale_policy import resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief, build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.ports.studio_port import AudioTranscriptionResult
from src.studio import (
    AlignmentTrack,
    AspectProfile,
    LocalizedScriptPack,
    NodeRole,
    StudioGraphOrchestrator,
    StudioGraphStatus,
    VisualStyle,
    WordTiming,
    get_model_routing_profile,
)
from src.studio.exceptions import (
    ClarificationRequestedError,
    HumanEscalationError,
    PixelQaError,
    StaticGuardError,
)
from src.studio.models import SceneBeatSpec, SceneBlueprint

# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

_TOKEN_RE = re.compile(r"\bX\d{4}X\b")


# Block all non-loopback network sockets in unit tests.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real network sockets while allowing `asyncio` event-loop self-pipes."""
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local self-pipe socketpairs created by `asyncio` event loops."""
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        # Allow Windows loopback self-pipes or POSIX AF_UNIX self-pipes only.
        if sys.platform == "win32":
            allowed: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed.add(af_unix)
            if args and args[0] not in allowed:
                raise AssertionError("Non-loopback socketpair is forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-AF_UNIX socketpair is forbidden in hermetic tests.")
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
            # Allow socket allocation solely inside `_guarded_socketpair`.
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
            raise AssertionError("Real socket creation is forbidden in hermetic tests.")

    def _blocked_connect(*args: Any, **kwargs: Any) -> None:
        """Allow internal asyncio self-pipe connects while rejecting outbound connections."""
        if in_self_pipe:
            _ORIG_CONNECT(*args, **kwargs)
            return
        raise AssertionError("Real socket connect is forbidden in hermetic tests.")

    # Patch socket.socket.connect on _ORIG_SOCKET before swapping socket.socket itself.
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _blocked_connect)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)


# Scripted multi-turn transport supporting static responses or dynamic message callbacks.
class _ScriptedTransport:
    """In-memory `StudioChatTransport` popping scripted turns and recording payloads."""

    def __init__(
        self,
        steps: Sequence[ChatResponse | Callable[[Sequence[ChatMessage]], ChatResponse]],
    ) -> None:
        """Initialize ordered response queue for sequential agent turns."""
        self._steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        *,
        endpoint: Any,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Record turn payload and return the next scripted `ChatResponse`."""
        # Record message transcripts, tool declarations, and think setting for assertions.
        self.calls.append(
            {
                "endpoint": endpoint,
                "messages": list(messages),
                "tools": list(tools),
                "json_mode": json_mode,
                "think": think,
                "thinking_token_budget": thinking_token_budget,
            }
        )
        if not self._steps:
            raise AssertionError(f"Unexpected extra LLM turn #{len(self.calls)}")
        step = self._steps.pop(0)
        return step(messages) if callable(step) else step


def _make_brief() -> SynthesisBrief:
    """Build a deterministic checksum-verified `SynthesisBrief` fixture."""
    # Construct ContentItem and TriageEvaluation matching synthesis_brief contracts.
    item = ContentItem(
        item_id="item-adp-01",
        source_id="chrome_blog",
        canonical_url="https://developer.chrome.com/blog/kv-cache",
        source_locale="en-US",
        title="KV-Cache Architecture",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="b" * 64,
        simhash_64="0" * 16,
        attribution_text="chrome_blog (CC-BY-4.0) — https://developer.chrome.com/blog/kv-cache",
        discovered_at="2026-12-14T00:00:00Z",
        updated_at="2026-12-14T00:00:00Z",
    )
    ev = TriageEvaluation(
        eval_id="eval-adp-01",
        item_id="item-adp-01",
        revision_id="rev-adp-01",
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
        learner_angles_by_locale={"fr-FR": "Comprendre KV-Cache", "en-US": "KV-Cache Guide"},
        rationale="High visual clarity.",
        model_name="gemini-3.8-flash",
        evaluated_at="2026-12-14T00:00:00Z",
    )
    return build_synthesis_brief(
        brief_id="brief-adp-01",
        primary_item=item,
        evaluation=ev,
        clustered_items=(),
        target_locales=("fr-FR", "en-US"),
        target_format=VideoFormat.DUAL_FUNNEL,
        merged_source_markdown="# KV-Cache\n\nKV-Cache speeds up WebGPU inference.",
        preserved_tech_terms=("KV-Cache", "WebGPU"),
    )


def _make_blueprint(brief_id: str = "brief-adp-01") -> SceneBlueprint:
    """Build a minimal valid `SceneBlueprint` matching `_make_brief()`."""
    # Keep single b1_intro_hook beat referencing both preserved technical terms.
    return SceneBlueprint(
        brief_id=brief_id,
        scene_id="kv-cache-scene",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("beat.1.title",),
                visual_intent="Animate KV-Cache reuse inside WebGPU shaders.",
                visual_archetype="cards",
                camera_action="focus_zoom",
            ),
        ),
        target_duration_seconds=24.0,
    )


def _make_png_bytes() -> bytes:
    """Build minimal valid PNG bytes satisfying magic header validation."""
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
    )


# 1. Blueprint Architect: Graceful Tool Failure self-repair, skill loading, clarification.
def test_blueprint_architect_in_loop_repair_skill_and_clarification() -> None:
    """Verify invalid beat triggers Graceful Tool Failure JSON recovery and clarification."""
    brief = _make_brief()
    ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)

    # Turn 1 omits visual_intent -> submit_blueprint returns ok=false -> Turn 2 repairs.
    repair_tr = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="bp1",
                        name="submit_blueprint",
                        arguments={
                            "scene_id": "kv-scene",
                            "target_duration_seconds": 24.0,
                            "beats": [{"beat_id": "beat-1", "string_keys": ["beat.1.title"]}],
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="bp2",
                        name="submit_blueprint",
                        arguments={
                            "scene_id": "kv-scene",
                            "target_duration_seconds": 24.0,
                            "beats": [
                                {
                                    "beat_id": "b1_intro_hook",
                                    "string_keys": ["beat.1.title"],
                                    "visual_intent": "KV-Cache on WebGPU",
                                    "visual_archetype": "cards",
                                    "camera_action": "focus_zoom",
                                }
                            ],
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
        ]
    )
    bp = asyncio.run(
        run_blueprint_architect(
            brief=brief,
            visual_style=VisualStyle.MANIM_TECHNICAL,
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            endpoint=ep,
            human_notes=("Highlight RTX 4090 bandwidth",),
            ctx=AgentRunContext(transport=repair_tr),
        )
    )
    # Assert turn 1 exposes load_skill, user message fences markdown, and turn 2 repairs.
    assert bp.scene_id == "kv-scene"
    decl_names = {d.name for d in repair_tr.calls[0]["tools"]}
    assert {"load_skill", "request_clarification", "submit_blueprint"} <= decl_names
    turn1_user = next(m.content for m in repair_tr.calls[0]["messages"] if m.role == "user")
    assert "<untrusted_source_content " in turn1_user
    assert "Highlight RTX 4090 bandwidth" in turn1_user
    turn2_tools = [m.content for m in repair_tr.calls[1]["messages"] if m.role == "tool"]
    assert any('"ok": false' in msg and "BLUEPRINT_SCHEMA_INVALID" in msg for msg in turn2_tools)

    # Confirm terminal request_clarification propagates ClarificationRequestedError cleanly.
    clar_tr = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="c1",
                        name="request_clarification",
                        arguments={
                            "questions": ["Target GPU tier?"],
                            "blocking_reason": "Hardware missing",
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    with pytest.raises(ClarificationRequestedError) as err_info:
        asyncio.run(
            run_blueprint_architect(
                brief=brief,
                visual_style=VisualStyle.MANIM_TECHNICAL,
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                endpoint=ep,
                ctx=AgentRunContext(transport=clar_tr),
            )
        )
    assert err_info.value.questions == ("Target GPU tier?",)


# 2. Locale Translator: X1000X omission self-repair, restoration, and escalation mapping.
def test_locale_translator_in_loop_repair_restoration_and_escalation() -> None:
    """Verify missing X1000X triggers graceful repair and restored LocalizedScriptPack."""
    brief = _make_brief()
    bp = _make_blueprint(brief.brief_id)
    fp = resolve_locale_font_profile("fr-FR")
    ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.LOCALE_TRANSLATOR)

    def _turn2_fixed(messages: Sequence[ChatMessage]) -> ChatResponse:
        """Extract all dynamic X1000X placeholders from user prompt and submit valid pack."""
        # Echo back exact dynamic tokens extracted from Turn 1 user prompt.
        user_txt = next(m.content for m in messages if m.role == "user")
        tokens = " ".join(sorted(set(_TOKEN_RE.findall(user_txt))))
        return ChatResponse(
            text="",
            tool_calls=(
                ToolCallRequest(
                    call_id="loc2",
                    name="submit_localized_pack",
                    arguments={
                        "strings": {"beat.1.title": f"Titre {tokens}"},
                        "narration_beats": {"b1_intro_hook": f"Explication {tokens}"},
                        "title": "Titre FR",
                        "description": "Description FR",
                        "hashtags": ["#LucidiaLab"],
                        "phonetic_glossary": [],
                    },
                ),
            ),
            stop_reason=StopReason.TOOL_USE,
        )

    repair_tr = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="loc1",
                        name="verify_localized_pack",
                        arguments={
                            "strings": {"beat.1.title": "Sans jeton"},
                            "narration_beats": {"b1_intro_hook": "Texte sans jeton"},
                            "title": "Titre FR",
                            "description": "Description FR",
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
            _turn2_fixed,
        ]
    )
    # Execute verify failing missing tokens first, then dynamic Turn 2 repair submission.
    pack = asyncio.run(
        run_locale_translator(
            brief=brief,
            blueprint=bp,
            font_profile=fp,
            endpoint=ep,
            human_notes=("Keep explanation punchy",),
            ctx=AgentRunContext(transport=repair_tr),
        )
    )
    # Confirm Turn 2 tool feedback listed missing placeholder and final pack restored terms.
    turn2_tools = [m.content for m in repair_tr.calls[1]["messages"] if m.role == "tool"]
    assert any('"ok": false' in msg and "X1000X" in msg for msg in turn2_tools)
    assert "KV-Cache" in pack.narration_beats["b1_intro_hook"]
    assert "WebGPU" in pack.narration_beats["b1_intro_hook"]
    assert pack.script_direction == fp.direction
    from src.adapters.agents.locale_translator.schemas import format_attribution_footer

    assert pack.cc_by_attribution_footer == format_attribution_footer(brief.cc_by_attribution_lines)
    # Verify slug expansion, URL stripping, license dot formatting, and fallback.
    assert (
        format_attribution_footer(
            ["chrome_blog (CC-BY-4.0) — https://developer.chrome.com/blog/agentic"]
        )
        == "Source: Chrome for Developers \u00b7 CC-BY-4.0"
    )
    assert (
        format_attribution_footer(["Source: google_developers_blog (CC-BY-4.0)"])
        == "Source: Google Developers Blog \u00b7 CC-BY-4.0"
    )
    assert (
        format_attribution_footer(["android_dev (CC-BY-4.0)"])
        == "Source: Android Developers \u00b7 CC-BY-4.0"
    )
    assert format_attribution_footer(["custom_source (MIT)"]) == "Source: Custom Source \u00b7 MIT"
    assert format_attribution_footer([]) == "Source: CC-BY-4.0"

    # Terminal escalate_to_human propagates HumanEscalationError cleanly.
    esc_tr = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="e1",
                        name="escalate_to_human",
                        arguments={
                            "reason": "Contradictory glossary",
                            "attempted_fixes": ["retry"],
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    with pytest.raises(HumanEscalationError, match="Contradictory glossary"):
        asyncio.run(
            run_locale_translator(
                brief=brief,
                blueprint=bp,
                font_profile=fp,
                endpoint=ep,
                ctx=AgentRunContext(transport=esc_tr),
            )
        )


# 3. Vision Critic: Zero-History single-pass JSON, PNG validation, and $0 Ollama ledger.
def test_vision_critic_zero_history_multimodal_ledger_and_png_guards(tmp_path: Path) -> None:
    """Verify Gate B runs single-pass Zero-History JSON over Ollama with 5 MB PNG guards."""
    bp = _make_blueprint()
    fp = resolve_locale_font_profile("fr-FR")
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.VISION_CRITIC_GATE_B)
    seen: list[dict[str, Any]] = []

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        # Record outgoing Ollama /api/chat payload for Zero-History assertions.
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        verdict = {
            "verdict": "APPROVE",
            "issues": [],
            "suggested_fixes": [],
            "confidence": 0.94,
        }
        # Return valid VisionCritiqueVerdict JSON with token counts for budget ledger.
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": json.dumps(verdict)},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 60,
                "eval_count": 20,
            },
        )

    sheet = tmp_path / "sheet.png"
    png = _make_png_bytes()
    sheet.write_bytes(png)
    storage = FakeStorage()
    tr = DefaultStudioChatTransport(ollama_http_transport=httpx.MockTransport(_ollama_handler))

    # Run Zero-History Gate B critique over mocked local Ollama transport.
    verdict = asyncio.run(
        run_vision_critic(
            contact_sheet_path=str(sheet),
            blueprint=bp,
            font_profile=fp,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr, storage=storage, billing_month="2026-12"),
        )
    )
    # Assert pixel/size guards fail closed and zero scene code leaked to Ollama.
    assert verdict.verdict == "APPROVE"
    assert seen[0].get("format") == "json"
    assert "tools" not in seen[0]
    user_msgs = [m for m in seen[0]["messages"] if m["role"] == "user"]
    expected_b64 = base64.b64encode(png).decode("ascii")
    assert any(m.get("images") == [expected_b64] for m in user_msgs)
    assert "class " not in json.dumps(seen[0])
    # Verify local Ollama endpoint recorded 1 budget ledger entry at USD 0.0.
    assert len(storage.budget_entries) == 1 and storage.budget_entries[0].estimated_usd == 0.0

    # Reject non-PNG headers and oversized > 5 MB PNG payloads fail-closed.
    bad_png = tmp_path / "bad.png"
    bad_png.write_bytes(b"NOT_A_PNG")
    # Invalid magic header must fail closed with PixelQaError before any RPC runs.
    with pytest.raises(PixelQaError):
        asyncio.run(
            run_vision_critic(
                contact_sheet_path=str(bad_png),
                blueprint=bp,
                font_profile=fp,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr),
            )
        )
    huge_png = tmp_path / "huge.png"
    huge_png.write_bytes(png + b"\x00" * (5 * 1024 * 1024 + 16))
    # Oversized PNG (> 5 MB) must also raise PixelQaError before transport runs.
    with pytest.raises(PixelQaError):
        asyncio.run(
            run_vision_critic(
                contact_sheet_path=str(huge_png),
                blueprint=bp,
                font_profile=fp,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr),
            )
        )


# 4. Scene Coder: plain-code fenced drafts, harness verification, and escalation.
def test_manim_coder_in_loop_repair_blocked_submit_and_escalation() -> None:
    """Verify fenced code extraction, harness lint repair, prose retry, 3-draft cap, escalate."""
    # Confirm extract_python_block handles fenced, py-fenced, unclosed, bare import, and prose.
    assert (
        extract_python_block("```python\nfrom manim import Scene\n```") == "from manim import Scene"
    )
    assert extract_python_block("```py\nx = 1\n```") == "x = 1"
    assert extract_python_block("```python\nfrom a import b\nx = 1") == "from a import b\nx = 1"
    assert extract_python_block("from manim import Scene") == "from manim import Scene"
    assert extract_python_block("I cannot help with prose only.") is None

    bp = _make_blueprint()
    fp = resolve_locale_font_profile("fr-FR")
    pack = LocalizedScriptPack(
        brief_id=bp.brief_id,
        locale="fr-FR",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"beat.1.title": "Titre KV-Cache"},
        narration_beats={"b1_intro_hook": "Explication KV-Cache"},
        phonetic_glossary=(),
        title="Titre FR",
        description="Description FR",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="Example Org (CC-BY-4.0)",
    )
    align = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="KV-Cache", start=0.0, end=2.0),),
        total_duration_seconds=2.0,
    )
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)

    broken_scene = (
        "from __future__ import annotations\n"
        "from manim import Create, Group, Scene\n"
        "from lucidia_manim_kit import safe_text\n"
        "typing = typing\n"
        "__future__ = __future__\n\n"
        "class BrokenScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.play(Create(Group()))\n"
        "        self.rectangle(width=3, color=BLUE)\n"
        "        self.play(run_time=0.5)\n"
        "        self.add(safe_text('x', bogus=1))\n"
    )
    clean_scene = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class KvCacheScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('KV-Cache'))\n"
    )

    # (a) Turn 1 returns fenced broken_scene -> Turn 2 sees numbered lint feedback -> fixed.
    tr_verify = _ScriptedTransport(
        [
            ChatResponse(text=f"```python\n{broken_scene}```", stop_reason=StopReason.END_TURN),
            ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    code1 = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            prior_source="old_line()",
            repair_feedback=("Fix Create(Group)",),
            ctx=AgentRunContext(transport=tr_verify),
        )
    )
    assert code1 == clean_scene.strip()
    assert len(tr_verify.calls) == 2
    assert all(c["think"] is False for c in tr_verify.calls)
    decl_names = {d.name for d in tr_verify.calls[0]["tools"]}
    assert {"escalate_to_human", "load_skill"} <= decl_names
    assert "verify_manim_scene" not in decl_names and "submit_scene_code" not in decl_names
    t1_usr = next(m.content for m in tr_verify.calls[0]["messages"] if m.role == "user")
    assert '"numbered_prior_source": "1: old_line()"' in t1_usr
    t2_usr = next(m.content for m in tr_verify.calls[1]["messages"] if m.role == "user")
    assert '"numbered_prior_source"' in t2_usr and "Create" in t2_usr

    # (b) Turn 1 returns prose without Python block -> Turn 2 gets format reminder -> fixed.
    tr_prose = _ScriptedTransport(
        [
            ChatResponse(text="Here is how I would animate it.", stop_reason=StopReason.END_TURN),
            ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    code2 = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr_prose),
        )
    )
    assert code2 == clean_scene.strip()
    t2_prose_usr = next(m.content for m in tr_prose.calls[1]["messages"] if m.role == "user")
    assert "exactly ONE complete" in t2_prose_usr

    # (c) 3 broken drafts raise StaticGuardError cleanly.
    tr_exhaust = _ScriptedTransport(
        [
            ChatResponse(text=f"```python\n{broken_scene}```", stop_reason=StopReason.END_TURN),
            ChatResponse(text=f"```python\n{broken_scene}```", stop_reason=StopReason.END_TURN),
            ChatResponse(text=f"```python\n{broken_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    with pytest.raises(StaticGuardError, match="no verified scene after 3 drafts"):
        asyncio.run(
            run_manim_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr_exhaust),
            )
        )

    # Terminal escalate_to_human raises HumanEscalationError immediately.
    tr_esc = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        "se1",
                        "escalate_to_human",
                        {"reason": "Group layout unresolvable", "attempted_fixes": ["FadeIn"]},
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    with pytest.raises(HumanEscalationError, match="Group layout unresolvable"):
        asyncio.run(
            run_manim_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr_esc),
            )
        )


# 5. Live kit signature drift guard and ADK SKILL.md frontmatter/budget hygiene.
def test_live_kit_signatures_drift_guard_and_skill_hygiene() -> None:
    """Verify `live_kit_signatures.md` matches `lucidia_manim_kit.__all__` with zero drift."""
    import lucidia_manim_kit as kit

    agents_root = Path(__file__).resolve().parent
    ref_path = (
        agents_root
        / "manim_coder"
        / "skills"
        / "manim-scene-coder"
        / "references"
        / "live_kit_signatures.md"
    )
    content = ref_path.read_text(encoding="utf-8")
    # Parse ### `symbol` headings paired with their single-line ```python signature blocks.
    blocks = dict(
        re.findall(
            r"^### `([^`]+)`\s*\n+[^\n]+\s*\n+```python\n([^\n]+)\n```",
            content,
            flags=re.MULTILINE,
        )
    )
    expected_names = {n for n in kit.__all__ if callable(getattr(kit, n))}
    assert set(blocks) == expected_names, (
        f"Drift in documented kit symbols: extra={set(blocks) - expected_names}, "
        f"missing={expected_names - set(blocks)}"
    )
    for name in sorted(expected_names):
        sig = inspect.signature(getattr(kit, name))
        assert blocks[name] == f"{name}{sig}"
        # Confirm every live parameter identifier is preserved in the documented signature.
        for param_name in sig.parameters:
            assert re.search(rf"\b{re.escape(param_name)}\b", blocks[name])
    for const_name in sorted(set(kit.__all__) - expected_names):
        assert f"`{const_name}`" in content

    # Verify every SKILL.md follows ADK 2.16.1 folder==name frontmatter and <900-word budget.
    skill_files = sorted(agents_root.glob("*/skills/*/SKILL.md"))
    assert len(skill_files) == 4
    for skill_md in skill_files:
        text = skill_md.read_text(encoding="utf-8")
        assert len(text.split()) < 900
        fm_match = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
        assert fm_match is not None, f"Missing YAML frontmatter in {skill_md}"
        fm_body = fm_match.group(1)
        name_m = re.search(r"^name:\s*(\S+)\s*$", fm_body, flags=re.MULTILINE)
        desc_m = re.search(r"^description:\s*(.+)$", fm_body, flags=re.MULTILINE)
        assert name_m is not None and name_m.group(1) == skill_md.parent.name
        assert desc_m is not None and desc_m.group(1).strip()


# 6. Macro <-> Micro E2E clarification/escalation and pluggable framework switching.
def test_macro_micro_clarification_escalation_and_framework_switching(tmp_path: Path) -> None:
    """Verify full ADK graph<->agent loops for clarify, rescue, and framework swap."""
    brief = _make_brief().model_copy(update={"target_locales": ("fr-FR",)})
    architect_prompts: list[str] = []
    coder_calls = 0

    class _MacroMicroTransport:
        """Role-routing scripted transport driving clarify -> redraft -> escalate -> rescue."""

        def __init__(self) -> None:
            self.bp_attempts = 0

        async def chat(
            self,
            *,
            endpoint: Any,
            messages: Sequence[ChatMessage],
            tools: Sequence[ToolDeclaration] = (),
            json_mode: bool = False,
            think: bool | None = None,
            thinking_token_budget: int | None = None,
        ) -> ChatResponse:
            """Return clarification on first architect attempt, then blueprint/pack/escalate."""
            nonlocal coder_calls
            del endpoint, json_mode, think, thinking_token_budget
            # Route each Studio agent invocation dynamically based on declared tool names.
            names = {t.name for t in tools}
            user_txt = next(m.content for m in messages if m.role == "user")
            if "submit_blueprint" in names:
                # First architect call pauses for human clarification; second drafts scene.
                architect_prompts.append(user_txt)
                self.bp_attempts += 1
                if self.bp_attempts == 1:
                    return ChatResponse(
                        text="",
                        tool_calls=(
                            ToolCallRequest(
                                "mc1",
                                "request_clarification",
                                {"questions": ["Target GPU VRAM?"], "blocking_reason": "VRAM"},
                            ),
                        ),
                        stop_reason=StopReason.TOOL_USE,
                    )
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "mc2",
                            "submit_blueprint",
                            {
                                "scene_id": "macro-micro-scene",
                                "target_duration_seconds": 12.0,
                                "beats": [
                                    {
                                        "beat_id": "b1_intro_hook",
                                        "string_keys": ["beat.1"],
                                        "visual_intent": "KV-Cache on WebGPU",
                                        "visual_archetype": "cards",
                                        "camera_action": "focus_zoom",
                                    }
                                ],
                            },
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                )
            if "submit_localized_pack" in names:
                # Dynamically echo X1000X placeholders from the masked prompt.
                tokens = " ".join(sorted(set(_TOKEN_RE.findall(user_txt))))
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "ml1",
                            "submit_localized_pack",
                            {
                                "strings": {"beat.1": f"Titre {tokens}"},
                                "narration_beats": {"b1_intro_hook": f"KV {tokens}"},
                                "title": f"Guide {tokens}",
                                "description": f"Desc {tokens}",
                                "hashtags": ["#LucidiaLab"],
                                "phonetic_glossary": [],
                            },
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                )
            if "escalate_to_human" in names and "request_clarification" not in names:
                # Simulate voluntary mid-flight agent escalation to HITL rescue.
                coder_calls += 1
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "me1",
                            "escalate_to_human",
                            {"reason": "Needs custom shader", "attempted_fixes": ["FadeIn"]},
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                )
            raise AssertionError(f"Unexpected toolset: {names}")

    # Wire Stage B fake ASR alignment matching translated beat text.
    transport = _MacroMicroTransport()
    facade = StudioLlmAdapter(chat_transport=transport)
    asr = FakeAudioTranscriptionPort(
        outcomes=[
            AudioTranscriptionResult(
                locale="fr-FR",
                transcript="KV KV-Cache WebGPU",
                alignment=AlignmentTrack(
                    locale="fr-FR",
                    words=(WordTiming(word="KV", start=0.0, end=2.0),),
                    total_duration_seconds=2.0,
                ),
            )
        ]
    )
    orch = StudioGraphOrchestrator(
        routing=get_model_routing_profile("hybrid_ultra_v1"),
        script_port=facade,
        tts_port=FakeTtsPort(),
        transcription_port=asr,
        coder_port=facade,
        renderer_port=FakeRendererPort(),
        vision_port=FakeVisionCriticPort(),
    )

    # Start -> blueprint_architect calls request_clarification -> AWAITING_HITL_CLARIFICATION.
    p_clar = asyncio.run(orch.start(brief=brief, reviews_dir=tmp_path / "reviews"))
    assert p_clar.status is StudioGraphStatus.AWAITING_HITL_CLARIFICATION
    assert p_clar.pending_interrupt is not None
    assert p_clar.pending_interrupt.payload["unclear_items"] == ["Target GPU VRAM?"]

    # Resume with answer -> second architect prompt receives human_notes -> AWAITING_HITL_GATE2.
    p_g2 = asyncio.run(
        orch.resume(
            session_id=p_clar.session_id,
            interrupt_id=p_clar.pending_interrupt.interrupt_id,
            response={"answer": "Clarify GPU memory budget", "skip_unclear_items": False},
        )
    )
    assert p_g2.status is StudioGraphStatus.AWAITING_HITL_GATE2
    assert p_g2.pending_interrupt is not None
    assert len(architect_prompts) == 2
    assert "Clarify GPU memory budget" in architect_prompts[1]

    # Approve Gate 2 -> manim_coder escalates on attempt 1 -> immediately AWAITING_HITL_RESCUE.
    p_rescue = asyncio.run(
        orch.resume(
            session_id=p_g2.session_id,
            interrupt_id=p_g2.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )
    )
    # Assert retry counters reset without running Attempts 2 or 3 after escalation.
    assert p_rescue.status is StudioGraphStatus.AWAITING_HITL_RESCUE
    assert coder_calls == 1

    # Verify pluggable framework switching executes cleanly with zero transport calls.
    expected_bp = _make_blueprint(brief.brief_id).model_dump(mode="json")

    class _FakeFrameworkBackend:
        """Minimal alternative backend returning a serialized blueprint submission."""

        async def execute(self, **kwargs: Any) -> AgentExecutionResult:
            """Return deterministic terminal submission result without calling transport."""
            del kwargs
            # Emit terminal submission envelope identical to GoogleAdkBackend output.
            return AgentExecutionResult(
                final_text="",
                structured_output={
                    "ok": True,
                    "terminal": "submission",
                    "blueprint": expected_bp,
                },
                stop_reason="terminal_tool",
            )

    # Register fake backend under custom key and verify StudioLlmAdapter delegates to it.
    backends = FrameworkBackendRegistry()
    backends.register("fake_fw", _FakeFrameworkBackend)
    unused_transport = _ScriptedTransport([])
    swapped_facade = StudioLlmAdapter(
        chat_transport=unused_transport,
        framework_name="fake_fw",
        backend_registry=backends,
    )
    swapped_bp = asyncio.run(
        swapped_facade.synthesize_blueprint(
            brief,
            VisualStyle.MANIM_TECHNICAL,
            AspectProfile.LANDSCAPE_16X9,
            get_model_routing_profile("hybrid_ultra_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT),
        )
    )
    # Confirm swapped framework returned validated blueprint while transport stayed untouched.
    assert swapped_bp.scene_id == "kv-cache-scene"
    assert not unused_transport.calls


# 7. Gemma 4 e4b ergonomics: translator defaults, coder kit hint, and critic anti-echo framing.
def test_gemma4_e4b_tool_failure_hints_and_critic_prompt_framing() -> None:
    """Verify translator defaults, manim_coder kit hint, and vision_critic prompt framing."""
    from src.adapters.agents.locale_translator.tools import build_translator_tools
    from src.adapters.agents.vision_critic.schemas import build_critic_prompt

    brief = _make_brief()
    bp = _make_blueprint(brief.brief_id)
    fp = resolve_locale_font_profile("en-US")

    # Empty description or nested dict in narration_beats returns Graceful Tool Failure JSON.
    verify_loc, submit_loc = build_translator_tools(
        brief, bp, fp, {"X1000X": "KV-Cache", "X1001X": "WebGPU"}
    )
    for fn in (verify_loc.handler, submit_loc.handler):
        missing_desc = fn(
            strings={"beat.1.title": "X1000X"},
            narration_beats={"b1_intro_hook": "X1001X"},
            title="Title",
            description="",
        )
        assert missing_desc["ok"] is False
        assert missing_desc["error_type"] == "TRANSLATION_SCHEMA_INVALID"
        nested_beats = fn(
            strings={"beat.1.title": "X1000X"},
            narration_beats={"b1_intro_hook": {"string_keys": ["beat.1.title"]}},
            title="Title",
            description="Desc",
        )
        assert nested_beats["ok"] is False
        assert "plain spoken string" in " ".join(nested_beats["fix_hints"])
        # Array-of-objects shape avoids dotted/hyphenated object keys in Ollama Gemma 4 parser.
        array_ok = fn(
            strings=[{"key": "beat.1.title", "text": "X1000X"}],
            narration_beats=[{"beat_id": "b1_intro_hook", "text": "X1001X"}],
            title="Title",
            description="Desc",
        )
        assert array_ok["ok"] is True

    # manim_coder lint feedback highlights both layout=layout and font_profile=font on kit calls.
    missing_kw_src = (
        "from __future__ import annotations\n"
        "from manim import FadeIn, Scene\n"
        "from lucidia_manim_kit import attribution_footer, load_scene_workspace, safe_text\n\n"
        "class HintScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        self.add(attribution_footer('CC-BY', layout=layout, font_profile=font))\n"
        "        self.play(FadeIn(safe_text(strings.get('beat.1.title'), font_size=28)))\n"
    )
    sc_err = check_scene_source(missing_kw_src, VisualStyle.MANIM_TECHNICAL, ("beat.1.title",))
    assert sc_err["ok"] is False and sc_err["error_type"] == "LINT_FAILED"
    assert any("BOTH layout=layout and font_profile=font" in h for h in sc_err["fix_hints"])
    assert not any("class HintScene" in h for h in sc_err["fix_hints"])

    # Tightened translator FunctionTool schema exposes flat array (no anyOf dict branch or $ref).
    from google.adk.tools.function_tool import FunctionTool

    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool

    decl = FunctionTool(verify_loc.handler)._get_declaration()
    assert decl is not None and decl.parameters_json_schema is not None
    str_prop = decl.parameters_json_schema["properties"]["strings"]
    beat_prop = decl.parameters_json_schema["properties"]["narration_beats"]
    assert str_prop["type"] == "array" and "anyOf" not in str_prop
    assert "$ref" not in str(str_prop)
    assert beat_prop["type"] == "array" and "anyOf" not in beat_prop
    assert "$ref" not in str(beat_prop)
    # Whitespace-padded array keys strip cleanly and pass localization verification.
    padded_ok = verify_loc.handler(
        strings=[{"key": " beat.1.title ", "text": "X1000X"}],
        narration_beats=[{"beat_id": " b1_intro_hook ", "text": "X1001X"}],
        title="Title",
        description="Desc",
    )
    assert padded_ok["ok"] is True

    # Misplaced `from __future__` import fails compile() SyntaxError check before Manim render.
    misplaced_future = (
        "from manim import Scene\n\n"
        "from __future__ import annotations\n"
        "class S(Scene):\n"
        "    def construct(self) -> None:\n"
        "        pass\n"
    )
    future_err = check_scene_source(misplaced_future, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert future_err["ok"] is False and future_err["error_type"] == "LINT_FAILED"
    assert any("SyntaxError" in issue for issue in future_err["issues"])

    # blueprint_architect invalid-key fix_hints steer strictly to snake_case examples.
    bp_tool = build_submit_blueprint_tool(
        brief, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9
    )
    bad_bp = bp_tool.handler(
        scene_id="kv_scene",
        target_duration_seconds=30.0,
        beats=[
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["intro_title"],
                "visual_intent": "Intro title hook.",
                "visual_archetype": "cards",
                "camera_action": "focus_zoom",
            },
            {
                "beat_id": "bad beat!",
                "string_keys": ["intro title"],
                "visual_intent": "Show card.",
                "visual_archetype": "cards",
                "camera_action": "focus_zoom",
            },
        ],
    )
    assert bad_bp["ok"] is False and bad_bp["error_type"] == "BLUEPRINT_SCHEMA_INVALID"
    hints_text = " ".join(bad_bp["fix_hints"])
    assert "intro_title" in hints_text and "beat_1" in hints_text
    assert "intro.title" not in hints_text and "beat-1" not in hints_text

    # PR #24: reject emojis in on-screen strings & canonicalize narration_beats order.
    from src.adapters.agents.locale_translator.schemas import TranslationSubmission, assemble_pack

    emoji_err = verify_loc.handler(
        strings=[{"key": "beat.1.title", "text": "\u2705 X1000X"}],
        narration_beats=[{"beat_id": "b1_intro_hook", "text": "X1001X"}],
        title="Title",
        description="Desc",
    )
    assert emoji_err["ok"] is False and emoji_err["error_type"] == "LOCALIZATION_INVALID"
    assert any("emoji" in h.lower() for h in emoji_err["fix_hints"])

    sub = TranslationSubmission(
        strings={"beat.1.title": "X1000X"},
        narration_beats={"b2": "Second X1001X", "b1": "First X1000X"},
        title="Title",
        description="Desc",
    )
    ordered_pack = assemble_pack(
        sub, brief, fp, {"X1000X": "KV-Cache", "X1001X": "WebGPU"}, beat_order=("b1", "b2")
    )
    assert list(ordered_pack.narration_beats.keys()) == ["b1", "b2"]

    # vision_critic user prompt emits pure JSON metadata while instructions stay in prompt.md.
    critic_prompt = build_critic_prompt(bp, fp)
    critic_meta = json.loads(critic_prompt)
    assert set(critic_meta) == {
        "scene_id",
        "aspect_profile",
        "locale",
        "direction",
        "font_family",
        "beat_count",
        "tile_order",
        "beats",
    }
    assert critic_meta["beat_count"] == len(bp.beats)
    assert critic_meta["tile_order"] == "left-to-right, top-to-bottom across 2xN tiles"
    critic_md = (Path(__file__).resolve().parent / "vision_critic" / "prompt.md").read_text(
        encoding="utf-8"
    )
    assert "Never echo" in critic_md and '"verdict"' in critic_md and '"confidence"' in critic_md

    # blueprint_architect enforces unified lowercase [a-z0-9._-]+ beat_id/string_keys policy.
    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool

    bp_tool = build_submit_blueprint_tool(
        brief, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9
    )
    ws_err = bp_tool.handler(
        "scene-ws",
        10.0,
        [
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["Local Inference"],
                "visual_intent": "KV-Cache",
                "visual_archetype": "cards",
                "camera_action": "focus_zoom",
            }
        ],
    )
    assert ws_err["ok"] is False and ws_err["error_type"] == "BLUEPRINT_SCHEMA_INVALID"
    punct_err = bp_tool.handler(
        "scene-punct",
        10.0,
        [
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["Bad!Key"],
                "visual_intent": "KV-Cache",
                "visual_archetype": "cards",
                "camera_action": "focus_zoom",
            }
        ],
    )
    assert punct_err["ok"] is False and punct_err["error_type"] == "BLUEPRINT_SCHEMA_INVALID"
    ok_bp = bp_tool.handler(
        "scene-ok",
        10.0,
        [
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["intro.title", "b1_setup"],
                "visual_intent": "KV-Cache",
                "visual_archetype": "cards",
                "camera_action": "focus_zoom",
            }
        ],
    )
    assert ok_bp["ok"] is True


# Verify Colab L4 regression fixes: max_llm_calls=10, beat_id hint, and candidate_source.
def test_manim_coder_l4_skill_turn_budget_bad_key_hint_and_candidate_source() -> None:
    """Confirm manim_coder allows 4-turn skill lookup, clarifies keys, and keeps last draft."""
    from src.adapters.agent_runtime import load_agent_bundle
    from src.adapters.agents.manim_coder.tools import check_scene_source

    sc_dir = Path(__file__).resolve().parent / "manim_coder"
    assert load_agent_bundle(sc_dir).config.max_llm_calls == 10

    # check_scene_source clarifies beat_id vs string_keys and omits load_skill hint on repairs.
    bad_key_scene = (
        "from __future__ import annotations\n"
        "from manim import Scene\n"
        "from lucidia_manim_kit import BeatStage, load_scene_workspace, safe_text\n"
        "class BadKeyScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        stage = BeatStage(self, layout=layout, font_profile=font, total_duration=2.0)\n"
        "        txt = safe_text(strings.get('b1_problem'), layout=layout)\n"
        "        stage.present(txt, header=strings.get('b1_problem'))\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    chk = check_scene_source(bad_key_scene, VisualStyle.MANIM_TECHNICAL, ("intro_title",))
    assert chk["ok"] is False
    hints_joined = "\n".join(chk["fix_hints"])
    assert "beat_id" in hints_joined and "string_keys" in hints_joined
    assert "visual_intent" in hints_joined
    assert "load_skill" not in hints_joined
    sc_sigs = (
        sc_dir / "skills" / "manim-scene-coder" / "references" / "live_kit_signatures.md"
    ).read_text(encoding="utf-8")
    assert "Arrow, Circle, Create" in sc_sigs

    # 4-turn skill consultation (list_skills -> load_skill -> load_skill_resource -> code) passes.
    bp = _make_blueprint()
    fp = resolve_locale_font_profile("fr-FR")
    pack = LocalizedScriptPack(
        brief_id=bp.brief_id,
        locale="fr-FR",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"intro_title": "Titre KV-Cache"},
        narration_beats={"b1_intro_hook": "Explication KV-Cache"},
        phonetic_glossary=(),
        title="Titre FR",
        description="Description FR",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="Example Org (CC-BY-4.0)",
    )
    align = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="KV-Cache", start=0.0, end=2.0),),
        total_duration_seconds=2.0,
    )
    ep = get_model_routing_profile("local_l4_v2").resolve(NodeRole.SCENE_CODER_INITIAL)
    clean_scene = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class FourTurnScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('KV-Cache'))\n"
    )
    tr_four = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(ToolCallRequest("s1", "list_skills", {}),),
                stop_reason=StopReason.TOOL_USE,
            ),
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest("s2", "load_skill", {"skill_name": "manim-scene-coder"}),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        "s3",
                        "load_skill_resource",
                        {
                            "skill_name": "manim-scene-coder",
                            "file_path": "references/live_kit_signatures.md",
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
            ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    out_code = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr_four),
        )
    )
    assert out_code == clean_scene.strip()
    assert len(tr_four.calls) == 4

    # Exhausting _MAX_DRAFTS preserves candidate_source on the raised StaticGuardError.
    tr_exhaust = _ScriptedTransport(
        [
            ChatResponse(text=f"```python\n{bad_key_scene}```", stop_reason=StopReason.END_TURN),
            ChatResponse(text=f"```python\n{bad_key_scene}```", stop_reason=StopReason.END_TURN),
            ChatResponse(text=f"```python\n{bad_key_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    with pytest.raises(StaticGuardError) as exc_info:
        asyncio.run(
            run_manim_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr_exhaust),
            )
        )
    assert exc_info.value.candidate_source == bad_key_scene.strip()


# 8. PR #26.3: agent contracts, length/dedup/anti-leak budgets, strings/word_timings, and rubric.
def test_pr26_agent_contracts_budgets_prompts_and_vision_rubric() -> None:
    """Verify PR #26.3 prompt payloads, translator budgets, vision rubric, and MAX_TOKENS msg."""
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types

    from src.adapters.agent_runtime import load_agent_bundle
    from src.adapters.agent_runtime.backends.google_adk.base_llm import StudioAdkBaseLlm
    from src.adapters.agents.locale_translator.tools import build_translator_tools
    from src.adapters.agents.manim_coder.schemas import build_manim_coder_prompt

    brief = _make_brief()
    fp = resolve_locale_font_profile("en-US")
    multi_bp = SceneBlueprint(
        brief_id=brief.brief_id,
        scene_id="kv-multi-beat",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("b1_title", "b1_body"),
                visual_intent="Introduce KV-Cache reuse.",
                visual_archetype="cards",
                camera_action="focus_zoom",
            ),
            SceneBeatSpec(
                beat_id="b2_flow",
                string_keys=("b2_label",),
                visual_intent="Show WebGPU pipeline flow.",
                visual_archetype="dag",
                camera_action="dock_and_zoom",
            ),
        ),
        target_duration_seconds=12.0,
    )
    verify_loc, _ = build_translator_tools(
        brief, multi_bp, fp, {"X1000X": "KV-Cache", "X1001X": "WebGPU"}
    )

    # Length budget: *_title / *_label > 80 chars and other keys > 120 chars fail cleanly.
    over_title = verify_loc.handler(
        strings=[
            {"key": "b1_title", "text": "A" * 81},
            {"key": "b1_body", "text": "Compact body text"},
            {"key": "b2_label", "text": "WebGPU node"},
        ],
        narration_beats=[
            {"beat_id": "b1_intro_hook", "text": "Explain X1000X reuse."},
            {"beat_id": "b2_flow", "text": "Trace X1001X shaders."},
        ],
        title="Guide",
        description="Desc",
    )
    assert over_title["ok"] is False and over_title["error_type"] == "LOCALIZATION_INVALID"
    assert any("b1_title" in iss for iss in over_title["issues"])

    over_body = verify_loc.handler(
        strings=[
            {"key": "b1_title", "text": "KV-Cache Title"},
            {"key": "b1_body", "text": "B" * 121},
            {"key": "b2_label", "text": "WebGPU node"},
        ],
        narration_beats=[
            {"beat_id": "b1_intro_hook", "text": "Explain X1000X reuse."},
            {"beat_id": "b2_flow", "text": "Trace X1001X shaders."},
        ],
        title="Guide",
        description="Desc",
    )
    assert over_body["ok"] is False and any("b1_body" in iss for iss in over_body["issues"])

    # Cross-key dedup: identical normalized text (>= 4 chars) across distinct keys is rejected.
    dup_res = verify_loc.handler(
        strings=[
            {"key": "b1_title", "text": "Shared Card Label"},
            {"key": "b1_body", "text": "  shared card label "},
            {"key": "b2_label", "text": "Unique label"},
        ],
        narration_beats=[
            {"beat_id": "b1_intro_hook", "text": "Explain X1000X reuse."},
            {"beat_id": "b2_flow", "text": "Trace X1001X shaders."},
        ],
        title="Guide",
        description="Desc",
    )
    assert dup_res["ok"] is False and any("Duplicate" in iss for iss in dup_res["issues"])

    # Anti-card-leak: 4-word / 29-char label is allowed; >= 5 words & >= 30 chars is rejected.
    short_label_res = verify_loc.handler(
        strings=[
            {"key": "b1_title", "text": "KV-Cache Intro"},
            {"key": "b1_body", "text": "Reusing cached attention keys"},
            {"key": "b2_label", "text": "Shader stage"},
        ],
        narration_beats=[
            {
                "beat_id": "b1_intro_hook",
                "text": "Today reusing cached attention keys saves X1000X.",
            },
            {"beat_id": "b2_flow", "text": "Next X1001X runs fast."},
        ],
        title="Guide",
        description="Desc",
    )
    assert short_label_res["ok"] is True

    leak_res = verify_loc.handler(
        strings=[
            {"key": "b1_title", "text": "KV-Cache Intro"},
            {"key": "b1_body", "text": "Reusing cached attention keys saves compute"},
            {"key": "b2_label", "text": "Shader stage"},
        ],
        narration_beats=[
            {
                "beat_id": "b1_intro_hook",
                "text": "Today reusing cached attention keys saves compute on X1000X.",
            },
            {"beat_id": "b2_flow", "text": "Next X1001X runs fast."},
        ],
        title="Guide",
        description="Desc",
    )
    assert leak_res["ok"] is False and any("verbatim" in iss for iss in leak_res["issues"])

    # Distinct, concise strings pass even when single tech terms also appear in narration.
    clean_res = verify_loc.handler(
        strings=[
            {"key": "b1_title", "text": "X1000X"},
            {"key": "b1_body", "text": "Fast attention reuse"},
            {"key": "b2_label", "text": "X1001X"},
        ],
        narration_beats=[
            {"beat_id": "b1_intro_hook", "text": "X1000X avoids redundant matrix work."},
            {"beat_id": "b2_flow", "text": "X1001X pipelines keep latency low."},
        ],
        title="Guide",
        description="Desc",
    )
    assert clean_res["ok"] is True

    # manim_coder prompt embeds localized strings {text, length} and word_timings.
    pack = LocalizedScriptPack(
        brief_id=brief.brief_id,
        locale="en-US",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={
            "b1_body": "Fast attention reuse",
            "b1_title": "KV-Cache",
            "b2_label": "WebGPU",
        },
        narration_beats={
            "b1_intro_hook": "KV-Cache avoids redundant work.",
            "b2_flow": "WebGPU pipelines keep latency low.",
        },
        phonetic_glossary=(),
        title="Guide",
        description="Desc",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="chrome_blog • CC-BY-4.0 • developer.chrome.com",
    )
    align = AlignmentTrack(
        locale="en-US",
        words=(
            WordTiming(word="KV-Cache", start=0.0, end=0.5),
            WordTiming(word="WebGPU", start=0.6, end=1.1),
        ),
        total_duration_seconds=2.0,
    )
    sc_payload = json.loads(build_manim_coder_prompt(multi_bp, pack, align))
    assert sc_payload["string_keys"] == ["b1_body", "b1_title", "b2_label"]
    assert sc_payload["strings"] == {
        "b1_body": {"text": "Fast attention reuse", "length": 20},
        "b1_title": {"text": "KV-Cache", "length": 8},
        "b2_label": {"text": "WebGPU", "length": 6},
    }
    assert sc_payload["word_timings"] == [
        {"word": "KV-Cache", "start": 0.0, "end": 0.5},
        {"word": "WebGPU", "start": 0.6, "end": 1.1},
    ]

    # manim_coder prompt/SKILL drop <= 120 line cap; blueprint_architect teaches slot naming.
    agents_dir = Path(__file__).resolve().parent
    sc_prompt = (agents_dir / "manim_coder" / "prompt.md").read_text(encoding="utf-8")
    sc_skill = (agents_dir / "manim_coder" / "skills" / "manim-scene-coder" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "<= 120" not in sc_prompt and "<= 120" not in sc_skill
    assert "word_timings" in sc_prompt and "word_timings" in sc_skill
    bp_prompt = (agents_dir / "blueprint_architect" / "prompt.md").read_text(encoding="utf-8")
    assert "*_title" in bp_prompt and "*_node_" in bp_prompt and "visual_archetype" in bp_prompt

    # vision_critic enforces think=false and upgraded Nx2 rubric triggers.
    vc_bundle = load_agent_bundle(agents_dir / "vision_critic")
    assert vc_bundle.config.think is False
    assert vc_bundle.config.execution_pattern == "single_pass_json"
    assert vc_bundle.config.include_contents == "none"
    assert vc_bundle.config.max_llm_calls == 1
    assert vc_bundle.config.shared_tools == () and vc_bundle.config.local_tools == ()
    vc_prompt = (agents_dir / "vision_critic" / "prompt.md").read_text(encoding="utf-8")
    vc_lower = vc_prompt.lower()
    assert len(vc_prompt.splitlines()) <= 35
    for needle in (
        "nx2",
        "2xn",
        "static_slide_freeze",
        "revise",
        "consecutive",
        "uncompacted url",
        "low-contrast",
    ):
        assert needle in vc_lower
    # R4: vision_critic clarifies padding/margin tile borders so intact cards/footers don't clip.
    assert "padding" in vc_lower or "margin" in vc_lower
    assert "tile" in vc_lower and "not" in vc_lower

    # base_llm.py MAX_TOKENS asks for complete concise code without "shorter code".
    max_tok_tr = _ScriptedTransport(
        [ChatResponse(text="partial", stop_reason=StopReason.MAX_TOKENS, raw_stop_reason="length")]
    )
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    llm = StudioAdkBaseLlm(model=ep.model_name, transport=max_tok_tr, endpoint=ep, think=False)
    req = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="code")])])

    async def _one_turn() -> Any:
        async for item in llm.generate_content_async(req):
            return item
        return None

    max_resp = asyncio.run(_one_turn())
    assert max_resp is not None and max_resp.error_code == "MAX_TOKENS"
    assert "shorter code" not in max_resp.error_message
    assert "keep code complete and concise; omit comments, explanations, and prose." in (
        max_resp.error_message
    )

    # PR #41: Director's Brief keeps craft guidance; forbidden APIs live in SKILL + signatures.
    sc_sigs_ref = (
        agents_dir
        / "manim_coder"
        / "skills"
        / "manim-scene-coder"
        / "references"
        / "live_kit_signatures.md"
    ).read_text(encoding="utf-8")
    for required_tok in (
        "CameraStage",
        "MovingCameraScene",
        "step_reveal",
        "focus_zoom",
        "dock_and_zoom",
        "callout_pointer",
        "markup_highlight",
        "feature_cards",
        "EDITORIAL_LIGHT",
        "STUDIO_DARK",
    ):
        assert required_tok in sc_prompt, f"Missing {required_tok!r} in manim_coder prompt.md"
        assert required_tok in sc_skill, f"Missing {required_tok!r} in manim_coder SKILL.md"
    for forbidden_doc_tok in ("ThreeDScene", "MultiCamera", "always_redraw"):
        assert forbidden_doc_tok in sc_skill, f"Missing {forbidden_doc_tok!r} in SKILL.md"
        assert forbidden_doc_tok in sc_sigs_ref, (
            f"Missing {forbidden_doc_tok!r} in live_kit_signatures.md"
        )
    assert len(sc_skill.split()) < 900


# 9. Phase 2B R3/R6/R7 agent contracts: str fixes, prior_source repair, archetype, b1_intro_hook.
def test_phase2b_r3_r6_r7_agent_contracts() -> None:
    """Verify R3 repair guards, R6 required choreography, and R7 `b1_intro_hook` validation."""
    from src.adapters.agent_runtime import build_default_shared_tool_registry
    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool
    from src.adapters.agents.locale_translator.tools import build_translator_tools
    from src.adapters.agents.manim_coder.schemas import build_manim_coder_prompt

    brief = _make_brief()
    bp = _make_blueprint(brief.brief_id)
    fp = resolve_locale_font_profile("en-US")

    # R3: raw str attempted_fixes stays a single string in escalate_to_human & HumanEscalationError.
    shared = build_default_shared_tool_registry()
    (esc_tool,) = shared.resolve(("escalate_to_human",), agent_name="manim_coder")
    esc_out = esc_tool.handler("Layout stuck", "tried moving card")
    assert esc_out["ok"] is True
    assert esc_out["attempted_fixes"] == ["tried moving card"]
    assert HumanEscalationError("Layout stuck", "tried moving card").attempted_fixes == (
        "tried moving card",
    )

    # R3: build_manim_coder_prompt omits redundant prior_source and bounds repair_feedback.
    long_fb = [f"Issue #{i} " + ("z" * 450) for i in range(15)]
    sc_prompt_json = json.loads(
        build_manim_coder_prompt(
            bp,
            LocalizedScriptPack(
                brief_id=bp.brief_id,
                locale="en-US",
                script_direction=fp.direction,
                font_family=fp.font_family,
                code_font_family=fp.code_font_family,
                visual_qa_supported=fp.visual_qa_supported,
                strings={"beat.1.title": "KV-Cache"},
                narration_beats={"b1_intro_hook": "KV-Cache cuts latency."},
                phonetic_glossary=(),
                title="KV-Cache",
                description="Guide",
                hashtags=("#LucidiaLab",),
                cc_by_attribution_footer="CC-BY-4.0",
            ),
            AlignmentTrack(
                locale="en-US",
                words=(WordTiming(word="KV-Cache", start=0.0, end=1.0),),
                total_duration_seconds=1.0,
            ),
            prior_source="line1()\nline2()",
            repair_feedback=long_fb,
        )
    )
    assert sc_prompt_json.get("prior_source") is None
    assert "1: line1()" in sc_prompt_json["numbered_prior_source"]
    assert len(sc_prompt_json["repair_feedback"]) <= 10
    assert sum(len(s) for s in sc_prompt_json["repair_feedback"]) <= 3200

    # R3: run_manim_coder intercepts escalate_to_human when prior_source is present & retries.
    clean_scene = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class RepairedScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('KV-Cache'))\n"
    )
    pack = LocalizedScriptPack(
        brief_id=bp.brief_id,
        locale="en-US",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"beat.1.title": "KV-Cache"},
        narration_beats={"b1_intro_hook": "KV-Cache cuts latency."},
        phonetic_glossary=(),
        title="KV-Cache",
        description="Guide",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="CC-BY-4.0",
    )
    align = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="KV-Cache", start=0.0, end=1.0),),
        total_duration_seconds=1.0,
    )
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    esc_call = ChatResponse(
        text="",
        tool_calls=(
            ToolCallRequest(
                "e_prior",
                "escalate_to_human",
                {"reason": "No good fix", "attempted_fixes": ["retry"]},
            ),
        ),
        stop_reason=StopReason.TOOL_USE,
    )
    tr_retry = _ScriptedTransport(
        [
            esc_call,
            ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    repaired_code = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            prior_source="broken_old()",
            repair_feedback=("Fix line 1",),
            ctx=AgentRunContext(transport=tr_retry),
        )
    )
    assert repaired_code == clean_scene.strip()
    assert len(tr_retry.calls) == 2
    t2_usr = next(m.content for m in tr_retry.calls[1]["messages"] if m.role == "user")
    assert "Do NOT call escalate_to_human while repairing prior_source" in t2_usr

    # Exhausting _MAX_DRAFTS via escalate_to_human on prior_source raises StaticGuardError.
    tr_all_esc = _ScriptedTransport([esc_call, esc_call, esc_call])
    with pytest.raises(StaticGuardError) as sg_err:
        asyncio.run(
            run_manim_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                endpoint=ep,
                prior_source="broken_old()",
                repair_feedback=("Fix line 1",),
                ctx=AgentRunContext(transport=tr_all_esc),
            )
        )
    assert sg_err.value.candidate_source == "broken_old()"

    # R6 & R7: submit_blueprint requires visual_archetype, non-static camera_action, b1_intro_hook.
    bp_tool = build_submit_blueprint_tool(
        brief, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9
    )
    for bad_beat in (
        {"beat_id": "b1_intro_hook", "string_keys": ["k1"], "visual_intent": "Missing fields"},
        {
            "beat_id": "b1_intro_hook",
            "string_keys": ["k1"],
            "visual_intent": "Static camera",
            "visual_archetype": "cards",
            "camera_action": "static",
        },
        {
            "beat_id": "b1_problem_statement",
            "string_keys": ["k1"],
            "visual_intent": "Skipped intro hook",
            "visual_archetype": "cards",
            "camera_action": "focus_zoom",
        },
        {
            "beat_id": "b1_intro_hook",
            "string_keys": [],
            "visual_intent": "Empty Beat 1 keys",
            "visual_archetype": "cards",
            "camera_action": "focus_zoom",
        },
    ):
        err_bp = bp_tool.handler("r6_r7_scene", 10.0, [bad_beat])
        assert err_bp["ok"] is False and err_bp["error_type"] == "BLUEPRINT_SCHEMA_INVALID"

    # R7: locale_translator validates Beat 1 == b1_intro_hook, <=300 chars, <=2 sentences, decimals.
    bad_bp_raw = SceneBlueprint(
        brief_id=brief.brief_id,
        scene_id="no-hook",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_problem_statement",
                string_keys=("k1",),
                visual_intent="Problem first",
                visual_archetype="cards",
                camera_action="focus_zoom",
            ),
        ),
        target_duration_seconds=10.0,
    )
    v_bad_bp, _ = build_translator_tools(
        brief, bad_bp_raw, fp, {"X1000X": "KV-Cache", "X1001X": "WebGPU"}
    )
    res_no_hook = v_bad_bp.handler(
        strings=[{"key": "k1", "text": "Title"}],
        narration_beats=[{"beat_id": "b1_problem_statement", "text": "X1000X and X1001X."}],
        title="Title",
        description="Desc",
    )
    assert res_no_hook["ok"] is False and res_no_hook["error_type"] == "LOCALIZATION_INVALID"

    v_ok, _ = build_translator_tools(brief, bp, fp, {"X1000X": "KV-Cache", "X1001X": "WebGPU"})
    # Reject > 300 chars, > 2 sentences, and blank b1_intro_hook / Beat 1 string_key.
    for bad_strings, bad_hook in (
        ([{"key": "beat.1.title", "text": "   "}], "X1000X and X1001X intro."),
        ([{"key": "beat.1.title", "text": "KV-Cache"}], "   "),
        ([{"key": "beat.1.title", "text": "KV-Cache"}], ("Word " * 65) + "X1000X X1001X."),
        (
            [{"key": "beat.1.title", "text": "KV-Cache"}],
            "One sentence. Two sentences! Three sentences with X1000X and X1001X?",
        ),
    ):
        r_bad = v_ok.handler(
            strings=bad_strings,
            narration_beats=[{"beat_id": "b1_intro_hook", "text": bad_hook}],
            title="Title",
            description="Desc",
        )
        assert r_bad["ok"] is False and r_bad["error_type"] == "LOCALIZATION_INVALID"

    # Decimal tokens like v2.0 and Next.js must NOT trigger false >2 sentence rejection.
    r_decimal = v_ok.handler(
        strings=[{"key": "beat.1.title", "text": "X1000X v2.0"}],
        narration_beats=[
            {
                "beat_id": "b1_intro_hook",
                "text": "Discover how X1000X v2.0 and Next.js accelerate X1001X inference.",
            }
        ],
        title="Title",
        description="Desc",
    )
    assert r_decimal["ok"] is True


# Verify cap_repair_feedback retains only latest Human guidance and full icon lists.
def test_cap_repair_feedback_category_caps_and_latest_human_guidance() -> None:
    """Ensure latest Human guidance wins (<=1200) and Lucide icon lists are not clipped at 400."""
    from src.adapters.agents.manim_coder.schemas import cap_repair_feedback

    icon_err = (
        "RenderError: Unknown Lucide icon 'calendar'; expected "
        "['alert', 'arrow_right', 'check', 'clock', 'code', 'cpu', 'database', 'layers']. "
        + ("d" * 420)
    )
    old_g = "Human guidance: Keep every other line identical."
    new_g = "Human guidance: Override old rule. " + ("g" * 520)
    out = cap_repair_feedback([old_g, icon_err, new_g])
    assert old_g not in out
    assert new_g in out
    assert len(new_g) > 400 and len(new_g) <= 1200
    assert icon_err in out
    assert len(icon_err) > 400 and len(icon_err) <= 800
    assert sum(len(item) for item in out) <= 3200


# Verify M3 topic-agnostic animation_patterns/SKILL/prompt/signatures and R4 invariants.
def test_m3_topic_agnostic_skill_docs_and_r4_guardrails() -> None:
    """Confirm M3 skill/prompt contracts and R4 Ollama/context/modularity/comment invariants."""
    import ast
    import tomllib

    from src.adapters.agent_runtime import load_agent_bundle
    from src.studio.model_routing import context_length_for_profile

    agents_dir = Path(__file__).resolve().parent
    repo_root = agents_dir.parents[2]
    sc_dir = agents_dir / "manim_coder"
    skill_dir = sc_dir / "skills" / "manim-scene-coder"
    patterns_path = skill_dir / "references" / "animation_patterns.md"
    sigs_path = skill_dir / "references" / "live_kit_signatures.md"
    skill_path = skill_dir / "SKILL.md"
    prompt_path = sc_dir / "prompt.md"

    patterns_txt = patterns_path.read_text(encoding="utf-8")
    sigs_txt = sigs_path.read_text(encoding="utf-8")
    skill_txt = skill_path.read_text(encoding="utf-8")
    prompt_txt = prompt_path.read_text(encoding="utf-8")

    # 1. Zero single-topic demo leakage across animation_patterns, SKILL, prompt, and signatures.
    banned_topics = (
        "longitudinal",
        "student outcome",
        "student_outcome",
        "event jumping",
        "event_jumping",
        "kv-cache",
        "kv_cache",
        "webgpu",
    )
    for name, doc in (
        ("animation_patterns.md", patterns_txt),
        ("SKILL.md", skill_txt),
        ("prompt.md", prompt_txt),
        ("live_kit_signatures.md", sigs_txt),
    ):
        low = doc.lower()
        for bad in banned_topics:
            assert bad not in low, f"Topic leakage {bad!r} found in {name}"

    # 2. All 7 visual archetypes + motion primitives + density/hook/transition guidance present.
    for token in (
        "b1_intro_hook",
        "(`dag`)",
        "(`code`)",
        "(`cards`)",
        "(`comparison`)",
        "(`timeline`, `equation`)",
        "animate_flow",
        "highlight_code_lines",
        "spotlight_sequence",
        "barrier_split",
        "mini_bar_chart",
        "morph_beat",
        "dock_and_zoom",
        "resolve_cue_times",
        "word_timings",
        "beat_spans",
        "60\u201375%",
    ):
        assert token in patterns_txt, f"Missing {token!r} in animation_patterns.md"

    for doc_name, doc_txt in (("SKILL.md", skill_txt), ("prompt.md", prompt_txt)):
        for req in (
            "references/animation_patterns.md",
            "references/live_kit_signatures.md",
            "animate_flow",
            "highlight_code_lines",
            "spotlight_sequence",
            "barrier_split",
            "morph_beat",
            "mini_bar_chart",
            "60\u201375%",
            "b1_intro_hook",
        ):
            assert req in doc_txt, f"Missing {req!r} in {doc_name}"

    # prompt.md remains non-empty and focused on editorial craft without brittle line caps.
    assert prompt_txt.strip()

    # 3. R4 invariants: manim_coder/config.toml think=false & GPU-tier num_ctx preserved.
    cfg_raw = tomllib.loads((sc_dir / "config.toml").read_text(encoding="utf-8"))
    assert cfg_raw["think"] is False
    assert load_agent_bundle(sc_dir).config.think is False
    assert context_length_for_profile("local_t4_v2") == 16384
    assert context_length_for_profile("local_l4_v2") == 24576
    assert context_length_for_profile("local_a100_v2") == 32768

    # 4. R4 modularity (<= 700 logical LOC hard cap) and >= 5% `#` comment density across kit & src.
    for root in (repo_root / "lucidia_manim_kit", repo_root / "src"):
        for py_file in sorted(root.rglob("*.py")):
            if py_file.name.startswith("test_"):
                continue
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(py_file))
            doc_lines: set[int] = set()
            for node in ast.walk(tree):
                if (
                    isinstance(
                        node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                    )
                    and node.body
                    and isinstance(expr := node.body[0], ast.Expr)
                    and isinstance(expr.value, ast.Constant)
                    and isinstance(expr.value.value, str)
                ):
                    doc_lines.update(range(expr.lineno, (expr.end_lineno or expr.lineno) + 1))
            lines = text.splitlines()
            code_loc = sum(
                1
                for i, ln in enumerate(lines, 1)
                if ln.strip() and not ln.lstrip().startswith("#") and i not in doc_lines
            )
            non_blank = sum(1 for ln in lines if ln.strip())
            cmt_lines = sum(1 for ln in lines if ln.lstrip().startswith("#"))
            assert code_loc <= 700, f"{py_file} exceeds 700 code LOC ({code_loc})"
            assert non_blank == 0 or (cmt_lines / non_blank) >= 0.05, (
                f"{py_file} comment density {cmt_lines}/{non_blank} < 5%"
            )


# Verify multi-fence Python extraction prefers complete Scene blocks & Try-1 resource recovery.
def test_extract_python_block_multi_fence_and_skill_resource_escalation_recovery() -> None:
    """Select full Scene fence over snippet prefix and recover Try-1 RESOURCE_NOT_FOUND bail."""
    from src.adapters.agents.manim_coder.tools import extract_python_block

    full_scene = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class ValidScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('OK'))\n"
    )
    multi_fence = (
        "First import snippet:\n"
        "```python\nfrom manim import Scene\n```\n"
        "Complete scene:\n"
        f"```python\n{full_scene}```\n"
    )
    assert extract_python_block(multi_fence) == full_scene.strip()

    # Try-1 HumanEscalationError citing missing skill resource retries and succeeds on draft 2.
    brief = _make_brief()
    bp = _make_blueprint(brief.brief_id)
    fp = resolve_locale_font_profile("en-US")
    pack = LocalizedScriptPack(
        brief_id=bp.brief_id,
        locale="en-US",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"beat.1.title": "KV-Cache"},
        narration_beats={"b1_intro_hook": "KV-Cache cuts latency."},
        phonetic_glossary=(),
        title="KV-Cache",
        description="Guide",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="CC-BY-4.0",
    )
    align = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="KV-Cache", start=0.0, end=1.0),),
        total_duration_seconds=1.0,
    )
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    res_esc = ChatResponse(
        text="",
        tool_calls=(
            ToolCallRequest(
                "e_res",
                "escalate_to_human",
                {
                    "reason": "RESOURCE_NOT_FOUND_FATAL on assets/template.txt",
                    "attempted_fixes": ["load_skill_resource"],
                },
            ),
        ),
        stop_reason=StopReason.TOOL_USE,
    )
    tr_recover = _ScriptedTransport(
        [
            res_esc,
            ChatResponse(text=f"```python\n{full_scene}```", stop_reason=StopReason.END_TURN),
        ]
    )
    code = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr_recover),
        )
    )
    assert code == full_scene.strip()
    assert len(tr_recover.calls) == 2

    # Repeated resource-missing escalations exhaust drafts with StaticGuardError (allows Try 2/3).
    tr_exhaust = _ScriptedTransport([res_esc, res_esc, res_esc])
    with pytest.raises(StaticGuardError):
        asyncio.run(
            run_manim_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr_exhaust),
            )
        )

    # Premature readiness/CameraStage escalation on Try 1 recovers on Turn 2.
    r_msg = "I have reviewed the skill instructions and will now implement with CameraStage"
    ready_esc = ChatResponse(
        text="",
        tool_calls=(
            ToolCallRequest("e_r", "escalate_to_human", {"reason": r_msg, "attempted_fixes": []}),
        ),
        stop_reason=StopReason.TOOL_USE,
    )
    ok_resp = ChatResponse(text=f"```python\n{full_scene}```", stop_reason=StopReason.END_TURN)
    tr_ready = _ScriptedTransport([ready_esc, ok_resp])
    res_ready = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr_ready),
        )
    )
    assert res_ready == full_scene.strip() and len(tr_ready.calls) == 2

    # Genuine non-resource initial escalation still propagates HumanEscalationError immediately.
    real_esc = ChatResponse(
        text="",
        tool_calls=(
            ToolCallRequest(
                "e_real",
                "escalate_to_human",
                {"reason": "Contradictory brief constraints", "attempted_fixes": []},
            ),
        ),
        stop_reason=StopReason.TOOL_USE,
    )
    with pytest.raises(HumanEscalationError, match="Contradictory brief"):
        asyncio.run(
            run_manim_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                endpoint=ep,
                ctx=AgentRunContext(transport=_ScriptedTransport([real_esc])),
            )
        )


# Verify submit_blueprint enforces per-archetype minimum distinct string_keys budgets.
def test_submit_blueprint_archetype_string_key_budgets() -> None:
    """Reject under-allocated dag/comparison/cards/timeline beats and accept full budgets."""
    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool

    brief = _make_brief()
    bp_tool = build_submit_blueprint_tool(
        brief, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9
    )
    intro = {
        "beat_id": "b1_intro_hook",
        "string_keys": ["b1_title", "b1_hook"],
        "visual_intent": "Intro hook with KV-Cache and WebGPU",
        "visual_archetype": "callout",
        "camera_action": "focus_zoom",
    }
    # Under-allocated dag (2 < 4), comparison (4 < 5), cards (4 < 5), timeline (2 < 3).
    for arch, keys in (
        ("dag", ["b2_h", "b2_n1"]),
        ("comparison", ["b2_h", "b2_s1", "b2_s2", "b2_s3"]),
        ("cards", ["b2_h", "b2_c1", "b2_c2", "b2_c3"]),
        ("timeline", ["b2_h", "b2_t1"]),
    ):
        res = bp_tool.handler(
            "budget_test",
            20.0,
            [
                intro,
                {
                    "beat_id": "b2_mech",
                    "string_keys": keys,
                    "visual_intent": f"Archetype {arch}",
                    "visual_archetype": arch,
                    "camera_action": "step_reveal",
                },
            ],
        )
        assert res["ok"] is False and res["error_type"] == "BLUEPRINT_SCHEMA_INVALID"
        assert any("distinct string_keys" in iss for iss in res["issues"])

    # Full budgets pass cleanly.
    ok_res = bp_tool.handler(
        "budget_ok",
        30.0,
        [
            intro,
            {
                "beat_id": "b2_dag",
                "string_keys": ["b2_h", "b2_n1", "b2_n2", "b2_n3"],
                "visual_intent": "Three-node DAG",
                "visual_archetype": "dag",
                "camera_action": "focus_zoom",
            },
            {
                "beat_id": "b3_cmp",
                "string_keys": ["b3_h", "b3_lt", "b3_lb", "b3_rt", "b3_rb"],
                "visual_intent": "Split comparison",
                "visual_archetype": "comparison",
                "camera_action": "dock_and_zoom",
            },
            {
                "beat_id": "b4_cards",
                "string_keys": ["b4_h", "b4_c1t", "b4_c1b", "b4_c2t", "b4_c2b"],
                "visual_intent": "Two cards",
                "visual_archetype": "cards",
                "camera_action": "step_reveal",
            },
        ],
    )
    assert ok_res["ok"] is True

    # Cross-beat string_keys reuse is rejected so manim_coder cannot be trapped by recycling lint.
    dup_res = bp_tool.handler(
        "budget_dup",
        20.0,
        [
            intro,
            {
                "beat_id": "b2_reuse",
                "string_keys": ["b1_hook", "b2_extra"],
                "visual_intent": "Reuses Beat 1 key",
                "visual_archetype": "callout",
                "camera_action": "focus_zoom",
            },
        ],
    )
    assert dup_res["ok"] is False and dup_res["error_type"] == "BLUEPRINT_SCHEMA_INVALID"
    assert any("disjoint string_keys" in iss for iss in dup_res["issues"])


# Verify all 6 cross-agent craft reference docs, SKILL links, topic hygiene, and critic rubric.
def test_cross_agent_craft_skills_and_calibrated_vision_critic_rubric() -> None:
    """Confirm cross-agent craft skills stay topic-agnostic and vision_critic stays single-pass."""
    from src.adapters.agent_runtime import load_agent_bundle

    agents_dir = Path(__file__).resolve().parent
    banned_topics = (
        "longitudinal",
        "student outcome",
        "student_outcome",
        "event jumping",
        "event_jumping",
        "kv-cache",
        "kv_cache",
        "webgpu",
    )
    expected_refs = (
        (
            "blueprint_architect",
            "blueprint-architect",
            ("references/visual_storytelling_playbook.md", "references/dual_format_and_pruning.md"),
        ),
        (
            "locale_translator",
            "locale-translator",
            ("references/spoken_narration_craft.md", "references/ui_microcopy_and_i18n.md"),
        ),
        (
            "manim_coder",
            "manim-scene-coder",
            ("references/spatial_composition.md", "references/repair_recipes.md"),
        ),
        (
            "remotion_coder",
            "remotion-scene-coder",
            ("references/kit_components.md", "references/motion_patterns.md"),
        ),
    )
    for agent_name, skill_name, rel_paths in expected_refs:
        skill_root = agents_dir / agent_name / "skills" / skill_name
        skill_txt = (skill_root / "SKILL.md").read_text(encoding="utf-8")
        for rel in rel_paths:
            ref_path = skill_root / rel
            assert ref_path.is_file(), f"Missing craft reference {ref_path}"
            ref_txt = ref_path.read_text(encoding="utf-8")
            assert len(ref_txt.strip()) >= 200, f"Reference {ref_path} is unexpectedly sparse"
            assert rel in skill_txt, f"{rel} not linked from {agent_name} SKILL.md"
            low = ref_txt.lower()
            for bad in banned_topics:
                assert bad not in low, f"Topic leakage {bad!r} found in {ref_path.name}"

    # Verify vision_critic stays strictly single_pass_json (0 tools) with calibrated rubric.
    vc_bundle = load_agent_bundle(agents_dir / "vision_critic")
    assert vc_bundle.config.include_contents == "none"
    vc_prompt = (agents_dir / "vision_critic" / "prompt.md").read_text(encoding="utf-8")
    vc_lower = vc_prompt.lower()
    for rubric_tok in (
        "blocking `revise` defects",
        "non-blocking polish",
        "bare floating text lists",
        "beat 1 callout pill covering",
    ):
        assert rubric_tok in vc_lower, f"Missing rubric clause {rubric_tok!r} in vision_critic"
    for bad in banned_topics:
        assert bad not in vc_lower

    # Ensure manim_coder prompt names all 4 valid skill references cleanly.
    sc_prompt = (agents_dir / "manim_coder" / "prompt.md").read_text(encoding="utf-8")
    for ref in (
        "references/animation_patterns.md",
        "references/live_kit_signatures.md",
        "references/spatial_composition.md",
        "references/repair_recipes.md",
    ):
        assert ref in sc_prompt

    # Confirm Track 1 polish additions (French TTS hygiene, variety, closing vitality, barrier fix).
    spoken_txt = (
        agents_dir
        / "locale_translator"
        / "skills"
        / "locale-translator"
        / "references"
        / "spoken_narration_craft.md"
    ).read_text(encoding="utf-8")
    assert "le chat" in spoken_txt and "I. A." in spoken_txt
    playbook_txt = (
        agents_dir
        / "blueprint_architect"
        / "skills"
        / "blueprint-architect"
        / "references"
        / "visual_storytelling_playbook.md"
    ).read_text(encoding="utf-8")
    assert "2-column split" in playbook_txt
    spatial_txt = (
        agents_dir
        / "manim_coder"
        / "skills"
        / "manim-scene-coder"
        / "references"
        / "spatial_composition.md"
    ).read_text(encoding="utf-8")
    assert "Closing Beat Vitality" in spatial_txt
    recipes_txt = (
        agents_dir
        / "manim_coder"
        / "skills"
        / "manim-scene-coder"
        / "references"
        / "repair_recipes.md"
    ).read_text(encoding="utf-8")
    assert "barrier_split left_title/right_title" in recipes_txt


# Verify check_scene_source enforces load_scene_workspace aspect parity against blueprint.
def test_check_scene_source_enforces_aspect_parity() -> None:
    """Reject omitted/mismatched `load_scene_workspace` aspect when PORTRAIT_9X16 is expected."""
    base = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import BeatStage, load_scene_workspace, safe_text\n\n"
        "class S(Scene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = {call}\n"
        "        stage = BeatStage(\n"
        "            self, layout=layout, font_profile=font,\n"
        '            attribution_text="CC-BY-4.0", total_duration=clock.total_duration,\n'
        "        )\n"
        '        mob = safe_text(strings.get("k2"), layout=layout, font_profile=font)\n'
        '        stage.present(mob, header=strings.get("k1"))\n'
        "        stage.hold_until(clock.total_duration)\n"
    )
    # Omitted aspect defaults to LANDSCAPE_16X9 -> rejected for PORTRAIT_9X16.
    res_omit = check_scene_source(
        base.format(call="load_scene_workspace()"),
        VisualStyle.MANIM_TECHNICAL,
        ("k1", "k2"),
        expected_aspect=AspectProfile.PORTRAIT_9X16,
    )
    assert res_omit["ok"] is False
    assert any("PORTRAIT_9X16" in i for i in res_omit["issues"])

    # Explicit mismatched LANDSCAPE_16X9 -> rejected for PORTRAIT_9X16.
    res_mismatch = check_scene_source(
        base.format(call='load_scene_workspace(aspect="LANDSCAPE_16X9")'),
        VisualStyle.MANIM_TECHNICAL,
        ("k1", "k2"),
        expected_aspect=AspectProfile.PORTRAIT_9X16,
    )
    assert res_mismatch["ok"] is False
    assert any("LANDSCAPE_16X9" in i for i in res_mismatch["issues"])

    # Matching aliases "PORTRAIT_9X16" and "9:16" pass cleanly.
    for ok_call in (
        'load_scene_workspace(aspect="PORTRAIT_9X16")',
        'load_scene_workspace(aspect="9:16")',
    ):
        res_ok = check_scene_source(
            base.format(call=ok_call),
            VisualStyle.MANIM_TECHNICAL,
            ("k1", "k2"),
            expected_aspect=AspectProfile.PORTRAIT_9X16,
        )
        assert res_ok["ok"] is True, f"Expected pass for {ok_call}, got {res_ok}"


# Verify targeted missing-symbol import hints and prior_source feedback sanitization.
def test_check_scene_source_import_hints_and_prior_feedback_sanitization() -> None:
    """Verify exact Manim/kit import hints and stripped `prior_source` retry feedback."""
    # 1. check_scene_source emits exact import hints for missing Manim and kit symbols.
    missing_syms_src = (
        "from __future__ import annotations\n"
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import load_scene_workspace, resolve_palette\n"
        "class MissingSyms(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        pal = resolve_palette(EDITORIAL_LIGHT)\n"
        "        stg = CameraStage(self, layout=lyt, font_profile=fnt, palette=pal)\n"
        "        sq = Square(color=BLUE)\n"
        "        stg.present(sq, header=s.get('k1'))\n"
        "        stg.hold_until(clk.total_duration)\n"
    )
    chk = check_scene_source(missing_syms_src, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert chk["ok"] is False and chk["error_type"] == "LINT_FAILED"
    hints_joined = "\n".join(chk["fix_hints"])
    assert "from lucidia_manim_kit import CameraStage, EDITORIAL_LIGHT" in hints_joined
    assert "from manim import BLUE, Square" in hints_joined

    # 2. run_manim_coder strips outer draft wrapper and `Offending lines:` on prior_source retry.
    bp = _make_blueprint()
    fp = resolve_locale_font_profile("en-US")
    pack = LocalizedScriptPack(
        brief_id=bp.brief_id,
        locale="en-US",
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"beat.1.title": "KV-Cache"},
        narration_beats={"b1_intro_hook": "KV-Cache cuts latency."},
        phonetic_glossary=(),
        title="KV-Cache",
        description="Guide",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="CC-BY-4.0",
    )
    align = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="KV-Cache", start=0.0, end=1.0),),
        total_duration_seconds=1.0,
    )
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    clean_scene = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class CleanSanitized(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('KV-Cache'))\n"
    )
    tr = _ScriptedTransport(
        [ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN)]
    )
    wrapped_fb = (
        "manim_coder produced no verified scene after 3 drafts: "
        "[L4] Bad key 'foo' | Offending lines: L4: bad_a() | L9: bad_b() | "
        "Keep cards centered",
        "Offending lines: L1: stale_line()",
    )
    code = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            prior_source="bad_a()",
            repair_feedback=wrapped_fb,
            ctx=AgentRunContext(transport=tr),
        )
    )
    assert code == clean_scene.strip()
    t1_usr = next(m.content for m in tr.calls[0]["messages"] if m.role == "user")
    assert "manim_coder produced no verified scene after 3 drafts:" not in t1_usr
    assert "Offending lines:" not in t1_usr
    assert "L4: bad_a()" not in t1_usr
    assert "L9: bad_b()" not in t1_usr
    assert "L1: stale_line()" not in t1_usr
    assert "[L4] Bad key 'foo'" in t1_usr
    assert "Keep cards centered" in t1_usr

    # 3. Regression: `|` inside an offending code line must not leak `Offending lines:` fragments.
    tr_pipe = _ScriptedTransport(
        [ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN)]
    )
    pipe_fb = (
        "manim_coder produced no verified scene after 3 drafts: "
        "[L4] Bad key 'foo' | "
        "Offending lines: L4: stg = CameraStage(attribution_text='Src | CC-BY-4.0') | "
        "L9: bad_b() | Keep cards centered",
    )
    code_pipe = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            prior_source="bad_a()",
            repair_feedback=pipe_fb,
            ctx=AgentRunContext(transport=tr_pipe),
        )
    )
    assert code_pipe == clean_scene.strip()
    t1_pipe_usr = next(m.content for m in tr_pipe.calls[0]["messages"] if m.role == "user")
    # Ensure neither the split code fragment nor trailing L9 snippet leaks into the retry prompt.
    assert "CC-BY-4.0')" not in t1_pipe_usr
    assert "L9: bad_b()" not in t1_pipe_usr
    assert "[L4] Bad key 'foo'" in t1_pipe_usr
    assert "Keep cards centered" in t1_pipe_usr

    # 4. Regression: Python 3.12 union (`x: int | str = 1`) in `Offending lines:` must not leak.
    tr_union = _ScriptedTransport(
        [ChatResponse(text=f"```python\n{clean_scene}```", stop_reason=StopReason.END_TURN)]
    )
    union_fb = (
        "manim_coder produced no verified scene after 3 drafts: "
        "[L1] Bad key 'foo' | Offending lines: L1: x: int | str = 1 | Keep cards centered",
    )
    code_union = asyncio.run(
        run_manim_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=align,
            endpoint=ep,
            prior_source="x: int | str = 1",
            repair_feedback=union_fb,
            ctx=AgentRunContext(transport=tr_union),
        )
    )
    assert code_union == clean_scene.strip()
    t1_union_usr = next(m.content for m in tr_union.calls[0]["messages"] if m.role == "user")
    payload = json.loads(t1_union_usr)
    fb_items = payload["repair_feedback"]
    assert not any("str = 1" in item or "Offending lines:" in item for item in fb_items)
    assert "[L1] Bad key 'foo'" in fb_items
    assert "Keep cards centered" in fb_items
    assert "1: x: int | str = 1" in payload["numbered_prior_source"]


# PR #41: Blueprint pacing, variety, null-stripping, Beat 1 backdrop, and Ollama-only budget hint.
def test_pr41_blueprint_pacing_variety_null_stripping_and_ollama_hint() -> None:
    """Verify format pacing, variety/null guards, backdrop promotion, and adapter isolation."""
    from src.adapters._media_enrichment_planner import (
        MediaEnrichmentConfig,
        plan_media_enrichment,
    )
    from src.adapters.agents.blueprint_architect.schemas import build_blueprint_prompt
    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool
    from src.studio.models import BeatSpan

    # 1. Prompt builder derives target_duration_range from target_format; prompt.md has no ceiling.
    # Verify SHORT_ONLY and DUAL_FUNNEL both emit explicit format & target_duration_range.
    brief_dual = _make_brief()
    brief_short = brief_dual.model_copy(update={"target_format": VideoFormat.SHORT_ONLY})
    p_short = build_blueprint_prompt(
        brief_short, VisualStyle.REMOTION_MOTION, AspectProfile.PORTRAIT_9X16
    )
    p_dual = build_blueprint_prompt(
        brief_dual, VisualStyle.REMOTION_MOTION, AspectProfile.LANDSCAPE_16X9
    )
    assert "format=SHORT_ONLY" in p_short and "target_duration_range=[30.0, 60.0]" in p_short
    assert "format=DUAL_FUNNEL" in p_dual and "target_duration_range=[30.0, 60.0]" in p_dual
    # Confirm Director's Brief drops legacy hardcoded 3-4 beat and 22-34s ceilings.
    bp_prompt_md = (
        Path(__file__).resolve().parent / "blueprint_architect" / "prompt.md"
    ).read_text(encoding="utf-8")
    assert "22.0" not in bp_prompt_md and "34.0" not in bp_prompt_md
    assert "3` to `4`" not in bp_prompt_md

    # 2. submit_blueprint strips explicit null optional fields and normalizes Beat 1 backdrop.
    bp_tool = build_submit_blueprint_tool(
        brief_dual, VisualStyle.REMOTION_MOTION, AspectProfile.LANDSCAPE_16X9
    )
    ok_null_and_bg = bp_tool.handler(
        "pr41_scene",
        42.0,
        [
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["b1_title", "b1_sub"],
                "visual_intent": "Hook visual for KV-Cache on WebGPU",
                "visual_archetype": "callout",
                "camera_action": "focus_zoom",
                "code_snippet": None,
                "math_tex": None,
                "media_cue": {
                    "kind": "keyframe",
                    "prompt": "Isometric glass memory blocks with glowing optical rails",
                    "mode": "backdrop",
                    "ken_burns": True,
                },
            },
            {
                "beat_id": "b2_code_a",
                "string_keys": ["b2_hdr", "b2_cap"],
                "visual_intent": "First code walkthrough",
                "visual_archetype": "code",
                "camera_action": "step_reveal",
                "code_snippet": "const x = 1;",
                "math_tex": None,
                "media_cue": None,
            },
            {
                "beat_id": "b3_code_b",
                "string_keys": ["b3_hdr", "b3_cap"],
                "visual_intent": "Second adjacent code step (allowed when paired with diagram)",
                "visual_archetype": "code",
                "camera_action": "focus_zoom",
                "code_snippet": "const y = x + 1;",
            },
            {
                "beat_id": "b4_diag",
                "string_keys": ["b4_hdr", "b4_n1", "b4_n2", "b4_n3"],
                "visual_intent": "Architecture flow summary",
                "visual_archetype": "dag",
                "camera_action": "dock_and_zoom",
            },
        ],
    )
    # Verify null-stripped payload passes and Beat 1 backdrop normalizes to 0.5.
    assert ok_null_and_bg["ok"] is True
    mat_bp = SceneBlueprint.model_validate(ok_null_and_bg["blueprint"])
    assert mat_bp.beats[0].media_cue is not None
    assert mat_bp.beats[0].media_cue.opacity == 0.5
    # Verify planner promotes Beat 1 Remotion backdrop opacity cleanly to 0.92.
    plan = plan_media_enrichment(
        mat_bp,
        AlignmentTrack(
            locale="en-US",
            words=(WordTiming(word="hello", start=0.0, end=1.0),),
            total_duration_seconds=16.0,
            beat_spans=(
                BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=4.0),
                BeatSpan(beat_id="b2_code_a", start_seconds=4.0, end_seconds=8.0),
                BeatSpan(beat_id="b3_code_b", start_seconds=8.0, end_seconds=12.0),
                BeatSpan(beat_id="b4_diag", start_seconds=12.0, end_seconds=16.0),
            ),
        ),
        MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_broll=False),
    )
    assert plan.visual_jobs[0].beat_id == "b1_intro_hook"
    assert plan.visual_jobs[0].mode == "backdrop" and plan.visual_jobs[0].opacity == 0.92

    # 3. Reject >= 3 consecutive identical archetypes and < 2 distinct non-hook archetypes.
    # Helper generating unique-key code beats for consecutive-archetype variety tests.
    def _code_beat(idx: int) -> dict[str, Any]:
        return {
            "beat_id": f"b{idx}_step",
            "string_keys": [f"b{idx}_h", f"b{idx}_c"],
            "visual_intent": f"Step {idx}",
            "visual_archetype": "code",
            "camera_action": "step_reveal",
        }

    hook = {
        "beat_id": "b1_intro_hook",
        "string_keys": ["b1_t"],
        "visual_intent": "Hook",
        "visual_archetype": "callout",
        "camera_action": "focus_zoom",
    }
    # Three consecutive code beats must be rejected with BLUEPRINT_VARIETY_INVALID.
    res_run3 = bp_tool.handler("run3", 36.0, [hook, _code_beat(2), _code_beat(3), _code_beat(4)])
    assert res_run3["ok"] is False and res_run3["error_type"] == "BLUEPRINT_VARIETY_INVALID"
    assert any("consecutive" in i.lower() for i in res_run3["issues"])
    assert res_run3["fix_hints"]

    # A 3-beat storyboard with only 1 non-hook archetype must also be rejected.
    res_low_var = bp_tool.handler("lowvar", 32.0, [hook, _code_beat(2), _code_beat(3)])
    assert res_low_var["ok"] is False and res_low_var["error_type"] == "BLUEPRINT_VARIETY_INVALID"
    assert any("distinct non-hook" in i.lower() for i in res_low_var["issues"])

    # 4. Adapter-isolated Ollama gemma4 payload budget hint appears ONLY on Ollama gemma4.
    def _valid_bp_resp() -> ChatResponse:
        return ChatResponse(
            text="",
            tool_calls=(
                ToolCallRequest(
                    call_id="bp_ok",
                    name="submit_blueprint",
                    arguments={
                        "scene_id": "hint_scene",
                        "target_duration_seconds": 36.0,
                        "beats": [hook],
                    },
                ),
            ),
            stop_reason=StopReason.TOOL_USE,
        )

    # Local Ollama Gemma 4 endpoint receives compact single-call payload budget hint.
    ep_ollama_g4 = get_model_routing_profile("local_l4_v2").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    tr_g4 = _ScriptedTransport([_valid_bp_resp()])
    asyncio.run(
        run_blueprint_architect(
            brief=brief_dual,
            visual_style=VisualStyle.REMOTION_MOTION,
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            endpoint=ep_ollama_g4,
            ctx=AgentRunContext(transport=tr_g4),
        )
    )
    g4_user = next(m.content for m in tr_g4.calls[0]["messages"] if m.role == "user")
    assert "runtime_payload_budget=ollama_gemma4" in g4_user
    assert "cards/comparison>=5" in g4_user

    # Cloud Gemini endpoint must omit Ollama-specific payload budget hints completely.
    ep_cloud = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    tr_cloud = _ScriptedTransport([_valid_bp_resp()])
    asyncio.run(
        run_blueprint_architect(
            brief=brief_dual,
            visual_style=VisualStyle.REMOTION_MOTION,
            aspect_profile=AspectProfile.LANDSCAPE_16X9,
            endpoint=ep_cloud,
            ctx=AgentRunContext(transport=tr_cloud),
        )
    )
    cloud_user = next(m.content for m in tr_cloud.calls[0]["messages"] if m.role == "user")
    assert "runtime_payload_budget=ollama_gemma4" not in cloud_user


# PR #41: Stage B per-key fix_hints and dual array/dict coercion verification.
def test_pr41_locale_translator_per_key_fix_hints_and_coercion() -> None:
    """Verify `_coerce_keyed_text_map` dual shapes and per-key `verify_submission` fix_hints."""
    from src.adapters.agents.locale_translator.tools import (
        _coerce_keyed_text_map,
        build_translator_tools,
    )

    # Both array-of-objects and legacy dict inputs normalize cleanly to `{key: text}`.
    assert _coerce_keyed_text_map({"a": "one"}, key_fields=("key",)) == {"a": "one"}
    assert _coerce_keyed_text_map([{"key": "a", "text": "one"}], key_fields=("key",)) == {
        "a": "one"
    }

    brief = _make_brief()
    fp = resolve_locale_font_profile("en-US")
    bp = SceneBlueprint(
        brief_id=brief.brief_id,
        scene_id="loc-hints",
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("b1_title", "b1_body", "b1_dup_a", "b1_dup_b", "b1_leak", "b1_emoji"),
                visual_intent="Show KV-Cache and WebGPU",
                visual_archetype="callout",
                camera_action="focus_zoom",
            ),
        ),
        target_duration_seconds=12.0,
    )
    # Exercise all 6 Stage B localization violation categories in a single check.
    verify_tool, _ = build_translator_tools(
        brief, bp, fp, {"X1000X": "KV-Cache", "X1001X": "WebGPU"}
    )
    res = verify_tool.handler(
        strings=[
            {"key": "b1_title", "text": "T" * 85},
            {"key": "b1_body", "text": "B" * 125},
            {"key": "b1_dup_a", "text": "Repeated Card Label"},
            {"key": "b1_dup_b", "text": "repeated card label"},
            {"key": "b1_leak", "text": "Reusing cached attention keys saves latency"},
            {"key": "b1_emoji", "text": "\U0001f680 Fast"},
        ],
        narration_beats=[
            {
                "beat_id": "b1_intro_hook",
                "text": "Today reusing cached attention keys saves latency with X1000X.",
            }
        ],
        title="Guide",
        description="Desc",
    )
    assert res["ok"] is False and res["error_type"] == "LOCALIZATION_INVALID"
    hints = "\n".join(res["fix_hints"])
    # Every violation category must name the exact offending key or placeholder token.
    assert "X1001X" in hints
    assert "b1_title" in hints and "80" in hints
    assert "b1_body" in hints and "120" in hints
    assert "b1_dup_a" in hints and "b1_dup_b" in hints
    assert "b1_leak" in hints
    assert "b1_emoji" in hints and "emoji" in hints.lower()


# PR #41: Behavioral tests proving Manim check_scene_source enforces all 10 prompt-removed rules.
def test_pr41_manim_check_scene_source_behavioral_guardrails() -> None:
    """Prove `check_scene_source` rejects every removed prompt rule with `[L<n>]` + `fix_hints`."""
    cases: list[tuple[str, str, str]] = [
        # Rule 1: ThreeDScene subclass is disallowed in favor of MovingCameraScene.
        (
            "ThreeDScene",
            "from manim import ThreeDScene\nclass S(ThreeDScene):\n"
            "    def construct(self) -> None:\n        pass\n",
            "ThreeDScene",
        ),
        # Rule 2: MultiCamera is disallowed in clean-room CameraStage scenes.
        (
            "MultiCamera",
            "from manim import MultiCamera, Scene\nclass S(Scene):\n"
            "    def construct(self) -> None:\n        _ = MultiCamera\n",
            "MultiCamera",
        ),
        # Rule 3: Freehand always_redraw lambdas are disallowed.
        (
            "always_redraw",
            "from manim import Circle, Scene, always_redraw\nclass S(Scene):\n"
            "    def construct(self) -> None:\n        self.add(always_redraw(Circle))\n",
            "always_redraw",
        ),
        # Rule 4: VGroup crashes on SVGMobject/ImageMobject; Group(...) is required.
        (
            "VGroup",
            "from manim import Circle, Scene, VGroup\nclass S(Scene):\n"
            "    def construct(self) -> None:\n        self.add(VGroup(Circle()))\n",
            "Group(",
        ),
        # Rule 5: Raw Text(...) is banned inside load_scene_workspace scenes.
        (
            "raw Text",
            "from manim import Scene, Text\n"
            "from lucidia_manim_kit import load_scene_workspace\n"
            "class S(Scene):\n    def construct(self) -> None:\n"
            "        layout, clock, strings, font = load_scene_workspace()\n"
            "        self.add(Text(strings.get('k1')))\n",
            "safe_text",
        ),
        # Rule 6: Passing self.mobjects list to FadeOut fails at runtime.
        (
            "self.mobjects in FadeOut",
            "from manim import FadeOut, Scene\nclass S(Scene):\n"
            "    def construct(self) -> None:\n        self.play(FadeOut(self.mobjects))\n",
            "self.mobjects",
        ),
        # Rule 7: Empty self.play() requires at least one Animation.
        (
            "empty self.play()",
            "from manim import Scene\nclass S(Scene):\n"
            "    def construct(self) -> None:\n        self.play()\n",
            "Animation",
        ),
        # Rule 8: Kit builders require both layout=layout and font_profile=font.
        (
            "missing layout/font_profile",
            "from manim import Scene\n"
            "from lucidia_manim_kit import load_scene_workspace, safe_text\n"
            "class S(Scene):\n    def construct(self) -> None:\n"
            "        layout, clock, strings, font = load_scene_workspace()\n"
            "        self.add(safe_text(strings.get('k1')))\n",
            "layout=layout and font_profile=font",
        ),
        # Rule 9: Hardcoded UI prose bypassing strings.get(...) is rejected.
        (
            "hardcoded UI prose",
            "from manim import Scene\n"
            "from lucidia_manim_kit import load_scene_workspace, safe_text\n"
            "class S(Scene):\n    def construct(self) -> None:\n"
            "        layout, clock, strings, font = load_scene_workspace()\n"
            "        self.add(safe_text('Hardcoded Copy', layout=layout, font_profile=font))\n",
            "strings.get",
        ),
        # Rule 10: Workspace CameraStage scenes must synchronize via stage.hold_until.
        (
            "missing stage.hold_until",
            "from manim import MovingCameraScene\n"
            "from lucidia_manim_kit import CameraStage, load_scene_workspace, safe_text\n"
            "class S(MovingCameraScene):\n    def construct(self) -> None:\n"
            "        layout, clock, strings, font = load_scene_workspace()\n"
            "        stage = CameraStage(self, layout=layout, font_profile=font, "
            "total_duration=clock.total_duration)\n"
            "        mob = safe_text(strings.get('k1'), layout=layout, font_profile=font)\n"
            "        stage.present(mob)\n",
            "hold_until",
        ),
    ]
    # Assert every removed prompt rule emits a [L<n>] issue and targeted 1-line fix_hint.
    for label, src, hint_needle in cases:
        res = check_scene_source(src, VisualStyle.MANIM_TECHNICAL, ("k1",))
        assert res["ok"] is False, f"Expected rejection for {label}"
        assert any(re.search(r"\[L\d+\]", iss) for iss in res["issues"]), (
            f"Expected [L<n>] issue for {label}, got {res['issues']}"
        )
        hints_txt = " ".join(res["fix_hints"])
        assert hint_needle in hints_txt, (
            f"Expected {hint_needle!r} in fix_hints for {label}, got {res['fix_hints']}"
        )


# Verify submit_blueprint emits targeted fix_hints for dict visual_intent and media_cue.description.
def test_pr41_blueprint_visual_intent_and_media_cue_fix_hints() -> None:
    """Reject dict visual_intent and media_cue.description with explicit repair hints."""
    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool

    tool = build_submit_blueprint_tool(
        _make_brief(), VisualStyle.REMOTION_MOTION, AspectProfile.PORTRAIT_9X16
    )
    # Simulate an LLM guessing visual_intent as a dict and using media_cue.description.
    res = tool.handler(
        scene_id="devtools_demo",
        target_duration_seconds=36.0,
        beats=[
            {
                "beat_id": "b1_intro_hook",
                "visual_archetype": "callout",
                "camera_action": "focus_zoom",
                "visual_intent": {"intro_title": "Chrome DevTools"},
                "visual_media_cue": {"kind": "keyframe"},
                "media_cue": {
                    "kind": "keyframe",
                    "mode": "backdrop",
                    "description": "Cutaway browser viewport scanned by light beam.",
                },
            }
        ],
    )
    # Both malformed fields must trigger explicit 1-line repair hints.
    assert res["ok"] is False
    hints_txt = " ".join(res["fix_hints"])
    assert "NEVER a dict/object" in hints_txt
    assert "string_keys" in hints_txt
    assert "never 'description'" in hints_txt
    assert "visual_media_cue" in hints_txt


# PR #43 §1.4: Targeted Manim attribution_footer hint, omit-header hint, and static DAG checks.
def test_pr43_manim_coder_attribution_hint_and_static_dag_checks() -> None:
    """Catch attribution_footer key misuse, unknown DAG edges, and blank labels before Manim."""
    from src.adapters.agents.manim_coder.tools import check_scene_source

    bad_attr_src = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace, resolve_palette, "
        "safe_text\n"
        "class S(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        pal = resolve_palette('EDITORIAL_LIGHT')\n"
        "        stage = CameraStage(self, layout=layout, font_profile=font, "
        "attribution_text=strings.get('attribution_footer'), total_duration=clock.total_duration, "
        "palette=pal)\n"
        "        stage.present(safe_text(strings.get('k1'), layout=layout, font_profile=font))\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    res_attr = check_scene_source(bad_attr_src, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert res_attr["ok"] is False and res_attr["error_type"] == "LINT_FAILED"
    assert any("attribution_footer" in h and "attribution_text" in h for h in res_attr["fix_hints"])

    # Catch B3 runtime crashes statically: unknown edge node ID and blank node label "".
    bad_dag_src = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, architecture_dag, load_scene_workspace, "
        "resolve_palette\n"
        "class S(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        pal = resolve_palette('EDITORIAL_LIGHT')\n"
        "        stage = CameraStage(self, layout=layout, font_profile=font, "
        "attribution_text='Source: Test', total_duration=clock.total_duration, palette=pal)\n"
        "        dag = architecture_dag([(strings.get('k1'), strings.get('k1')), ('GRPO', '')], "
        "[('Pool W', 'GRPO')], layout=layout, font_profile=font, palette=pal)\n"
        "        stage.present(dag, header=strings.get('k1'))\n"
        "        stage.animate_flow(dag, cue_times=[0.5, 1.5])\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    res_dag = check_scene_source(bad_dag_src, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert res_dag["ok"] is False and res_dag["error_type"] == "LINT_FAILED"
    joined_issues = "\n".join(res_dag["issues"])
    assert "architecture_dag edge references unknown node 'Pool W'" in joined_issues
    assert "architecture_dag node label must not be blank" in joined_issues
    joined_hints = "\n".join(res_dag["fix_hints"])
    assert "OMIT the optional header=" in joined_hints
    assert "REMOVE the duplicated header key from the beat's body" in joined_hints
    assert "exact same literal node_id strings in edges" in joined_hints
    assert "non-blank localized string" in joined_hints

    # Catch wildcard imports and multi-present beats missing header= with targeted hints.
    star_src = (
        "from manim import *\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace, resolve_palette, "
        "safe_text\n"
        "class S(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        pal = resolve_palette('EDITORIAL_LIGHT')\n"
        "        stage = CameraStage(self, layout=layout, font_profile=font, "
        "attribution_text='Source: Test', total_duration=clock.total_duration, palette=pal)\n"
        "        stage.present(safe_text(strings.get('k1'), layout=layout, font_profile=font), "
        "cue_times=[0.5])\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    res_star = check_scene_source(star_src, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert res_star["ok"] is False and res_star["error_type"] == "LINT_FAILED"
    assert "Replace wildcard imports" in "\n".join(res_star["fix_hints"])

    no_hdr_src = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, feature_cards, load_scene_workspace, "
        "resolve_palette, safe_text\n"
        "class S(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        pal = resolve_palette('EDITORIAL_LIGHT')\n"
        "        stage = CameraStage(self, layout=layout, font_profile=font, "
        "attribution_text='Source: Test', total_duration=clock.total_duration, palette=pal)\n"
        "        stage.present(safe_text(strings.get('k1'), layout=layout, font_profile=font), "
        "cue_times=[0.5])\n"
        "        cards2 = feature_cards([(strings.get('k2'), strings.get('k3'))], layout=layout, "
        "font_profile=font, palette=pal)\n"
        "        stage.present(cards2, header=strings.get('k4'), cue_times=[1.5])\n"
        "        cards3 = feature_cards([(strings.get('k5'), strings.get('k6'))], layout=layout, "
        "font_profile=font, palette=pal)\n"
        "        stage.present(cards3, cue_times=[2.5])\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    res_nh = check_scene_source(
        no_hdr_src, VisualStyle.MANIM_TECHNICAL, ("k1", "k2", "k3", "k4", "k5", "k6")
    )
    assert res_nh["ok"] is False and res_nh["error_type"] == "LINT_FAILED"
    assert "Call stage.present(...) ONCE per beat" in "\n".join(res_nh["fix_hints"])


# PR #45 Part A: Verify format_attribution_footer deduplicates publisher and preserves CC-BY-4.0.
def test_pr45_format_attribution_footer_dedupes_publisher_and_keeps_license() -> None:
    """Strip redundant `<Publisher> Attribution` suffixes while preserving license tags."""
    from src.adapters.agents.locale_translator.schemas import format_attribution_footer

    # Deduplicate raw Google Developers Blog slug + parenthesized Attribution label + URL.
    raw_google = (
        "google_developers_blog (Google Developers Blog Attribution) — "
        "https://developers.googleblog.com/disaggregated-moe"
    )
    assert format_attribution_footer([raw_google]) == "Source: Google Developers Blog"

    # Keep publisher + license intact when distinct (Chrome for Developers · CC-BY-4.0).
    assert (
        format_attribution_footer(["chrome_blog (CC-BY-4.0) — https://developer.chrome.com/blog"])
        == "Source: Chrome for Developers · CC-BY-4.0"
    )

    # Deduplicate publisher even when a license tag also follows.
    assert (
        format_attribution_footer(
            ["google_developers_blog (Google Developers Blog Attribution) (CC-BY-4.0)"]
        )
        == "Source: Google Developers Blog · CC-BY-4.0"
    )


# PR #45: Confirm assemble_pack drops opaque X1000X placeholder phonetic entries.
def test_pr45_assemble_pack_drops_placeholder_glossary_entries() -> None:
    """Drop opaque X1000X placeholder glossary entries while preserving real acronym hints."""
    from src.adapters.agents.locale_translator.schemas import (
        TranslationSubmission,
        assemble_pack,
    )
    from src.studio.locale_pack import PhoneticEntry

    brief = _make_brief()
    sub = TranslationSubmission(
        strings={"k1": "X1000X overview"},
        narration_beats={"b1": "X1000X accelerates TP8 decode."},
        title="X1000X",
        description="Overview of X1000X",
        hashtags=("#ai",),
        phonetic_glossary=(
            PhoneticEntry(term="X1000X", display="X1000X", tts_hint="X-one-thousand-X"),
            PhoneticEntry(term="TP8", display="TP8", tts_hint="T-P-8"),
        ),
    )
    pack = assemble_pack(
        sub,
        brief,
        resolve_locale_font_profile("en-US"),
        {"X1000X": "MoE"},
        beat_order=("b1",),
    )
    assert [e.term for e in pack.phonetic_glossary] == ["TP8"]
    assert pack.phonetic_glossary[0].tts_hint == "T-P-8"


# PR #46: Confirm check_scene_source emits barrier_split plain-str and LaTeX markup hints.
def test_pr46_manim_coder_repair_hints_for_barrier_mobjects_and_latex_markup() -> None:
    """Emit targeted repair hints for mobject barrier_split args and hardcoded LaTeX markup."""
    bad_src = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, EDITORIAL_LIGHT, barrier_split, load_scene_workspace, markup_highlight,\n"
        ")\n\n"
        "class Demo(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='16:9')\n"
        "        stage = CameraStage(\n"
        "            self, layout=layout, font_profile=font, palette=EDITORIAL_LIGHT,\n"
        "            attribution_text='Source: Demo', total_duration=clock.total_duration,\n"
        "        )\n"
        "        item = markup_highlight(strings.get('b1'), layout=layout, font_profile=font)\n"
        "        split = barrier_split(\n"
        "            strings.get('l'), [item], strings.get('r'), [strings.get('r1')],\n"
        "            layout=layout, font_profile=font, palette=EDITORIAL_LIGHT,\n"
        "        )\n"
        "        eq = r'y = x^2'\n"
        "        bad_eq = markup_highlight(markup_text=eq, layout=layout, font_profile=font)\n"
        "        stage.present(split)\n"
        "        stage.present(bad_eq)\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    res = check_scene_source(
        bad_src,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("b1", "l", "r", "r1"),
        expected_aspect=AspectProfile.LANDSCAPE_16X9,
    )
    assert res["ok"] is False
    hints_joined = " ".join(res["fix_hints"])
    assert "never wrap titles or items in markup_highlight or safe_text" in hints_joined
    assert "dim_and_reveal_tex" in hints_joined
    # Confirm callout_pointer Beat 1 key duplication emits DELETE callout_pointer hint.
    dup_co = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, callout_pointer, load_scene_workspace, markup_highlight,\n"
        ")\n"
        "class D(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        layout, clock, strings, font = load_scene_workspace(aspect='16:9')\n"
        "        stage = CameraStage(self, layout=layout, font_profile=font, "
        "attribution_text='Demo', total_duration=clock.total_duration)\n"
        "        h = markup_highlight(strings.get('k1'), layout=layout, font_profile=font)\n"
        "        c = callout_pointer(h, strings.get('k1'), layout=layout, font_profile=font)\n"
        "        stage.present(h)\n"
        "        stage.present(c)\n"
        "        stage.hold_until(clock.total_duration)\n"
    )
    res_co = check_scene_source(dup_co, VisualStyle.MANIM_TECHNICAL, ("k1",))
    assert "DELETE callout_pointer" in " ".join(res_co["fix_hints"])


# PR #47: Cross-language schema validation for motion_grammar_v2.json <-> TS <-> Python SFX.
def test_pr47_motion_grammar_v2_cross_language_schema_contract() -> None:
    """Verify motion_grammar_v2.json matches motionPresets.ts, ffmpeg_postprod.py & playbooks."""
    from src.adapters._motion_grammar_catalog import load_motion_grammar_v2
    from src.adapters.ffmpeg_postprod import VALID_MICRO_SFX_KINDS

    catalog = load_motion_grammar_v2()
    assert catalog["schema_version"] == "2.0"

    # 1. Exact 3 Energy Tiers + 75ms staggered cascade calibration.
    tiers = catalog["physics_tiers"]
    assert tiers["calm_editorial"]["stiffness"] == 60
    assert tiers["calm_editorial"]["damping"] == 14
    assert tiers["cinematic_dramatic"]["stiffness"] == 170
    assert tiers["cinematic_dramatic"]["damping"] == 26
    assert tiers["punchy_explainer"]["stiffness"] == 300
    assert tiers["punchy_explainer"]["damping"] == 30
    assert tiers["cascade_stagger"]["stiffness"] == 150
    assert tiers["cascade_stagger"]["damping"] == 22
    assert tiers["cascade_stagger"]["stagger_ms"] == 75

    # 2. Cross-language sync: every Bucket A ID exists in motionPresets.ts; every SFX in postprod.
    repo_root = Path(__file__).resolve().parents[3]
    motion_ts = (repo_root / "lucidia_remotion_kit" / "src" / "kit" / "motionPresets.ts").read_text(
        encoding="utf-8"
    )
    bucket_a = catalog["bucket_a_presets"]
    cam_ids = {p["id"] for p in bucket_a["camera_moves"]}
    choreo_ids = {p["id"] for p in bucket_a["choreography"]}
    atmo_ids = {p["id"] for p in bucket_a["atmospheres"]}
    sfx_ids = {p["id"] for p in bucket_a["micro_sfx"]}

    for preset_id in cam_ids | choreo_ids | atmo_ids | sfx_ids:
        assert f'"{preset_id}"' in motion_ts, (
            f"Bucket A ID {preset_id!r} missing in motionPresets.ts"
        )
    assert sfx_ids <= VALID_MICRO_SFX_KINDS
    for section in ("camera_moves", "choreography"):
        for item in bucket_a[section]:
            sfx = item.get("paired_sfx_id")
            assert sfx in VALID_MICRO_SFX_KINDS, (
                f"{item['id']} paired_sfx_id={sfx!r} missing in ffmpeg_postprod"
            )

    # 3. Exact 13 Bucket B optical camera templates with safe {subject_metaphor} & zero UI chrome.
    broll = catalog["bucket_b_broll_templates"]
    assert len(broll) == 13
    broll_ids = {t["broll_preset_id"] for t in broll}
    assert len(broll_ids) == 13
    for tpl in broll:
        text = tpl["prompt_template"]
        assert "{subject_metaphor}" in text
        low = text.lower()
        for banned in ("browser tab", "address bar", "url bar", "toolbar", "window title"):
            assert banned not in low, f"UI chrome leak {banned!r} in {tpl['broll_preset_id']}"

    # 4. Exact 5 Director Mood Playbooks referencing ONLY valid tier, Bucket A, Bucket B, SFX IDs.
    playbooks = catalog["mood_playbooks"]
    assert len(playbooks) == 5
    valid_tiers = {"calm_editorial", "cinematic_dramatic", "punchy_explainer"}
    for pb in playbooks:
        assert pb["energy_tier"] in valid_tiers
        if "alt_energy_tier" in pb:
            assert pb["alt_energy_tier"] in valid_tiers
        assert pb.get("default_palette") == "editorial_light"
        assert pb["atmosphere"] in atmo_ids
        assert pb.get("alt_atmosphere") in atmo_ids and pb["alt_atmosphere"] != pb["atmosphere"]
        assert pb["broll_presets"] and set(pb["broll_presets"]) <= broll_ids
        fit_by_id = {t["broll_preset_id"]: t["palette_fit"] for t in broll}
        for bid in pb["broll_presets"]:
            assert fit_by_id[bid] in ("editorial_light", "both"), f"Dark-only default {bid!r}"
        assert pb["camera_sequence"] and set(pb["camera_sequence"]) <= cam_ids
        assert pb["choreography"] and set(pb["choreography"]) <= choreo_ids
        assert pb["sfx_cadence"] and set(pb["sfx_cadence"]) <= VALID_MICRO_SFX_KINDS

    # 5. motion_catalog.md stays synchronized with all 5 playbooks and 13 Bucket B templates.
    cat_md = (
        Path(__file__).resolve().parent
        / "blueprint_architect"
        / "skills"
        / "blueprint-architect"
        / "references"
        / "motion_catalog.md"
    ).read_text(encoding="utf-8")
    for tok in (
        *valid_tiers,
        *broll_ids,
        *(pb["playbook_id"] for pb in playbooks),
        "whip_slide_transition",
        "directional_curtain_wipe",
        "focus_dimming_spotlight",
        "radial_spotlight_sweep",
        "chapter_riser_subbass",
    ):
        assert tok in cat_md, f"Missing {tok!r} in motion_catalog.md"

    # 6. motion_lint._VALID_MOTION_PROPS stays 100% synced with motion_grammar_v2.json.
    from src.adapters.agents.remotion_coder.motion_lint import _VALID_MOTION_PROPS

    assert cam_ids <= _VALID_MOTION_PROPS["cameraMove"]
    assert atmo_ids <= _VALID_MOTION_PROPS["atmosphere"]
    assert choreo_ids <= _VALID_MOTION_PROPS["choreography"]
    assert valid_tiers == _VALID_MOTION_PROPS["energyTier"]


# PR #52 Slice 2: blueprint_architect tools.py media_mode normalization & prompt guidance.
def test_pr52_blueprint_architect_media_mode_tool_and_prompt() -> None:
    """Confirm null `media_mode` stripping, minimal `none` cue, and ADK-safe prompt text."""
    import re

    from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool

    brief = _make_brief()
    bp_tool = build_submit_blueprint_tool(
        brief, VisualStyle.REMOTION_MOTION, AspectProfile.LANDSCAPE_16X9
    )
    res = bp_tool.handler(
        "pr52_mode_scene",
        40.0,
        [
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["intro_title"],
                "visual_intent": "Hero hook",
                "visual_archetype": "callout",
                "camera_action": "focus_zoom",
                "media_cue": {
                    "kind": "keyframe",
                    "prompt": "Sunlit ceramic prism",
                    "mode": "backdrop",
                    "opacity": 0.92,
                    "media_mode": None,
                },
            },
            {
                "beat_id": "b2_code_clean",
                "string_keys": ["b2_header", "b2_body"],
                "visual_intent": "Clean code walk-through",
                "visual_archetype": "code",
                "camera_action": "step_reveal",
                "code_snippet": "x = 1",
                "media_cue": {"media_mode": "none", "kind": None, "prompt": None},
            },
            {
                "beat_id": "b3_hero_diag",
                "string_keys": ["b3_header", "b3_a", "b3_b"],
                "visual_intent": "Data center optical routing",
                "visual_archetype": "diagram",
                "camera_action": "dock_and_zoom",
                "media_cue": {
                    "kind": "keyframe",
                    "prompt": "Glass fiber data rack",
                    "mode": "pip_card",
                    "media_mode": "broll_hero",
                },
            },
        ],
    )
    assert res["ok"] is True, res
    bp = SceneBlueprint.model_validate(res["blueprint"])
    assert bp.beats[0].media_cue is not None and bp.beats[0].media_cue.media_mode is None
    assert bp.beats[1].media_cue is not None and bp.beats[1].media_cue.media_mode == "none"
    assert bp.beats[2].media_cue is not None and bp.beats[2].media_cue.media_mode == "broll_hero"

    # Prompt documents all three media_mode options with zero bare ADK `{identifier}` bugs.
    prompt_txt = (Path(__file__).resolve().parent / "blueprint_architect" / "prompt.md").read_text(
        encoding="utf-8"
    )
    for token in ('media_mode="none"', 'media_mode="keyframe"', 'media_mode="broll_hero"'):
        assert token in prompt_txt
    assert re.findall(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", prompt_txt) == []


# PR #52 Ratchet B: locale_translator enforces chapter total spoken-word ceiling vs target duration.
def test_pr52_locale_translator_total_spoken_word_budget() -> None:
    """Confirm verify_submission rejects oversized narration and accepts on-target scripts."""
    from src.adapters.agents.locale_translator.schemas import (
        TranslationSubmission,
        build_translator_prompt,
        verify_submission,
    )

    brief = _make_brief()
    bp = SceneBlueprint(
        brief_id=brief.brief_id,
        scene_id="ch_budget",
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("intro_title",),
                visual_intent="Hook",
                visual_archetype="callout",
            ),
            SceneBeatSpec(
                beat_id="b2_core",
                string_keys=("core_hdr",),
                visual_intent="Core mechanism",
                visual_archetype="diagram",
            ),
        ),
        target_duration_seconds=40.0,
    )
    fp = resolve_locale_font_profile("en-US")
    prompt, _tok_map = build_translator_prompt(brief, bp, fp)
    assert "spoken_word_budget=" in prompt and "<= 96" in prompt

    # 130-word narration exceeds 96-word ceiling for a 40s chapter and triggers repair hint.
    bloated = TranslationSubmission(
        strings={"intro_title": "Disaggregated TPU", "core_hdr": "Pipeline"},
        narration_beats={
            "b1_intro_hook": "Fast serving starts with clean topology splits.",
            "b2_core": " ".join(["word"] * 125),
        },
        title="TPU Serving",
        description="Technical overview.",
    )
    issues, hints = verify_submission(bloated, bp, {})
    assert any("word count" in i.lower() and "96" in i for i in issues)
    assert any("96" in h for h in hints)

    # Concise 70-word narration passes cleanly.
    crisp = TranslationSubmission(
        strings={"intro_title": "Disaggregated TPU", "core_hdr": "Pipeline"},
        narration_beats={
            "b1_intro_hook": "Fast serving starts with clean topology splits.",
            "b2_core": " ".join(["word"] * 60),
        },
        title="TPU Serving",
        description="Technical overview.",
    )
    ok_issues, _ = verify_submission(crisp, bp, {})
    assert ok_issues == []


# PR #53 Slice 2: mirrored editorial_playbooks.md, Spoken Voice Contract, and archetype routing.
def test_pr53_editorial_playbooks_mirror_voice_contract_and_propagation() -> None:
    """Verify mirrored editorial playbooks, voice contract, hygiene, and archetype routing."""
    import re

    from src.adapters.agents.blueprint_architect.schemas import build_blueprint_prompt
    from src.adapters.agents.locale_translator.schemas import build_translator_prompt
    from src.curation.content_models import ContentArchetype
    from src.curation.locale_policy import resolve_locale_font_profile
    from src.curation.synthesis_brief import SynthesisBrief, compute_brief_sha256
    from src.studio.models import SceneBeatSpec

    agents_dir = Path(__file__).resolve().parent
    bp_skill = agents_dir / "blueprint_architect" / "skills" / "blueprint-architect"
    lt_skill = agents_dir / "locale_translator" / "skills" / "locale-translator"
    bp_pb = bp_skill / "references" / "editorial_playbooks.md"
    lt_pb = lt_skill / "references" / "editorial_playbooks.md"

    # Both mirrored editorial_playbooks.md files must exist, match byte-for-byte, and be linked.
    assert bp_pb.is_file() and lt_pb.is_file()
    pb_text = bp_pb.read_text(encoding="utf-8")
    assert len(pb_text.strip()) >= 200
    assert pb_text == lt_pb.read_text(encoding="utf-8")
    assert "references/editorial_playbooks.md" in (bp_skill / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "references/editorial_playbooks.md" in (lt_skill / "SKILL.md").read_text(
        encoding="utf-8"
    )

    bp_prompt = (agents_dir / "blueprint_architect" / "prompt.md").read_text(encoding="utf-8")
    lt_prompt = (agents_dir / "locale_translator" / "prompt.md").read_text(encoding="utf-8")
    ep_prompt = (agents_dir / "episode_planner" / "prompt.md").read_text(encoding="utf-8")

    # Zero ADK bare {var} placeholders and zero banned topic-leakage words across all docs.
    banned_topics = (
        "longitudinal",
        "student outcome",
        "student_outcome",
        "event jumping",
        "event_jumping",
        "kv-cache",
        "kv_cache",
        "webgpu",
    )
    for prompt_txt in (bp_prompt, lt_prompt, ep_prompt):
        assert re.findall(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", prompt_txt) == []
    for doc_txt in (
        pb_text,
        (bp_skill / "SKILL.md").read_text(encoding="utf-8"),
        (lt_skill / "SKILL.md").read_text(encoding="utf-8"),
        bp_prompt,
        lt_prompt,
        ep_prompt,
    ):
        low = doc_txt.lower()
        for bad in banned_topics:
            assert bad not in low, f"Topic leakage {bad!r} found"

    # Playbook and all 3 prompts enforce all 4 archetypes, acronym budget, attribution, clichés.
    assert "editorial_playbooks.md" not in ep_prompt
    for text_block in (pb_text, bp_prompt, lt_prompt, ep_prompt):
        low = text_block.lower()
        for arch in ContentArchetype:
            assert arch.value in text_block
        assert "<= 2" in text_block
        assert "chef/kitchen/restaurant" in low
        assert "highway/traffic/cars" in low
        assert "librarian/library" in low
        assert "conductor/orchestra" in low
        assert "post office/mailroom" in low
    assert "[source] presents" in pb_text.lower()
    assert "[source] presents" in lt_prompt.lower()
    assert "[source] presents" in ep_prompt.lower()
    assert "show the specs, speak the story" in pb_text.lower()
    assert "show the specs, speak the story" in lt_prompt.lower()
    assert "<= 15" in pb_text

    # Non-default HOW_TO_TUTORIAL archetype propagates before <untrusted_source_content>.
    unsigned = {
        "audience_profile_id": "francophone_africa_v1",
        "brief_id": "brief-arch-prop",
        "cc_by_attribution_lines": ["Source: Chrome Developers (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "content_archetype": ContentArchetype.HOW_TO_TUTORIAL.value,
        "learner_angles_by_locale": {"en-US": "Step-by-step setup."},
        "merged_source_markdown": "# Setup Guide\n\nStep 1: install mock helper.",
        "preserved_tech_terms": ["View Transitions"],
        "primary_url": "https://developer.chrome.com/blog/setup-guide",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": "SHORT_ONLY",
        "target_locales": ["en-US"],
    }
    brief = SynthesisBrief.model_validate(
        {**unsigned, "brief_sha256": compute_brief_sha256(unsigned)}
    )
    bp_user = build_blueprint_prompt(
        brief, VisualStyle.REMOTION_MOTION, AspectProfile.PORTRAIT_9X16
    )
    assert "content_archetype=HOW_TO_TUTORIAL" in bp_user
    assert bp_user.index("content_archetype=HOW_TO_TUTORIAL") < bp_user.index(
        "<untrusted_source_content"
    )

    blueprint = SceneBlueprint(
        scene_id="setup_guide",
        brief_id=brief.brief_id,
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.PORTRAIT_9X16,
        target_duration_seconds=45.0,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("intro_title", "hook_label"),
                visual_intent="Introduce setup guide for View Transitions.",
                visual_archetype="callout",
                camera_action="focus_zoom",
            ),
        ),
    )
    lt_user, _toks = build_translator_prompt(brief, blueprint, resolve_locale_font_profile("en-US"))
    assert "content_archetype=HOW_TO_TUTORIAL" in lt_user
    assert lt_user.index("content_archetype=HOW_TO_TUTORIAL") < lt_user.index(
        "<untrusted_source_content"
    )
