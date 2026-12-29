"""Thin execution entrypoint for the isolated Episode Planner slice."""

from __future__ import annotations

import functools
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, raise_on_control, run_slice, submission_payload
from src.adapters.agents.episode_planner.schemas import build_episode_planner_prompt
from src.adapters.agents.episode_planner.tools import build_submit_episode_plan_tool
from src.curation.exceptions import SchemaValidationError
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.episode_models import EpisodeConfig, EpisodePlan
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent
# Compact single-line payload guard scoped strictly to local Ollama Gemma 4 parser limits.
_OLLAMA_GEMMA4_EPISODE_HINT = (
    "runtime_payload_budget=ollama_gemma4: keep submit_episode_plan compact "
    "(5 chapters for >=210s targets with 2 concise key_points each, rich 70-100 word "
    "source_excerpt, and 1-sentence transitions) under Ollama's tool-call string ceiling."
)


# Detect local Ollama Gemma 4 endpoints subject to gemma4.go tool-call string limits.
def _needs_ollama_gemma4_budget_hint(endpoint: ModelEndpointSpec) -> bool:
    """Return True only when `endpoint` targets Ollama running a Gemma 4 model."""
    return endpoint.provider == "ollama" and "gemma4" in endpoint.model_name.lower()


# Cache immutable config.toml + prompt.md bundle across calls.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `episode_planner` declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute Episode Planner through Layer 1 agent_runtime and return validated EpisodePlan.
async def run_episode_planner(
    *,
    brief: SynthesisBrief,
    config: EpisodeConfig,
    endpoint: ModelEndpointSpec,
    human_notes: Sequence[str] = (),
    ctx: AgentRunContext,
) -> EpisodePlan:
    """Run the `episode_planner` vertical slice and return a validated `EpisodePlan`.

    Args:
        brief: Verified Context A `SynthesisBrief` supplying source markdown and terms.
        config: Target `EpisodeConfig` controlling total duration, style, and locale.
        endpoint: Resolved `ModelEndpointSpec` for planning.
        human_notes: Optional editorial instructions.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Strictly validated immutable `EpisodePlan`.

    Raises:
        ClarificationRequestedError: If the agent invokes `request_clarification`.
        HumanEscalationError: If the agent invokes `escalate_to_human`.
        SchemaValidationError: If the run finishes without a valid `submit_episode_plan` call.
        StudioError: On transport or fail-closed runtime errors.
    """
    prompt = build_episode_planner_prompt(brief, config, human_notes=human_notes)
    # Isolate Ollama Gemma 4 payload budget hint strictly inside this adapter entrypoint.
    if _needs_ollama_gemma4_budget_hint(endpoint):
        prompt = f"{prompt}\n{_OLLAMA_GEMMA4_EPISODE_HINT}"
    submit_tool = build_submit_episode_plan_tool(brief, config)
    res = await run_slice(
        _bundle(),
        AgentRequest(user_prompt=prompt, local_tools=(submit_tool,)),
        endpoint,
        ctx,
    )
    raise_on_control(res)
    payload = submission_payload(res, "episode_plan")
    if payload is None:
        raise SchemaValidationError(
            "episode_planner finished without a valid submit_episode_plan call "
            f"(stop_reason={res.stop_reason})."
        )
    try:
        return EpisodePlan.model_validate(payload)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid EpisodePlan submission: {err}") from err


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["run_episode_planner"]
