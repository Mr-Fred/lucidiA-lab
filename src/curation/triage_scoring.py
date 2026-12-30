"""Pure Stage-0 pre-filter, 5-axis editorial rubric, and strict LLM parsing (`EC-11`).

Decouples untrusted raw LLM triage JSON (`LlmTriageItem`, `LlmTriageBatchPayload`)
from deterministically scored `TriageEvaluation` records so external models cannot
spoof weighted totals or video format recommendations.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator

from src.curation.content_models import (
    ContentArchetype,
    ContentState,
    VideoFormat,
    normalize_content_archetype,
)
from src.curation.exceptions import LocaleError, SchemaValidationError
from src.curation.locale_policy import AudienceProfile, validate_bcp47_locale

logger = logging.getLogger(__name__)

_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
_MIN_PROSE_WORDS = 250
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_MD_SYNTAX_RE = re.compile(r"[`*_#>|\[\]\(\)]+")
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_PROMO_TITLE_RE = re.compile(
    r"\b(?:register now|save the date|join us live"
    r"|livestream recap|early bird|call for speakers)\b",
    re.IGNORECASE,
)
_BUGFIX_TITLE_RE = re.compile(
    r"\b(?:bug\s*fix(?:es)?|patch notes|minor release|security fixes only|changelog)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Stage0Decision:
    """Deterministic zero-token pre-filter outcome for a normalized document."""

    passed: bool
    reason: str
    word_count: int
    next_state: ContentState


class TriageScores(BaseModel):
    """Strict 5-axis integer rubric scores (`0..100`) returned by batched LLM triage."""

    model_config = _STRICT_CONFIG

    conceptual_depth: StrictInt = Field(ge=0, le=100)
    visual_explainability: StrictInt = Field(ge=0, le=100)
    learner_relevance: StrictInt = Field(ge=0, le=100)
    language_gap: StrictInt = Field(ge=0, le=100)
    hook_strength: StrictInt = Field(ge=0, le=100)


def freeze_locale_map(angles: Mapping[str, str]) -> Mapping[str, str]:
    """Return a deeply immutable, key-sorted read-only copy of a locale->text map.

    Args:
        angles: Mapping of BCP-47 locale keys to localized learner angles.

    Returns:
        `MappingProxyType` over a sorted private copy; item assignment raises `TypeError`.
    """
    # Sorting here keeps iteration order (and downstream hashes) input-order independent.
    return MappingProxyType(dict(sorted(angles.items())))


class LlmTriageItem(BaseModel):
    """Untrusted per-item JSON payload returned by `BatchTriageLlmPort`."""

    model_config = _STRICT_CONFIG

    item_id: str = Field(min_length=1)
    scores: TriageScores
    learner_angles_by_locale: dict[str, str]
    rationale: str = Field(min_length=1)
    content_archetype: ContentArchetype = ContentArchetype.CONCEPT_EXPLAINER

    @field_validator("content_archetype", mode="before")
    @classmethod
    def _normalize_archetype(cls, value: object) -> ContentArchetype:
        """Normalize untrusted archetype text with deterministic fallback for local LLMs."""
        # Prevent small local models from failing batch parsing on omitted/noisy enum text.
        return normalize_content_archetype(value)

    @field_validator("learner_angles_by_locale")
    @classmethod
    def _canonicalize_locale_keys(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate and canonicalize every BCP-47 locale key at parse time.

        Args:
            value: Untrusted locale->angle mapping emitted by the LLM.

        Returns:
            Mapping keyed by canonical BCP-47 tags.

        Raises:
            ValueError: If any key is malformed/unsafe or two keys collide once canonical.
        """
        # Collisions are rejected so `fr-fr` and `fr-FR` cannot silently overwrite each other.
        canonical: dict[str, str] = {}
        for raw_key, angle in value.items():
            try:
                key = validate_bcp47_locale(raw_key)
            except LocaleError as err:
                raise ValueError(str(err)) from err
            if key in canonical:
                raise ValueError(f"Duplicate locale after canonicalization: {key!r}")
            canonical[key] = angle
        return canonical


class LlmTriageBatchPayload(BaseModel):
    """Strict batch envelope returned by Gemini Flash triage calls."""

    model_config = _STRICT_CONFIG

    items: tuple[LlmTriageItem, ...] = Field(min_length=1)


