"""Quarantined ADK `2.16.1` `AgentFrameworkBackend` implementation."""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass, field
from typing import Any

from google.adk.agents import LlmAgent, RunConfig
from google.adk.plugins import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.skills import load_skills_from_dir
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.skill_toolset import SkillToolset
from google.genai import types

from src.adapters.agent_runtime.backends.google_adk.base_llm import StudioAdkBaseLlm
from src.adapters.agent_runtime.backends.google_adk.plugins import (
    SkillResourceGuardPlugin,
    StudioBudgetLedgerPlugin,
    TerminalToolPlugin,
    build_retry_plugins,
)
from src.adapters.agent_runtime.spec import AgentBundle, AgentExecutionResult, AgentRequest
from src.adapters.agent_runtime.tool_registry import ToolSpec, wrap_graceful_tool
from src.adapters.agent_runtime.transport import DefaultStudioChatTransport, StudioChatTransport
from src.curation.exceptions import BudgetExceededError
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec


# Mutable per-execution counters populated by FunctionTool wrappers.
@dataclass
class _RunTracker:
    """Mutable per-invocation metrics collected across tool callbacks."""

    tool_calls_count: int = 0
    clarification_questions: tuple[str, ...] = ()
    escalated_reason: str | None = None
    terminal_hit: bool = False
    terminal_payload: dict[str, Any] = field(default_factory=dict)


# Unwrap ADK plugin RuntimeError wrappers to recover BudgetExceededError or StudioError.
def _unwrap_domain_error(err: BaseException) -> BaseException | None:
    """Walk `__cause__`/`__context__` chain to recover `BudgetExceededError` or `StudioError`."""
    seen: set[int] = set()
    curr: BaseException | None = err
    while curr is not None and id(curr) not in seen:
        seen.add(id(curr))
        if isinstance(curr, (BudgetExceededError, StudioError)):
            return curr
        curr = curr.__cause__ or curr.__context__
    return None


# Adapt framework-agnostic ToolSpec into ADK FunctionTool with terminal tracking.
def _adapt_function_tool(spec: ToolSpec, tracker: _RunTracker) -> FunctionTool:
    """Wrap a framework-agnostic `ToolSpec` into an ADK `FunctionTool`."""
    safe_handler = wrap_graceful_tool(spec.handler)

    @functools.wraps(spec.handler)
    def _adk_tool(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """Invoke wrapped handler, count tool calls, and capture terminal choices."""
        tracker.tool_calls_count += 1
        result = safe_handler(*args, **kwargs)
        if spec.is_terminal and result.get("ok") is True:
            tracker.terminal_hit = True
            tracker.terminal_payload = dict(result)
            if result.get("terminal") == "clarification":
                tracker.clarification_questions = tuple(str(q) for q in result.get("questions", ()))
            elif result.get("terminal") == "escalation":
                tracker.escalated_reason = str(result.get("reason") or "")
        return result

    # Override lambda/wrapped metadata so ADK advertises ToolSpec's canonical name and doc.
    _adk_tool.__name__ = spec.name
    _adk_tool.__qualname__ = spec.name
    _adk_tool.__doc__ = spec.description
    return FunctionTool(_adk_tool)


# Concatenate text parts emitted on ADK's terminal response event.
def _extract_final_text(event: Any) -> str:
    """Extract concatenated text parts from a terminal ADK `Event`."""
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) or []
    return "".join(str(p.text) for p in parts if getattr(p, "text", None))


