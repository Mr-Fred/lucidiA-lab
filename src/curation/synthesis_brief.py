"""Immutable `SynthesisBrief` v1 handoff contract and HITL Gate 1 digest renderer.

Bridges Context A (Adaptive Curation) to Context B (Multi-Lingual Manim Studio)
via a deterministic, language-neutral JSON payload carrying merged CC-BY-4.0
attributions, validated BCP-47 fan-out locales, and canonical SHA-256 integrity.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_serializer,
    field_validator,
)

from src.curation.content_models import (
    ContentArchetype,
    ContentItem,
    ContentState,
    VideoFormat,
)
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.exceptions import ContentStateError, SchemaValidationError
from src.curation.locale_policy import resolve_target_locales, validate_bcp47_locale
from src.curation.triage_scoring import TriageEvaluation, freeze_locale_map

_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Markdown-active characters escaped when untrusted text is embedded in the digest.
_MD_ACTIVE_RE = re.compile(r"([\\`\[\]<>])")


class SynthesisBrief(BaseModel):
    """Immutable versioned Context A -> Context B handoff contract (v1)."""

    model_config = _STRICT_CONFIG

    brief_id: str = Field(min_length=1)
    schema_version: Literal["1.0"] = "1.0"
    source_locale: str = Field(min_length=2)
    target_locales: tuple[str, ...] = Field(min_length=1)
    audience_profile_id: str = Field(min_length=1)
    primary_url: str = Field(min_length=8)
    clustered_source_urls: tuple[str, ...]
    cc_by_attribution_lines: tuple[str, ...] = Field(min_length=1)
    merged_source_markdown: str = Field(min_length=1)
    target_format: VideoFormat
    content_archetype: ContentArchetype = ContentArchetype.CONCEPT_EXPLAINER
    learner_angles_by_locale: Mapping[str, str]
    preserved_tech_terms: tuple[str, ...]
    brief_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("learner_angles_by_locale")
    @classmethod
    def _freeze_angles(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        """Wrap the angle map in a read-only proxy so tampering cannot desync the hash."""
        return freeze_locale_map(value)

    @field_serializer("learner_angles_by_locale")
    def _serialize_angles(self, value: Mapping[str, str]) -> dict[str, str]:
        """Serialize the read-only map as a key-sorted plain dict for JSON output."""
        return dict(sorted(value.items()))

    @field_validator("cc_by_attribution_lines")
    @classmethod
    def _validate_non_blank_attributions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject blank CC-BY attribution lines to preserve license compliance."""
        if any(not line.strip() for line in value):
            raise ValueError("Attribution lines must be non-blank.")
        return value


def compute_brief_sha256(fields: Mapping[str, Any]) -> str:
    """Hash canonical UTF-8 JSON of all contract fields except `brief_sha256`.

    Args:
        fields: JSON-compatible unsigned brief payload.

    Returns:
        64-character lowercase SHA-256 hex digest.
    """
    # sort_keys + compact separators make the byte stream independent of dict order.
    canonical_json = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


# Backwards-compatible internal alias retained for existing callers/tests.
_digest_fields = compute_brief_sha256


def verify_brief_integrity(brief: SynthesisBrief) -> bool:
    """Recompute the canonical SHA-256 of `brief` and compare to `brief.brief_sha256`.

    Supports both PR #53 briefs (which hash `content_archetype`) and legacy
    pre-PR-#53 JSON briefs (which omitted `content_archetype` and default to
    `CONCEPT_EXPLAINER`) without weakening tamper detection.

    Args:
        brief: Brief to verify (e.g., after loading from disk).

    Returns:
        True when the stored digest matches the recomputed digest.
    """
    # Rebuild the unsigned payload exactly as the builder hashed it.
    unsigned = brief.model_dump(mode="json", exclude={"brief_sha256"})
    if hmac.compare_digest(compute_brief_sha256(unsigned), brief.brief_sha256):
        return True
    # Allow pre-PR-#53 briefs hashed before content_archetype existed (default archetype only).
    if brief.content_archetype is ContentArchetype.CONCEPT_EXPLAINER:
        legacy_unsigned = brief.model_dump(
            mode="json", exclude={"brief_sha256", "content_archetype"}
        )
        return hmac.compare_digest(compute_brief_sha256(legacy_unsigned), brief.brief_sha256)
    return False