@dataclass(frozen=True)
class TriageEvaluation:
    """Deterministically scored evaluation record for `TRIAGE_EVALUATIONS`."""

    eval_id: str
    item_id: str
    revision_id: str
    audience_profile_id: str
    scores: TriageScores
    weighted_score: float
    recommended_format: VideoFormat | None
    next_state: ContentState
    learner_angles_by_locale: Mapping[str, str]
    rationale: str
    model_name: str
    evaluated_at: str
    recommended_archetype: ContentArchetype = ContentArchetype.CONCEPT_EXPLAINER

    def __post_init__(self) -> None:
        """Replace the angle map with a read-only copy so the record is deeply frozen."""
        object.__setattr__(
            self, "learner_angles_by_locale", freeze_locale_map(self.learner_angles_by_locale)
        )


def _count_prose_words(markdown_body: str) -> tuple[int, float]:
    """Count prose words excluding Markdown syntax/URLs and compute table-line ratio.

    Args:
        markdown_body: Normalized Markdown content body.

    Returns:
        Tuple of `(prose_word_count, table_or_bullet_line_ratio)`.
    """
    # Blank lines are ignored so spacing cannot skew the table ratio.
    non_empty_lines = [line.strip() for line in markdown_body.splitlines() if line.strip()]
    if not non_empty_lines:
        return 0, 0.0
    # Measure dense tabular/list ratio to distinguish raw changelogs from narratives.
    table_or_bullet = sum(
        1 for line in non_empty_lines if line.startswith(("|", "- ", "* ")) or "---" in line
    )
    table_ratio = table_or_bullet / len(non_empty_lines)
    # Exclude Markdown table rows and URLs so syntax noise cannot inflate word count.
    prose_lines = [line for line in non_empty_lines if not line.startswith("|")]
    stripped = _MD_SYNTAX_RE.sub(" ", _URL_RE.sub(" ", "\n".join(prose_lines)))
    # Word count is taken after stripping syntax so only real prose counts.
    return len(_WORD_RE.findall(stripped)), table_ratio


def run_stage0_prefilter(title: str, markdown_body: str) -> Stage0Decision:
    """Run deterministic zero-token Stage-0 pre-filter before batched LLM triage.

    Args:
        title: Document title.
        markdown_body: Clean normalized Markdown body.

    Returns:
        Frozen `Stage0Decision` routing the item to `TRIAGE_PENDING` or
        `PREFILTERED_OUT` with an auditable reason.
    """
    word_count, table_ratio = _count_prose_words(markdown_body)
    # Drop short blurbs early so zero LLM tokens are wasted on thin announcements.
    if word_count < _MIN_PROSE_WORDS:
        return Stage0Decision(
            passed=False,
            reason=f"Below minimum prose threshold ({word_count} < {_MIN_PROSE_WORDS} words).",
            word_count=word_count,
            next_state=ContentState.PREFILTERED_OUT,
        )
    # High-precision noise rejection: require explicit promo title or dense bugfix table.
    # Event pages with short prose are marketing, not evergreen technical content.
    if _PROMO_TITLE_RE.search(title) and word_count < 500:
        return Stage0Decision(
            passed=False,
            reason="Event or promotional announcement with low technical prose.",
            word_count=word_count,
            next_state=ContentState.PREFILTERED_OUT,
        )
    if _BUGFIX_TITLE_RE.search(title) and table_ratio >= 0.65:
        return Stage0Decision(
            passed=False,
            reason="Pure bugfix/changelog table without conceptual narrative.",
            word_count=word_count,
            next_state=ContentState.PREFILTERED_OUT,
        )
    # Everything else proceeds to batched LLM triage.
    return Stage0Decision(
        passed=True,
        reason="Passed Stage-0 deterministic quality checks.",
        word_count=word_count,
        next_state=ContentState.TRIAGE_PENDING,
    )


def compute_weighted_score(scores: TriageScores, profile: AudienceProfile) -> float:
    """Compute the deterministic weighted 0..100 score for a given `AudienceProfile`.

    Args:
        scores: Validated 5-axis integer scores.
        profile: Target learner cohort weights summing to 1.0.

    Returns:
        Weighted score rounded to 2 decimal places.
    """
    # Compute weighted average deterministically in Python rather than trusting LLM math.
    total = (
        scores.conceptual_depth * profile.weight_depth
        + scores.visual_explainability * profile.weight_visual
        + scores.learner_relevance * profile.weight_learner_relevance
        + scores.language_gap * profile.weight_language_gap
        + scores.hook_strength * profile.weight_hook
    )
    return round(total, 2)


