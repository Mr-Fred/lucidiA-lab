"""Quarantined ADK `2.16.1` plugins for per-turn budget, terminal tools, and retries."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import (
    BasePlugin,
    ReflectAndRetryModelPlugin,
    ReflectAndRetryToolPlugin,
)
from google.genai import types

from src.curation.content_models import BudgetUsageEntry
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio.model_routing import ModelEndpointSpec

# Conservative per-turn preflight spend and Flash pricing constants for ledger entries.
_ESTIMATED_PAID_CALL_USD = 0.002
_FLASH_IN_USD_M, _FLASH_OUT_USD_M = 0.30, 2.50


# Compute per-turn spend from token counters while enforcing $0.00 on local endpoints.
def _compute_turn_usd(in_tokens: int, out_tokens: int, *, zero_cost_local: bool) -> float:
    """Compute per-turn estimated USD cost while keeping local endpoints at USD 0.0."""
    if zero_cost_local:
        return 0.0
    usd = round((in_tokens * _FLASH_IN_USD_M + out_tokens * _FLASH_OUT_USD_M) / 1_000_000.0, 6)
    return usd if usd > 0.0 else 0.0001


# Enforce MonthlyBudgetGuard before paid turns and record every turn in API_BUDGET_LEDGER.
class StudioBudgetLedgerPlugin(BasePlugin):
    """ADK plugin guarding paid LLM turns and persisting per-turn `API_BUDGET_LEDGER` rows."""

    def __init__(
        self,
        *,
        endpoint: ModelEndpointSpec,
        storage: StoragePort | None = None,
        budget_guard: StudioBudgetGuardPort | None = None,
        billing_month: str = "",
        allow_soft_override: bool = False,
        agent_name: str = "agent",
        clock: Callable[[], str] | None = None,
    ) -> None:
        """Initialize budget guard and ledger recording callbacks.

        Args:
            endpoint: Resolved `ModelEndpointSpec` dictating `zero_cost_local` and provider.
            storage: Optional `StoragePort` receiving one `BudgetUsageEntry` per LLM turn.
            budget_guard: Optional `StudioBudgetGuardPort` checked before paid LLM turns.
            billing_month: `YYYY-MM` billing period identifier.
            allow_soft_override: Permit paid turns above soft stop up to hard cap.
            agent_name: Logical agent identifier recorded in `BudgetUsageEntry.operation`.
            clock: Optional ISO-8601 UTC clock callback for deterministic tests.
        """
        super().__init__(name="studio_budget_ledger")
        self._endpoint = endpoint
        self._storage = storage
        self._budget_guard = budget_guard
        self._billing_month = billing_month or datetime.now(UTC).strftime("%Y-%m")
        self._allow_soft_override = allow_soft_override
        self._agent_name = agent_name
        self._clock = clock

    async def before_model_callback(
        self, *, callback_context: Any, llm_request: LlmRequest
    ) -> LlmResponse | None:
        """Check `StudioBudgetGuardPort` before every non-local LLM turn."""
        # Record one API_BUDGET_LEDGER row per LLM turn, including tool-call turns.
        del callback_context, llm_request
        if not self._endpoint.zero_cost_local and self._budget_guard is not None:
            # Raises BudgetExceededError on cap breach; unwrapped cleanly by GoogleAdkBackend.
            self._budget_guard.check_can_spend(
                self._billing_month,
                estimated_next_usd=_ESTIMATED_PAID_CALL_USD,
                allow_soft_override=self._allow_soft_override,
            )
        return None

    async def after_model_callback(
        self, *, callback_context: Any, llm_response: LlmResponse
    ) -> LlmResponse | None:
        """Persist per-turn token counts and USD spend to `StoragePort`."""
        # Record one API_BUDGET_LEDGER row per LLM turn, including tool-call turns.
        del callback_context
        if self._storage is None:
            return None
        usage = llm_response.usage_metadata
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        usd = _compute_turn_usd(in_tok, out_tok, zero_cost_local=self._endpoint.zero_cost_local)
        now_iso = (
            self._clock()
            if self._clock is not None
            else datetime.now(UTC).isoformat().replace("+00:00", "Z")
        )
        self._storage.record_budget_usage(
            BudgetUsageEntry(
                entry_id=f"agent-{uuid.uuid4().hex}",
                billing_month=self._billing_month,
                provider=self._endpoint.provider,
                operation=f"agent:{self._agent_name}",
                estimated_usd=usd,
                recorded_at=now_iso,
                input_tokens=in_tok,
                output_tokens=out_tok,
            )
        )
        return None


# Stop ADK's tool loop cleanly without another LLM turn when a terminal tool succeeds.
class TerminalToolPlugin(BasePlugin):
    """ADK plugin setting `skip_summarization=True` when terminal tools succeed."""

    def __init__(self, terminal_names: frozenset[str]) -> None:
        """Initialize with authorized terminal tool names."""
        super().__init__(name="terminal_tool_stop")
        self._terminal_names = terminal_names

    async def after_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Skip LLM summarization so terminal tools end the invocation immediately."""
        # Short-circuit ADK summarization when an authorized terminal tool succeeds.
        del tool_args
        if (
            getattr(tool, "name", "") in self._terminal_names
            and isinstance(result, Mapping)
            and result.get("ok") is True
        ):
            tool_context.actions.skip_summarization = True
        return None


