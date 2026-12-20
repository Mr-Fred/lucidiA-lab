"""Shared Layer 2 agent execution kernel (`src.adapters.agents`).

Provides framework-agnostic `AgentRunContext`, single-call `run_slice()` runner
bridge, terminal control exception mapping (`raise_on_control`), and typed
submission extraction without importing `google.adk`, `google.genai`, or any
specialist sibling agent package.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.adapters.agent_runtime import (
    AgentBundle,
    AgentExecutionResult,
    AgentRequest,
    FrameworkBackendRegistry,
    StudioChatTransport,
    ToolRegistry,
    run_agent_bundle,
)
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio.exceptions import ClarificationRequestedError, HumanEscalationError
from src.studio.model_routing import ModelEndpointSpec


# Shared immutable runtime dependency context injected into specialist slices.
@dataclass(frozen=True)
class AgentRunContext:
    """Framework-agnostic execution dependencies for one specialist agent slice."""

    transport: StudioChatTransport | None = None
    storage: StoragePort | None = None
    budget_guard: StudioBudgetGuardPort | None = None
    billing_month: str = ""
    allow_soft_override: bool = False
    framework_name: str | None = None
    backend_registry: FrameworkBackendRegistry | None = None
    tool_registry: ToolRegistry | None = None


# Delegate slice execution to Layer 1 runtime using configured framework and context.
async def run_slice(
    bundle: AgentBundle,
    request: AgentRequest,
    endpoint: ModelEndpointSpec,
    ctx: AgentRunContext,
) -> AgentExecutionResult:
    """Run a validated `AgentBundle` via Layer 1 `run_agent_bundle`.

    Args:
        bundle: Declarative agent package loaded from `config.toml` and `prompt.md`.
        request: Invocation input payload and local `ToolSpec` tuple.
        endpoint: Resolved `ModelEndpointSpec` for this role.
        ctx: Runtime dependency bundle specifying transport, ledger, and backend.

    Returns:
        Normalized `AgentExecutionResult` produced by the active framework backend.
    """
    return await run_agent_bundle(
        bundle=bundle,
        request=request,
        endpoint=endpoint,
        tool_registry=ctx.tool_registry,
        backend_registry=ctx.backend_registry,
        framework_name=ctx.framework_name,
        transport=ctx.transport,
        storage=ctx.storage,
        budget_guard=ctx.budget_guard,
        billing_month=ctx.billing_month,
        allow_soft_override=ctx.allow_soft_override,
    )


# Translate terminal HITL control tools into pure Studio graph exceptions.
def raise_on_control(res: AgentExecutionResult) -> None:
    """Raise pure Studio HITL exceptions when a terminal control tool terminated `res`.

    Args:
        res: Normalized `AgentExecutionResult` returned by `run_slice()`.

    Raises:
        ClarificationRequestedError: If `request_clarification` ended execution.
        HumanEscalationError: If `escalate_to_human` ended execution.
    """
    payload = res.structured_output or {}
    if res.clarification_questions:
        reason = str(payload.get("blocking_reason", ""))
        raise ClarificationRequestedError(res.clarification_questions, reason)
    if res.escalated_reason is not None:
        raw_fixes = payload.get("attempted_fixes", ())
        # Wrap bare string attempted_fixes cleanly instead of dropping or splitting chars.
        if isinstance(raw_fixes, str):
            cleaned_fix = raw_fixes.strip()
            fixes: tuple[str, ...] = (cleaned_fix,) if cleaned_fix else ()
        elif isinstance(raw_fixes, (list, tuple)):
            fixes = tuple(str(x) for x in raw_fixes)
        else:
            fixes = ()
        raise HumanEscalationError(res.escalated_reason, fixes)


# Extract a submitted JSON object from terminal tool structured_output.
def submission_payload(res: AgentExecutionResult, key: str) -> Any:
    """Return `res.structured_output[key]` when present, else `None`.

    Args:
        res: Completed `AgentExecutionResult`.
        key: Submission field name written by the terminal submission tool.

    Returns:
        Extracted submission payload or `None` if absent.
    """
    return (res.structured_output or {}).get(key)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "AgentRunContext",
    "raise_on_control",
    "run_slice",
    "submission_payload",
]
