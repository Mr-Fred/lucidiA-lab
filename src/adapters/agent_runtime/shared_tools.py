"""Shared framework-agnostic terminal tools (`request_clarification`, `escalate_to_human`).

Registered once in `ToolRegistry` and bound declaratively across independent
agents via `config.toml` (`shared_tools = [...]`) with zero cross-agent imports.
"""

from __future__ import annotations

from typing import Any

from src.adapters.agent_runtime.tool_registry import (
    ToolRegistry,
    ToolSpec,
    graceful_tool_error,
)


# Shared terminal tool: pause for missing brief/context answers from a human reviewer.
def request_clarification(questions: list[str], blocking_reason: str) -> dict[str, Any]:
    """Request missing clarifications from a human reviewer and terminate the loop.

    Args:
        questions: Non-empty list of concrete questions blocking task completion.
        blocking_reason: Short summary explaining why the agent cannot guess safely.

    Returns:
        Structured confirmation dict (`ok=True`, `terminal="clarification"`) or
        Graceful Tool Failure JSON (`ok=False`) when inputs are blank.
    """
    # Require at least one concrete question and a blocking reason before pausing.
    cleaned_qs = [q.strip() for q in questions if q.strip()]
    if not cleaned_qs:
        return graceful_tool_error(
            "ClarificationValidationError",
            ["questions must contain at least one non-empty question."],
            ["Provide 1-3 concrete questions for the human reviewer."],
        )
    if not blocking_reason.strip():
        return graceful_tool_error(
            "ClarificationValidationError",
            ["blocking_reason must not be blank."],
            ["Summarize what information is missing before asking."],
        )
    return {
        "ok": True,
        "terminal": "clarification",
        "questions": cleaned_qs,
        "blocking_reason": blocking_reason.strip(),
    }


# Shared terminal tool: escalate after exhausting bounded repairs or unrecoverable blocks.
def escalate_to_human(reason: str, attempted_fixes: list[str]) -> dict[str, Any]:
    """Escalate an unrecoverable failure to a human operator with attempted fixes.

    Args:
        reason: Concise explanation of why the task is blocked.
        attempted_fixes: List of repair steps already attempted.

    Returns:
        Structured confirmation dict (`ok=True`, `terminal="escalation"`) or
        Graceful Tool Failure JSON (`ok=False`) when `reason` is blank.
    """
    # Reject empty escalation reasons cleanly with actionable fix hints.
    if not reason.strip():
        return graceful_tool_error(
            "EscalationValidationError",
            ["reason must not be blank."],
            ["Describe the root cause blocking completion."],
        )
    # Guard against models passing a bare string instead of a list of attempted fixes.
    if isinstance(attempted_fixes, str):
        stripped = attempted_fixes.strip()
        cleaned_fixes = [stripped] if stripped else []
    else:
        cleaned_fixes = [str(f).strip() for f in attempted_fixes if str(f).strip()]
    return {
        "ok": True,
        "terminal": "escalation",
        "reason": reason.strip(),
        "attempted_fixes": cleaned_fixes,
    }


# Build the default shared tool registry pre-populated with terminal HITL tools.
def build_default_shared_tool_registry() -> ToolRegistry:
    """Create a `ToolRegistry` containing default shared HITL terminal tools.

    Returns:
        Populated `ToolRegistry` registering `request_clarification` and
        `escalate_to_human` with `is_terminal=True`.
    """
    registry = ToolRegistry()
    # Register shared terminal tools so any tool_loop agent can bind them via config.toml.
    registry.register(
        ToolSpec(
            name="request_clarification",
            description=(
                "Ask the human reviewer concrete clarifying questions when source context "
                "is ambiguous or incomplete, stopping the current run."
            ),
            handler=request_clarification,
            is_terminal=True,
        )
    )
    registry.register(
        ToolSpec(
            name="escalate_to_human",
            description=(
                "Escalate to a human operator with root cause and attempted fixes when "
                "bounded repairs cannot succeed."
            ),
            handler=escalate_to_human,
            is_terminal=True,
        )
    )
    return registry


__all__ = [
    "build_default_shared_tool_registry",
    "escalate_to_human",
    "request_clarification",
]
