"""Thin execution entrypoint and bounded draft verifier for the Scene Coder slice."""

from __future__ import annotations

import functools
from collections.abc import Sequence
from pathlib import Path

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, raise_on_control, run_slice
from src.adapters.agents.scene_coder.schemas import build_scene_coder_prompt
from src.adapters.agents.scene_coder.tools import check_scene_source, extract_python_block
from src.studio import models as sm
from src.studio.exceptions import StaticGuardError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent
# Bounded in-slice draft retries per Stage C compile attempt (`P2-EC-07` bounds macro retries).
_MAX_DRAFTS = 3


# Cache immutable config.toml + prompt.md + skills/ bundle across coding retries.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `scene_coder` declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute Scene Coder with harness-side static_guard and scene_linter verification.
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
    """Run `scene_coder` plain-code drafts, verify locally, and return verified Python source.

    Args:
        blueprint: Storyboard blueprint defining beats and visual intent.
        script_pack: Externalized localized strings and typography profile.
        alignment: Monotonic `AlignmentTrack` for `BeatClock` timing cues.
        endpoint: Resolved `ModelEndpointSpec` (initial or Attempt-3 escalated).
        prior_source: Optional previous scene source on repair retries.
        repair_feedback: Optional static-guard, Gate A, or Gate B feedback lines.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Static-guard and lint-verified Manim scene Python source string.

    Raises:
        HumanEscalationError: If the agent invokes `escalate_to_human`.
        StaticGuardError: If `_MAX_DRAFTS` consecutive drafts fail static verification.
        StudioError: On transport or fail-closed runtime errors.
    """
    # Bounded draft verification loop lives inside this Layer 2 slice, never Layer 3 facade.
    cur_src, cur_fb = prior_source, list(repair_feedback)
    allowed_keys = tuple(script_pack.strings)
    for _ in range(_MAX_DRAFTS):
        prompt = build_scene_coder_prompt(
            blueprint,
            script_pack,
            alignment,
            prior_source=cur_src,
            repair_feedback=cur_fb,
        )
        res = await run_slice(_bundle(), AgentRequest(user_prompt=prompt), endpoint, ctx)
        raise_on_control(res)
        code = extract_python_block(res.final_text)
        if code is None:
            # Prompt for a clean fenced Python script when only prose was returned.
            cur_fb = [
                *repair_feedback,
                "Reply with exactly ONE complete ```python fenced block containing "
                "the full Scene source and nothing else.",
            ]
            continue
        chk = check_scene_source(code, blueprint.visual_style, allowed_keys)
        if chk.get("ok"):
            return code
        cur_src = code
        cur_fb = [*repair_feedback, *chk["issues"], *chk["fix_hints"]]
    raise StaticGuardError(
        f"scene_coder produced no verified scene after {_MAX_DRAFTS} drafts: "
        f"{' | '.join(str(x) for x in cur_fb[-5:])}"
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_scene_coder"]
