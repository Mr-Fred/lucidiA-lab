"""Thin execution entrypoint for the isolated Locale Translator slice."""

from __future__ import annotations

import functools
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, raise_on_control, run_slice, submission_payload
from src.adapters.agents.locale_translator.schemas import build_translator_prompt
from src.adapters.agents.locale_translator.tools import build_translator_tools
from src.curation.exceptions import SchemaValidationError
from src.curation.locale_policy import LocaleFontProfile, resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent


# Cache immutable config.toml + prompt.md + skills/ bundle across calls.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `locale_translator` declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute Locale Translator through Layer 1 agent_runtime and return LocalizedScriptPack.
async def run_locale_translator(
    *,
    brief: SynthesisBrief,
    blueprint: sm.SceneBlueprint,
    font_profile: LocaleFontProfile,
    endpoint: ModelEndpointSpec,
    human_notes: Sequence[str] = (),
    ctx: AgentRunContext,
) -> LocalizedScriptPack:
    """Run the `locale_translator` vertical slice and return a validated `LocalizedScriptPack`.

    Args:
        brief: Source `SynthesisBrief` carrying preserved terms and attributions.
        blueprint: Storyboard blueprint defining beat IDs and string keys.
        font_profile: Target `LocaleFontProfile` (canonicalized before localization).
        endpoint: Resolved `ModelEndpointSpec` for `LOCALE_TRANSLATOR`.
        human_notes: Optional HITL clarification or Gate 2 revision notes.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Typography- and placeholder-verified `LocalizedScriptPack`.

    Raises:
        ClarificationRequestedError: If the agent invokes `request_clarification`.
        HumanEscalationError: If the agent invokes `escalate_to_human`.
        SchemaValidationError: If the run ends without a valid submission payload.
        StudioError: On transport or fail-closed runtime errors.
    """
    # Canonicalize locale font profile before masking terms and assembling tool schemas.
    fp = resolve_locale_font_profile(font_profile.locale)
    prompt, token_map = build_translator_prompt(brief, blueprint, fp, human_notes=human_notes)
    local_tools = build_translator_tools(brief, blueprint, fp, token_map)
    res = await run_slice(
        _bundle(),
        AgentRequest(user_prompt=prompt, local_tools=local_tools),
        endpoint,
        ctx,
    )
    # Propagate terminal clarification or human escalation signals to ADK Workflow routers.
    raise_on_control(res)
    payload = submission_payload(res, "pack")
    if payload is None:
        raise SchemaValidationError(
            f"locale_translator finished without a valid submit_localized_pack call "
            f"(stop_reason={res.stop_reason})."
        )
    try:
        return LocalizedScriptPack.model_validate(payload)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid LocalizedScriptPack submission: {err}") from err


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_locale_translator"]
