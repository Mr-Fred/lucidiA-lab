"""Pure ADK-free graph state models and Gate 2 artifact helpers (`src.studio.graph_state`).

Defines strict immutable Pydantic v2 run status, per-locale scene outcomes,
resumable HITL Gate 2 checkpoints, French-first locale ordering, and atomic
traversal-safe Gate 2 Markdown review sheet persistence with zero `google.adk`
or `src.adapters` dependencies.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from src.curation.exceptions import LocaleError
from src.curation.locale_policy import validate_bcp47_locale
from src.studio.exceptions import StudioError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneArtifact,
    SceneBlueprint,
    VisualStyle,
)

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Safe filesystem slug allowlist rejecting whitespace, separators, and oversize IDs.
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


# Macro-level workflow states across HITL Gate 2 pause, success, and rescue paths.
class StudioRunStatus(StrEnum):
    """Terminal or paused execution status of a Studio ADK 2.0 graph run."""

    AWAITING_HITL_GATE2 = "AWAITING_HITL_GATE2"
    COMPLETED = "COMPLETED"
    HITL_GATE2_RESCUE = "HITL_GATE2_RESCUE"


# Promote French (`fr-FR` first, else first `fr*`) to index 0 for master coding.
def order_locales_french_first(target_locales: Sequence[str]) -> tuple[str, ...]:
    """Canonicalize, deduplicate, and promote French primary locale to index 0.

    Args:
        target_locales: Non-empty sequence of target BCP-47 locale tags.

    Returns:
        Ordered tuple of unique canonical BCP-47 tags with `"fr-FR"` (or the
        first `"fr"` / `"fr-*"` tag) moved to index 0 when present.

    Raises:
        LocaleError: If `target_locales` is empty or contains an invalid BCP-47 tag.
    """
    if not target_locales:
        raise LocaleError("target_locales must contain at least one BCP-47 locale.")
    seen: set[str] = set()
    deduped: list[str] = []
    # Canonicalize tags via `validate_bcp47_locale` while preserving first-seen order.
    for raw in target_locales:
        canonical = validate_bcp47_locale(raw)
        if canonical not in seen:
            seen.add(canonical)
            deduped.append(canonical)

    # Prefer exact `fr-FR` as the master locale; fall back to the first `fr` / `fr-*` tag.
    primary_idx: int | None = None
    if "fr-FR" in seen:
        primary_idx = deduped.index("fr-FR")
    else:
        for idx, loc in enumerate(deduped):
            if loc == "fr" or loc.startswith("fr-"):
                primary_idx = idx
                break
    # Keep existing order when no French locale exists or French is already first.
    if primary_idx is None or primary_idx == 0:
        return tuple(deduped)
    primary = deduped.pop(primary_idx)
    return (primary, *deduped)


# Traversal-safe atomic writer for Stage A HITL Gate 2 Markdown review sheets.
def write_gate2_review_sheet(
    reviews_dir: Path,
    brief_id: str,
    locale: str,
    markdown: str,
) -> Path:
    """Atomically write a localized HITL Gate 2 Markdown review sheet.

    Args:
        reviews_dir: Target directory receiving Gate 2 Markdown review sheets.
        brief_id: Brief identifier validated against strict slug and traversal rules.
        locale: Target BCP-47 locale tag validated before path construction.
        markdown: Rendered UTF-8 Markdown content to persist.

    Returns:
        Resolved `Path` to the written review Markdown file.

    Raises:
        ValueError: If `brief_id` fails slug safety or resolved path escapes `reviews_dir`.
        LocaleError: If `locale` fails BCP-47 validation.
        StudioError: If directory creation, temp-file write, or atomic replace fails.
    """
    # Reject empty strings, traversal segments, and separators before touching any path.
    if (
        not brief_id
        or not brief_id.strip()
        or ".." in brief_id
        or "/" in brief_id
        or "\\" in brief_id
        or "\x00" in brief_id
        or _SAFE_SLUG_RE.fullmatch(brief_id) is None
    ):
        raise ValueError(f"Unsafe or invalid brief_id for review sheet: {brief_id!r}")

    # Validate locale tag independently so filename composition cannot escape base_dir.
    canonical_locale = validate_bcp47_locale(locale)
    base_dir = reviews_dir.resolve()
    out_path = (base_dir / f"{brief_id}_{canonical_locale}_review.md").resolve()
    # Defense-in-depth containment verification after resolving symlinks and relative parts.
    if not out_path.is_relative_to(base_dir):
        raise ValueError(f"Review sheet path {out_path} escapes reviews_dir {base_dir}.")

    tmp_name: str | None = None
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        # Write UTF-8 content to a same-directory temp file so os.replace stays atomic.
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=base_dir,
            prefix=".tmp-",
            delete=False,
        ) as tmp:
            written_path = tmp.name
            tmp_name = written_path
            tmp.write(markdown)
            tmp.flush()
        # Close the temporary handle prior to `os.replace` to avoid Windows sharing locks.
        os.replace(written_path, out_path)
    except OSError as err:
        # Remove orphaned temp files when directory creation, write, or replace fails.
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise StudioError(f"Failed to write Gate 2 review sheet {out_path}: {err}") from err
    return out_path


# Validate non-blank string mappings while preserving insertion order.
def _copy_non_blank_paths(mapping: dict[str, str], label: str) -> dict[str, str]:
    """Copy a locale-to-path mapping while validating non-blank values.

    Args:
        mapping: Source mapping of locale tags to filesystem paths.
        label: Diagnostic field label for error reporting.

    Returns:
        Defensive shallow copy preserving insertion order.

    Raises:
        ValueError: If any path string is empty or whitespace-only.
    """
    cleaned: dict[str, str] = {}
    for key, raw_path in mapping.items():
        stripped = raw_path.strip()
        if not stripped:
            raise ValueError(f"{label}[{key!r}] must not be blank.")
        cleaned[key] = stripped
    return cleaned


# Immutable per-locale outcome capturing Stage B audio QA and Stage C render/QA outputs.
class LocaleSceneResult(BaseModel):
    """Frozen per-locale execution outcome across Stage B audio and Stage C visual QA."""

    model_config = _STRICT_CONFIG

    locale: str = Field(min_length=2)
    status: Literal["APPROVED", "HITL_GATE2_RESCUE"]
    artifact: SceneArtifact | None = None
    audio_path: str | None = None
    alignment: AlignmentTrack | None = None
    compile_tries: StrictInt = Field(default=0, ge=0, le=3)
    visual_tries: StrictInt = Field(default=0, ge=0, le=3)
    audio_tries: StrictInt = Field(default=0, ge=0, le=3)
    reused_master_code: StrictBool = False
    needs_human_visual_spot_check: StrictBool = False
    rescue_reasons: tuple[str, ...] = ()

    @field_validator("locale")
    @classmethod
    def _validate_locale(cls, value: str) -> str:
        """Validate and canonicalize the result's BCP-47 locale tag.

        Args:
            value: Raw BCP-47 locale string.

        Returns:
            Canonicalized BCP-47 locale identifier.

        Raises:
            ValueError: If `value` fails BCP-47 validation.
        """
        # Delegate BCP-47 validation to the pure curation locale policy.
        try:
            return validate_bcp47_locale(value)
        except LocaleError as err:
            raise ValueError(str(err)) from err

    @model_validator(mode="after")
    def _validate_result_invariants(self) -> LocaleSceneResult:
        """Verify completeness and locale alignment of `APPROVED` outcomes.

        Returns:
            Validated `LocaleSceneResult` instance.

        Raises:
            ValueError: If `APPROVED` lacks matching `artifact`, `audio_path`, or `alignment`.
        """
        if self.status == "APPROVED":
            # Approved outcomes must carry locale-matched artifact, audio path, and alignment.
            if self.artifact is None or self.artifact.locale != self.locale:
                raise ValueError("APPROVED LocaleSceneResult requires locale-matched artifact.")
            if self.audio_path is None or not self.audio_path.strip():
                raise ValueError("APPROVED LocaleSceneResult requires a non-blank audio_path.")
            if self.alignment is None or self.alignment.locale != self.locale:
                raise ValueError("APPROVED LocaleSceneResult requires locale-matched alignment.")
        return self


# Resumable Stage A checkpoint emitted before HITL Gate 2 pause and accepted on resume.
class StudioGraphCheckpoint(BaseModel):
    """Immutable Stage A checkpoint binding storyboard blueprint, packs, and Gate 2 state."""

    model_config = _STRICT_CONFIG

    brief_id: str = Field(min_length=1)
    visual_style: VisualStyle
    aspect_profile: AspectProfile
    profile_id: str = Field(min_length=1)
    blueprint: SceneBlueprint
    locale_packs: dict[str, LocalizedScriptPack]
    review_paths: dict[str, str]
    gate2_approved: StrictBool = False

    @field_validator("brief_id", "profile_id")
    @classmethod
    def _strip_required_slug(cls, value: str) -> str:
        """Strip and reject blank string identifiers.

        Args:
            value: Raw identifier string.

        Returns:
            Trimmed non-empty identifier string.

        Raises:
            ValueError: If `value` is empty or whitespace-only.
        """
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Identifier field must not be blank.")
        return cleaned

    @field_validator("locale_packs")
    @classmethod
    def _copy_locale_packs(
        cls, value: dict[str, LocalizedScriptPack]
    ) -> dict[str, LocalizedScriptPack]:
        """Return a defensive insertion-ordered copy of `locale_packs`.

        Args:
            value: Mapping of locale tag to `LocalizedScriptPack`.

        Returns:
            Shallow copy preserving French-first insertion order.
        """
        # Preserve French-first insertion order instead of sorting keys alphabetically.
        return dict(value.items())

    @field_validator("review_paths")
    @classmethod
    def _copy_review_paths(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate non-blank review paths and return a defensive copy.

        Args:
            value: Mapping of locale tag to Gate 2 Markdown review file path.

        Returns:
            Defensive copy preserving insertion order.
        """
        return _copy_non_blank_paths(value, "review_paths")

    @model_validator(mode="after")
    def _validate_checkpoint_consistency(self) -> StudioGraphCheckpoint:
        """Enforce French-first locale ordering and brief/pack/review parity.

        Returns:
            Validated `StudioGraphCheckpoint` instance.

        Raises:
            ValueError: If `locale_packs`, `blueprint`, or `review_paths` fail checks.
        """
        if not self.locale_packs:
            raise ValueError("locale_packs must contain at least one locale.")
        # Verify French-first canonical deduplicated key order on `locale_packs`.
        keys = tuple(self.locale_packs.keys())
        try:
            expected_order = order_locales_french_first(keys)
        except LocaleError as err:
            raise ValueError(str(err)) from err
        if keys != expected_order:
            raise ValueError("locale_packs keys must be canonical, deduplicated, and French-first.")
        if self.blueprint.brief_id != self.brief_id:
            raise ValueError(
                f"blueprint.brief_id {self.blueprint.brief_id!r} != {self.brief_id!r}."
            )
        # Require exact key parity across `locale_packs` and `review_paths`.
        if set(self.review_paths) != set(keys):
            raise ValueError("review_paths keys must match locale_packs keys exactly.")
        for key, pack in self.locale_packs.items():
            if pack.locale != key:
                raise ValueError(f"locale_packs[{key!r}].locale {pack.locale!r} != {key!r}.")
        return self


