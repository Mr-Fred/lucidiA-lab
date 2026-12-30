"""Hermetic tests for Layer 1 agent runtime foundation (`src.adapters.agent_runtime`).

Runs completely offline (`< 3s`, zero real sockets, zero skips) covering:
1. Bundle/config fail-closed validation and Zero-History isolation invariants.
2. Declarative shared tools, `allowed_agents` policy, and Graceful Tool Failure JSON.
3. Pluggable backend registry switching (`FakeFrameworkBackend` vs `google_adk`).
4. Multi-tool single-turn threading and strict `StopReason` contract in ADK `2.16.1`.
5. `SkillToolset` progressive disclosure via `load_skills_from_dir`.
6. Per-turn `StudioBudgetLedgerPlugin` ledger writes and mid-loop cap trip.
7. Ollama `format="json"` gating, loopback SSRF check, and AST/grep quarantine.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from src.adapters.agent_runtime import (
    AgentBundle,
    AgentConfig,
    AgentExecutionResult,
    AgentRequest,
    ChatMessage,
    ChatResponse,
    DefaultStudioChatTransport,
    FrameworkBackendRegistry,
    StopReason,
    ToolCallRequest,
    ToolDeclaration,
    ToolSpec,
    build_default_shared_tool_registry,
    graceful_tool_error,
    load_agent_bundle,
    run_agent_bundle,
    wrap_graceful_tool,
)
from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.fakes.fake_ports import FakeStorage
from src.curation.content_models import BudgetUsageEntry
from src.curation.exceptions import BudgetExceededError, UrlPolicyError
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec, NodeRole, get_model_routing_profile

# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

_RUNTIME_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _RUNTIME_DIR.parents[2]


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

    # Patch stdlib socket construction, connect, and DNS helpers for the test session.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)


def _write_bundle(
    base_dir: Path,
    *,
    config_toml: str,
    prompt_md: str = "You are a helpful Studio agent.",
    skill_name: str | None = None,
) -> Path:
    """Create a declarative agent bundle directory inside `tmp_path`."""
    # Write valid config.toml and prompt.md, plus optional kebab-case SKILL.md.
    base_dir.mkdir(parents=True, exist_ok=True)
    (base_dir / "config.toml").write_text(config_toml, encoding="utf-8")
    (base_dir / "prompt.md").write_text(prompt_md, encoding="utf-8")
    if skill_name is not None:
        sdir = base_dir / "skills" / skill_name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: Demo skill for tests.\n---\n\n# Demo\nSteps.\n",
            encoding="utf-8",
        )
    return base_dir


class _ScriptedTransport:
    """Fake multi-turn `StudioChatTransport` recording all messages and tool declarations."""

    def __init__(self, responses: Sequence[ChatResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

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
        """Record request details and pop the next scripted `ChatResponse`."""
        # Capture endpoint, ordered messages, tool declarations, json_mode, and think per turn.
        idx = len(self.calls)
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
        return self._responses[idx]


# 1. Bundle & config fail-closed validation tests.
def test_bundle_loading_and_fail_closed_invariants(tmp_path: Path) -> None:
    """Verify valid bundle loading and fail-closed rejection of invalid/unsafe configs."""
    valid_dir = _write_bundle(
        tmp_path / "valid_agent",
        config_toml=(
            'name = "valid_agent"\n'
            'role = "scene_coder"\n'
            'execution_pattern = "tool_loop"\n'
            "max_llm_calls = 6\n"
            'include_contents = "default"\n'
            'shared_tools = ["escalate_to_human"]\n'
            'skills_subdir = "skills"\n'
        ),
        skill_name="demo-skill",
    )
    # Verify valid declarative bundle resolves skills_dir inside agent_dir.
    bundle = load_agent_bundle(valid_dir)
    assert bundle.config.name == "valid_agent"
    assert bundle.skills_dir == (valid_dir / "skills").resolve()

    # Unknown TOML key, blank prompt.md, missing skills dir, and Zero-History checks fail closed.
    unknown_key = _write_bundle(
        tmp_path / "unknown_key",
        config_toml=(
            'name = "a"\nrole = "r"\nexecution_pattern = "tool_loop"\n'
            'max_llm_calls = 2\ninclude_contents = "default"\nextra_field = true\n'
        ),
    )
    with pytest.raises(StudioError, match="Invalid agent config"):
        load_agent_bundle(unknown_key)

    blank_prompt = _write_bundle(
        tmp_path / "blank_prompt",
        config_toml=(
            'name = "a"\nrole = "r"\nexecution_pattern = "tool_loop"\n'
            'max_llm_calls = 2\ninclude_contents = "default"\n'
        ),
        prompt_md="   \n",
    )
    with pytest.raises(StudioError, match="must not be blank"):
        load_agent_bundle(blank_prompt)

    missing_skills = _write_bundle(
        tmp_path / "missing_skills",
        config_toml=(
            'name = "a"\nrole = "r"\nexecution_pattern = "tool_loop"\n'
            'max_llm_calls = 2\ninclude_contents = "default"\nskills_subdir = "skills"\n'
        ),
    )
    with pytest.raises(StudioError, match="skills_subdir"):
        load_agent_bundle(missing_skills)

    # Zero-History / single_pass_json must forbid tools and skills at config validation time.
    with pytest.raises(ValueError, match="forbid tools and skills"):
        AgentConfig(
            name="vc",
            role="vision_critic",
            execution_pattern="single_pass_json",
            max_llm_calls=1,
            include_contents="none",
            shared_tools=("escalate_to_human",),
        )
    with pytest.raises(ValueError, match="forbid tools and skills"):
        AgentConfig(
            name="vc2",
            role="vision_critic",
            execution_pattern="tool_loop",
            max_llm_calls=2,
            include_contents="none",
            skills_subdir="skills",
        )


# 2. Seamless shared tools, access policies, and Graceful Tool Failure JSON tests.
def test_shared_tool_registry_policy_and_graceful_errors(tmp_path: Path) -> None:
    """Verify two distinct bundles share tools cleanly, policy blocks, and graceful JSON."""
    dir_a = _write_bundle(
        tmp_path / "agent_a",
        config_toml=(
            'name = "agent_a"\nrole = "r1"\nexecution_pattern = "tool_loop"\n'
            'max_llm_calls = 4\ninclude_contents = "default"\n'
            'shared_tools = ["escalate_to_human", "request_clarification"]\n'
        ),
    )
    dir_b = _write_bundle(
        tmp_path / "agent_b",
        config_toml=(
            'name = "agent_b"\nrole = "r2"\nexecution_pattern = "tool_loop"\n'
            'max_llm_calls = 4\ninclude_contents = "default"\n'
            'shared_tools = ["escalate_to_human", "request_clarification"]\n'
        ),
    )
    # Both independent bundles resolve the exact same shared tool specs.
    b_a, b_b = load_agent_bundle(dir_a), load_agent_bundle(dir_b)
    reg = build_default_shared_tool_registry()
    assert reg.resolve(b_a.config.shared_tools, agent_name="agent_a") == reg.resolve(
        b_b.config.shared_tools, agent_name="agent_b"
    )

    # Enforce duplicate registration, unknown tool, and allowed_agents restriction.
    restricted = ToolSpec(
        name="secret_tool",
        description="Restricted to agent_a only.",
        handler=lambda: {"ok": True},
        allowed_agents=frozenset({"agent_a"}),
    )
    reg.register(restricted)
    assert reg.resolve(("secret_tool",), agent_name="agent_a") == (restricted,)
    with pytest.raises(StudioError, match="not permitted"):
        reg.resolve(("secret_tool",), agent_name="agent_b")
    with pytest.raises(StudioError, match="Duplicate tool"):
        reg.register(restricted)
    with pytest.raises(StudioError, match="Unknown shared tool"):
        reg.resolve(("missing_tool",), agent_name="agent_a")

    # Verify wrap_graceful_tool converts declared domain exceptions into failure JSON.
    def _validate_value(x: int) -> dict[str, Any]:
        """Validate positive integer input."""
        if x <= 0:
            raise ValueError("x must be positive")
        return {"ok": True, "x": x}

    wrapped = wrap_graceful_tool(_validate_value)
    assert wrapped(0) == graceful_tool_error("ValueError", ["x must be positive"])
    assert wrapped(5) == {"ok": True, "x": 5}


# 3. Pluggable framework backend switching test.
def test_framework_backend_switching_without_bundle_changes(tmp_path: Path) -> None:
    """Verify `FrameworkBackendRegistry` switches backends via arg or `config.toml` override."""
    seen: list[tuple[str, tuple[str, ...]]] = []

    class _FakeBackend:
        async def execute(
            self,
            *,
            bundle: AgentBundle,
            request: AgentRequest,
            resolved_tools: tuple[ToolSpec, ...],
            endpoint: ModelEndpointSpec,
            transport: Any = None,
            storage: StoragePort | None = None,
            budget_guard: StudioBudgetGuardPort | None = None,
            billing_month: str = "",
            allow_soft_override: bool = False,
        ) -> AgentExecutionResult:
            del request, endpoint, transport, storage, budget_guard, billing_month
            del allow_soft_override
            seen.append((bundle.config.name, tuple(t.name for t in resolved_tools)))
            return AgentExecutionResult(final_text="from_fake_fw", llm_turns=1)

    # Register pluggable fake backend under both explicit name and default slot.
    backends = FrameworkBackendRegistry()
    backends.register("fake_fw", _FakeBackend)
    backends.register("google_adk", _FakeBackend)

    bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "fw_agent",
            config_toml=(
                'name = "fw_agent"\nrole = "r"\nexecution_pattern = "tool_loop"\n'
                'max_llm_calls = 3\ninclude_contents = "default"\n'
                'shared_tools = ["escalate_to_human"]\n'
            ),
        )
    )
    # Verify runtime framework_name override selects fake_fw cleanly.
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    res1 = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="go"),
            endpoint=ep,
            backend_registry=backends,
            framework_name="fake_fw",
        )
    )
    assert res1.final_text == "from_fake_fw"

    # Also test config.toml framework_override selection cleanly.
    override_bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "fw_override",
            config_toml=(
                'name = "fw_override"\nrole = "r"\nexecution_pattern = "tool_loop"\n'
                'max_llm_calls = 3\ninclude_contents = "default"\n'
                'framework_override = "fake_fw"\n'
            ),
        )
    )
    res2 = asyncio.run(
        run_agent_bundle(
            bundle=override_bundle,
            request=AgentRequest(user_prompt="go"),
            endpoint=ep,
            backend_registry=backends,
        )
    )
    assert res2.final_text == "from_fake_fw"
    assert seen == [("fw_agent", ("escalate_to_human",)), ("fw_override", ())]


# 4. ADK multi-tool single-turn threading, stop_reason contract, and terminal tools.
def test_adk_multi_tool_single_turn_and_stop_reason_contracts(tmp_path: Path) -> None:
    """Verify parallel tools thread in 1 turn, malformed retries, fail-closed, and terminal."""
    bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "tool_agent",
            config_toml=(
                'name = "tool_agent"\nrole = "coder"\nexecution_pattern = "tool_loop"\n'
                'max_llm_calls = 6\ninclude_contents = "default"\n'
                'shared_tools = ["request_clarification", "escalate_to_human"]\n'
                'local_tools = ["tool_alpha", "tool_beta"]\n'
            ),
        )
    )
    called: list[tuple[str, Any]] = []

    def tool_alpha(x: int) -> dict[str, Any]:
        """Run alpha check."""
        called.append(("alpha", x))
        return {"ok": True, "alpha": x}

    def tool_beta(label: str) -> dict[str, Any]:
        """Run beta check."""
        called.append(("beta", label))
        return {"ok": True, "beta": label}

    local_specs = (
        ToolSpec(name="tool_alpha", description="Alpha tool", handler=tool_alpha),
        ToolSpec(name="tool_beta", description="Beta tool", handler=tool_beta),
    )
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)

    # Turn 1 requests 2 parallel tools -> ADK executes both and threads 2 tool msgs in turn 2.
    transport = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(call_id="c1", name="tool_alpha", arguments={"x": 7}),
                    ToolCallRequest(call_id="c2", name="tool_beta", arguments={"label": "ok"}),
                ),
                stop_reason=StopReason.TOOL_USE,
                input_tokens=10,
                output_tokens=5,
            ),
            ChatResponse(
                text="all good",
                stop_reason=StopReason.END_TURN,
                input_tokens=20,
                output_tokens=4,
            ),
        ]
    )
    res = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="check both", local_tools=local_specs),
            endpoint=ep,
            transport=transport,
        )
    )
    # Confirm both tools ran and ADK threaded two tool messages in a single turn.
    assert res.final_text == "all good"
    assert res.tool_calls_count == 2 and res.llm_turns == 2
    assert called == [("alpha", 7), ("beta", "ok")]
    turn2_roles = [m.role for m in transport.calls[1]["messages"]]
    assert turn2_roles == ["system", "user", "assistant", "tool", "tool"]

    # MALFORMED_TOOL_CALL triggers bounded ReflectAndRetryModelPlugin retry and recovers.
    mal_transport = _ScriptedTransport(
        [
            ChatResponse(
                text="", stop_reason=StopReason.MALFORMED_TOOL_CALL, raw_stop_reason="bad"
            ),
            ChatResponse(text="recovered", stop_reason=StopReason.END_TURN),
        ]
    )
    res_mal = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="retry", local_tools=local_specs),
            endpoint=ep,
            transport=mal_transport,
        )
    )
    # Confirm bounded ReflectAndRetryModelPlugin retry recovers on turn 2.
    assert res_mal.final_text == "recovered" and res_mal.llm_turns == 2

    # Confirm MAX_TOKENS triggers bounded ReflectAndRetryModelPlugin retry for brevity.
    trunc_transport = _ScriptedTransport(
        [
            ChatResponse(
                text="too long", stop_reason=StopReason.MAX_TOKENS, raw_stop_reason="length"
            ),
            ChatResponse(text="short", stop_reason=StopReason.END_TURN),
        ]
    )
    res_trunc = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="retry brevity", local_tools=local_specs),
            endpoint=ep,
            transport=trunc_transport,
        )
    )
    assert res_trunc.final_text == "short" and res_trunc.llm_turns == 2
    assert any(
        "concisely" in str(tc.arguments)
        for m in trunc_transport.calls[1]["messages"]
        for tc in m.tool_calls
    )

    # Confirm 3 consecutive MAX_TOKENS exhaust retries and surface StudioError.
    exhaust_tr = _ScriptedTransport(
        [
            ChatResponse(text="1", stop_reason=StopReason.MAX_TOKENS, raw_stop_reason="length"),
            ChatResponse(text="2", stop_reason=StopReason.MAX_TOKENS, raw_stop_reason="length"),
            ChatResponse(text="3", stop_reason=StopReason.MAX_TOKENS, raw_stop_reason="length"),
        ]
    )
    with pytest.raises(StudioError):
        asyncio.run(
            run_agent_bundle(
                bundle=bundle,
                request=AgentRequest(user_prompt="always long", local_tools=local_specs),
                endpoint=ep,
                transport=exhaust_tr,
            )
        )

    # SAFETY and UNKNOWN remain strictly fail-closed with StudioError.
    for bad_reason in (StopReason.SAFETY, StopReason.UNKNOWN):
        bad_transport = _ScriptedTransport([ChatResponse(text="cut", stop_reason=bad_reason)])
        with pytest.raises(StudioError, match="fail-closed"):
            asyncio.run(
                run_agent_bundle(
                    bundle=bundle,
                    request=AgentRequest(user_prompt="fail", local_tools=local_specs),
                    endpoint=ep,
                    transport=bad_transport,
                )
            )

    # Terminal shared tools populate clarification_questions / escalated_reason and stop cleanly.
    clar_transport = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="q1",
                        name="request_clarification",
                        arguments={"questions": ["What GPU?"], "blocking_reason": "Need spec"},
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    res_clar = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="clarify", local_tools=local_specs),
            endpoint=ep,
            transport=clar_transport,
        )
    )
    # Confirm request_clarification stops loop immediately with clarification_questions.
    assert res_clar.stop_reason == "terminal_tool"
    assert res_clar.clarification_questions == ("What GPU?",)
    assert res_clar.structured_output is not None
    assert res_clar.structured_output["terminal"] == "clarification"
    assert res_clar.structured_output["questions"] == ["What GPU?"]
    assert res_clar.llm_turns == 1

    esc_transport = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="e1",
                        name="escalate_to_human",
                        arguments={"reason": "Lint stuck", "attempted_fixes": ["fix1"]},
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    res_esc = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="escalate", local_tools=local_specs),
            endpoint=ep,
            transport=esc_transport,
        )
    )
    # Confirm escalate_to_human stops loop immediately with escalated_reason.
    assert res_esc.stop_reason == "terminal_tool"
    assert res_esc.escalated_reason == "Lint stuck"
    assert res_esc.structured_output is not None
    assert res_esc.structured_output["terminal"] == "escalation"
    assert res_esc.structured_output["reason"] == "Lint stuck"


# 5. SkillToolset progressive disclosure test.
def test_skill_toolset_progressive_disclosure_loaded_in_adk(tmp_path: Path) -> None:
    """Verify `SkillToolset` loads `skills/demo-skill/SKILL.md` and exposes `load_skill`."""
    bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "skill_agent",
            config_toml=(
                'name = "skill_agent"\nrole = "coder"\nexecution_pattern = "tool_loop"\n'
                'max_llm_calls = 3\ninclude_contents = "default"\nskills_subdir = "skills"\n'
            ),
            skill_name="demo-skill",
        )
    )
    transport = _ScriptedTransport([ChatResponse(text="done", stop_reason=StopReason.END_TURN)])
    ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    res = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="use skill"),
            endpoint=ep,
            transport=transport,
        )
    )
    assert res.final_text == "done"
    # Verify SkillToolset exposes list_skills, load_skill, and load_skill_resource.
    decl_names = {d.name for d in transport.calls[0]["tools"]}
    assert {"list_skills", "load_skill", "load_skill_resource"}.issubset(decl_names)


# 6. Per-turn StudioBudgetLedgerPlugin accounting and mid-loop guard enforcement.
def test_per_turn_budget_ledger_and_mid_loop_guard_trip(tmp_path: Path) -> None:
    """Verify 3-turn ledger rows ($0 Ollama vs paid Gemini) and mid-loop guard trip."""
    bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "ledger_agent",
            config_toml=(
                'name = "ledger_agent"\nrole = "coder"\nexecution_pattern = "tool_loop"\n'
                'max_llm_calls = 5\ninclude_contents = "default"\nlocal_tools = ["ping"]\n'
            ),
        )
    )
    ping_spec = ToolSpec(name="ping", description="Ping", handler=lambda v: {"ok": True, "v": v})
    three_turns = [
        ChatResponse(
            text="",
            tool_calls=(ToolCallRequest("t1", "ping", {"v": 1}),),
            stop_reason=StopReason.TOOL_USE,
            input_tokens=100,
            output_tokens=20,
        ),
        ChatResponse(
            text="",
            tool_calls=(ToolCallRequest("t2", "ping", {"v": 2}),),
            stop_reason=StopReason.TOOL_USE,
            input_tokens=120,
            output_tokens=30,
        ),
        ChatResponse(
            text="done", stop_reason=StopReason.END_TURN, input_tokens=140, output_tokens=40
        ),
    ]

    # Local Ollama endpoint writes 3 rows with USD 0.0 and advertises ToolSpec metadata.
    ollama_storage = FakeStorage()
    local_tr = _ScriptedTransport(three_turns)
    local_ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(
        NodeRole.SCENE_CODER_INITIAL
    )
    res_local = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="3 turns", local_tools=(ping_spec,)),
            endpoint=local_ep,
            transport=local_tr,
            storage=ollama_storage,
            billing_month="2026-12",
        )
    )
    # Confirm all 3 turns recorded with USD 0.0 for local Ollama and lambda ping tool ran twice.
    assert res_local.tool_calls_count == 2
    assert any((d.name, d.description) == ("ping", "Ping") for d in local_tr.calls[0]["tools"])
    assert len(ollama_storage.budget_entries) == 3
    assert all(e.estimated_usd == 0.0 for e in ollama_storage.budget_entries)

    # Paid Gemini endpoint writes 3 rows with computed USD > 0.
    gemini_storage = FakeStorage()
    paid_tr = _ScriptedTransport(three_turns)
    paid_ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    res_paid = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="3 turns", local_tools=(ping_spec,)),
            endpoint=paid_ep,
            transport=paid_tr,
            storage=gemini_storage,
            billing_month="2026-12",
        )
    )
    # Confirm all 3 turns recorded with computed USD > 0 for paid Gemini and ping ran twice.
    assert res_paid.tool_calls_count == 2
    assert any((d.name, d.description) == ("ping", "Ping") for d in paid_tr.calls[0]["tools"])
    assert len(gemini_storage.budget_entries) == 3
    assert all(e.estimated_usd > 0.0 for e in gemini_storage.budget_entries)

    # Mid-loop MonthlyBudgetGuard trips before turn 2 when turn 1 pushes spend over $25 soft stop.
    trip_storage = FakeStorage()
    trip_storage.record_budget_usage(
        BudgetUsageEntry("seed", "2026-12", "gemini", "triage", 24.997, "2026-12-01T00:00:00Z")
    )
    trip_transport = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(ToolCallRequest("t1", "ping", {"v": 1}),),
                stop_reason=StopReason.TOOL_USE,
                input_tokens=10_000,
                output_tokens=1_000,
            ),
            ChatResponse(text="unreachable", stop_reason=StopReason.END_TURN),
        ]
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(
            run_agent_bundle(
                bundle=bundle,
                request=AgentRequest(user_prompt="trip mid-loop", local_tools=(ping_spec,)),
                endpoint=paid_ep,
                transport=trip_transport,
                storage=trip_storage,
                budget_guard=MonthlyBudgetGuard(trip_storage),
                billing_month="2026-12",
            )
        )
    # Confirm mid-loop BudgetExceededError tripped after turn 1 without running turn 2.
    assert len(trip_transport.calls) == 1


# 7. Ollama format="json" gating, loopback SSRF check, and AST/grep quarantine tests.
def test_ollama_format_json_gating_zero_history_and_quarantine(tmp_path: Path) -> None:
    """Verify Ollama format='json' gating, SSRF loopback rejection, and ADK quarantine."""
    seen_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if body.get("tools"):
            return httpx.Response(
                200,
                json={
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"function": {"name": "fn_a", "arguments": {"n": 1}}},
                            {"function": {"name": "fn_b", "arguments": {"s": "ok"}}},
                        ],
                    },
                    "done_reason": "stop",
                    "prompt_eval_count": 12,
                    "eval_count": 6,
                },
            )
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": '{"verdict":"APPROVE"}'},
                "done_reason": "stop",
                "prompt_eval_count": 8,
                "eval_count": 4,
            },
        )

    http_tr = DefaultStudioChatTransport(ollama_http_transport=httpx.MockTransport(_handler))
    local_ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(
        NodeRole.SCENE_CODER_INITIAL
    )

    # Single-pass Zero-History bundle emits format="json" and tools=[] via GoogleAdkBackend.
    vc_bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "vc_agent",
            config_toml=(
                'name = "vc_agent"\nrole = "vision_critic"\n'
                'execution_pattern = "single_pass_json"\n'
                'max_llm_calls = 1\ninclude_contents = "none"\n'
            ),
        )
    )
    vc_res = asyncio.run(
        run_agent_bundle(
            bundle=vc_bundle,
            request=AgentRequest(user_prompt="critique", image_png_bytes=b"pngbytes"),
            endpoint=local_ep,
            transport=http_tr,
        )
    )
    # Confirm single-pass Zero-History output parses into structured_output and sends image bytes.
    assert vc_res.structured_output == {"verdict": "APPROVE"}
    assert seen_payloads[0].get("format") == "json"
    assert seen_payloads[0].get("think") is False
    assert "tools" not in seen_payloads[0]
    expected_b64 = base64.b64encode(b"pngbytes").decode("ascii")
    user_msgs = [m for m in seen_payloads[0]["messages"] if m["role"] == "user"]
    assert any(
        "critique" in m.get("content", "") and m.get("images") == [expected_b64] for m in user_msgs
    )

    # Tool-calling request omits format="json" and think, and parses parallel tool calls.
    tool_resp = asyncio.run(
        http_tr.chat(
            endpoint=local_ep,
            messages=[ChatMessage(role="user", content="call tools")],
            tools=[
                ToolDeclaration(name="fn_a", description="A", parameters={"type": "object"}),
                ToolDeclaration(name="fn_b", description="B", parameters={"type": "object"}),
            ],
            json_mode=True,
        )
    )
    assert "format" not in seen_payloads[1]
    assert "think" not in seen_payloads[1]
    assert "tools" in seen_payloads[1]
    assert tool_resp.stop_reason is StopReason.TOOL_USE and len(tool_resp.tool_calls) == 2

    # Explicit think=False overrides default and sends think=False even when tools are active.
    asyncio.run(
        http_tr.chat(
            endpoint=local_ep,
            messages=[ChatMessage(role="user", content="no think with tools")],
            tools=[ToolDeclaration(name="fn_a", description="A", parameters={"type": "object"})],
            think=False,
        )
    )
    assert seen_payloads[2].get("think") is False

    # Config with think = false loads cleanly into AgentConfig.think.
    no_think_bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "no_think_agent",
            config_toml=(
                'name = "no_think"\nrole = "coder"\nexecution_pattern = "tool_loop"\n'
                'max_llm_calls = 3\ninclude_contents = "default"\nthink = false\n'
            ),
        )
    )
    assert no_think_bundle.config.think is False

    # Non-loopback Ollama URL fails closed with UrlPolicyError.
    remote_ep = local_ep.model_copy(update={"base_url": "https://evil.example.com"})
    with pytest.raises(UrlPolicyError):
        asyncio.run(
            http_tr.chat(endpoint=remote_ep, messages=[ChatMessage(role="user", content="hi")])
        )

    # AST quarantine: zero google.adk imports outside backends/google_adk/ in agent_runtime/.
    for py_file in sorted(_RUNTIME_DIR.rglob("*.py")):
        if py_file.name.startswith("test_"):
            continue
        rel = py_file.relative_to(_RUNTIME_DIR).as_posix()
        in_adk_pkg = rel.startswith("backends/google_adk/")
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod:
                    names.append(mod)
                names.extend(f"{mod}.{a.name}" if mod else a.name for a in node.names)
            for name in names:
                if not in_adk_pkg:
                    assert not (name == "google.adk" or name.startswith("google.adk.")), (
                        f"ADK import leaked outside backends/google_adk/: {rel} -> {name}"
                    )

    # Ensure zero Gemma3 function-calling mixin references exist anywhere in tracked sources/docs.
    forbidden_mixin = "Gemma" + "FunctionCallingMixin"
    for root in (_REPO_ROOT / "src", _REPO_ROOT / "docs", _REPO_ROOT / "lucidia_manim_kit"):
        for path in sorted(root.rglob("*")):
            if path.suffix in {".py", ".md"} and path.is_file():
                assert forbidden_mixin not in path.read_text(encoding="utf-8"), f"Found in {path}"
    assert forbidden_mixin not in (_REPO_ROOT / "lucidia_tool.py").read_text(encoding="utf-8")


# 8. Empty Gemini candidates fail-closed mapping and backend enforcement.
def test_gemini_empty_candidates_fail_closed(tmp_path: Path) -> None:
    """Confirm empty Gemini candidates fail closed as SAFETY or UNKNOWN, never END_TURN."""
    from src.adapters.agent_runtime._gemini_chat import _parse_gemini_response

    # Empty candidates with SAFETY block_reason must map to StopReason.SAFETY.
    safety_resp = SimpleNamespace(
        candidates=[],
        prompt_feedback=SimpleNamespace(block_reason="SAFETY"),
        usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=0),
    )
    parsed_safety = _parse_gemini_response(safety_resp)
    assert parsed_safety.stop_reason is StopReason.SAFETY
    assert parsed_safety.raw_stop_reason == "SAFETY"

    # Prefixed enum strings like BlockedReason.PROHIBITED_CONTENT must also map to SAFETY.
    prefixed_resp = SimpleNamespace(
        candidates=[],
        prompt_feedback=SimpleNamespace(block_reason="BlockedReason.PROHIBITED_CONTENT"),
        usage_metadata=None,
    )
    assert _parse_gemini_response(prefixed_resp).stop_reason is StopReason.SAFETY

    # Empty candidates with no prompt_feedback must map to StopReason.UNKNOWN.
    blank_resp = SimpleNamespace(candidates=[], prompt_feedback=None, usage_metadata=None)
    parsed_blank = _parse_gemini_response(blank_resp)
    assert parsed_blank.stop_reason is StopReason.UNKNOWN
    assert parsed_blank.raw_stop_reason == "empty_candidates"

    # Both fail closed with StudioError when surfaced through GoogleAdkBackend.
    d = _write_bundle(
        tmp_path / "gemini_guard",
        config_toml=(
            'name = "g"\nrole = "r"\nexecution_pattern = "tool_loop"\n'
            'max_llm_calls = 2\ninclude_contents = "default"\n'
        ),
    )
    bundle = load_agent_bundle(d)
    ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    for blocked in (parsed_safety, parsed_blank):
        with pytest.raises(StudioError, match="fail-closed"):
            asyncio.run(
                run_agent_bundle(
                    bundle=bundle,
                    request=AgentRequest(user_prompt="hi"),
                    endpoint=ep,
                    transport=_ScriptedTransport([blocked]),
                )
            )


# 9. Ollama tool-call parse 500 maps to StopReason.MALFORMED_TOOL_CALL while other 500s fail.
def test_ollama_tool_parse_500_maps_to_malformed_tool_call() -> None:
    """Verify Ollama tool-parse HTTP 500 triggers MALFORMED_TOOL_CALL retry instead of crash."""
    responses: list[httpx.Response] = [
        httpx.Response(500, text='{"error":"error parsing tool call: invalid arguments"}'),
        httpx.Response(500, text='{"error":"CUDA out of memory"}'),
        httpx.Response(500, text='{"error":"error parsing tool call: invalid arguments"}'),
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        del request
        return responses.pop(0)

    http_tr = DefaultStudioChatTransport(ollama_http_transport=httpx.MockTransport(_handler))
    local_ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.LOCALE_TRANSLATOR)
    tools = [ToolDeclaration(name="verify_localized_pack", description="v", parameters={})]

    # Tool-parse 500 with active tools maps cleanly to StopReason.MALFORMED_TOOL_CALL.
    malformed = asyncio.run(
        http_tr.chat(
            endpoint=local_ep,
            messages=[ChatMessage(role="user", content="localize")],
            tools=tools,
        )
    )
    assert malformed.stop_reason is StopReason.MALFORMED_TOOL_CALL
    assert "ollama_tool_parse_500" in malformed.raw_stop_reason

    # Unrelated 500 with active tools and tool-parse 500 without tools still fail closed.
    for call_tools in (tools, ()):
        with pytest.raises(StudioError, match="Ollama chat call failed"):
            asyncio.run(
                http_tr.chat(
                    endpoint=local_ep,
                    messages=[ChatMessage(role="user", content="localize")],
                    tools=call_tools,
                )
            )


# 10. Ollama VRAM unload on model transitions, error resilience, and SSRF fail-closed.
def test_ollama_vram_unload_on_model_transitions_and_resilience() -> None:
    """Verify keep_alive=0 unloads on model switch only, tolerates errors, and enforces SSRF."""
    events: list[tuple[str, dict[str, Any]]] = []
    unload_behavior: list[httpx.Response | Exception] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        events.append((request.url.path, body))
        if request.url.path == "/api/generate":
            if unload_behavior:
                outcome = unload_behavior.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            return httpx.Response(200, json={"done": True})
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "ok"},
                "done_reason": "stop",
                "prompt_eval_count": 4,
                "eval_count": 2,
            },
        )

    http_tr = DefaultStudioChatTransport(ollama_http_transport=httpx.MockTransport(_handler))
    base_ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    ep_gemma = base_ep.model_copy(update={"model_name": "gemma4:26b"})
    ep_coder = base_ep.model_copy(update={"model_name": "qwen3-coder:30b"})
    ep_vl = base_ep.model_copy(update={"model_name": "qwen3-vl:8b-instruct"})
    msg = [ChatMessage(role="user", content="ping")]

    # (a) Repeated chat() calls to the same (base_url, model_name) emit ZERO /api/generate calls.
    asyncio.run(http_tr.chat(endpoint=ep_gemma, messages=msg))
    asyncio.run(http_tr.chat(endpoint=ep_gemma, messages=msg))
    assert events == [
        ("/api/chat", events[0][1]),
        ("/api/chat", events[1][1]),
    ]
    assert all(path == "/api/chat" for path, _ in events)

    # (b) Switching models unloads prior model strictly BEFORE posting chat for new model.
    events.clear()
    asyncio.run(http_tr.chat(endpoint=ep_coder, messages=msg))
    asyncio.run(http_tr.chat(endpoint=ep_coder, messages=msg))
    asyncio.run(http_tr.chat(endpoint=ep_vl, messages=msg))
    assert [(p, b.get("model")) for p, b in events] == [
        ("/api/generate", "gemma4:26b"),
        ("/api/chat", "qwen3-coder:30b"),
        ("/api/chat", "qwen3-coder:30b"),
        ("/api/generate", "qwen3-coder:30b"),
        ("/api/chat", "qwen3-vl:8b-instruct"),
    ]
    assert events[0][1] == {"model": "gemma4:26b", "keep_alive": 0}
    assert events[3][1] == {"model": "qwen3-coder:30b", "keep_alive": 0}

    # (c) Unload HTTP 404, HTTP 500, and ConnectError do not fail chat() transitions.
    unload_behavior.extend(
        [
            httpx.Response(404, text="not found"),
            httpx.Response(500, text="server error"),
            httpx.ConnectError("connection refused"),
        ]
    )
    for target_ep in (ep_gemma, ep_coder, ep_vl):
        res = asyncio.run(http_tr.chat(endpoint=target_ep, messages=msg))
        assert res.text == "ok"

    # Non-loopback URLs fail closed with UrlPolicyError before any unload request is sent.
    events.clear()
    remote_ep = ep_gemma.model_copy(update={"base_url": "https://evil.example.com"})
    with pytest.raises(UrlPolicyError):
        asyncio.run(http_tr.chat(endpoint=remote_ep, messages=msg))
    assert events == []
    with pytest.raises(UrlPolicyError):
        asyncio.run(http_tr.unload_ollama_model("m", base_url="https://evil.example.com"))
    assert events == []

    # flush_active_ollama_model is a no-op when idle, unloads once when active, and resets cache.
    idle_tr = DefaultStudioChatTransport(ollama_http_transport=httpx.MockTransport(_handler))
    asyncio.run(idle_tr.flush_active_ollama_model())
    assert events == []
    asyncio.run(idle_tr.chat(endpoint=ep_gemma, messages=msg))
    events.clear()
    asyncio.run(idle_tr.flush_active_ollama_model())
    assert events == [("/api/generate", {"model": "gemma4:26b", "keep_alive": 0})]
    events.clear()
    asyncio.run(idle_tr.flush_active_ollama_model())
    assert events == []


# 11. PR #28.2: GPU-tier num_ctx, forced Ollama think=False, and bounded Gemini ThinkingConfig.
def test_gpu_tier_num_ctx_ollama_think_guard_and_gemini_thinking_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify v2 Ollama num_ctx scaling, forced think=False, and bounded Gemini ThinkingConfig."""
    from pydantic import ValidationError

    # 1. AgentConfig.thinking_token_budget validates strict 0..8192 integer bounds.
    cfg_ok = AgentConfig(
        name="cloud_thinker",
        role="architect",
        execution_pattern="tool_loop",
        max_llm_calls=4,
        include_contents="default",
        think=True,
        thinking_token_budget=2048,
    )
    assert cfg_ok.thinking_token_budget == 2048
    assert (
        AgentConfig(
            name="zero_budget",
            role="architect",
            execution_pattern="tool_loop",
            max_llm_calls=2,
            include_contents="default",
            thinking_token_budget=0,
        ).thinking_token_budget
        == 0
    )
    for bad_budget in (-1, 8193, True):
        with pytest.raises(ValidationError):
            AgentConfig(
                name="bad",
                role="architect",
                execution_pattern="tool_loop",
                max_llm_calls=2,
                include_contents="default",
                thinking_token_budget=bad_budget,
            )

    # 2. Ollama options include num_ctx for v2 tiers, omit for v1, and force think=True -> False.
    ollama_bodies: list[dict[str, Any]] = []

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/api/chat":
            ollama_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "ok"},
                "done_reason": "stop",
                "prompt_eval_count": 5,
                "eval_count": 2,
            },
        )

    tr = DefaultStudioChatTransport(ollama_http_transport=httpx.MockTransport(_ollama_handler))
    msg = [ChatMessage(role="user", content="ping")]
    tools = [ToolDeclaration(name="fn_a", description="A", parameters={"type": "object"})]

    ep_v1 = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    ep_t4 = get_model_routing_profile("local_t4_v2").resolve(NodeRole.SCENE_CODER_INITIAL)
    ep_l4 = get_model_routing_profile("local_l4_v2").resolve(NodeRole.SCENE_CODER_INITIAL)
    ep_a100 = get_model_routing_profile("local_a100_v2").resolve(NodeRole.SCENE_CODER_INITIAL)

    asyncio.run(tr.chat(endpoint=ep_v1, messages=msg, think=True))
    asyncio.run(tr.chat(endpoint=ep_t4, messages=msg, tools=tools, think=True))
    asyncio.run(tr.chat(endpoint=ep_l4, messages=msg))
    asyncio.run(tr.chat(endpoint=ep_a100, messages=msg))

    assert "num_ctx" not in ollama_bodies[0]["options"]
    assert ollama_bodies[0]["think"] is False
    assert ollama_bodies[1]["options"]["num_ctx"] == 16384
    assert ollama_bodies[1]["think"] is False
    assert ollama_bodies[2]["options"]["num_ctx"] == 24576
    assert ollama_bodies[3]["options"]["num_ctx"] == 32768

    # 3. Cloud Gemini wires ThinkingConfig(thinking_budget=...) ONLY when think=True + budget set.
    from google import genai

    gemini_configs: list[Any] = []

    class _FakeModels:
        async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            del model, contents
            gemini_configs.append(config)
            return SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        finish_reason="STOP",
                        content=SimpleNamespace(parts=[SimpleNamespace(text="ok")]),
                    )
                ],
                usage_metadata=SimpleNamespace(prompt_token_count=3, candidates_token_count=1),
            )

    class _FakeAio:
        def __init__(self) -> None:
            self.models = _FakeModels()

        async def aclose(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, *, api_key: str) -> None:
            del api_key
            self.aio = _FakeAio()

    monkeypatch.setattr(genai, "Client", _FakeClient)
    gemini_ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    gemini_tr = DefaultStudioChatTransport(api_key="fake-test-key")

    asyncio.run(
        gemini_tr.chat(
            endpoint=gemini_ep,
            messages=msg,
            think=True,
            thinking_token_budget=2048,
        )
    )
    asyncio.run(
        gemini_tr.chat(
            endpoint=gemini_ep,
            messages=msg,
            think=False,
            thinking_token_budget=2048,
        )
    )
    asyncio.run(gemini_tr.chat(endpoint=gemini_ep, messages=msg, think=True))

    assert gemini_configs[0].thinking_config is not None
    assert gemini_configs[0].thinking_config.thinking_budget == 2048
    assert gemini_configs[1].thinking_config is None
    assert gemini_configs[2].thinking_config is None