def _dedupe_preserving_order(items: Sequence[str]) -> tuple[str, ...]:
    """Return unique stripped non-empty strings in first-seen order.

    Args:
        items: Sequence of raw strings to normalize and deduplicate.

    Returns:
        Ordered tuple of unique NFC-normalized strings.
    """
    # `seen` gives O(1) membership checks while `ordered` keeps first-seen order.
    seen: set[str] = set()
    ordered: list[str] = []
    # Preserve deterministic insertion order so canonical SHA-256 stays stable.
    for raw in items:
        cleaned = normalize_unicode_nfc(raw).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return tuple(ordered)


def build_synthesis_brief(
    *,
    brief_id: str,
    primary_item: ContentItem,
    evaluation: TriageEvaluation,
    clustered_items: Sequence[ContentItem],
    target_locales: Sequence[str],
    target_format: VideoFormat,
    merged_source_markdown: str,
    preserved_tech_terms: Sequence[str],
    content_archetype: ContentArchetype | None = None,
) -> SynthesisBrief:
    """Build an immutable `SynthesisBrief` v1 with deterministic canonical SHA-256.

    Args:
        brief_id: Unique brief identifier.
        primary_item: Canonical primary `ContentItem` approved at HITL Gate 1.
        evaluation: Associated `TriageEvaluation` carrying cohort and locale angles.
        clustered_items: Secondary near-duplicate items whose URLs and CC-BY
            attributions must be merged into the handoff contract.
        target_locales: Non-empty BCP-47 locales approved for native fan-out.
        target_format: Approved publishing format (`DUAL_FUNNEL` or `SHORT_ONLY`).
        merged_source_markdown: Clean merged source Markdown body.
        preserved_tech_terms: English CS/AI terms protected from translation.
        content_archetype: Optional Gate 1 archetype override; defaults to
            `evaluation.recommended_archetype` when omitted.

    Returns:
        Frozen, schema-valid `SynthesisBrief` v1 with computed `brief_sha256`.

    Raises:
        ContentStateError: If `primary_item` is not `APPROVED_FOR_SYNTHESIS`.
        LocaleError: If `source_locale` or any `target_locales` tag is invalid.
        SchemaValidationError: If `evaluation` belongs to another item, or any brief
            field fails strict Pydantic validation.
    """
    # Only Gate-1-approved items may cross into Context B; evaluation must match the item.
    if primary_item.lifecycle_state is not ContentState.APPROVED_FOR_SYNTHESIS:
        raise ContentStateError(
            f"Item {primary_item.item_id!r} is {primary_item.lifecycle_state.value}, "
            "not APPROVED_FOR_SYNTHESIS."
        )
    if evaluation.item_id != primary_item.item_id:
        raise SchemaValidationError(
            f"Evaluation item_id {evaluation.item_id!r} != primary item {primary_item.item_id!r}."
        )
    # Validate and canonicalize source + fan-out BCP-47 locales before hashing.
    source_locale = validate_bcp47_locale(primary_item.source_locale)
    resolved_profiles = resolve_target_locales(target_locales)
    canonical_targets = tuple(profile.locale for profile in resolved_profiles)

    # Merge primary + clustered attributions to preserve CC-BY-4.0 provenance.
    all_items = (primary_item, *clustered_items)
    clustered_urls = _dedupe_preserving_order([item.canonical_url for item in clustered_items])
    attributions = _dedupe_preserving_order([item.attribution_text for item in all_items])
    clean_markdown = normalize_unicode_nfc(merged_source_markdown).strip()
    clean_terms = _dedupe_preserving_order(list(preserved_tech_terms))
    # Sort locale angle keys so dictionary insertion order cannot perturb SHA-256.
    clean_angles = {
        validate_bcp47_locale(loc): normalize_unicode_nfc(angle).strip()
        for loc, angle in sorted(evaluation.learner_angles_by_locale.items())
    }

    # Inherit Stage-1 recommended archetype unless explicitly overridden at Gate 1.
    resolved_archetype = (
        content_archetype if content_archetype is not None else evaluation.recommended_archetype
    )
    # Hash every contract field except brief_sha256 itself.
    fields: dict[str, Any] = {
        "audience_profile_id": evaluation.audience_profile_id,
        "brief_id": brief_id.strip(),
        "cc_by_attribution_lines": list(attributions),
        "clustered_source_urls": list(clustered_urls),
        "content_archetype": resolved_archetype.value,
        "learner_angles_by_locale": clean_angles,
        "merged_source_markdown": clean_markdown,
        "preserved_tech_terms": list(clean_terms),
        "primary_url": primary_item.canonical_url,
        "schema_version": "1.0",
        "source_locale": source_locale,
        "target_format": target_format.value,
        "target_locales": list(canonical_targets),
    }
    digest = compute_brief_sha256(fields)

    # Validate final handoff contract under strict extra="forbid" Pydantic rules.
    try:
        return SynthesisBrief(
            brief_id=brief_id.strip(),
            source_locale=source_locale,
            target_locales=canonical_targets,
            audience_profile_id=evaluation.audience_profile_id,
            primary_url=primary_item.canonical_url,
            clustered_source_urls=clustered_urls,
            cc_by_attribution_lines=attributions,
            merged_source_markdown=clean_markdown,
            target_format=target_format,
            content_archetype=resolved_archetype,
            learner_angles_by_locale=clean_angles,
            preserved_tech_terms=clean_terms,
            brief_sha256=digest,
        )
    except ValidationError as err:
        raise SchemaValidationError(f"SynthesisBrief validation failed: {err}") from err


