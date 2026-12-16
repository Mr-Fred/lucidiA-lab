"""Framework-agnostic tool registry and graceful failure helpers.

Defines `ToolSpec`, `ToolRegistry`, and Graceful Tool Failure JSON adapters
with zero dependencies on `google.adk` or any LLM vendor SDK.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from src.studio.exceptions import StudioError


# Immutable framework-agnostic tool descriptor wrapping a pure Python handler.
@dataclass(frozen=True)
class ToolSpec:
    """Framework-agnostic tool descriptor and metadata."""

    name: str
    description: str
    handler: Callable[..., dict[str, Any]]
    is_terminal: bool = False
    allowed_agents: frozenset[str] | None = None

    def __post_init__(self) -> None:
        """Validate tool identifier and description at construction.

        Raises:
            ValueError: If `name` is not a valid Python identifier or description is blank.
        """
        # Tool names must be valid Python identifiers so LLM schemas bind cleanly.
        if not self.name.isidentifier():
            raise ValueError(f"ToolSpec.name must be a valid Python identifier: {self.name!r}")
        if not self.description.strip():
            raise ValueError(f"ToolSpec.description must not be blank for {self.name!r}")


# Structured failure envelope returned to LLMs instead of crashing tool loops.
def graceful_tool_error(
    error_type: str,
    issues: Sequence[str],
    fix_hints: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a Graceful Tool Failure JSON payload (`{"ok": False, ...}`).

    Args:
        error_type: Machine-readable error category name.
        issues: Non-empty diagnostic strings describing validation failures.
        fix_hints: Optional actionable repair hints for the model.

    Returns:
        JSON-serializable failure dictionary for tool-loop self-correction.
    """
    return {
        "ok": False,
        "error_type": error_type,
        "issues": [str(issue) for issue in issues],
        "fix_hints": [str(hint) for hint in fix_hints],
    }


# Wrap pure handlers so declared domain exceptions return structured failure JSON.
def wrap_graceful_tool(
    handler: Callable[..., dict[str, Any]],
    *,
    catch: tuple[type[Exception], ...] = (ValueError, StudioError),
) -> Callable[..., dict[str, Any]]:
    """Wrap `handler` to map domain exceptions into `graceful_tool_error()` JSON.

    Args:
        handler: Pure Python tool callable returning a JSON-serializable dict.
        catch: Explicit domain exception classes converted into failure payloads.

    Returns:
        Signature-preserving synchronous wrapper around `handler`.
    """

    @functools.wraps(handler)
    def _wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """Invoke `handler` and convert expected domain exceptions to failure JSON."""
        try:
            return handler(*args, **kwargs)
        except catch as err:
            # Never swallow non-domain exceptions; only convert declared validation errors.
            return graceful_tool_error(type(err).__name__, [str(err)])

    return _wrapped


# Central registry enforcing unique names and optional per-agent access policies.
class ToolRegistry:
    """Registry of shared framework-agnostic tools with per-agent allowlists."""

    def __init__(self) -> None:
        """Initialize an empty `ToolRegistry`."""
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        """Register a `ToolSpec`, rejecting duplicate tool names fail-closed.

        Args:
            spec: Immutable `ToolSpec` to register.

        Raises:
            StudioError: If a tool with `spec.name` is already registered.
        """
        if spec.name in self._tools:
            raise StudioError(f"Duplicate tool registration: {spec.name!r}")
        self._tools[spec.name] = spec

    def resolve(self, names: Sequence[str], *, agent_name: str) -> tuple[ToolSpec, ...]:
        """Resolve declared tool names for `agent_name`, enforcing `allowed_agents`.

        Args:
            names: Ordered tool names declared by an agent bundle.
            agent_name: Target agent identifier checked against `allowed_agents`.

        Returns:
            Ordered tuple of authorized `ToolSpec` objects.

        Raises:
            StudioError: If any name is unregistered or disallowed for `agent_name`.
        """
        resolved: list[ToolSpec] = []
        # Preserve caller-declared order while checking existence and policy per tool.
        for name in names:
            spec = self._tools.get(name)
            if spec is None:
                raise StudioError(f"Unknown shared tool {name!r} requested by {agent_name!r}.")
            if spec.allowed_agents is not None and agent_name not in spec.allowed_agents:
                raise StudioError(f"Tool {name!r} is not permitted for agent {agent_name!r}.")
            resolved.append(spec)
        return tuple(resolved)

    def names(self) -> tuple[str, ...]:
        """Return sorted names of all currently registered tools."""
        return tuple(sorted(self._tools))


__all__ = [
    "ToolRegistry",
    "ToolSpec",
    "graceful_tool_error",
    "wrap_graceful_tool",
]