# 12. End-to-end run_agent_bundle forwards AgentConfig.thinking_token_budget to transport.chat.
def test_run_agent_bundle_forwards_thinking_token_budget_to_transport(tmp_path: Path) -> None:
    """Verify `run_agent_bundle` forwards `think` and `thinking_token_budget` end-to-end."""
    bundle = load_agent_bundle(
        _write_bundle(
            tmp_path / "cloud_think_agent",
            config_toml=(
                'name = "cloud_think_agent"\n'
                'role = "architect"\n'
                'execution_pattern = "tool_loop"\n'
                "max_llm_calls = 3\n"
                'include_contents = "default"\n'
                "think = true\n"
                "thinking_token_budget = 2048\n"
            ),
        )
    )
    tr = _ScriptedTransport([ChatResponse(text="done", stop_reason=StopReason.END_TURN)])
    ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.BLUEPRINT_ARCHITECT)
    res = asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="think carefully"),
            endpoint=ep,
            transport=tr,
        )
    )
    assert res.final_text == "done"
    assert len(tr.calls) == 1
    assert tr.calls[0]["think"] is True
    assert tr.calls[0]["thinking_token_budget"] == 2048


# 13. Ollama tool_call_id round-trip & SkillResourceGuardPlugin dedup / non-fatal errors.
def test_ollama_tool_call_id_and_skill_resource_guard_plugin() -> None:
    """Verify Ollama tool call IDs round-trip and skill resource loops/fatals are guarded."""
    from src.adapters.agent_runtime.backends.google_adk.plugins import SkillResourceGuardPlugin
    from src.adapters.agent_runtime.transport import (
        _parse_ollama_chat_payload,
        _to_ollama_messages,
    )

    # _to_ollama_messages preserves assistant tool_calls[*].id and tool tool_call_id + tool_name.
    wire = _to_ollama_messages(
        [
            ChatMessage(
                role="assistant",
                content="thinking",
                tool_calls=(
                    ToolCallRequest(
                        call_id="cid_42",
                        name="load_skill_resource",
                        arguments={"skill_name": "manim-scene-coder", "path": "references/a.md"},
                    ),
                ),
            ),
            ChatMessage(
                role="tool",
                content='{"ok": true}',
                tool_name="load_skill_resource",
                tool_call_id="cid_42",
            ),
        ]
    )
    assert wire[0]["content"] == ""
    assert wire[0]["tool_calls"] == [
        {
            "id": "cid_42",
            "function": {
                "name": "load_skill_resource",
                "arguments": {"skill_name": "manim-scene-coder", "path": "references/a.md"},
            },
        }
    ]
    assert wire[1]["tool_name"] == "load_skill_resource"
    assert wire[1]["tool_call_id"] == "cid_42"

    # _parse_ollama_chat_payload preserves server-supplied tool_call id.
    parsed = _parse_ollama_chat_payload(
        {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "srv_99", "function": {"name": "load_skill", "arguments": {}}}
                ],
            },
            "done_reason": "stop",
        }
    )
    assert parsed.tool_calls[0].call_id == "srv_99"

    # SkillResourceGuardPlugin deduplicates repeated loads and softens RESOURCE_NOT_FOUND_FATAL.
    plugin = SkillResourceGuardPlugin()
    lsr_tool = SimpleNamespace(name="load_skill_resource")
    args = {"skill_name": "manim-scene-coder", "path": "references/live_kit_signatures.md"}
    first = asyncio.run(
        plugin.before_tool_callback(tool=lsr_tool, tool_args=args, tool_context=None)
    )
    second = asyncio.run(
        plugin.before_tool_callback(tool=lsr_tool, tool_args=args, tool_context=None)
    )
    assert first is None
    assert second is not None and second["already_loaded"] is True

    softened = asyncio.run(
        plugin.after_tool_callback(
            tool=lsr_tool,
            tool_args={"path": "assets/template.txt"},
            tool_context=None,
            result={"error_code": "RESOURCE_NOT_FOUND_FATAL", "message": "Stop and report."},
        )
    )
    assert softened is not None and softened["ok"] is False
    assert softened["error_type"] == "RESOURCE_NOT_FOUND"
    assert "do NOT call escalate_to_human" in softened["message"]

    # Text-only guard blocks premature post-skill readiness escalations and strips tools.
    cg, run = SkillResourceGuardPlugin(text_only_completion=True), asyncio.run
    ls_t, esc_t = SimpleNamespace(name="load_skill"), SimpleNamespace(name="escalate_to_human")
    assert (
        run(cg.before_tool_callback(tool=ls_t, tool_args={"name": "s"}, tool_context=None)) is None
    )
    ok_a = {"reason": "Contradictory brief constraints", "attempted_fixes": []}
    assert run(cg.before_tool_callback(tool=esc_t, tool_args=ok_a, tool_context=None)) is None
    prem = {"reason": "Reviewed CameraStage skill; proceed to scene", "attempted_fixes": []}
    blk = run(cg.before_tool_callback(tool=esc_t, tool_args=prem, tool_context=None))
    assert blk is not None and blk["error_type"] == "PREMATURE_ESCALATION_BLOCKED"
    req_c: Any = SimpleNamespace(config=SimpleNamespace(tools=["a"]))
    assert run(cg.before_model_callback(callback_context=None, llm_request=req_c)) is None
    assert req_c.config.tools == []
    # Default non-text-only guard leaves tools intact.
    req_d: Any = SimpleNamespace(config=SimpleNamespace(tools=["a"]))
    assert run(plugin.before_model_callback(callback_context=None, llm_request=req_d)) is None
    assert req_d.config.tools == ["a"]
    # Allow SKILL.md + 4 craft references before forcing text-only turn on the 5th unique load.
    cg5 = SkillResourceGuardPlugin(text_only_completion=True)
    for i in range(4):
        assert (
            run(cg5.before_tool_callback(tool=ls_t, tool_args={"name": f"r{i}"}, tool_context=None))
            is None
        )
    req_4: Any = SimpleNamespace(config=SimpleNamespace(tools=["t"]))
    assert run(cg5.before_model_callback(callback_context=None, llm_request=req_4)) is None
    assert req_4.config.tools == ["t"]
    assert (
        run(cg5.before_tool_callback(tool=ls_t, tool_args={"name": "r4"}, tool_context=None))
        is None
    )
    req_5: Any = SimpleNamespace(config=SimpleNamespace(tools=["t"]))
    assert run(cg5.before_model_callback(callback_context=None, llm_request=req_5)) is None
    assert req_5.config.tools == []

    normal = asyncio.run(
        plugin.after_tool_callback(
            tool=lsr_tool,
            tool_args=args,
            tool_context=None,
            result={"ok": True, "content": "# Signatures"},
        )
    )
    assert normal is None