def _sanitize_inline(text: str) -> str:
    """Neutralize untrusted text for single-line Markdown embedding.

    Args:
        text: Untrusted scraped or LLM-authored string.

    Returns:
        One-line string with control/line-separator characters replaced by spaces,
        whitespace collapsed, and Markdown-active characters backslash-escaped.
    """
    # Cc covers CR/LF/TAB/NUL; Zl/Zp are Unicode line/paragraph separators.
    flattened = "".join(
        " " if unicodedata.category(ch) in {"Cc", "Zl", "Zp"} else ch for ch in text
    )
    # Escape link/heading/HTML-significant characters so scraped text stays literal.
    return _MD_ACTIVE_RE.sub(r"\\\1", " ".join(flattened.split()))


def render_gate1_digest_markdown(
    evaluations: Sequence[TriageEvaluation],
    items_by_id: Mapping[str, ContentItem],
    generated_at: str,
) -> str:
    """Render a deterministic Markdown HITL Gate 1 triage digest for human review.

    Args:
        evaluations: Scored `TriageEvaluation` candidates from Stage-1 triage.
        items_by_id: Lookup map from `item_id` to `ContentItem` for titles/URLs.
        generated_at: ISO-8601 UTC timestamp for the digest header.

    Returns:
        Formatted Markdown digest ranked by `weighted_score` descending.
    """
    # Tie-break equal scores by item_id to keep digest snapshots deterministic.
    # Sanitized fields below prevent scraped titles from forging headings or links.
    ranked = sorted(evaluations, key=lambda ev: (-ev.weighted_score, ev.item_id))
    lines = [
        "# HITL Gate 1 — Triage Digest",
        "",
        f"- **Generated At:** `{generated_at}`",
        f"- **Candidates:** {len(ranked)}",
        "",
    ]
    for rank, ev in enumerate(ranked, start=1):
        item = items_by_id.get(ev.item_id)
        title = _sanitize_inline(item.title if item is not None else ev.item_id)
        url = item.canonical_url if item is not None else "unknown"
        fmt_label = ev.recommended_format.value if ev.recommended_format else "HUMAN_CHOICE"
        # Present score breakdown and locale angles for rapid human sign-off.
        lines.extend(
            [
                f"## {rank}. {title} (`{ev.weighted_score:.2f}/100` — `{fmt_label}`)",
                f"- **Item ID:** `{ev.item_id}` | **State:** `{ev.next_state.value}` "
                f"| **Archetype:** `{ev.recommended_archetype.value}`",
                f"- **Source URL:** {url}",
                f"- **Scores:** depth={ev.scores.conceptual_depth}, "
                f"visual={ev.scores.visual_explainability}, "
                f"relevance={ev.scores.learner_relevance}, "
                f"gap={ev.scores.language_gap}, hook={ev.scores.hook_strength}",
                f"- **Rationale:** {_sanitize_inline(ev.rationale)}",
            ]
        )
        for loc, angle in sorted(ev.learner_angles_by_locale.items()):
            lines.append(f"- **Angle (`{loc}`):** {_sanitize_inline(angle)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
