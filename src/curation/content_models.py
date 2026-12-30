"""Core immutable content, source, revision, and budget ledger models.

Co-locates the persistent entity value objects shared across curation policies
and `StoragePort`, keeping each downstream module focused on its own domain
contracts without a catch-all `types.py` god module.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum


class ContentState(StrEnum):
    """16-state lifecycle FSM spanning Context A curation and Context B studio."""

    # Context A discovery, deduplication, pre-filter, LLM triage, and Gate 1 states.
    DISCOVERED = "DISCOVERED"
    UNCHANGED_SKIPPED = "UNCHANGED_SKIPPED"
    FETCH_FAILED_RETRYABLE = "FETCH_FAILED_RETRYABLE"
    DEAD_LETTER = "DEAD_LETTER"
    FETCHED = "FETCHED"
    DUPLICATE_CLUSTERED = "DUPLICATE_CLUSTERED"
    PREFILTERED_OUT = "PREFILTERED_OUT"
    TRIAGE_PENDING = "TRIAGE_PENDING"
    REJECTED_LOW_SIGNAL = "REJECTED_LOW_SIGNAL"
    TRIAGED_CANDIDATE = "TRIAGED_CANDIDATE"
    ARCHIVED_BY_HUMAN = "ARCHIVED_BY_HUMAN"
    APPROVED_FOR_SYNTHESIS = "APPROVED_FOR_SYNTHESIS"
    # Context B multi-lingual Manim studio states preserved for end-to-end FSM checks.
    STORYBOARD_DRAFTED = "STORYBOARD_DRAFTED"
    STORYBOARD_APPROVED = "STORYBOARD_APPROVED"
    RENDERED_PREVIEW = "RENDERED_PREVIEW"
    PUBLISHED = "PUBLISHED"


class VideoFormat(StrEnum):
    """Supported target video formats for the dual-format publishing funnel."""

    # 16:9 5-8 min deep dive paired with a 9:16 60-90s Shorts hook.
    DUAL_FUNNEL = "DUAL_FUNNEL"
    # Standalone 9:16 60-90s vertical explainer for timely updates.
    SHORT_ONLY = "SHORT_ONLY"


class ContentArchetype(StrEnum):
    """Closed 4-value editorial archetype routing Context B script voice and visuals."""

    # Deep architecture, ML mechanics, or paper breakdown with 1 Beat-2 analogy.
    CONCEPT_EXPLAINER = "CONCEPT_EXPLAINER"
    # Product launches, changelogs, or API release notes framed as Before -> After.
    RELEASE_BRIEF = "RELEASE_BRIEF"
    # Hands-on CLI setups, API recipes, or coding workflows structured as sequential steps.
    HOW_TO_TUTORIAL = "HOW_TO_TUTORIAL"
    # Model evaluations, latency/throughput studies, and quantitative tradeoff analyses.
    BENCHMARK_BREAKDOWN = "BENCHMARK_BREAKDOWN"


# Shared pure normalizer used by LLM triage validation and SQLite row hydration.
def normalize_content_archetype(raw: object) -> ContentArchetype:
    """Coerce an untrusted value into a valid `ContentArchetype`, defaulting safely.

    Args:
        raw: Untrusted enum, string, or arbitrary JSON/DB value.

    Returns:
        Matched `ContentArchetype` or `ContentArchetype.CONCEPT_EXPLAINER` fallback.
    """
    if isinstance(raw, ContentArchetype):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip().upper()
        try:
            return ContentArchetype(cleaned)
        except ValueError:
            return ContentArchetype.CONCEPT_EXPLAINER
    return ContentArchetype.CONCEPT_EXPLAINER


class SourceTier(StrEnum):
    """Adaptive scraping strategy tier assigned to an allowlisted seed source."""

    # Tier ordering mirrors cost: RSS/Atom -> Static HTML -> Playwright XHR.
    TIER1_FEED = "TIER1_FEED"
    TIER2_HTML = "TIER2_HTML"
    TIER3_BROWSER = "TIER3_BROWSER"


@dataclass(frozen=True)
class SourceSpec:
    """Immutable configuration for an allowlisted content seed source."""

    source_id: str
    seed_url: str
    source_locale: str
    primary_tier: SourceTier
    allowed_hosts: frozenset[str]
    path_prefixes: tuple[str, ...]
    license_type: str
    max_items_per_run: int = 30
    max_depth: int = 1

    def __post_init__(self) -> None:
        """Validate positive run limits and non-negative crawl depth bounds.

        Raises:
            ValueError: If `max_items_per_run <= 0` or `max_depth` is outside `0..2`.
        """
        # Guard against unbounded scraping configurations at construction time.
        if self.max_items_per_run <= 0:
            raise ValueError("SourceSpec.max_items_per_run must be > 0.")
        # Cap evergreen BFS depth at 2 hops per docs/ARCHITECTURE.md §3.
        if self.max_depth < 0 or self.max_depth > 2:
            raise ValueError("SourceSpec.max_depth must be between 0 and 2.")


@dataclass(frozen=True)
class ContentItem:
    """Canonical tracked content item corresponding to `CONTENT_ITEMS`."""

    item_id: str
    source_id: str
    canonical_url: str
    source_locale: str
    title: str
    lifecycle_state: ContentState
    latest_content_sha256: str
    simhash_64: str
    attribution_text: str
    discovered_at: str
    updated_at: str
    cluster_parent_id: str | None = None
    retry_count: int = 0


@dataclass(frozen=True)
class ContentRevision:
    """Immutable normalized Markdown snapshot corresponding to `CONTENT_REVISIONS`."""

    revision_id: str
    item_id: str
    revision_number: int
    content_sha256: str
    delta_ratio: float
    word_count: int
    markdown_body: str
    retrieved_at: str


@dataclass(frozen=True)
class BudgetUsageEntry:
    """Single API spend ledger record corresponding to `API_BUDGET_LEDGER`."""

    entry_id: str
    billing_month: str
    provider: str
    operation: str
    estimated_usd: float
    recorded_at: str
    input_tokens: int = 0
    output_tokens: int = 0
    tts_chars: int = 0

    def __post_init__(self) -> None:
        """Reject non-finite or negative spend and token counters before persistence.

        Raises:
            ValueError: If `estimated_usd` is NaN/Inf/negative or counters are negative.
        """
        # Enforce finite non-negative accounting so NaN cannot poison MonthlyBudgetGuard.
        if not math.isfinite(self.estimated_usd) or self.estimated_usd < 0.0:
            raise ValueError("BudgetUsageEntry.estimated_usd must be finite and >= 0.0.")
        if self.input_tokens < 0 or self.output_tokens < 0 or self.tts_chars < 0:
            raise ValueError("BudgetUsageEntry usage counters must be >= 0.")


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "BudgetUsageEntry",
    "ContentArchetype",
    "ContentItem",
    "ContentRevision",
    "ContentState",
    "SourceSpec",
    "SourceTier",
    "VideoFormat",
    "normalize_content_archetype",
]
