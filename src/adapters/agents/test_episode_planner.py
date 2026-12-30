"""Hermetic unit tests for the isolated `episode_planner` vertical-slice agent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from src.adapters.agent_runtime import (
    ChatMessage,
    ChatResponse,
    StopReason,
    ToolCallRequest,
    ToolDeclaration,
)
from src.adapters.agents import AgentRunContext
from src.adapters.agents.episode_planner import run_episode_planner
from src.adapters.fakes.fake_ports import FakeStorage
from src.curation.content_models import VideoFormat
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.episode_models import EpisodeConfig
from src.studio.model_routing import (
    ModelEndpointSpec,
    ModelTier,
    NodeRole,
    get_model_routing_profile,
)


# Minimal scripted StudioChatTransport capturing prompts and replaying tool turns.
class _ScriptedEpisodeTransport:
    """Hermetic transport returning pre-scripted `ChatResponse` turns."""

    def __init__(self, responses: Sequence[ChatResponse]) -> None:
        """Initialize transport with ordered mock chat responses."""
        self._responses = list(responses)
        self.recorded_messages: list[tuple[ChatMessage, ...]] = []

    async def chat(
        self,
        *,
        endpoint: ModelEndpointSpec,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Record incoming messages and pop the next scripted response."""
        del endpoint, tools, json_mode, think, thinking_token_budget
        self.recorded_messages.append(tuple(messages))
        return self._responses.pop(0)