# Verify SSRF validation for loopback HTTP vs allowlisted HTTPS openai_compat endpoints.
def test_openai_compat_ssrf_url_validation() -> None:
    """Accept loopback HTTP / allowlisted HTTPS and reject unsafe URLs or private DNS IPs."""
    from src.adapters.agent_runtime._openai_compat_chat import validate_openai_compat_base_url

    # Valid local loopback HTTP origins.
    for url in ("http://127.0.0.1:8000/v1/", "http://localhost:8000/v1", "http://[::1]:8000/v1"):
        norm, is_loop = validate_openai_compat_base_url(url)
        assert is_loop is True and not norm.endswith("/")

    # Valid allowlisted remote HTTPS origins (router, HF dedicated endpoint, custom host).
    for url in (
        "https://router.huggingface.co/v1/",
        "https://abc123.endpoints.huggingface.cloud/v1",
    ):
        norm, is_loop = validate_openai_compat_base_url(url, resolved_ips=("13.225.10.20",))
        assert is_loop is False and norm.startswith("https://")
    norm_custom, is_loop_c = validate_openai_compat_base_url(
        "https://llm.internal-example.org/v1",
        allowed_remote_hosts={"llm.internal-example.org"},
        resolved_ips=("13.225.10.20",),
    )
    assert is_loop_c is False and norm_custom == "https://llm.internal-example.org/v1"

    # Reject non-loopback HTTP, unallowlisted HTTPS, IP literal, userinfo, traversal, query.
    for bad in (
        "http://example.com/v1",
        "http://169.254.169.254/v1",
        "https://evil.example/v1",
        "https://1.2.3.4/v1",
        "https://user:pass@router.huggingface.co/v1",
        "https://router.huggingface.co/v1/../admin",
        "https://router.huggingface.co/v1/%2e%2e/admin",
        "https://router.huggingface.co/v1?x=1",
        "https://router.huggingface.co/v1#frag",
        "https://.endpoints.huggingface.cloud/v1",
        "ftp://127.0.0.1:8000/v1",
    ):
        with pytest.raises(UrlPolicyError):
            validate_openai_compat_base_url(bad)

    # Reject private, loopback, and cloud-metadata DNS-resolved IPs on remote HTTPS hosts.
    for bad_ip in ("169.254.169.254", "10.0.0.1", "127.0.0.1"):
        with pytest.raises(UrlPolicyError):
            validate_openai_compat_base_url(
                "https://router.huggingface.co/v1", resolved_ips=(bad_ip,)
            )


