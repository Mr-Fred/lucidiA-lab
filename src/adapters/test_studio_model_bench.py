"""Hermetic tests for `studio-bench` local model comparison harness."""

from __future__ import annotations

import asyncio
import re
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

import lucidia_tool
from src.adapters.agent_runtime import (
    ChatMessage,
    ChatResponse,
    StopReason,
    ToolCallRequest,
    ToolDeclaration,
)
from src.adapters.studio_cli_runner import build_smoke_brief
from src.adapters.studio_model_bench import BenchRow, bench_summary, run_model_bench
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec

# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

_TOKEN_RE = re.compile(r"\bX\d{4}X\b")
_CLEAN_SCENE = (
    "from __future__ import annotations\n"
    "from manim import Scene, Text\n\n"
    "class BenchScene(Scene):\n"
    "    def construct(self) -> None:\n"
    "        self.add(Text('ok'))\n"
)


# Guard real network sockets while permitting asyncio event-loop self-pipes.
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
                raise AssertionError("Non-loopback socketpair is forbidden.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-AF_UNIX socketpair is forbidden.")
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
            raise AssertionError("Real socket creation is forbidden.")

    def _blocked_connect(self: socket.socket, address: Any) -> None:
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup.

        Args:
            self: Socket instance on which `connect` was invoked.
            address: Target address tuple or filesystem socket path.

        Raises:
            AssertionError: On any non-loopback or non-self-pipe connect attempt.
        """
        # Allow loopback self-pipe connects on Windows; block all external targets.
        if (
            sys.platform == "win32"
            and in_self_pipe
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in {"127.0.0.1", "::1"}
        ):
            _ORIG_CONNECT(self, address)
            return
        raise AssertionError("Real socket connect is forbidden.")

    # Patch socket.socket.connect on _ORIG_SOCKET before swapping socket.socket itself.
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _blocked_connect)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)


# Exercise multi-model sweep, summary aggregation, Ollama-only guard, and CLI flags.
def test_run_model_bench_summary_provider_guard_and_cli() -> None:
    """Verify per-model bench metrics, stage skipping on failure, provider guard, and CLI."""
    seen_models: list[str] = []

    class _BenchTransport:
        """Scripted multi-model role router succeeding on 'good' and failing on 'bad'."""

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
            """Return valid tool/code responses for `'good'` and prose for `'bad'`."""
            del json_mode, think, thinking_token_budget
            seen_models.append(endpoint.model_name)
            names = {t.name for t in tools}
            user_txt = next(m.content for m in messages if m.role == "user")
            # Route 'bad' straight to plain-text failure while 'good' completes all 3 stages.
            if endpoint.model_name == "bad":
                return ChatResponse(text="No tool call.", stop_reason=StopReason.END_TURN)
            if "submit_blueprint" in names:
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "bp1",
                            "submit_blueprint",
                            {
                                "scene_id": "bench-scene",
                                "target_duration_seconds": 8.0,
                                "beats": [
                                    {
                                        "beat_id": "b1_intro_hook",
                                        "string_keys": ["beat.1"],
                                        "visual_intent": "Ollama and KV-Cache",
                                        "visual_archetype": "cards",
                                        "camera_action": "focus_zoom",
                                    }
                                ],
                            },
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                    input_tokens=40,
                    output_tokens=20,
                )
            if "submit_localized_pack" in names:
                # Echo masked X1000X placeholders cleanly back to translator tools.
                tokens = " ".join(sorted(set(_TOKEN_RE.findall(user_txt))))
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "loc1",
                            "submit_localized_pack",
                            {
                                "strings": {"beat.1": f"Title {tokens}"},
                                "narration_beats": {"b1_intro_hook": f"Explain {tokens}"},
                                "title": f"Guide {tokens}",
                                "description": f"Note {tokens}",
                                "hashtags": ["#LucidiaLab"],
                                "phonetic_glossary": [],
                            },
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                    input_tokens=30,
                    output_tokens=15,
                )
            if "escalate_to_human" in names and "request_clarification" not in names:
                return ChatResponse(
                    text=f"```python\n{_CLEAN_SCENE}```",
                    stop_reason=StopReason.END_TURN,
                    input_tokens=50,
                    output_tokens=25,
                )
            raise AssertionError(f"Unexpected tool names: {names}")

    brief = build_smoke_brief(["en-US"])
    rows: list[BenchRow] = asyncio.run(
        run_model_bench(
            models=["good", "bad"],
            briefs=[brief],
            profile_id="local_ollama_gpu_v1",
            transport=_BenchTransport(),
        )
    )
    # Confirm 'good' completed 3 stages while 'bad' failed at blueprint and skipped downstream.
    assert [r.stage for r in rows if r.model == "good"] == ["blueprint", "translate", "scene"]
    assert all(r.ok for r in rows if r.model == "good")
    assert [(r.stage, r.ok) for r in rows if r.model == "bad"] == [("blueprint", False)]
    assert "good" in seen_models and "bad" in seen_models

    # Confirm 'good' achieved 100% E2E and first-call coding while 'bad' failed at blueprint.
    summary = bench_summary(rows)
    assert summary["good"]["e2e_success_rate"] == 1.0
    assert summary["good"]["scene_first_call_rate"] == 1.0
    assert summary["bad"]["e2e_success_rate"] == 0.0

    # Confirm non-Ollama profiles fail closed before issuing any transport calls.
    with pytest.raises(StudioError, match="local Ollama"):
        asyncio.run(
            run_model_bench(
                models=["good"],
                briefs=[brief],
                profile_id="cloud_gemini_v1",
                transport=_BenchTransport(),
            )
        )

    # Verify lucidia_tool CLI parser wires studio-bench flags cleanly.
    parsed = lucidia_tool.build_parser().parse_args(["studio-bench", "--models", "a,b"])
    assert parsed.command == "studio-bench" and parsed.limit == 10
    assert parsed.models == "a,b"
    assert Path("data/studio/bench.jsonl").name == "bench.jsonl"


# Verify run_model_bench unloads prior model once per distinct transition only.
def test_run_model_bench_unloads_previous_model_once_per_transition() -> None:
    """Verify unload_ollama_model runs once on model-a -> model-b and skips duplicate tags."""
    unloaded: list[tuple[str, str]] = []

    class _UnloadAwareTransport:
        """Fake transport failing fast per blueprint while recording unload invocations."""

        async def unload_ollama_model(self, model_name: str, *, base_url: str = "") -> None:
            """Record each requested Ollama model unload and base URL."""
            unloaded.append((model_name, base_url))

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
            """Return plain prose so each model completes in one fast blueprint attempt."""
            del endpoint, messages, tools, json_mode, think, thinking_token_budget
            return ChatResponse(text="No tool call.", stop_reason=StopReason.END_TURN)

    brief = build_smoke_brief(["en-US"])
    rows = asyncio.run(
        run_model_bench(
            models=["model-a", "model-a", "model-b", "model-b"],
            briefs=[brief],
            profile_id="local_ollama_gpu_v1",
            transport=_UnloadAwareTransport(),
        )
    )
    assert len(rows) == 4
    # Exactly one unload must occur between consecutive distinct tags model-a -> model-b.
    assert len(unloaded) == 1
    assert unloaded[0][0] == "model-a"
    assert unloaded[0][1].startswith("http://")


# Verify run_studio_bench flushes the final active Ollama model on CLI exit.
def test_run_studio_bench_flushes_active_model_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `run_studio_bench` calls `flush_active_ollama_model()` once in `finally`."""
    import src.adapters.studio_model_bench as smb

    flushed: list[str] = []

    class _FakeBenchTransport:
        """Fake transport recording `flush_active_ollama_model()` on exit."""

        def __init__(self, **_kwargs: Any) -> None:
            """Accept optional transport kwargs forwarded by `run_studio_bench`."""

        async def flush_active_ollama_model(self) -> None:
            """Record exit VRAM flush invocation."""
            flushed.append("flushed")

        async def chat(
            self,
            *,
            endpoint: ModelEndpointSpec,
            messages: Sequence[ChatMessage],
            tools: Sequence[ToolDeclaration] = (),
            json_mode: bool = False,
            think: bool | None = None,
        ) -> ChatResponse:
            """Return prose so the single bench model exits cleanly."""
            del endpoint, messages, tools, json_mode, think
            return ChatResponse(text="No tool call.", stop_reason=StopReason.END_TURN)

    monkeypatch.setattr(smb, "DefaultStudioChatTransport", _FakeBenchTransport)
    args = lucidia_tool.build_parser().parse_args(
        [
            "studio-bench",
            "--models",
            "model-final",
            "--briefs-dir",
            str(tmp_path / "no_briefs"),
            "--out",
            str(tmp_path / "bench.jsonl"),
        ]
    )
    asyncio.run(smb.run_studio_bench(args, repo=None))  # type: ignore[arg-type]
    assert flushed == ["flushed"]