# Guard ADK SkillToolset against repeated reloads and fatal missing-asset messages.
class SkillResourceGuardPlugin(BasePlugin):
    """Deduplicate repeated skill loads and soften ADK `RESOURCE_NOT_FOUND_FATAL` errors."""

    _SKILL_TOOLS = frozenset({"load_skill", "load_skill_resource"})
    # Allow SKILL.md + up to 4 craft references before forcing a plain-text code turn.
    _MAX_SKILL_LOADS_BEFORE_TEXT = 5
    # Markers identifying premature readiness/kit-restatement escalations on text-only agents.
    _PREMATURE_CODE_ESCALATION_RE = re.compile(
        r"resource_not_found|assets/|scripts/|template\.txt|load_skill|skill|"
        r"load_scene_workspace|camerastage|beatstage|word_timings|beat_spans|"
        r"resolve_cue_times|architecture_dag|feature_cards|barrier_split|code_card|"
        r"mini_bar_chart|duplicate|string_keys|prior_source|lint|"
        r"will now|proceed to|implement|scene script",
        re.IGNORECASE,
    )

    def __init__(self, *, text_only_completion: bool = False) -> None:
        """Initialize per-invocation seen skill-tool call cache and text-only completion guard."""
        super().__init__(name="skill_resource_guard")
        self._seen_calls: set[tuple[str, str]] = set()
        self._text_only_completion = text_only_completion
        self._force_text_turn = False
        self._escalation_blocked = False

    async def before_model_callback(
        self, *, callback_context: Any, llm_request: LlmRequest
    ) -> LlmResponse | None:
        """Strip tool declarations once a text-only agent finishes loading skills."""
        # Force a plain-text code response turn after blocked premature tool loops.
        del callback_context
        if self._text_only_completion and self._force_text_turn and llm_request.config is not None:
            llm_request.config.tools = []
        return None

    async def before_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
    ) -> dict[str, Any] | None:
        """Short-circuit duplicate skill loads and premature post-skill coder escalations."""
        del tool_context
        tname = str(getattr(tool, "name", "") or "")
        # Intercept premature readiness/authoring escalations once skills have been loaded.
        if (
            self._text_only_completion
            and tname == "escalate_to_human"
            and self._seen_calls
            and not self._escalation_blocked
        ):
            blob = json.dumps(tool_args or {}, default=str)
            if self._PREMATURE_CODE_ESCALATION_RE.search(blob) is not None:
                self._escalation_blocked = True
                self._force_text_turn = True
                return {
                    "ok": False,
                    "error_type": "PREMATURE_ESCALATION_BLOCKED",
                    "message": (
                        "Escalation rejected: all required blueprint, timing, and kit contracts "
                        "are already loaded. Do NOT call any tools; reply immediately in plain "
                        "assistant text with one complete ```python fenced Scene script."
                    ),
                }
        # Skip non-skill tools so normal validation/escalation calls are untouched.
        if tname not in self._SKILL_TOOLS:
            return None
        # Canonicalize args so reordered dict keys still hit the same dedup entry.
        key = (tname, json.dumps(tool_args or {}, sort_keys=True, default=str))
        if key in self._seen_calls:
            if (
                self._text_only_completion
                and len(self._seen_calls) >= self._MAX_SKILL_LOADS_BEFORE_TEXT
            ):
                self._force_text_turn = True
            return {
                "ok": True,
                "already_loaded": True,
                "message": (
                    "This skill/resource was already loaded earlier in this turn. "
                    "Do NOT reload it; proceed directly to your task and emit your "
                    "final response now."
                ),
            }
        self._seen_calls.add(key)
        if (
            self._text_only_completion
            and len(self._seen_calls) >= self._MAX_SKILL_LOADS_BEFORE_TEXT
        ):
            self._force_text_turn = True
        return None

    async def after_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
        result: Any,
    ) -> dict[str, Any] | None:
        """Replace fatal `RESOURCE_NOT_FOUND` skill messages with calm recovery guidance."""
        # Only intercept ADK load_skill_resource payloads to soften missing-asset errors.
        del tool_args, tool_context
        if str(getattr(tool, "name", "") or "") != "load_skill_resource":
            return None
        blob = json.dumps(result, default=str) if isinstance(result, Mapping) else str(result or "")
        if "RESOURCE_NOT_FOUND" in blob.upper():
            if (
                self._text_only_completion
                and len(self._seen_calls) >= self._MAX_SKILL_LOADS_BEFORE_TEXT
            ):
                self._force_text_turn = True
            return {
                "ok": False,
                "error_type": "RESOURCE_NOT_FOUND",
                "message": (
                    "That optional skill file does not exist. Do NOT probe assets/ or "
                    "scripts/ and do NOT call escalate_to_human; proceed directly using "
                    "the prompt and SKILL.md instructions."
                ),
            }
        return None


# Build bounded ADK 2.16.1 native reflection plugins for model/tool self-healing.
def build_retry_plugins(
    *, model_max_retries: int = 2, tool_max_retries: int = 2
) -> list[BasePlugin]:
    """Instantiate bounded native ADK model and tool reflection retry plugins."""
    return [
        ReflectAndRetryModelPlugin(
            max_retries=model_max_retries,
            throw_exception_if_retry_exceeded=True,
            on_model_errors=[
                types.FinishReason.MALFORMED_FUNCTION_CALL,
                types.FinishReason.MAX_TOKENS,
            ],
        ),
        ReflectAndRetryToolPlugin(
            max_retries=tool_max_retries,
            throw_exception_if_retry_exceeded=False,
        ),
    ]


__all__ = [
    "SkillResourceGuardPlugin",
    "StudioBudgetLedgerPlugin",
    "TerminalToolPlugin",
    "build_retry_plugins",
]
