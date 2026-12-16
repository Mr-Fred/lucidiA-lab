"""Thin execution entrypoint for the isolated Scene Coder slice."""

from __future__ import annotations

import functools
from collections.abc import Sequence
from pathlib import Path

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, raise_on_control, run_slice, submission_payload
from src.adapters.agents.scene_coder.schemas import build_scene_coder_prompt
from src.adapters.agents.scene_coder.tools import build_scene_coder_tools
from src.studio import models as sm
from src.studio.exceptions import StaticGuardError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent


# Cache immutable config.toml + prompt.md + skills/ bundle across coding retries.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `scene_coder` declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute Scene Coder through Layer 1 agent_runtime and return verified scene source.
async def run_scene_coder(
    *,
    blueprint: sm.SceneBlueprint,
    script_pack: LocalizedScriptPack,
    alignment: sm.AlignmentTrack,
    endpoint: ModelEndpointSpec,
    prior_source: str | None = None,
    repair_feedback: Sequence[str] = (),
    ctx: AgentRunContext,
) -> str:
    """Run the `scene_coder` vertical slice and return verified Python scene code.

    Args:
        blueprint: Storyboard blueprint defining beats and visual intent.
        script_pack: Externalized localized strings and typography profile.
        alignment: Monotonic `AlignmentTrack` for `BeatClock` timing cues.
        endpoint: Resolved `ModelEndpointSpec` (initial or Attempt-3 escalated).
        prior_source: Optional previous scene source on repair retries.
        repair_feedback: Optional static-guard, Gate A, or Gate B feedback lines.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Verified Manim scene Python source string ready for `RendererPort`.

    Raises:
        HumanEscalationError: If the agent invokes `escalate_to_human`.
        StaticGuardError: If execution finishes without a verified `submit_scene_code` call.
        StudioError: On transport or fail-closed runtime errors.
    """
    prompt = build_scene_coder_prompt(
        blueprint,
        script_pack,
        alignment,
        prior_source=prior_source,
        repair_feedback=repair_feedback,
    )
    local_tools = build_scene_coder_tools(blueprint.visual_style, tuple(script_pack.strings))
    # Delegate tool loop execution to Layer 1 runtime without inline retry loops.
    res = await run_slice(
        _bundle(),
        AgentRequest(user_prompt=prompt, local_tools=local_tools),
        endpoint,
        ctx,
    )
    raise_on_control(res)
    code = submission_payload(res, "source_code")
    if not isinstance(code, str) or not code.strip():
        raise StaticGuardError(
            f"scene_coder finished without a verified submit_scene_code call "
            f"(stop_reason={res.stop_reason})."
        )
    return code


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_scene_coder"]