# Verify OpenAI-compat local vLLM, HF remote auth/redaction, multimodal vision, and ADK ledger.
def test_openai_compat_transport_tools_vision_auth_and_adk_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise tools, thinking retry, multimodal JSON, HF auth/redaction, and ADK ledger."""
    from src.adapters.agent_runtime._openai_compat_chat import call_openai_compat_chat

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_TOKEN", raising=False)

    ep_local = get_model_routing_profile("local_vllm_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    ep_remote = get_model_routing_profile("hf_inference_v1").resolve(NodeRole.SCENE_CODER_INITIAL)
    decl = ToolDeclaration(
        name="lookup_key",
        description="Look up key",
        parameters={"type": "object", "properties": {"k": {"type": "string"}}},
    )

    # 1. Local vLLM: keyless, tools omit response_format, chat_template_kwargs 400 retry, TOOL_USE.
    seen_reqs: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def _local_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_reqs.append((str(req.url), dict(req.headers), body))
        if len(seen_reqs) == 1:
            return httpx.Response(400, text="Unknown parameter: chat_template_kwargs")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "lookup_key", "arguments": '{"k":"a"}'},
                                },
                                {
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {"name": "lookup_key", "arguments": '{"k":"b"}'},
                                },
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            },
        )

    tr_local = DefaultStudioChatTransport(openai_http_transport=httpx.MockTransport(_local_handler))
    resp = asyncio.run(
        tr_local.chat(
            endpoint=ep_local,
            messages=(ChatMessage(role="user", content="Look up a and b"),),
            tools=(decl,),
            json_mode=True,
            think=False,
        )
    )
    assert resp.stop_reason is StopReason.TOOL_USE
    assert [tc.call_id for tc in resp.tool_calls] == ["call_1", "call_2"]
    assert resp.input_tokens == 120 and resp.output_tokens == 30
    assert seen_reqs[0][0] == "http://127.0.0.1:8000/v1/chat/completions"
    assert "authorization" not in {k.lower() for k in seen_reqs[0][1]}
    assert "response_format" not in seen_reqs[0][2]
    assert seen_reqs[0][2]["tool_choice"] == "auto"
    assert seen_reqs[0][2]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "chat_template_kwargs" not in seen_reqs[1][2]

    # 2. Malformed args, length -> MAX_TOKENS, content_filter -> SAFETY, tool parse 500.
    responses = [
        httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {"id": "c1", "function": {"name": "fn", "arguments": "{bad"}}
                            ]
                        },
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={"choices": [{"finish_reason": "length", "message": {"content": "cut"}}]},
        ),
        httpx.Response(
            200,
            json={"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]},
        ),
        httpx.Response(500, text="Failed to parse tool call invalid arguments JSON"),
    ]
    tr_err = DefaultStudioChatTransport(
        openai_http_transport=httpx.MockTransport(lambda _r: responses.pop(0))
    )
    r_bad_args = asyncio.run(
        tr_err.chat(
            endpoint=ep_local, messages=(ChatMessage(role="user", content="x"),), tools=(decl,)
        )
    )
    r_len = asyncio.run(
        tr_err.chat(endpoint=ep_local, messages=(ChatMessage(role="user", content="x"),))
    )
    r_safe = asyncio.run(
        tr_err.chat(endpoint=ep_local, messages=(ChatMessage(role="user", content="x"),))
    )
    r_500 = asyncio.run(
        tr_err.chat(
            endpoint=ep_local, messages=(ChatMessage(role="user", content="x"),), tools=(decl,)
        )
    )
    assert r_bad_args.stop_reason is StopReason.MALFORMED_TOOL_CALL
    assert r_len.stop_reason is StopReason.MAX_TOKENS
    assert r_safe.stop_reason is StopReason.SAFETY
    assert r_500.stop_reason is StopReason.MALFORMED_TOOL_CALL

    # 3. Multimodal Gate B PNG message + json_mode -> image_url data URI + response_format.
    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    seen_vis: list[dict[str, Any]] = []

    def _vis_handler(req: httpx.Request) -> httpx.Response:
        seen_vis.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '[{"type":"text","text":"ok"}]'},
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
            },
        )

    tr_vis = DefaultStudioChatTransport(openai_http_transport=httpx.MockTransport(_vis_handler))
    r_vis = asyncio.run(
        tr_vis.chat(
            endpoint=ep_local,
            messages=(ChatMessage(role="user", content="Audit", images=(png_bytes,)),),
            json_mode=True,
        )
    )
    assert r_vis.stop_reason is StopReason.END_TURN
    assert seen_vis[0]["response_format"] == {"type": "json_object"}
    content_parts = seen_vis[0]["messages"][0]["content"]
    expected_b64 = base64.b64encode(png_bytes).decode("ascii")
    assert content_parts[1]["image_url"]["url"] == f"data:image/png;base64,{expected_b64}"

    # 4. Remote HF Inference: requires key, sends Bearer, omits chat_template_kwargs, scrubs errors.
    with pytest.raises(StudioError, match="Missing API key"):
        asyncio.run(
            call_openai_compat_chat(
                endpoint=ep_remote,
                messages=(ChatMessage(role="user", content="hi"),),
                http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
                dns_resolver=lambda _h: ("13.225.10.20",),
            )
        )
    # Private DNS IP rejected fail-closed even with valid HF token.
    secret = "hf_super_secret_token_12345"
    with pytest.raises(UrlPolicyError):
        asyncio.run(
            call_openai_compat_chat(
                endpoint=ep_remote,
                messages=(ChatMessage(role="user", content="hi"),),
                api_key=secret,
                http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
                dns_resolver=lambda _h: ("169.254.169.254",),
            )
        )
    # Verify Bearer auth sent, chat_template_kwargs omitted, and secret scrubbed on error.
    hf_seen: list[tuple[dict[str, str], dict[str, Any]]] = []

    def _hf_err_handler(req: httpx.Request) -> httpx.Response:
        hf_seen.append((dict(req.headers), json.loads(req.content.decode("utf-8"))))
        return httpx.Response(401, text=f"Invalid Authorization: Bearer {secret}")

    with pytest.raises(StudioError) as exc_info:
        asyncio.run(
            call_openai_compat_chat(
                endpoint=ep_remote,
                messages=(ChatMessage(role="user", content="hi"),),
                api_key=secret,
                think=False,
                http_transport=httpx.MockTransport(_hf_err_handler),
                dns_resolver=lambda _h: ("13.225.10.20",),
            )
        )
    assert hf_seen[0][0].get("authorization") == f"Bearer {secret}"
    assert "chat_template_kwargs" not in hf_seen[0][1]
    assert secret not in str(exc_info.value)

    # Prevent zero_cost_local endpoint from targeting remote paid hosts (0 HTTP calls).
    remote_override_calls = 0

    def _count_calls(_r: httpx.Request) -> httpx.Response:
        nonlocal remote_override_calls
        remote_override_calls += 1
        return httpx.Response(200, json={})

    with pytest.raises(UrlPolicyError, match="MonthlyBudgetGuard"):
        asyncio.run(
            call_openai_compat_chat(
                endpoint=ep_local,
                messages=(ChatMessage(role="user", content="hi"),),
                base_url_override="https://router.huggingface.co/v1",
                http_transport=httpx.MockTransport(_count_calls),
                dns_resolver=lambda _h: ("13.225.10.20",),
            )
        )
    assert remote_override_calls == 0

    # 3xx redirect fails closed with UrlPolicyError without exposing Location target.
    tr_redir = DefaultStudioChatTransport(
        openai_api_key=secret,
        openai_http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"location": "https://evil.example/steal"})
        ),
    )
    with pytest.raises(UrlPolicyError, match="302") as redir_exc:
        asyncio.run(
            tr_redir.chat(endpoint=ep_remote, messages=(ChatMessage(role="user", content="hi"),))
        )
    assert "evil.example" not in str(redir_exc.value)

    # 5. ADK run_agent_bundle + StudioBudgetLedgerPlugin: $0 local vs paid USD remote.
    bundle_dir = tmp_path / "oai_agent"
    bundle_dir.mkdir()
    (bundle_dir / "config.toml").write_text(
        'name = "oai_probe"\n'
        'role = "VISION_CRITIC_GATE_B"\n'
        'execution_pattern = "single_pass_json"\n'
        "max_llm_calls = 1\n"
        'include_contents = "none"\n'
        "shared_tools = []\n"
        "local_tools = []\n"
        "think = false\n",
        encoding="utf-8",
    )
    (bundle_dir / "prompt.md").write_text("Reply with JSON.", encoding="utf-8")
    bundle = load_agent_bundle(bundle_dir)

    ok_json = httpx.MockTransport(
        lambda _r: httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
            },
        )
    )
    storage = FakeStorage()
    guard = MonthlyBudgetGuard(storage)
    asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="go"),
            endpoint=ep_local,
            transport=DefaultStudioChatTransport(openai_http_transport=ok_json),
            storage=storage,
            budget_guard=guard,
            billing_month="2026-12",
            framework_name="google_adk",
        )
    )
    asyncio.run(
        run_agent_bundle(
            bundle=bundle,
            request=AgentRequest(user_prompt="go"),
            endpoint=ep_remote,
            transport=DefaultStudioChatTransport(
                openai_api_key=secret, openai_http_transport=ok_json
            ),
            storage=storage,
            budget_guard=guard,
            billing_month="2026-12",
            framework_name="google_adk",
        )
    )
    rows = storage.budget_entries
    assert len(rows) == 2
    assert rows[0].provider == "openai_compat" and rows[0].estimated_usd == 0.0
    assert rows[1].provider == "openai_compat" and rows[1].estimated_usd > 0.0


# PR #48 R2: Verify agy_cli argv flag order, structured_output priority, and ADK tool roundtrip.
def test_pr48_agy_cli_argv_structured_output_and_tool_roundtrip(tmp_path: Path) -> None:
    """Verify `shell=False`, flag ordering before `-p`, `structured_output`, and tool loops."""
    from src.adapters.agent_runtime._agy_cli_chat import (
        build_agy_cli_argv,
        call_agy_cli_chat,
    )
    from src.studio.model_routing import ModelTier

    ep = ModelEndpointSpec(
        provider="agy_cli",
        model_name="claude-sonnet-5-5-medium",
        tier=ModelTier.HEAVY_REASONING_VISION,
        zero_cost_local=True,
        timeout_seconds=150.0,
    )
    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    # 1. Exact verified flag order: all options + <N>s timeout precede `-p <prompt>`.
    argv = build_agy_cli_argv(
        agy_bin=str(fake_bin),
        endpoint=ep,
        prompt_text="[LUCIDIA SUBAGENT REQUEST]",
        schema_path=tmp_path / "schema.json",
        allow_fs_read=True,
    )
    assert argv[0] == str(fake_bin)
    assert argv[-2] == "-p" and argv[-1] == "[LUCIDIA SUBAGENT REQUEST]"
    p_idx = argv.index("-p")
    for flag in (
        "--model",
        "--disable-slash-commands",
        "--output-format",
        "--print-timeout",
        "--json-schema",
        "--mode",
    ):
        assert flag in argv and argv.index(flag) < p_idx
    assert argv[argv.index("--print-timeout") + 1] == "150s"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--mode") + 1] == "plan"

    # 2. structured_output beats prepended prose in `response` and preserves token counts.
    captured_calls: list[dict[str, Any]] = []

    class _FakeProc:
        def __init__(self, stdout_obj: dict[str, Any], rc: int = 0) -> None:
            self.returncode = rc
            self._stdout = json.dumps(stdout_obj).encode("utf-8")

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._stdout, b""

        def kill(self) -> None:
            pass

        async def wait(self) -> int:
            return self.returncode

    async def _fake_exec_structured(*args: Any, **kwargs: Any) -> _FakeProc:
        captured_calls.append({"argv": list(args), "cwd": kwargs.get("cwd")})
        return _FakeProc(
            {
                "status": "SUCCESS",
                "response": 'Sure! Here is your JSON:\n{"status":"wrong"}\n',
                "structured_output": {"status": "ok", "beat_count": 4},
                "usage": {"input_tokens": 14000, "output_tokens": 42},
            }
        )

    res = asyncio.run(
        call_agy_cli_chat(
            endpoint=ep,
            messages=(ChatMessage(role="user", content="check"),),
            json_schema={"type": "object", "properties": {"status": {"type": "string"}}},
            agy_bin=str(fake_bin),
            subprocess_exec=_fake_exec_structured,
        )
    )
    assert res.stop_reason is StopReason.END_TURN
    assert json.loads(res.text) == {"status": "ok", "beat_count": 4}
    assert res.input_tokens == 14000 and res.output_tokens == 42
    # Non-image turn must NOT pass `--mode plan` and temp cwd must already be deleted.
    assert "--mode" not in captured_calls[0]["argv"]
    assert not Path(captured_calls[0]["cwd"]).exists()

    # 3. Multi-turn ADK tool roundtrip: tool_calls -> StopReason.TOOL_USE -> final -> END_TURN.
    turn_payloads = iter(
        [
            {
                "status": "SUCCESS",
                "structured_output": {
                    "kind": "tool_calls",
                    "tool_calls": [{"name": "submit_demo", "arguments": {"x": 7}}],
                },
                "usage": {"input_tokens": 1200, "output_tokens": 30},
            },
            {
                "status": "SUCCESS",
                "structured_output": {"kind": "final", "text": "DONE_ALL"},
                "usage": {"input_tokens": 1500, "output_tokens": 20},
            },
        ]
    )

    async def _fake_exec_tools(*args: Any, **kwargs: Any) -> _FakeProc:
        del args, kwargs
        return _FakeProc(next(turn_payloads))

    tool_decl = ToolDeclaration(
        name="submit_demo",
        description="Submit demo result.",
        parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
    )
    t1 = asyncio.run(
        call_agy_cli_chat(
            endpoint=ep,
            messages=(ChatMessage(role="user", content="call tool"),),
            tools=(tool_decl,),
            agy_bin=str(fake_bin),
            subprocess_exec=_fake_exec_tools,
        )
    )
    assert t1.stop_reason is StopReason.TOOL_USE
    assert len(t1.tool_calls) == 1
    assert t1.tool_calls[0].name == "submit_demo" and t1.tool_calls[0].arguments == {"x": 7}

    t2 = asyncio.run(
        call_agy_cli_chat(
            endpoint=ep,
            messages=(
                ChatMessage(role="user", content="call tool"),
                ChatMessage(role="assistant", tool_calls=t1.tool_calls),
                ChatMessage(role="tool", tool_name="submit_demo", content='{"ok": true}'),
            ),
            tools=(tool_decl,),
            agy_bin=str(fake_bin),
            subprocess_exec=_fake_exec_tools,
        )
    )
    assert t2.stop_reason is StopReason.END_TURN and t2.text == "DONE_ALL"

    # 4. Security check: `_agy_cli_chat.py` never references credential/OAuth paths or shell=True.
    mod_src = (Path(__file__).resolve().parent / "_agy_cli_chat.py").read_text(encoding="utf-8")
    for banned in (".gemini", "oauth", "create_subprocess_shell", "shell=True"):
        assert banned not in mod_src.lower()


# PR #48 R3: Verify ephemeral PNG staging/cleanup, timeout kill/reap, and Ollama fallback.
def test_pr48_agy_cli_image_staging_cleanup_timeout_and_ollama_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify staged PNG cleanup on error, timeout kill/reap, and Ollama fallback routing."""
    from src.adapters.agent_runtime._agy_cli_chat import (
        AgyCliUnavailableError,
        call_agy_cli_chat,
    )
    from src.studio.model_routing import ModelTier

    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    fb_ollama = ModelEndpointSpec(
        provider="ollama",
        model_name="gemma4:26b",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=True,
        num_ctx=24576,
    )
    ep = ModelEndpointSpec(
        provider="agy_cli",
        model_name="gemini-4-carbon-medium",
        tier=ModelTier.HEAVY_REASONING_VISION,
        zero_cost_local=True,
        timeout_seconds=1.0,
        fallback=fb_ollama,
    )

    # 1. Staged PNG exists inside isolated temp cwd during call and is cleaned up even on error.
    observed_cwd: list[Path] = []
    observed_png_bytes: list[bytes] = []
    observed_prompt: list[str] = []
    png_sample = b"\x89PNG\r\n\x1a\nFAKEPNG"

    class _ErrProc:
        returncode = 1

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b"quota exceeded: five hour limit reached"

        def kill(self) -> None:
            pass

        async def wait(self) -> int:
            return 1

    async def _fake_exec_img_err(*args: Any, **kwargs: Any) -> _ErrProc:
        cwd_p = Path(str(kwargs["cwd"]))
        observed_cwd.append(cwd_p)
        staged = cwd_p / "input_image_0.png"
        assert staged.is_file()
        observed_png_bytes.append(staged.read_bytes())
        assert "--mode" in args and args[args.index("--mode") + 1] == "plan"
        observed_prompt.append(str(args[-1]))
        return _ErrProc()

    with pytest.raises(AgyCliUnavailableError, match="quota exceeded"):
        asyncio.run(
            call_agy_cli_chat(
                endpoint=ep,
                messages=(ChatMessage(role="user", content="audit sheet", images=(png_sample,)),),
                json_mode=True,
                agy_bin=str(fake_bin),
                subprocess_exec=_fake_exec_img_err,
            )
        )
    assert observed_png_bytes == [png_sample]
    assert "input_image_0.png" in observed_prompt[0]
    assert not observed_cwd[0].exists()

    # 2. Timeout kills and reaps the subprocess cleanly and removes the temp cwd.
    killed = {"kill": 0, "wait": 0}
    timeout_cwd: list[Path] = []

    class _HangProc:
        returncode = -9

        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.sleep(30.0)
            return b"", b""

        def kill(self) -> None:
            killed["kill"] += 1

        async def wait(self) -> int:
            killed["wait"] += 1
            return -9

    async def _fake_exec_hang(*args: Any, **kwargs: Any) -> _HangProc:
        del args
        timeout_cwd.append(Path(str(kwargs["cwd"])))
        return _HangProc()

    ep_fast = ep.model_copy(update={"timeout_seconds": 0.05})

    async def _immediate_timeout(coro: Any, timeout: float) -> Any:
        del timeout
        coro.close()
        raise TimeoutError()

    monkeypatch.setattr(asyncio, "wait_for", _immediate_timeout)
    with pytest.raises(AgyCliUnavailableError, match="timed out"):
        asyncio.run(
            call_agy_cli_chat(
                endpoint=ep_fast,
                messages=(ChatMessage(role="user", content="hi"),),
                agy_bin=str(fake_bin),
                subprocess_exec=_fake_exec_hang,
            )
        )
    monkeypatch.undo()
    assert killed == {"kill": 1, "wait": 1}
    assert not timeout_cwd[0].exists()

    # 3. DefaultStudioChatTransport transparently falls back to local Ollama on quota/auth outage.
    ollama_hits: list[dict[str, Any]] = []

    def _ollama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/chat":
            body = json.loads(req.content.decode("utf-8"))
            ollama_hits.append(body)
            return httpx.Response(
                200,
                json={
                    "message": {"role": "assistant", "content": '{"verdict": "APPROVE"}'},
                    "done_reason": "stop",
                    "prompt_eval_count": 50,
                    "eval_count": 12,
                },
            )
        return httpx.Response(200, json={"done": True})

    transport = DefaultStudioChatTransport(
        ollama_http_transport=httpx.MockTransport(_ollama_handler),
        agy_bin=str(fake_bin),
        agy_subprocess_exec=_fake_exec_img_err,
    )
    fb_res = asyncio.run(
        transport.chat(
            endpoint=ep,
            messages=(ChatMessage(role="user", content="critique", images=(png_sample,)),),
            json_mode=True,
        )
    )
    assert fb_res.stop_reason is StopReason.END_TURN
    assert json.loads(fb_res.text) == {"verdict": "APPROVE"}
    assert len(ollama_hits) == 1 and ollama_hits[0]["model"] == "gemma4:26b"
    # 4. Malformed usage fields coerce safely to 0 and exit-0 error payloads raise unavailable.
    from src.adapters.agent_runtime._agy_cli_chat import _decode_agy_response

    safe_r = _decode_agy_response(
        {
            "status": "SUCCESS",
            "response": "ok",
            "usage": {"input_tokens": "bad", "output_tokens": None},
        },
        has_tools=False,
        json_mode=False,
        has_schema=False,
    )
    assert safe_r.input_tokens == 0 and safe_r.output_tokens == 0
    with pytest.raises(AgyCliUnavailableError, match="quota"):
        _decode_agy_response(
            {"error": "quota exhausted"}, has_tools=False, json_mode=False, has_schema=False
        )


