"""Framework-agnostic agent bundle contracts and `tomllib` loader.

Validates declarative `config.toml` + `prompt.md` + optional `skills/`
directories fail-closed, guaranteeing Zero-History single-pass configurations
cannot declare tools or skills. Zero `google.adk` imports.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator

from src.adapters.agent_runtime.tool_registry import ToolSpec
from src.studio.exceptions import StudioError

_STRICT_CFG = ConfigDict(extra="forbid", frozen=True)


# Declarative agent configuration parsed strictly from `config.toml`.
class AgentConfig(BaseModel):
    """Frozen declarative agent configuration loaded from `config.toml`."""

    model_config = _STRICT_CFG

    name: str
    role: str
    execution_pattern: Literal["tool_loop", "single_pass_json"]
    max_llm_calls: StrictInt = Field(ge=1, le=12)
    include_contents: Literal["default", "none"]
    shared_tools: tuple[str, ...] = ()
    local_tools: tuple[str, ...] = ()
    skills_subdir: str | None = None
    framework_override: str | None = None
    # None = transport default; False disables model thinking (Ollama `think`).
    think: bool | None = None
    # Optional bounded thinking token budget (`0..8192`) for cloud thinking endpoints.
    thinking_token_budget: StrictInt | None = Field(default=None, ge=0, le=8192)

    @model_validator(mode="after")
    def _validate_invariants(self) -> AgentConfig:
        """Enforce non-blank identifiers, safe paths, and Zero-History isolation.

        Returns:
            Validated `AgentConfig`.

        Raises:
            ValueError: If fields are blank, duplicate, unsafe, or violate isolation.
        """
        if not self.name.strip() or not self.role.strip():
            raise ValueError("AgentConfig.name and role must not be blank.")
        if len(set(self.shared_tools)) != len(self.shared_tools):
            raise ValueError("AgentConfig.shared_tools must not contain duplicates.")
        if len(set(self.local_tools)) != len(self.local_tools):
            raise ValueError("AgentConfig.local_tools must not contain duplicates.")
        if set(self.shared_tools) & set(self.local_tools):
            raise ValueError("AgentConfig.shared_tools and local_tools must be disjoint.")
        if self.skills_subdir is not None:
            sub = self.skills_subdir.strip()
            if not sub or Path(sub).is_absolute() or ".." in Path(sub).parts or "\\" in sub:
                raise ValueError(f"Unsafe AgentConfig.skills_subdir: {self.skills_subdir!r}")
        # Fail closed: single-pass JSON / Zero-History agents cannot hold tools or skills.
        if (self.execution_pattern == "single_pass_json" or self.include_contents == "none") and (
            self.shared_tools or self.local_tools or self.skills_subdir is not None
        ):
            raise ValueError(
                "single_pass_json and include_contents='none' forbid tools and skills."
            )
        return self


# Loaded on-disk agent package ready for backend execution.
@dataclass(frozen=True)
class AgentBundle:
    """Validated declarative agent package (`config.toml` + `prompt.md` + `skills/`)."""

    config: AgentConfig
    prompt: str
    agent_dir: Path
    skills_dir: Path | None = None


# Runtime invocation inputs passed to a framework backend.
@dataclass(frozen=True)
class AgentRequest:
    """Framework-agnostic execution input for one agent bundle invocation."""

    user_prompt: str
    image_png_bytes: bytes | None = None
    local_tools: tuple[ToolSpec, ...] = ()
    session_state: Mapping[str, Any] | None = None


# Normalized runtime output returned by any pluggable `AgentFrameworkBackend`.
@dataclass(frozen=True)
class AgentExecutionResult:
    """Normalized execution output returned by `run_agent_bundle()`."""

    final_text: str
    structured_output: dict[str, Any] | None = None
    clarification_questions: tuple[str, ...] = ()
    escalated_reason: str | None = None
    tool_calls_count: int = 0
    llm_turns: int = 0
    stop_reason: str = "end_turn"


# Load and validate an agent folder (`config.toml`, `prompt.md`, optional `skills/`).
def load_agent_bundle(agent_dir: Path) -> AgentBundle:
    """Load and validate an `AgentBundle` from `agent_dir`.

    Args:
        agent_dir: Directory containing `config.toml`, `prompt.md`, and optional skills.

    Returns:
        Validated immutable `AgentBundle`.

    Raises:
        StudioError: If directory, TOML syntax, schema, prompt, or skills dir is invalid.
    """
    if not agent_dir.is_dir():
        raise StudioError(f"Agent bundle directory not found: {agent_dir}")
    cfg_path = agent_dir / "config.toml"
    try:
        raw_cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise StudioError(f"Failed loading agent config {cfg_path}: {err}") from err
    try:
        config = AgentConfig.model_validate(raw_cfg)
    except ValidationError as err:
        raise StudioError(f"Invalid agent config in {cfg_path}: {err}") from err

    prompt_path = agent_dir / "prompt.md"
    try:
        prompt = prompt_path.read_text(encoding="utf-8")
    except OSError as err:
        raise StudioError(f"Failed reading agent prompt {prompt_path}: {err}") from err
    if not prompt.strip():
        raise StudioError(f"Agent prompt {prompt_path} must not be blank.")

    skills_dir: Path | None = None
    if config.skills_subdir is not None:
        # Resolve skills_subdir strictly within agent_dir to block path escape.
        base = agent_dir.resolve()
        candidate = (base / config.skills_subdir.strip()).resolve()
        if not candidate.is_relative_to(base) or not candidate.is_dir():
            raise StudioError(
                f"Agent skills_subdir {config.skills_subdir!r} missing or escapes {agent_dir}."
            )
        skills_dir = candidate
    return AgentBundle(config=config, prompt=prompt, agent_dir=agent_dir, skills_dir=skills_dir)


__all__ = [
    "AgentBundle",
    "AgentConfig",
    "AgentExecutionResult",
    "AgentRequest",
    "load_agent_bundle",
]