# Final output model returned by `StudioGraphOrchestrator.run`.
class StudioRunResult(BaseModel):
    """Immutable macro-run summary covering Gate 2 pause, completion, or rescue."""

    model_config = _STRICT_CONFIG

    status: StudioRunStatus
    checkpoint: StudioGraphCheckpoint
    locale_results: dict[str, LocaleSceneResult] = Field(default_factory=dict)
    review_paths: dict[str, str] = Field(default_factory=dict)

    @field_validator("locale_results")
    @classmethod
    def _copy_locale_results(
        cls, value: dict[str, LocaleSceneResult]
    ) -> dict[str, LocaleSceneResult]:
        """Return a defensive insertion-ordered copy of `locale_results`.

        Args:
            value: Mapping from locale tag to `LocaleSceneResult`.

        Returns:
            Defensive shallow copy isolating frozen state from caller mutations.
        """
        return dict(value.items())

    @field_validator("review_paths")
    @classmethod
    def _copy_result_paths(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate non-blank review paths and return a defensive copy.

        Args:
            value: Mapping of locale tag to Gate 2 Markdown review file path.

        Returns:
            Defensive copy preserving insertion order.
        """
        return _copy_non_blank_paths(value, "review_paths")

    @model_validator(mode="after")
    def _validate_run_invariants(self) -> StudioRunResult:
        """Verify status-specific invariants across checkpoint and per-locale results.

        Returns:
            Validated `StudioRunResult` instance.

        Raises:
            ValueError: If locale keys, Gate 2 approval, or terminal status conflict.
        """
        for key, result in self.locale_results.items():
            if result.locale != key:
                raise ValueError(f"locale_results[{key!r}].locale {result.locale!r} != {key!r}.")

        # Paused runs return before Stage B/C and must have empty per-locale results.
        if self.status is StudioRunStatus.AWAITING_HITL_GATE2:
            if self.locale_results:
                raise ValueError("AWAITING_HITL_GATE2 must have empty locale_results.")
            return self

        # Completed and rescue runs require Gate 2 approval and full per-locale results.
        if not self.checkpoint.gate2_approved:
            raise ValueError(f"{self.status.value} requires checkpoint.gate2_approved=True.")
        if set(self.locale_results) != set(self.checkpoint.locale_packs):
            raise ValueError("locale_results keys must match checkpoint.locale_packs exactly.")
        if self.status is StudioRunStatus.COMPLETED:
            if any(res.status != "APPROVED" for res in self.locale_results.values()):
                raise ValueError("COMPLETED requires all locale_results to have status='APPROVED'.")
        elif not any(res.status == "HITL_GATE2_RESCUE" for res in self.locale_results.values()):
            raise ValueError(
                "HITL_GATE2_RESCUE requires at least one locale_result with "
                "status='HITL_GATE2_RESCUE'."
            )
        return self


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "LocaleSceneResult",
    "StudioGraphCheckpoint",
    "StudioRunResult",
    "StudioRunStatus",
    "order_locales_french_first",
    "write_gate2_review_sheet",
]
