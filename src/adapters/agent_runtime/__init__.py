"""Framework-oriented Layer 1 agent runtime (`src.adapters.agent_runtime`).

Exports framework-agnostic contracts, bundle loader, shared tool registry,
multi-turn provider transport, and pluggable backend registry with zero
`google.adk` imports at package level.
"""

from __future__ import annotations

# Headless `agy` CLI subagent transport & preflight helpers.
from src.adapters.agent_runtime._agy_cli_chat import (
    AgyCliUnavailableError,
    check_agy_cli_preflight,
)

# Framework-agnostic runtime contracts and bundle loader.
from src.adapters.agent_runtime.backend import (
    AgentFrameworkBackend,
    BackendFactory,
    FrameworkBackendRegistry,
    default_backend_registry,
    run_agent_bundle,
)

# Shared terminal tool definitions and registry factory.
from src.adapters.agent_runtime.shared_tools import (
    build_default_shared_tool_registry,
    escalate_to_human,
    request_clarification,
)

# Declarative TOML config, bundle loader, and runtime DTOs.
from src.adapters.agent_runtime.spec import (
    AgentBundle,
    AgentConfig,
    AgentExecutionResult,
    AgentRequest,
    load_agent_bundle,
)

# Framework-agnostic tool registry and graceful failure wrappers.
from src.adapters.agent_runtime.tool_registry import (
    ToolRegistry,
    ToolSpec,
    graceful_tool_error,
    wrap_graceful_tool,
)

# Multi-turn provider chat transport and StopReason enum.
from src.adapters.agent_runtime.transport import (
    ChatMessage,
    ChatResponse,
    DefaultStudioChatTransport,
    StopReason,
    StudioChatTransport,
    ToolCallRequest,
    ToolDeclaration,
)

# Alphabetically sorted explicit exports required by Ruff RUF022.
__all__ = [
    "AgentBundle",
    "AgentConfig",
    "AgentExecutionResult",
    "AgentFrameworkBackend",
    "AgentRequest",
    "AgyCliUnavailableError",
    "BackendFactory",
    "ChatMessage",
    "ChatResponse",
    "DefaultStudioChatTransport",
    "FrameworkBackendRegistry",
    "StopReason",
    "StudioChatTransport",
    "ToolCallRequest",
    "ToolDeclaration",
    "ToolRegistry",
    "ToolSpec",
    "build_default_shared_tool_registry",
    "check_agy_cli_preflight",
    "default_backend_registry",
    "escalate_to_human",
    "graceful_tool_error",
    "load_agent_bundle",
    "request_clarification",
    "run_agent_bundle",
    "wrap_graceful_tool",
]