# Build a verified sample SynthesisBrief representing a long technical blog post.
def _make_brief() -> SynthesisBrief:
    """Create a checksum-verified sample `SynthesisBrief` for planner tests."""
    unsigned: dict[str, Any] = {
        "audience_profile_id": "developers_global_v1",
        "brief_id": "brief-hybrid-moe",
        "cc_by_attribution_lines": ["Source: Google Developers Blog (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "learner_angles_by_locale": {"en-US": "Deep dive into disaggregated MoE serving."},
        "merged_source_markdown": (
            "# Disaggregated Serving for Hybrid MoE Models\n\n"
            "Prefill and decode have opposite compute and memory profiles. "
            "Separating prefill pools from decode pools eliminates TTFT jitter and boosts TPOT."
        ),
        "preserved_tech_terms": ["MoE", "KV-Cache", "TTFT", "TPOT"],
        "primary_url": "https://developers.googleblog.com/en/hybrid-moe",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": VideoFormat.DUAL_FUNNEL.value,
        "target_locales": ["en-US"],
    }
    canon = json.dumps(unsigned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    unsigned["brief_sha256"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return SynthesisBrief.model_validate(unsigned)


# Build four valid distinct chapters summing cleanly to 240s.
def _valid_chapters() -> list[dict[str, Any]]:
    """Return 4 distinct valid chapter dicts totaling 240s."""
    return [
        {
            "chapter_id": "ch01_bottleneck",
            "chapter_index": 1,
            "title": "Why Colocated Prefill and Decode Stall Hybrid MoE",
            "target_duration_seconds": 60.0,
            "source_excerpt": "Prefill is compute-bound while decode is memory-bandwidth-bound.",
            "key_points": ["Prefill spikes stall active decode batches", "TTFT vs TPOT conflict"],
            "transition_from_prev": "",
            "transition_to_next": "Next, we split prefill and decode onto dedicated pools.",
            "recommended_visual_style": "REMOTION_MOTION",
        },
        {
            "chapter_id": "ch02_disaggregation",
            "chapter_index": 2,
            "title": "Splitting Prefill Compute From Decode Pools",
            "target_duration_seconds": 60.0,
            "source_excerpt": "Disaggregated serving routes prompts to prefill workers first.",
            "key_points": ["Independent pool sizing", "Zero interference between phases"],
            "transition_from_prev": "Once separated, each pool optimizes its own bottleneck.",
            "transition_to_next": "Now the key question is moving KV-Cache fast enough.",
            "recommended_visual_style": "REMOTION_MOTION",
        },
        {
            "chapter_id": "ch03_kv_transfer",
            "chapter_index": 3,
            "title": "Zero-Stall KV-Cache Transfer Across Interconnects",
            "target_duration_seconds": 60.0,
            "source_excerpt": "RDMA and NVLink stream KV blocks layer-by-layer during prefill.",
            "key_points": ["Layer-wise pipelined KV streaming", "Hybrid attention shrinks payload"],
            "transition_from_prev": "Moving KV-Cache cleanly is what makes splitting viable.",
            "transition_to_next": "Finally, let us measure real production latency gains.",
            "recommended_visual_style": "REMOTION_MOTION",
        },
        {
            "chapter_id": "ch04_production",
            "chapter_index": 4,
            "title": "Production Latency Wins and Capacity Planning",
            "target_duration_seconds": 60.0,
            "source_excerpt": "Disaggregated clusters meet strict TTFT and TPOT latency SLOs.",
            "key_points": ["Higher goodput per accelerator", "Elastic pool autoscaling"],
            "transition_from_prev": "With streaming in place, cluster SLOs stabilize.",
            "transition_to_next": "",
            "recommended_visual_style": "REMOTION_MOTION",
        },
    ]


# Verify prompt hygiene: <= 25 lines and zero ADK curly-brace state variable traps.
def test_episode_planner_prompt_hygiene() -> None:
    """Confirm `episode_planner/prompt.md` is <= 25 lines with zero `{var}` placeholders."""
    prompt_path = Path(__file__).resolve().parent / "episode_planner" / "prompt.md"
    text = prompt_path.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 25
    # ADK interpolates {identifier} as session state keys; ensure zero matches exist.
    assert re.findall(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", text) == []


# Verify Graceful Tool Failure self-repair loop and provider-scoped Ollama hint isolation.
def test_episode_planner_self_repair_and_ollama_hint_isolation() -> None:
    """Recover from +/-15% duration sum mismatch via tool error hints and isolate Ollama hint."""
    brief = _make_brief()
    cfg = EpisodeConfig(target_total_seconds=240.0)
    # Turn 1 intentionally violates +/-15% duration sum (4 x 35s = 140s < 204s).
    bad_chapters = [dict(ch, target_duration_seconds=35.0) for ch in _valid_chapters()]
    transport = _ScriptedEpisodeTransport(
        [
            ChatResponse(
                text="",
                stop_reason=StopReason.TOOL_USE,
                tool_calls=(
                    ToolCallRequest(
                        call_id="c1",
                        name="submit_episode_plan",
                        arguments={
                            "episode_id": "hybrid-moe-ep",
                            "title": "Disaggregated Serving for Hybrid MoE",
                            "art_direction_seed": "Warm ceramic hardware racks with blue light",
                            "chapters": bad_chapters,
                        },
                    ),
                ),
            ),
            ChatResponse(
                text="",
                stop_reason=StopReason.TOOL_USE,
                tool_calls=(
                    ToolCallRequest(
                        call_id="c2",
                        name="submit_episode_plan",
                        arguments={
                            "episode_id": "hybrid-moe-ep",
                            "title": "Disaggregated Serving for Hybrid MoE",
                            "art_direction_seed": "Warm ceramic hardware racks with blue light",
                            "chapters": _valid_chapters(),
                        },
                    ),
                ),
            ),
        ]
    )
    # Execute the tool loop through the real ADK backend with zero live sockets.
    ctx = AgentRunContext(transport=transport, storage=FakeStorage(), framework_name="google_adk")
    # Cloud Gemini endpoint must NOT receive the Ollama Gemma 4 payload hint.
    cloud_ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    plan = asyncio.run(run_episode_planner(brief=brief, config=cfg, endpoint=cloud_ep, ctx=ctx))
    assert plan.episode_id == "hybrid-moe-ep"
    assert len(plan.chapters) == 4
    assert len(transport.recorded_messages) == 2
    first_user = "\n".join(m.content for m in transport.recorded_messages[0])
    assert "runtime_payload_budget=ollama_gemma4" not in first_user
    # Second turn must receive the structured +/-15% tool repair feedback.
    tool_msgs = [m.content for m in transport.recorded_messages[1] if m.role == "tool"]
    assert any("EPISODE_PLAN_SCHEMA_INVALID" in txt and "+/-15%" in txt for txt in tool_msgs)

    # Local Ollama Gemma 4 endpoint DOES receive the adapter-isolated payload budget hint.
    ollama_ep = ModelEndpointSpec(
        provider="ollama",
        model_name="gemma4:26b",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=True,
        base_url="http://127.0.0.1:11434",
    )
    t2 = _ScriptedEpisodeTransport(
        [
            ChatResponse(
                text="",
                stop_reason=StopReason.TOOL_USE,
                tool_calls=(
                    ToolCallRequest(
                        call_id="c3",
                        name="submit_episode_plan",
                        arguments={
                            "episode_id": "hybrid-moe-ep",
                            "title": "Disaggregated Serving for Hybrid MoE",
                            "art_direction_seed": "Warm ceramic hardware racks with blue light",
                            "chapters": _valid_chapters(),
                        },
                    ),
                ),
            )
        ]
    )
    # Verify Ollama Gemma 4 endpoint receives the compact payload hint.
    ctx2 = AgentRunContext(transport=t2, storage=FakeStorage(), framework_name="google_adk")
    asyncio.run(run_episode_planner(brief=brief, config=cfg, endpoint=ollama_ep, ctx=ctx2))
    ollama_prompt = "\n".join(m.content for m in t2.recorded_messages[0])
    assert "runtime_payload_budget=ollama_gemma4" in ollama_prompt


# PR #53 Slice 2: verify episode_planner prompt propagates non-default content_archetype.
def test_pr53_episode_planner_propagates_content_archetype() -> None:
    """Verify non-default content_archetype appears before untrusted source fence."""
    from src.adapters.agents.episode_planner.schemas import build_episode_planner_prompt
    from src.curation.content_models import ContentArchetype
    from src.curation.synthesis_brief import compute_brief_sha256

    unsigned = {
        "audience_profile_id": "francophone_africa_v1",
        "brief_id": "brief-ep-arch",
        "cc_by_attribution_lines": ["Source: Chrome Developers (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "content_archetype": ContentArchetype.HOW_TO_TUTORIAL.value,
        "learner_angles_by_locale": {"en-US": "Step-by-step tutorial."},
        "merged_source_markdown": "# Workflow\n\nStep 1: run CLI.",
        "preserved_tech_terms": ["CLI"],
        "primary_url": "https://developer.chrome.com/blog/workflow",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": "DUAL_FUNNEL",
        "target_locales": ["en-US"],
    }
    brief = SynthesisBrief.model_validate(
        {**unsigned, "brief_sha256": compute_brief_sha256(unsigned)}
    )
    prompt = build_episode_planner_prompt(brief, EpisodeConfig(target_total_seconds=240.0))
    assert "content_archetype=HOW_TO_TUTORIAL" in prompt
    assert prompt.index("content_archetype=HOW_TO_TUTORIAL") < prompt.index(
        "<untrusted_source_content"
    )
