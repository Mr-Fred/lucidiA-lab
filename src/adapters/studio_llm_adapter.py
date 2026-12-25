"""Thin Layer 3 hexagonal facade (`src.adapters.studio_llm_adapter`).

Implements `ScriptSynthesisPort`, `SceneCoderPort`, and Zero-History
`VisionCriticPort` strictly by delegating each role to its isolated Layer 2
specialist package (`src.adapters.agents.*`) executed via `agent_runtime`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import httpx

from src.adapters.agent_runtime import (
    DefaultStudioChatTransport,
    FrameworkBackendRegistry,
    StudioChatTransport,
    ToolRegistry,
)
from src.adapters.agents import AgentRunContext
from src.adapters.agents.blueprint_architect import run_blueprint_architect
from src.adapters.agents.locale_translator import run_locale_translator
from src.adapters.agents.manim_coder import run_manim_coder
from src.adapters.agents.remotion_coder import run_remotion_coder
from src.adapters.agents.vision_critic import run_vision_critic
from src.curation.locale_policy import LocaleFontProfile
from src.curation.synthesis_brief import SynthesisBrief
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio import models as sm
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec


# Thin hexagonal facade delegating Studio ports to isolated Layer 2 vertical slices.
class StudioLlmAdapter:
    """Hexagonal facade implementing Studio script, scene-coding, and Vision critic ports."""

    def __init__(
        self,
        *,
        chat_transport: StudioChatTransport | None = None,
        storage: StoragePort | None = None,
        budget_guard: StudioBudgetGuardPort | None = None,
        billing_month_fn: Callable[[], str] | None = None,
        allow_soft_override: bool = False,
        api_key: str | None = None,
        ollama_http_transport: httpx.AsyncBaseTransport | None = None,
        framework_name: str | None = None,
        backend_registry: FrameworkBackendRegistry | None = None,
        tool_registry: ToolRegistry | None = None,
    ) -> None:
        """Initialize the Layer 3 Studio LLM and Vision critic facade.

        Args:
            chat_transport: Optional multi-turn `StudioChatTransport` test seam.
            storage: Optional `StoragePort` receiving per-turn budget ledger rows.
            budget_guard: Optional `StudioBudgetGuardPort` checked before paid turns.
            billing_month_fn: Optional callable returning the active `YYYY-MM` period.
            allow_soft_override: Whether paid turns may exceed the soft budget stop.
            api_key: Optional explicit Gemini API key passed to default transport.
            ollama_http_transport: Optional `httpx.AsyncBaseTransport` for Ollama tests.
            framework_name: Optional runtime backend override (e.g. `"google_adk"`).
            backend_registry: Optional `FrameworkBackendRegistry` for backend switching.
            tool_registry: Optional shared `ToolRegistry` override.
        """
        # Default to dynamic multi-turn Gemini/Ollama transport when no seam is injected.
        self._transport: StudioChatTransport = chat_transport or DefaultStudioChatTransport(
            api_key=api_key,
            ollama_http_transport=ollama_http_transport,
        )
        # Store injected or default dependencies used to construct fresh AgentRunContext.
        self._storage = storage
        self._budget_guard = budget_guard
        self._billing_month_fn = billing_month_fn or (lambda: datetime.now(UTC).strftime("%Y-%m"))
        self._allow_soft_override = allow_soft_override
        self._framework_name = framework_name
        self._backend_registry = backend_registry
        self._tool_registry = tool_registry

    def _ctx(self) -> AgentRunContext:
        """Assemble fresh per-call `AgentRunContext` for specialist agent slices.

        Returns:
            Immutable `AgentRunContext` bound with active transport and budget policy.
        """
        # Evaluate billing month per RPC so long-lived worker processes roll cleanly across months.
        return AgentRunContext(
            transport=self._transport,
            storage=self._storage,
            budget_guard=self._budget_guard,
            billing_month=self._billing_month_fn(),
            allow_soft_override=self._allow_soft_override,
            framework_name=self._framework_name,
            backend_registry=self._backend_registry,
            tool_registry=self._tool_registry,
        )

    async def synthesize_blueprint(
        self,
        brief: SynthesisBrief,
        visual_style: sm.VisualStyle,
        aspect_profile: sm.AspectProfile,
        endpoint: ModelEndpointSpec,
        *,
        human_notes: Sequence[str] = (),
    ) -> sm.SceneBlueprint:
        """Delegate storyboard synthesis to the isolated `blueprint_architect` slice.

        Args:
            brief: Immutable `SynthesisBrief` v1 handoff from Context A.
            visual_style: Target clean-room visual engine.
            aspect_profile: Target aspect ratio profile (`16:9` or `9:16`).
            endpoint: Resolved `ModelEndpointSpec` for `BLUEPRINT_ARCHITECT`.
            human_notes: Optional HITL clarification or Gate 2 guidance notes.

        Returns:
            Strictly validated immutable `SceneBlueprint`.
        """
        # Delegate blueprint synthesis cleanly to the isolated blueprint_architect slice.
        return await run_blueprint_architect(
            brief=brief,
            visual_style=visual_style,
            aspect_profile=aspect_profile,
            endpoint=endpoint,
            human_notes=human_notes,
            ctx=self._ctx(),
        )

    async def localize_script(
        self,
        brief: SynthesisBrief,
        blueprint: sm.SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
        *,
        human_notes: Sequence[str] = (),
    ) -> LocalizedScriptPack:
        """Delegate localization to the isolated `locale_translator` slice.

        Args:
            brief: Source `SynthesisBrief` carrying preserved terms and attributions.
            blueprint: Storyboard blueprint defining beat and string keys.
            font_profile: Target `LocaleFontProfile`.
            endpoint: Resolved `ModelEndpointSpec` for `LOCALE_TRANSLATOR`.
            human_notes: Optional HITL clarification or Gate 2 guidance notes.

        Returns:
            Typography- and placeholder-verified `LocalizedScriptPack`.
        """
        # Delegate X1000X localization and placeholder repair to locale_translator.
        return await run_locale_translator(
            brief=brief,
            blueprint=blueprint,
            font_profile=font_profile,
            endpoint=endpoint,
            human_notes=human_notes,
            ctx=self._ctx(),
        )

    async def generate_scene_code(
        self,
        blueprint: sm.SceneBlueprint,
        script_pack: LocalizedScriptPack,
        alignment: sm.AlignmentTrack,
        endpoint: ModelEndpointSpec,
        *,
        prior_source: str | None = None,
        repair_feedback: Sequence[str] = (),
    ) -> str:
        """Delegate scene authoring and self-repair by `blueprint.visual_style`.

        Routes `VisualStyle.REMOTION_MOTION` deterministically to `remotion_coder`
        and all other styles to `manim_coder`, preserving the 4-agent-per-run cap.

        Args:
            blueprint: Storyboard blueprint defining beats, style, and visual intent.
            script_pack: Externalized localized strings and typography profile.
            alignment: Monotonic `AlignmentTrack` for beat-clock timing cues.
            endpoint: Resolved `ModelEndpointSpec` (initial or Attempt-3 escalated).
            prior_source: Optional previous scene source on repair attempts.
            repair_feedback: Optional static-guard, Gate A, or Gate B diagnostics.

        Returns:
            Static-guard and lint-verified scene source string.
        """
        # Route deterministically by visual engine with zero loops inside Layer 3.
        if blueprint.visual_style == sm.VisualStyle.REMOTION_MOTION:
            return await run_remotion_coder(
                blueprint=blueprint,
                script_pack=script_pack,
                alignment=alignment,
                endpoint=endpoint,
                prior_source=prior_source,
                repair_feedback=repair_feedback,
                ctx=self._ctx(),
            )
        # Delegate Manim generation and static_guard/linter self-repair to manim_coder.
        return await run_manim_coder(
            blueprint=blueprint,
            script_pack=script_pack,
            alignment=alignment,
            endpoint=endpoint,
            prior_source=prior_source,
            repair_feedback=repair_feedback,
            ctx=self._ctx(),
        )

    # Strict 4-argument Zero-History Gate B critic passing ZERO scene code or prior history.
    async def critique_contact_sheet(
        self,
        contact_sheet_path: str,
        blueprint: sm.SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
    ) -> sm.VisualCritiqueVerdict:
        """Delegate blind Gate B visual QA to the single-pass `vision_critic` slice.

        Args:
            contact_sheet_path: Path to the local 2x2 contact sheet PNG (`<= 5 MB`).
            blueprint: Storyboard blueprint specifying aspect and beat intent.
            font_profile: Expected locale typography and LTR/RTL direction profile.
            endpoint: Cross-family `ModelEndpointSpec` for `VISION_CRITIC_GATE_B`.

        Returns:
            Strictly validated `VisualCritiqueVerdict` (`APPROVE` or `REVISE`).
        """
        # Execute single-pass Zero-History critique with PNG verification inside vision_critic.
        return await run_vision_critic(
            contact_sheet_path=contact_sheet_path,
            blueprint=blueprint,
            font_profile=font_profile,
            endpoint=endpoint,
            ctx=self._ctx(),
        )


# Explicit alphabetically sorted exports required by Ruff RUF022.
# Layer 3 keeps zero legacy transport or inline retry helpers exported.
__all__ = ["StudioLlmAdapter"]