# Verify run_model_bench accepts local_vllm_v1 (no Ollama unload) and rejects paid hf_inference_v1.
def test_run_model_bench_local_vllm_allowed_and_paid_hf_rejected() -> None:
    """Allow zero-cost `local_vllm_v1` without Ollama unload; reject paid `hf_inference_v1`."""
    unloaded: list[str] = []

    class _VllmBenchTransport:
        async def unload_ollama_model(self, model_name: str, *, base_url: str = "") -> None:
            del base_url
            unloaded.append(model_name)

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
            del messages, tools, json_mode, think, thinking_token_budget
            assert endpoint.provider == "openai_compat"
            return ChatResponse(text="No tool call.", stop_reason=StopReason.END_TURN)

    # Run local vLLM benchmark sweep and confirm Ollama unload hook is never invoked.
    brief = build_smoke_brief(["en-US"])
    rows = asyncio.run(
        run_model_bench(
            models=["m-a", "m-b"],
            briefs=[brief],
            profile_id="local_vllm_v1",
            transport=_VllmBenchTransport(),
        )
    )
    assert len(rows) == 2
    assert unloaded == []

    # Reject remote paid HF Inference profiles fail-closed before calling transport.
    with pytest.raises(StudioError, match="local Ollama"):
        asyncio.run(
            run_model_bench(
                models=["m-a"],
                briefs=[brief],
                profile_id="hf_inference_v1",
                transport=_VllmBenchTransport(),
            )
        )

    # Reject zero_cost_local vLLM profile overriding base URL to a remote paid host.
    import httpx

    from src.adapters.agent_runtime import DefaultStudioChatTransport

    http_calls = 0

    def _forbid_http(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={})

    remote_tr = DefaultStudioChatTransport(
        openai_base_url="https://router.huggingface.co/v1",
        openai_http_transport=httpx.MockTransport(_forbid_http),
    )
    bad_rows = asyncio.run(
        run_model_bench(
            models=["m-a"],
            briefs=[brief],
            profile_id="local_vllm_v1",
            transport=remote_tr,
        )
    )
    assert http_calls == 0
    assert len(bad_rows) == 1 and bad_rows[0].ok is False
    assert "zero_cost_local" in bad_rows[0].error or "MonthlyBudgetGuard" in bad_rows[0].error