def map_recommended_format(
    weighted_score: float, scores: TriageScores, word_count: int
) -> tuple[VideoFormat | None, ContentState]:
    """Deterministically map rubric scores and word count to format and lifecycle state.

    Args:
        weighted_score: Weighted 0..100 editorial score.
        scores: Underlying 5-axis `TriageScores`.
        word_count: Prose word count of the normalized revision.

    Returns:
        Tuple of `(recommended_format, next_state)` where `>= 65` non-matching
        long-form candidates return `(None, TRIAGED_CANDIDATE)` for Gate 1 choice.
    """
    # Dual-funnel deep dives require strong depth AND Manim visual explainability.
    if (
        weighted_score >= 78.0
        and scores.conceptual_depth >= 75
        and scores.visual_explainability >= 70
    ):
        return VideoFormat.DUAL_FUNNEL, ContentState.TRIAGED_CANDIDATE
    # Concise or high-hook posts map directly to 60-90s vertical Shorts.
    if weighted_score >= 65.0 and (scores.hook_strength >= 75 or word_count < 900):
        return VideoFormat.SHORT_ONLY, ContentState.TRIAGED_CANDIDATE
    if weighted_score >= 65.0:
        # Candidate exceeds threshold but needs human format choice at HITL Gate 1.
        return None, ContentState.TRIAGED_CANDIDATE
    return None, ContentState.REJECTED_LOW_SIGNAL


def _reject_non_finite_json(token: str) -> Any:
    """Fail closed when JSON contains non-standard NaN or Infinity literals.

    Args:
        token: Non-finite JSON token string encountered by `json.loads`.

    Raises:
        ValueError: Always raised to reject non-standard JSON constants.
    """
    raise ValueError(f"Non-finite JSON constant {token!r} is forbidden.")


def parse_llm_triage_batch(raw_json: str) -> LlmTriageBatchPayload:
    """Parse and strictly validate a batched LLM triage JSON response.

    Args:
        raw_json: Untrusted JSON string emitted by `BatchTriageLlmPort`.

    Returns:
        Validated immutable `LlmTriageBatchPayload`.

    Raises:
        SchemaValidationError: If JSON decoding fails, non-finite floats appear,
            or any field violates `ConfigDict(extra="forbid")` schema rules.
    """
    # Parse with parse_constant hook so NaN/Infinity fail before Pydantic validation.
    try:
        decoded = json.loads(raw_json, parse_constant=_reject_non_finite_json)
    except (json.JSONDecodeError, ValueError) as err:
        logger.warning("Failed to parse LLM triage JSON: %s", err)
        raise SchemaValidationError(f"Invalid LLM triage JSON: {err}") from err
    if not isinstance(decoded, dict):
        raise SchemaValidationError("LLM triage JSON root must be an object.")
    # Validate untrusted keys under extra="forbid" to block prompt-injected fields.
    try:
        return LlmTriageBatchPayload.model_validate(decoded)
    except ValidationError as err:
        logger.warning("LLM triage payload failed strict schema validation: %s", err)
        raise SchemaValidationError(f"LLM triage schema violation: {err}") from err


def evaluate_triage_item(
    llm_item: LlmTriageItem,
    *,
    eval_id: str,
    revision_id: str,
    word_count: int,
    profile: AudienceProfile,
    model_name: str,
    evaluated_at: str,
) -> TriageEvaluation:
    """Convert a validated `LlmTriageItem` into a deterministically scored evaluation.

    Args:
        llm_item: Strict Pydantic output from batched LLM triage.
        eval_id: Unique evaluation record identifier.
        revision_id: Foreign key to the evaluated `ContentRevision`.
        word_count: Prose word count of the evaluated revision.
        profile: Target `AudienceProfile` used to weight the 5 axes.
        model_name: LLM model identifier recorded for auditability.
        evaluated_at: ISO-8601 UTC timestamp string.

    Returns:
        Frozen `TriageEvaluation` ready for persistence and Gate 1 rendering.
    """
    # Score and format come from Python, never from LLM-supplied numbers.
    weighted = compute_weighted_score(llm_item.scores, profile)
    rec_format, next_state = map_recommended_format(weighted, llm_item.scores, word_count)
    return TriageEvaluation(
        eval_id=eval_id,
        item_id=llm_item.item_id,
        revision_id=revision_id,
        audience_profile_id=profile.profile_id,
        scores=llm_item.scores,
        weighted_score=weighted,
        recommended_format=rec_format,
        next_state=next_state,
        learner_angles_by_locale=llm_item.learner_angles_by_locale,
        rationale=llm_item.rationale,
        model_name=model_name,
        evaluated_at=evaluated_at,
        recommended_archetype=llm_item.content_archetype,
    )
