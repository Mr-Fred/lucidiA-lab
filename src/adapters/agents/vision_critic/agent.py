"""Thin execution entrypoint for the Zero-History Vision Critic Gate B slice."""

from __future__ import annotations

import functools
from pathlib import Path

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, run_slice
from src.adapters.agents.vision_critic.schemas import (
    build_critic_prompt,
    parse_verdict,
    read_validated_png,
)
from src.curation.locale_policy import LocaleFontProfile
from src.studio import models as sm
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent


# Cache immutable config.toml + prompt.md bundle across Zero-History calls.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `vision_critic` single-pass declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute blind Zero-History Gate B critique with verified PNG <= 5 MB and zero history.
async def run_vision_critic(
    *,
    contact_sheet_path: str,
    blueprint: sm.SceneBlueprint,
    font_profile: LocaleFontProfile,
    endpoint: ModelEndpointSpec,
    ctx: AgentRunContext,
) -> sm.VisualCritiqueVerdict:
    """Run single-pass Zero-History Gate B critique and return `VisualCritiqueVerdict`.

    Args:
        contact_sheet_path: Local path to the rendered 2x2 contact sheet PNG (`<= 5 MB`).
        blueprint: Storyboard blueprint specifying aspect and beat intent.
        font_profile: Expected `LocaleFontProfile` for typography/RTL checks.
        endpoint: Cross-family `ModelEndpointSpec` for `VISION_CRITIC_GATE_B`.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Strictly validated `VisualCritiqueVerdict` (`APPROVE` or `REVISE`).

    Raises:
        PixelQaError: If the contact sheet fails regular-file, PNG, or `5 MB` checks.
        SchemaValidationError: If the model output violates `VisualCritiqueVerdict`.
        StudioError: On transport or fail-closed runtime errors.
    """
    png_bytes = read_validated_png(contact_sheet_path)
    prompt = build_critic_prompt(blueprint, font_profile)
    res = await run_slice(
        _bundle(),
        AgentRequest(user_prompt=prompt, image_png_bytes=png_bytes),
        endpoint,
        ctx,
    )
    # Execute strictly without tools or history; parse direct JSON verdict.
    return parse_verdict(res)


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_vision_critic"]
