"""Pluggable agent framework backend protocol, registry, and entrypoint.

Provides `AgentFrameworkBackend`, `FrameworkBackendRegistry`, and
`run_agent_bundle()` with zero direct `google.adk` imports. Backends are
resolved lazily by name so non-ADK deployments remain lightweight.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from src.adapters.agent_runtime.shared_tools import build_default_shared_tool_registry
from src.adapters.agent_runtime.spec import AgentBundle, AgentExecutionResult, AgentRequest
from src.adapters.agent_runtime.tool_registry import ToolRegistry, ToolSpec
from src.adapters.agent_runtime.transport import StudioChatTransport
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec


# Protocol implemented by any pluggable multi-turn agent execution framework.
@runtime_checkable
class AgentFrameworkBackend(Protocol):
    """Framework-agnostic execution contract for declarative `AgentBundle`s."""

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
        """Execute `bundle` against `request` using `resolved_tools` and `endpoint`.

        Note: `transport` is accepted as an optional keyword override so tests and
        callers can inject deterministic `StudioChatTransport` fakes across backends.
        """
        ...


type BackendFactory = Callable[[], AgentFrameworkBackend]


# Registry mapping framework identifiers (`google_adk`, fakes, etc.) to lazy factories.
class FrameworkBackendRegistry:
    """Registry of pluggable `AgentFrameworkBackend` factories."""

    def __init__(self) -> None:
        """Initialize an empty backend registry."""
        self._factories: dict[str, BackendFactory] = {}

    def register(self, name: str, factory: BackendFactory) -> None:
        """Register a backend factory under `name`, rejecting duplicates fail-closed.

        Args:
            name: Non-blank backend identifier (e.g. `"google_adk"`).
            factory: Zero-arg callable instantiating an `AgentFrameworkBackend`.

        Raises:
            StudioError: If `name` is blank or already registered.
        """
        # Reject blank or duplicate backend identifiers fail-closed.
        cleaned = name.strip()
        if not cleaned:
            raise StudioError("Backend name must not be blank.")
        if cleaned in self._factories:
            raise StudioError(f"Duplicate agent backend registration: {cleaned!r}")
        self._factories[cleaned] = factory

    def get(self, name: str) -> AgentFrameworkBackend:
        """Instantiate and return the backend registered under `name`.

        Args:
            name: Target backend identifier.

        Returns:
            Instantiated `AgentFrameworkBackend`.

        Raises:
            StudioError: If `name` is unregistered.
        """
        factory = self._factories.get(name)
        if factory is None:
            raise StudioError(f"Unknown agent backend {name!r}; available={list(self.available())}")
        return factory()

    def available(self) -> tuple[str, ...]:
        """Return sorted registered backend identifiers."""
        return tuple(sorted(self._factories))


# Lazy ADK factory keeps outer runtime package free of google.adk imports.
def _load_google_adk_backend() -> AgentFrameworkBackend:
    """Lazily import `GoogleAdkBackend` without polluting outer runtime modules."""
    try:
        mod = importlib.import_module("src.adapters.agent_runtime.backends.google_adk.backend")
    except ImportError as err:
        raise StudioError(
            "Agent runtime backend 'google_adk' requires `google-adk`; install `.[studio]`."
        ) from err
    backend_cls: type[AgentFrameworkBackend] = mod.GoogleAdkBackend
    return backend_cls()


# Build default backend registry pre-wired with lazy `google_adk`.
def default_backend_registry() -> FrameworkBackendRegistry:
    """Return a `FrameworkBackendRegistry` pre-registering lazy `google_adk`."""
    registry = FrameworkBackendRegistry()
    registry.register("google_adk", _load_google_adk_backend)
    return registry


# Validate runtime local_tools against config.toml declarations strictly.
def _resolve_local_tools(
    declared: tuple[str, ...], provided: tuple[ToolSpec, ...], *, agent_name: str
) -> tuple[ToolSpec, ...]:
    """Validate that runtime `local_tools` match `config.toml` declarations exactly."""
    by_name: dict[str, ToolSpec] = {}
    # Reject duplicates and enforce allowed_agents before matching declared names.
    for spec in provided:
        if spec.name in by_name:
            raise StudioError(f"Duplicate local tool {spec.name!r} passed to {agent_name!r}.")
        if spec.allowed_agents is not None and agent_name not in spec.allowed_agents:
            raise StudioError(f"Local tool {spec.name!r} is not permitted for {agent_name!r}.")
        by_name[spec.name] = spec

    missing = [name for name in declared if name not in by_name]
    extra = sorted(set(by_name) - set(declared))
    if missing or extra:
        raise StudioError(
            f"Local tool mismatch for {agent_name!r}: missing={missing}, unexpected={extra}."
        )
    return tuple(by_name[name] for name in declared)


# Orchestrate framework resolution, tool policy checks, and backend delegation.
async def run_agent_bundle(
    *,
    bundle: AgentBundle,
    request: AgentRequest,
    endpoint: ModelEndpointSpec,
    tool_registry: ToolRegistry | None = None,
    backend_registry: FrameworkBackendRegistry | None = None,
    framework_name: str | None = None,
    transport: StudioChatTransport | None = None,
    storage: StoragePort | None = None,
    budget_guard: StudioBudgetGuardPort | None = None,
    billing_month: str = "",
    allow_soft_override: bool = False,
) -> AgentExecutionResult:
    """Resolve tools and pluggable backend, enforce invariants, and run `bundle`.

    Args:
        bundle: Validated declarative `AgentBundle`.
        request: Invocation input payload and optional `local_tools`.
        endpoint: Resolved `ModelEndpointSpec` for this call.
        tool_registry: Optional shared `ToolRegistry` (defaults to built-in HITL tools).
        backend_registry: Optional `FrameworkBackendRegistry` (defaults to `google_adk`).
        framework_name: Optional runtime override selecting an alternative backend.
        transport: Optional `StudioChatTransport` seam passed through to the backend.
        storage: Optional `StoragePort` for per-turn `API_BUDGET_LEDGER` recording.
        budget_guard: Optional `StudioBudgetGuardPort` enforced before paid turns.
        billing_month: `YYYY-MM` billing period string for ledger/guard entries.
        allow_soft_override: Permit paid turns above soft stop up to hard cap.

    Returns:
        Normalized `AgentExecutionResult` from the selected backend.

    Raises:
        StudioError: If tools, backend selection, or Zero-History invariants fail.
    """
    # Resolve framework override priority: runtime kwarg -> config.toml -> google_adk.
    selected_fw = framework_name or bundle.config.framework_override or "google_adk"
    shared_reg = tool_registry or build_default_shared_tool_registry()
    backends = backend_registry or default_backend_registry()

    # Resolve declared shared and local tools and verify disjoint names.
    shared = shared_reg.resolve(bundle.config.shared_tools, agent_name=bundle.config.name)
    local = _resolve_local_tools(
        bundle.config.local_tools, request.local_tools, agent_name=bundle.config.name
    )
    if {s.name for s in shared} & {s.name for s in local}:
        raise StudioError(
            f"Tool name collision between shared and local tools in {bundle.config.name!r}."
        )
    resolved_tools = (*shared, *local)

    # Re-enforce Zero-History / single-pass isolation before handing off to any backend.
    if (
        bundle.config.execution_pattern == "single_pass_json"
        or bundle.config.include_contents == "none"
    ) and (resolved_tools or bundle.skills_dir is not None):
        raise StudioError(
            f"Agent {bundle.config.name!r} violates single_pass_json/Zero-History zero-tool guard."
        )

    backend = backends.get(selected_fw)
    return await backend.execute(
        bundle=bundle,
        request=request,
        resolved_tools=resolved_tools,
        endpoint=endpoint,
        transport=transport,
        storage=storage,
        budget_guard=budget_guard,
        billing_month=billing_month,
        allow_soft_override=allow_soft_override,
    )


__all__ = [
    "AgentFrameworkBackend",
    "BackendFactory",
    "FrameworkBackendRegistry",
    "default_backend_registry",
    "run_agent_bundle",
]