# PR #54 Slice 2: DefaultStudioChatTransport model switch + flush zero self-deadlock under gpu_lock.
def test_pr54_default_chat_transport_ollama_gpu_lock_switch_and_flush(tmp_path: Path) -> None:
    """Verify Ollama model switch and `flush_active_ollama_model()` never self-deadlock."""
    import httpx

    from src.adapters.agent_runtime.transport import ChatMessage, DefaultStudioChatTransport
    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    calls: list[tuple[str, str]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append((req.url.path, str(body.get("model", ""))))
        if req.url.path.endswith("/api/generate"):
            return httpx.Response(200, json={"done": True})
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "ok"}, "done": True},
        )

    rec = GpuLockRecorder()
    lock = GpuResourceLock(tmp_path / "ollama_rt.lock", poll_interval_s=0.005, recorder=rec)
    transport = DefaultStudioChatTransport(
        ollama_http_transport=httpx.MockTransport(_handler),
        gpu_lock=lock,
    )
    ep_a = ModelEndpointSpec(
        provider="ollama",
        model_name="gemma4:26b",
        tier=ModelTier.LITE_FAST,
        zero_cost_local=True,
        base_url="http://127.0.0.1:11434",
    )
    ep_b = ep_a.model_copy(update={"model_name": "qwen3-vl:8b-instruct"})

    async def _run() -> None:
        await transport.chat(endpoint=ep_a, messages=(ChatMessage(role="user", content="hi"),))
        # Model switch calls internal _unload_ollama_model_unlocked while holding gpu_lock.
        await transport.chat(endpoint=ep_b, messages=(ChatMessage(role="user", content="check"),))
        await transport.flush_active_ollama_model()

    asyncio.run(_run())
    assert calls == [
        ("/api/chat", "gemma4:26b"),
        ("/api/generate", "gemma4:26b"),
        ("/api/chat", "qwen3-vl:8b-instruct"),
        ("/api/generate", "qwen3-vl:8b-instruct"),
    ]
    assert [ev.holder for ev in rec.events] == ["ollama_llm", "ollama_llm", "ollama_llm"]


