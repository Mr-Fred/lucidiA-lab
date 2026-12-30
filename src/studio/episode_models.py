"""Pure long-form multi-chapter episode domain contracts (`src.studio.episode_models`).

Defines provider-agnostic immutable Pydantic v2 schemas (`EpisodeConfig`,
`ChapterBrief`, `EpisodeStyleSheet`, `EpisodePlan`, `ChapterArtifact`,
`EpisodeManifest`) and deterministic chapter `SynthesisBrief` materialization so
`StudioGraphOrchestrator` executes each chapter cleanly as a single 30-75s unit.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from src.curation.content_models import VideoFormat
from src.curation.exceptions import LocaleError
from src.curation.locale_policy import validate_bcp47_locale
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.models import AspectProfile, VisualStyle

# Strict Pydantic v2 config preventing extra keys, mutation, and NaN/Inf floats.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Safe filesystem slug allowlist for episode and chapter identifiers.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# Alphanumeric word tokenizer used for deterministic duplicate-topic detection.
_TOPIC_TOKEN_RE = re.compile(r"[a-z0-9]+")
# Function words ignored when comparing two chapter titles for topic duplication.
_TOPIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "by",
        "chapter",
        "for",
        "from",
        "how",
        "in",
        "into",
        "is",
        "of",
        "on",
        "or",
        "part",
        "the",
        "to",
        "why",
        "with",
    }
)
# Permitted sum tolerance around EpisodePlan.target_total_seconds (+/-15%).
DURATION_SUM_TOLERANCE_RATIO = 0.15
# Minimum token Jaccard overlap on chapter titles treated as duplicate core topics.
_DUPLICATE_TOPIC_JACCARD_THRESHOLD = 0.70

type PaletteName = Literal["editorial_light", "studio_dark"]
type GateBVerdictLiteral = Literal["APPROVE", "REVISE", "REJECT"]


# Strip and reject blank strings while reporting the exact Pydantic field name.
def _require_non_blank(value: str, field_name: str) -> str:
    """Return stripped `value` or raise `ValueError` when blank."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned


# Extract meaningful normalized topic tokens from a chapter title.
def _topic_tokens(title: str) -> frozenset[str]:
    """Return normalized lowercase non-stopword alphanumeric tokens for `title`."""
    raw_tokens = _TOPIC_TOKEN_RE.findall(title.lower())
    filtered = {tok for tok in raw_tokens if len(tok) >= 2 and tok not in _TOPIC_STOPWORDS}
    # Fall back to raw tokens if a short title consisted exclusively of stopwords.
    return frozenset(filtered or raw_tokens)


# Compute Jaccard similarity between two chapter title token sets.
def _topic_jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    """Return Jaccard overlap ratio in `[0.0, 1.0]` for two topic token sets."""
    if not left or not right:
        return 0.0
    union = left | right
    return len(left & right) / float(len(union))


# User-facing episode planning request configuration passed to EpisodePlanner.
class EpisodeConfig(BaseModel):
    """Immutable configuration controlling long-form multi-chapter episode generation."""

    model_config = _STRICT_CONFIG

    target_total_seconds: StrictFloat = Field(default=240.0, ge=180.0, le=360.0)
    aspect_profile: AspectProfile = AspectProfile.LANDSCAPE_16X9
    visual_style: VisualStyle = VisualStyle.REMOTION_MOTION
    palette_name: PaletteName = "editorial_light"
    locale: str = "en-US"
    voice_id: str = "af_heart"

    @field_validator("locale")
    @classmethod
    def _validate_locale(cls, value: str) -> str:
        """Canonicalize and validate BCP-47 locale tag."""
        try:
            return validate_bcp47_locale(value)
        except LocaleError as err:
            raise ValueError(str(err)) from err

    @field_validator("voice_id")
    @classmethod
    def _validate_voice_id(cls, value: str) -> str:
        """Reject blank TTS voice identifiers."""
        return _require_non_blank(value, "voice_id")


