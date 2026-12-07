"""Hexagonal LLM triage protocol isolating batched Gemini Flash evaluation.

Enforces that adapters accept pre-fenced `<untrusted_source_content>` payloads
and return strictly validated `LlmTriageItem` DTOs while keeping weighted
scoring and format mapping deterministic inside `src.curation.triage_scoring`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from src.curation.locale_policy import AudienceProfile
from src.curation.triage_scoring import LlmTriageItem


# Adapters receive pre-fenced prompts and return raw DTOs for deterministic scoring.
@runtime_checkable
class BatchTriageLlmPort(Protocol):
    """Structural protocol for batched Stage-1 LLM triage (`5-10` items/RPC)."""

    # Adapters must budget-check (MonthlyBudgetGuard) before any paid model call.
    async def evaluate_batch(
        self, fenced_items: Sequence[str], profile: AudienceProfile
    ) -> list[LlmTriageItem]:
        """Evaluate a batch of IPI-fenced articles for a target `AudienceProfile`.

        Args:
            fenced_items: Sequence of `<untrusted_source_content>` prompt blocks.
            profile: Cohort rubric defining evaluation focus and target locales.

        Returns:
            List of strictly schema-validated `LlmTriageItem` DTOs.
        """
        # Adapters must validate raw model JSON with parse_llm_triage_batch().
        ...