# Verify call_agy_cli_chat retries a single transient rc=3 print timeout and succeeds.
def test_pr54_agy_cli_retries_transient_rc3_print_timeout(tmp_path: Path) -> None:
    """Confirm transient `agy` exit code 3 print timeout retries once cleanly."""
    from src.adapters.agent_runtime._agy_cli_chat import call_agy_cli_chat
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    ep = ModelEndpointSpec(
        provider="agy_cli",
        model_name="gemini-4-carbon-medium",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=True,
        timeout_seconds=120.0,
    )
    calls = 0

    class _RcProc:
        def __init__(self, rc: int, out: bytes, err: bytes) -> None:
            self.returncode = rc
            self._out = out
            self._err = err
            self.pid = 99999

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._out, self._err

    async def _flaky_exec(*args: Any, **kwargs: Any) -> _RcProc:
        nonlocal calls
        del args, kwargs
        calls += 1
        if calls == 1:
            return _RcProc(3, b"", b"print timeout after 2m0s")
        return _RcProc(
            0, json.dumps({"status": "SUCCESS", "response": '{"ok":true}'}).encode(), b""
        )

    resp = asyncio.run(
        call_agy_cli_chat(
            endpoint=ep,
            messages=(ChatMessage(role="user", content="plan"),),
            json_mode=True,
            agy_bin=str(fake_bin),
            subprocess_exec=_flaky_exec,
        )
    )
    assert calls == 2
    assert resp.text == '{"ok":true}'