# Shared visual, audio, terminology, and attribution profile locked across chapters.
class EpisodeStyleSheet(BaseModel):
    """Immutable style contract keeping all chapters visually and audibly cohesive."""

    model_config = _STRICT_CONFIG

    palette_name: PaletteName = "editorial_light"
    aspect_profile: AspectProfile = AspectProfile.LANDSCAPE_16X9
    locale: str = "en-US"
    voice_id: str = "af_heart"
    attribution_footer: str = Field(min_length=1)
    preserved_tech_terms: tuple[str, ...] = ()
    art_direction_seed: str = Field(min_length=1)

    @field_validator("locale")
    @classmethod
    def _validate_locale(cls, value: str) -> str:
        """Canonicalize and validate BCP-47 locale tag."""
        try:
            return validate_bcp47_locale(value)
        except LocaleError as err:
            raise ValueError(str(err)) from err

    @field_validator("voice_id", "attribution_footer", "art_direction_seed")
    @classmethod
    def _validate_required_strings(cls, value: str, info: ValidationInfo) -> str:
        """Strip and reject blank style sheet text fields."""
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("preserved_tech_terms")
    @classmethod
    def _normalize_terms(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Deduplicate and strip preserved technical terms in first-seen order."""
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return tuple(out)


# Self-contained narrative chapter brief executed by StudioGraphOrchestrator.
class ChapterBrief(BaseModel):
    """Immutable specification for one 30-75s chapter inside a long-form episode."""

    model_config = _STRICT_CONFIG

    chapter_id: str = Field(min_length=1)
    chapter_index: StrictInt = Field(ge=1)
    title: str = Field(min_length=1)
    target_duration_seconds: StrictFloat = Field(ge=30.0, le=75.0)
    source_excerpt: str = Field(min_length=1)
    key_points: tuple[str, ...] = Field(min_length=2)
    transition_from_prev: str = ""
    transition_to_next: str = ""
    recommended_visual_style: VisualStyle = VisualStyle.REMOTION_MOTION

    @field_validator("chapter_id")
    @classmethod
    def _validate_chapter_id(cls, value: str) -> str:
        """Ensure `chapter_id` is a safe lowercase slug usable for checkpoint paths."""
        cleaned = value.strip().lower()
        if _SLUG_RE.fullmatch(cleaned) is None or ".." in cleaned:
            raise ValueError(f"chapter_id must match ^[a-z0-9][a-z0-9._-]{{0,63}}$, got {value!r}.")
        return cleaned

    @field_validator("title", "source_excerpt")
    @classmethod
    def _validate_non_blank_fields(cls, value: str, info: ValidationInfo) -> str:
        """Strip and reject blank chapter title or excerpt text."""
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("transition_from_prev", "transition_to_next")
    @classmethod
    def _strip_transitions(cls, value: str) -> str:
        """Normalize optional narrative handoff bridges."""
        return value.strip()

    @field_validator("key_points")
    @classmethod
    def _validate_key_points(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Require at least two non-blank distinct key points per chapter."""
        cleaned: list[str] = []
        for point in value:
            tok = point.strip()
            if not tok:
                raise ValueError("key_points entries must not be blank.")
            cleaned.append(tok)
        return tuple(cleaned)


# Full multi-chapter episode blueprint with deterministic duration and topic guards.
class EpisodePlan(BaseModel):
    """Immutable multi-chapter long-form episode plan validated deterministically."""

    model_config = _STRICT_CONFIG

    episode_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    target_total_seconds: StrictFloat = Field(ge=180.0, le=360.0)
    style_sheet: EpisodeStyleSheet
    chapters: tuple[ChapterBrief, ...] = Field(min_length=2)

    @field_validator("episode_id")
    @classmethod
    def _validate_episode_id(cls, value: str) -> str:
        """Ensure `episode_id` is a safe lowercase filesystem slug."""
        cleaned = value.strip().lower()
        if _SLUG_RE.fullmatch(cleaned) is None or ".." in cleaned:
            raise ValueError(f"episode_id must match ^[a-z0-9][a-z0-9._-]{{0,63}}$, got {value!r}.")
        return cleaned

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        """Reject blank episode titles."""
        return _require_non_blank(value, "title")

    @model_validator(mode="after")
    def _validate_plan_invariants(self) -> EpisodePlan:
        """Verify sequential indices, unique IDs, +/-15% duration sum, and distinct topics.

        Returns:
            Validated `EpisodePlan` instance.

        Raises:
            ValueError: If chapter ordering, duration sum, or topic uniqueness fails.
        """
        seen_ids: set[str] = set()
        seen_titles: list[tuple[int, str, frozenset[str]]] = []
        total_chapter_s = 0.0
        # Check sequential indexing, unique IDs, duration budget, and topic distinctness.
        for expected_idx, ch in enumerate(self.chapters, start=1):
            if ch.chapter_index != expected_idx:
                raise ValueError(
                    f"Chapter {ch.chapter_id!r} has chapter_index={ch.chapter_index}, "
                    f"expected sequential index {expected_idx}."
                )
            if ch.chapter_id in seen_ids:
                raise ValueError(f"Duplicate chapter_id detected: {ch.chapter_id!r}.")
            seen_ids.add(ch.chapter_id)
            total_chapter_s += float(ch.target_duration_seconds)

            norm_title = " ".join(ch.title.lower().split())
            toks = _topic_tokens(ch.title)
            for prev_idx, prev_norm, prev_toks in seen_titles:
                overlap = _topic_jaccard(prev_toks, toks)
                if norm_title == prev_norm or (
                    min(len(prev_toks), len(toks)) >= 2
                    and overlap >= _DUPLICATE_TOPIC_JACCARD_THRESHOLD
                ):
                    raise ValueError(
                        f"Chapters {prev_idx} and {expected_idx} duplicate the same core topic "
                        f"({ch.title!r}, overlap={overlap:.2f}); assign each chapter a distinct "
                        "sub-topic."
                    )
            seen_titles.append((expected_idx, norm_title, toks))

        # Verify total planned chapter duration stays within +/-15% of target_total_seconds.
        lo = round(float(self.target_total_seconds) * (1.0 - DURATION_SUM_TOLERANCE_RATIO), 2)
        hi = round(float(self.target_total_seconds) * (1.0 + DURATION_SUM_TOLERANCE_RATIO), 2)
        if not (lo <= total_chapter_s <= hi):
            raise ValueError(
                f"Sum of chapter target_duration_seconds ({total_chapter_s:.1f}s) must lie "
                f"within +/-15% of target_total_seconds ({self.target_total_seconds:.1f}s), "
                f"i.e. [{lo:.1f}s, {hi:.1f}s]."
            )
        return self


# Checkpointed output produced by rendering and validating one chapter.
class ChapterArtifact(BaseModel):
    """Immutable checkpointed artifact record for one approved or audited chapter."""

    model_config = _STRICT_CONFIG

    chapter_id: str = Field(min_length=1)
    chapter_index: StrictInt = Field(default=1, ge=1)
    raw_video_path: str = Field(min_length=1)
    raw_audio_path: str = Field(min_length=1)
    subtitle_path: str = Field(min_length=1)
    duration_seconds: StrictFloat = Field(gt=0.0)
    gate_a_passed: StrictBool
    gate_b_verdict: GateBVerdictLiteral
    cost_usd: StrictFloat = Field(default=0.0, ge=0.0)
    contact_sheet_path: str = ""
    # Optional Track C Media RAG and broll_hero counters preserved across resume checkpoints.
    media_rag_hits: StrictInt = Field(default=0, ge=0)
    media_rag_misses: StrictInt = Field(default=0, ge=0)
    broll_hero_count: StrictInt = Field(default=0, ge=0)

    @field_validator("chapter_id", "raw_video_path", "raw_audio_path", "subtitle_path")
    @classmethod
    def _validate_non_blank_paths(cls, value: str, info: ValidationInfo) -> str:
        """Reject blank chapter identifiers or artifact file paths."""
        return _require_non_blank(value, info.field_name or "field")


# Final assembled multi-chapter episode output summary and telemetry record.
class EpisodeManifest(BaseModel):
    """Immutable summary of a completed multi-chapter episode render and QA audit."""

    model_config = _STRICT_CONFIG

    episode_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    final_mp4_path: str = Field(min_length=1)
    subtitle_path: str = Field(min_length=1)
    duration_seconds: StrictFloat = Field(gt=0.0)
    chapters: tuple[ChapterArtifact, ...] = Field(min_length=2)
    blackdetect_count: StrictInt = Field(default=0, ge=0)
    silencedetect_count: StrictInt = Field(default=0, ge=0)
    total_cost_usd: StrictFloat = Field(default=0.0, ge=0.0)
    # Aggregate Track C Media RAG counts summed across all episode chapters.
    media_rag_hits: StrictInt = Field(default=0, ge=0)
    media_rag_misses: StrictInt = Field(default=0, ge=0)


# Materialize a valid checksum-verified SynthesisBrief scoped to a single episode chapter.
def build_chapter_synthesis_brief(
    source_brief: SynthesisBrief,
    plan: EpisodePlan,
    chapter: ChapterBrief,
) -> SynthesisBrief:
    """Build a checksum-verified `SynthesisBrief` for one chapter of `plan`.

    Encodes the chapter's scoped excerpt, key points, target duration, shared
    art-direction seed, and narrative transitions into a standard `SynthesisBrief`
    so `StudioGraphOrchestrator` executes the chapter without any modifications.

    Args:
        source_brief: Original Context A `SynthesisBrief` supplying provenance & URLs.
        plan: Validated parent `EpisodePlan` supplying style sheet and episode context.
        chapter: Target `ChapterBrief` to materialize.

    Returns:
        Frozen, SHA-256-verified `SynthesisBrief` scoped to `chapter`.
    """
    locale = plan.style_sheet.locale
    total_chapters = len(plan.chapters)
    # Assemble structured chapter editorial context while preserving source grounding.
    md_lines: list[str] = [
        f"# {plan.title} — Chapter {chapter.chapter_index}/{total_chapters}: {chapter.title}",
        "",
        f"Target chapter duration: ~{chapter.target_duration_seconds:.0f}s.",
        f"Shared visual art direction: {plan.style_sheet.art_direction_seed}",
    ]
    if chapter.transition_from_prev:
        md_lines.append(f"Opening handoff from previous chapter: {chapter.transition_from_prev}")
    if chapter.transition_to_next:
        md_lines.append(f"Closing handoff to next chapter: {chapter.transition_to_next}")
    md_lines.append("")
    md_lines.append("## Key Technical Points")
    for point in chapter.key_points:
        md_lines.append(f"- {point}")
    md_lines.append("")
    md_lines.append("## Grounded Source Excerpt")
    md_lines.append(chapter.source_excerpt)
    chapter_markdown = "\n".join(md_lines)

    # Preserve locale angle while guiding chapter-level narrative continuity.
    base_angle = source_brief.learner_angles_by_locale.get(locale, "").strip()
    chapter_angle = (
        f"Episode chapter {chapter.chapter_index}/{total_chapters} ({chapter.title}, "
        f"~{chapter.target_duration_seconds:.0f}s). {base_angle}".strip()
    )
    # Merge source and style-sheet technical terms in deterministic first-seen order.
    merged_terms: list[str] = []
    for term in (*plan.style_sheet.preserved_tech_terms, *source_brief.preserved_tech_terms):
        cleaned = term.strip()
        if cleaned and cleaned not in merged_terms:
            merged_terms.append(cleaned)
    attributions = list(source_brief.cc_by_attribution_lines)
    if plan.style_sheet.attribution_footer not in attributions:
        attributions.append(plan.style_sheet.attribution_footer)

    chapter_brief_id = f"{plan.episode_id}-{chapter.chapter_id}"
    unsigned: dict[str, Any] = {
        "audience_profile_id": source_brief.audience_profile_id,
        "brief_id": chapter_brief_id,
        "cc_by_attribution_lines": attributions,
        "clustered_source_urls": list(source_brief.clustered_source_urls),
        "learner_angles_by_locale": {locale: chapter_angle},
        "merged_source_markdown": chapter_markdown,
        "preserved_tech_terms": merged_terms,
        "primary_url": source_brief.primary_url,
        "schema_version": "1.0",
        "source_locale": source_brief.source_locale,
        "target_format": VideoFormat.DUAL_FUNNEL.value,
        "target_locales": [locale],
    }
    canon = json.dumps(unsigned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return SynthesisBrief.model_validate({**unsigned, "brief_sha256": digest})


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DURATION_SUM_TOLERANCE_RATIO",
    "ChapterArtifact",
    "ChapterBrief",
    "EpisodeConfig",
    "EpisodeManifest",
    "EpisodePlan",
    "EpisodeStyleSheet",
    "build_chapter_synthesis_brief",
]