# ADK 2.16.1 backend executing declarative `AgentBundle`s inside `Runner`.
class GoogleAdkBackend:
    """Quarantined `AgentFrameworkBackend` powered by Google ADK `2.16.1`."""

    async def execute(
        self,
        *,
        bundle: AgentBundle,
        request: AgentRequest,
        resolved_tools: tuple[ToolSpec, ...],
        endpoint: ModelEndpointSpec,
        transport: StudioChatTransport | None = None,
        storage: StoragePort | None = None,
        budget_guard: StudioBudgetGuardPort | None = None,
        billing_month: str = "",
        allow_soft_override: bool = False,
    ) -> AgentExecutionResult:
        """Execute `bundle` via ADK `LlmAgent`, `SkillToolset`, `Runner`, and plugins.

        Args:
            bundle: Validated `AgentBundle` defining prompt, limits, and skills.
            request: Runtime `AgentRequest` carrying user prompt and optional PNG bytes.
            resolved_tools: Authorized shared and local `ToolSpec`s.
            endpoint: Resolved `ModelEndpointSpec`.
            transport: Optional `StudioChatTransport` override for tests.
            storage: Optional `StoragePort` for per-turn ledger recording.
            budget_guard: Optional `StudioBudgetGuardPort` enforced before paid turns.
            billing_month: `YYYY-MM` billing period identifier.
            allow_soft_override: Permit paid turns above soft stop up to hard cap.

        Returns:
            Normalized `AgentExecutionResult`.

        Raises:
            BudgetExceededError: If a paid turn exceeds budget limits.
            StudioError: If execution, skill loading, JSON parsing, or limits fail.
        """
        # Bind wrapped FunctionTools and optional progressive Agent Skills toolset.
        tracker = _RunTracker()
        adk_tools: list[Any] = [_adapt_function_tool(spec, tracker) for spec in resolved_tools]
        if bundle.skills_dir is not None and bundle.config.execution_pattern == "tool_loop":
            # Load progressive Agent Skills from bundle skills directory via ADK 2.16.1.
            skills = load_skills_from_dir(bundle.skills_dir)
            if not skills:
                raise StudioError(f"No valid skills found under {bundle.skills_dir}")
            adk_tools.append(SkillToolset(skills=skills))

        # Build ephemeral LlmAgent with strict include_contents and RunConfig max_llm_calls.
        single_pass = bundle.config.execution_pattern == "single_pass_json"
        base_llm = StudioAdkBaseLlm(
            model=endpoint.model_name,
            transport=transport or DefaultStudioChatTransport(),
            endpoint=endpoint,
            json_mode=single_pass and not adk_tools,
            think=bundle.config.think,
            thinking_token_budget=bundle.config.thinking_token_budget,
        )
        agent = LlmAgent(
            name=bundle.config.name,
            model=base_llm,
            instruction=bundle.prompt,
            tools=adk_tools,
            include_contents=bundle.config.include_contents,
        )
        terminal_names = frozenset(spec.name for spec in resolved_tools if spec.is_terminal)
        plugins: list[BasePlugin] = [
            StudioBudgetLedgerPlugin(
                endpoint=endpoint,
                storage=storage,
                budget_guard=budget_guard,
                billing_month=billing_month,
                allow_soft_override=allow_soft_override,
                agent_name=bundle.config.name,
            ),
            TerminalToolPlugin(terminal_names),
            # Text-only agents (no submit_* local tools) force plain code after skill loops.
            SkillResourceGuardPlugin(text_only_completion=not bool(request.local_tools)),
            *build_retry_plugins(),
        ]
        user_parts: list[types.Part] = [types.Part(text=request.user_prompt)]
        if request.image_png_bytes is not None:
            user_parts.append(
                types.Part.from_bytes(data=request.image_png_bytes, mime_type="image/png")
            )
        user_msg = types.Content(role="user", parts=user_parts)
        run_cfg = RunConfig(max_llm_calls=bundle.config.max_llm_calls)
        state_delta = dict(request.session_state) if request.session_state else None

        final_text = ""
        try:
            async with Runner(
                agent=agent,
                app_name="lucidia_agent_runtime",
                session_service=InMemorySessionService(),
                plugins=plugins,
                auto_create_session=True,
            ) as runner:
                async for ev in runner.run_async(
                    user_id="studio_runtime",
                    session_id=f"{bundle.config.name}_run",
                    new_message=user_msg,
                    state_delta=state_delta,
                    run_config=run_cfg,
                ):
                    if ev.is_final_response():
                        final_text = _extract_final_text(ev) or final_text
        except Exception as err:
            # Unwrap ADK plugin RuntimeError wrappers to preserve domain exceptions intact.
            if (domain_err := _unwrap_domain_error(err)) is not None:
                raise domain_err from err
            raise StudioError(
                f"ADK backend execution failed for {bundle.config.name!r}: {err}"
            ) from err

        # Serialize terminal tool payload when skip_summarization ends with empty text.
        if tracker.terminal_hit and not final_text:
            final_text = json.dumps(tracker.terminal_payload, ensure_ascii=False, sort_keys=True)

        # Parse and validate JSON object strictly for single_pass_json agents.
        structured_output: dict[str, Any] | None = None
        if single_pass and not tracker.terminal_hit:
            try:
                parsed = json.loads(final_text)
            except json.JSONDecodeError as err:
                raise StudioError(
                    f"single_pass_json agent {bundle.config.name!r} returned invalid JSON: {err}"
                ) from err
            if not isinstance(parsed, dict):
                raise StudioError(
                    f"single_pass_json agent {bundle.config.name!r} output must be a JSON object."
                )
            structured_output = parsed
        if tracker.terminal_hit:
            # Expose validated terminal tool output directly in structured_output.
            structured_output = dict(tracker.terminal_payload)

        return AgentExecutionResult(
            final_text=final_text,
            structured_output=structured_output,
            clarification_questions=tracker.clarification_questions,
            escalated_reason=tracker.escalated_reason,
            tool_calls_count=tracker.tool_calls_count,
            llm_turns=base_llm.turns,
            stop_reason="terminal_tool" if tracker.terminal_hit else "end_turn",
        )


__all__ = ["GoogleAdkBackend"]