# Verify serialize_cli=True prevents overlapping live agy subprocesses on the same loop.
def test_pr54_agy_cli_serialize_cli_prevents_concurrent_overlap(tmp_path: Path) -> None:
    """Confirm two concurrent `call_agy_cli_chat(serialize_cli=True)` calls serialize."""
    from src.adapters.agent_runtime._agy_cli_chat import call_agy_cli_chat
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    ep = ModelEndpointSpec(
        provider="agy_cli",
        model_name="gemini-4-carbon-medium",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=True,
        timeout_seconds=120.0,
    )
    active, peak = 0, 0

    class _SlowProc:
        def __init__(self) -> None:
            self.returncode = 0
            self.pid = 99998

        async def communicate(self) -> tuple[bytes, bytes]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.04)
                return json.dumps({"status": "SUCCESS", "response": '{"ok":1}'}).encode(), b""
            finally:
                active -= 1

    async def _slow_exec(*args: Any, **kwargs: Any) -> _SlowProc:
        del args, kwargs
        return _SlowProc()

    async def _run_pair() -> None:
        await asyncio.gather(
            call_agy_cli_chat(
                endpoint=ep,
                messages=(ChatMessage(role="user", content="a"),),
                json_mode=True,
                agy_bin=str(fake_bin),
                subprocess_exec=_slow_exec,
                serialize_cli=True,
            ),
            call_agy_cli_chat(
                endpoint=ep,
                messages=(ChatMessage(role="user", content="b"),),
                json_mode=True,
                agy_bin=str(fake_bin),
                subprocess_exec=_slow_exec,
                serialize_cli=True,
            ),
        )

    asyncio.run(_run_pair())
    assert peak == 1


# Verify flush_active_ollama_model skips GPU lock when no Ollama model was ever loaded.
def test_pr54_flush_active_ollama_model_skips_gpu_lock_when_idle(tmp_path: Path) -> None:
    """Confirm pure agy runs with `_last_ollama_target is None` never acquire `gpu_lock`."""
    from src.adapters.agent_runtime.transport import DefaultStudioChatTransport
    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock

    rec = GpuLockRecorder()
    lock = GpuResourceLock(tmp_path / "idle.lock", recorder=rec)
    transport = DefaultStudioChatTransport(gpu_lock=lock)
    asyncio.run(transport.flush_active_ollama_model())
    assert len(rec.events) == 0
