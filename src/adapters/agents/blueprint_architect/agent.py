"""Thin execution entrypoint for the isolated Blueprint Architect slice."""

from __future__ import annotations

import functools
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, raise_on_control, run_slice, submission_payload
from src.adapters.agents.blueprint_architect.schemas import build_blueprint_prompt
from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool
from src.curation.exceptions import SchemaValidationError
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent


# Cache immutable config.toml + prompt.md + skills/ bundle across calls.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `blueprint_architect` declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute Blueprint Architect through Layer 1 agent_runtime and return validated SceneBlueprint.
async def run_blueprint_architect(
    *,
    brief: SynthesisBrief,
    visual_style: sm.VisualStyle,
    aspect_profile: sm.AspectProfile,
    endpoint: ModelEndpointSpec,
    human_notes: Sequence[str] = (),
    ctx: AgentRunContext,
) -> sm.SceneBlueprint:
    """Run the `blueprint_architect` vertical slice and return a validated `SceneBlueprint`.

    Args:
        brief: Immutable `SynthesisBrief` v1 handoff from Context A.
        visual_style: Target clean-room visual engine.
        aspect_profile: Target aspect ratio profile (`16:9` or `9:16`).
        endpoint: Resolved `ModelEndpointSpec` for `BLUEPRINT_ARCHITECT`.
        human_notes: Optional HITL clarification or Gate 2 revision notes.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Strictly validated immutable `SceneBlueprint`.

    Raises:
        ClarificationRequestedError: If the agent invokes `request_clarification`.
        HumanEscalationError: If the agent invokes `escalate_to_human`.
        SchemaValidationError: If the run ends without a valid `submit_blueprint` payload.
        StudioError: On transport or fail-closed runtime errors.
    """
    prompt = build_blueprint_prompt(brief, visual_style, aspect_profile, human_notes=human_notes)
    submit_tool = build_submit_blueprint_tool(brief, visual_style, aspect_profile)
    # Delegate tool-loop execution to shared Layer 2 kernel so ADK stays isolated.
    res = await run_slice(
        _bundle(),
        AgentRequest(user_prompt=prompt, local_tools=(submit_tool,)),
        endpoint,
        ctx,
    )
    # Surface terminal control tools (request_clarification / escalate_to_human) first.
    raise_on_control(res)
    payload = submission_payload(res, "blueprint")
    if payload is None:
        raise SchemaValidationError(
            f"blueprint_architect finished without a valid submit_blueprint call "
            f"(stop_reason={res.stop_reason})."
        )
    try:
        return sm.SceneBlueprint.model_validate(payload)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid SceneBlueprint submission: {err}") from err


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_blueprint_architect"]
