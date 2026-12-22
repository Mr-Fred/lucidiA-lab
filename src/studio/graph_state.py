"""Pure ADK-free HITL contracts, JSON-safe run state, and Gate 2 helpers (`src.studio.graph_state`).

Defines strict immutable Pydantic v2 HITL decision contracts, workflow result
models, mutable JSON-serializable run state for ADK session persistence,
French-first locale ordering, and atomic traversal-safe Gate 2 Markdown review
sheet persistence with zero `google.adk` or `src.adapters` dependencies.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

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
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.exceptions import StudioError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneArtifact,
    SceneBlueprint,
    VisualStyle,
)
from src.studio.pixel_qa import FrameTelemetry

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Mutable JSON-safe config for session-persisted ADK working state.
_STATE_CONFIG = ConfigDict(extra="forbid", allow_inf_nan=False)
# Safe filesystem slug allowlist rejecting whitespace, separators, and oversize IDs.
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")

type HitlKind = Literal["clarification", "gate2", "rescue"]
_PREFIX_TO_KIND: dict[str, HitlKind] = {
    "clarify": "clarification",
    "gate2": "gate2",
    "rescue": "rescue",
}


# Macro-level workflow states across HITL pauses, rejection, completion, and abort.
class StudioGraphStatus(StrEnum):
    """Execution or terminal status of a native ADK Studio workflow session."""

    AWAITING_HITL_CLARIFICATION = "AWAITING_HITL_CLARIFICATION"
    AWAITING_HITL_GATE2 = "AWAITING_HITL_GATE2"
    AWAITING_HITL_RESCUE = "AWAITING_HITL_RESCUE"
    REJECTED_AT_GATE2 = "REJECTED_AT_GATE2"
    COMPLETED = "COMPLETED"
    ABORTED_AT_RESCUE = "ABORTED_AT_RESCUE"


# Shared status-to-kind mapping validating AWAITING_* pause consistency.
_AWAITING_STATUS_KIND: dict[StudioGraphStatus, HitlKind] = {
    StudioGraphStatus.AWAITING_HITL_CLARIFICATION: "clarification",
    StudioGraphStatus.AWAITING_HITL_GATE2: "gate2",
    StudioGraphStatus.AWAITING_HITL_RESCUE: "rescue",
}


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


# Strictly typed human responses accepted by ADK RequestInput HITL nodes.
class Gate2Decision(BaseModel):
    """Human reviewer decision payload for HITL Gate 2."""

    model_config = _STRICT_CONFIG

    decision: Literal["approve", "revise", "reject"]
    human_notes: str = ""


# Optional clarification payload allowing skip or free-text answer.
class ClarificationResponse(BaseModel):
    """Human reviewer response payload when Stage A flags unclear items."""

    model_config = _STRICT_CONFIG

    answer: str = ""
    skip_unclear_items: StrictBool = False


# Bounded retry-exhaustion intervention decision at HITL rescue.
class RescueDecision(BaseModel):
    """Human intervention decision after bounded Stage B/C retry exhaustion."""

    model_config = _STRICT_CONFIG

    decision: Literal["retry_with_guidance", "approve", "abort"]
    guidance: str = ""


# Lookup table mapping HITL kind strings to their strict Pydantic response model.
HITL_RESPONSE_MODELS: dict[str, type[BaseModel]] = {
    "clarification": ClarificationResponse,
    "gate2": Gate2Decision,
    "rescue": RescueDecision,
}


# Map deterministic interrupt_id prefixes (`clarify:`, `gate2:`, `rescue:`) to HITL kind.
def hitl_kind_for_interrupt(interrupt_id: str) -> HitlKind:
    """Resolve HITL interrupt kind from an `interrupt_id` prefix.

    Args:
        interrupt_id: Structured interrupt identifier (`<prefix>:<brief_id>:...`).

    Returns:
        Canonical HITL kind (`"clarification"`, `"gate2"`, or `"rescue"`).

    Raises:
        StudioError: If `interrupt_id` lacks a recognized prefix.
    """
    prefix = interrupt_id.split(":", maxsplit=1)[0]
    kind = _PREFIX_TO_KIND.get(prefix)
    if kind is None:
        raise StudioError(f"Unrecognized HITL interrupt_id prefix: {interrupt_id!r}")
    return kind


# Serialized descriptor surfaced to callers when ADK yields RequestInput.
class PendingHitlInterrupt(BaseModel):
    """Frozen descriptor of an active ADK `RequestInput` pause."""

    model_config = _STRICT_CONFIG

    kind: HitlKind
    interrupt_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    message: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


# Compact JSON-safe reference to a versioned binary artifact persisted via ArtifactStorePort.
class ArtifactVersionRef(BaseModel):
    """Frozen lightweight pointer to a versioned Studio artifact (no raw bytes)."""

    model_config = _STRICT_CONFIG

    filename: str = Field(min_length=1)
    version: StrictInt = Field(ge=0)
    mime_type: str = Field(min_length=1)
    size_bytes: StrictInt = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)
    metadata: dict[str, str] = Field(default_factory=dict)


# Immutable per-locale outcome capturing Stage B audio QA and Stage C render/QA outputs.
class LocaleSceneResult(BaseModel):
    """Frozen per-locale execution outcome across Stage B audio and Stage C visual QA."""

    model_config = _STRICT_CONFIG

    locale: str = Field(min_length=2)
    status: Literal["APPROVED", "ABORTED_AT_RESCUE"]
    artifact: SceneArtifact | None = None
    audio_path: str | None = None
    alignment: AlignmentTrack | None = None
    compile_tries: StrictInt = Field(default=0, ge=0, le=3)
    visual_tries: StrictInt = Field(default=0, ge=0, le=3)
    audio_tries: StrictInt = Field(default=0, ge=0, le=3)
    reused_master_code: StrictBool = False
    needs_human_visual_spot_check: StrictBool = False
    rescue_reasons: tuple[str, ...] = ()
    artifact_refs: tuple[ArtifactVersionRef, ...] = ()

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


# Immutable macro-run result returned by `StudioGraphOrchestrator.start()` and `.resume()`.
class StudioGraphResult(BaseModel):
    """Frozen workflow summary for HITL pauses, Gate 2 rejection, completion, or rescue abort."""

    model_config = _STRICT_CONFIG

    status: StudioGraphStatus
    session_id: str = Field(min_length=1)
    brief_id: str = Field(min_length=1)
    review_paths: dict[str, str] = Field(default_factory=dict)
    locale_results: dict[str, LocaleSceneResult] = Field(default_factory=dict)
    pending_interrupt: PendingHitlInterrupt | None = None
    revision: StrictInt = Field(default=1, ge=1)
    stage_a_artifacts: tuple[ArtifactVersionRef, ...] = ()

    @field_validator("locale_results")
    @classmethod
    def _copy_locale_results(
        cls, value: dict[str, LocaleSceneResult]
    ) -> dict[str, LocaleSceneResult]:
        """Return a defensive insertion-ordered copy of `locale_results`.

        Args:
            value: Mapping from locale tag to `LocaleSceneResult`.

        Returns:
            Shallow copy preserving insertion order.
        """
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
    def _validate_graph_result_invariants(self) -> StudioGraphResult:
        """Enforce status-specific interrupt and locale-result invariants.

        Returns:
            Validated `StudioGraphResult` instance.

        Raises:
            ValueError: If status, `pending_interrupt`, or `locale_results` conflict.
        """
        # Validate every locale result key matches its payload locale.
        for key, res in self.locale_results.items():
            if res.locale != key:
                raise ValueError(f"locale_results[{key!r}].locale {res.locale!r} != {key!r}.")

        # Enforce AWAITING_* interrupt parity vs terminal status emptiness/completeness.
        expected_kind = _AWAITING_STATUS_KIND.get(self.status)
        if expected_kind is not None:
            if self.pending_interrupt is None or self.pending_interrupt.kind != expected_kind:
                raise ValueError(
                    f"{self.status.value} requires pending_interrupt.kind={expected_kind!r}."
                )
            return self
        if self.pending_interrupt is not None:
            raise ValueError(f"{self.status.value} must not carry pending_interrupt.")
        if self.status is StudioGraphStatus.REJECTED_AT_GATE2:
            if self.locale_results:
                raise ValueError("REJECTED_AT_GATE2 must have empty locale_results.")
            return self
        if self.status is StudioGraphStatus.COMPLETED:
            if not self.locale_results or any(
                r.status != "APPROVED" for r in self.locale_results.values()
            ):
                raise ValueError("COMPLETED requires non-empty APPROVED locale_results.")
            return self
        if not any(r.status == "ABORTED_AT_RESCUE" for r in self.locale_results.values()):
            raise ValueError("ABORTED_AT_RESCUE requires at least one ABORTED_AT_RESCUE result.")
        return self


# JSON-serializable per-locale buffer persisted inside ADK session `ctx.state`.
class LocaleBuffer(BaseModel):
    """Mutable JSON-safe per-locale working buffer across Stage B and Stage C."""

    model_config = _STATE_CONFIG

    locale: str
    audio_path: str | None = None
    alignment: AlignmentTrack | None = None
    current_source: str | None = None
    repair_feedback: list[str] = Field(default_factory=list)
    reused_master_code: bool = False
    needs_spot_check: bool = False
    compile_tries: int = 0
    visual_tries: int = 0
    audio_tries: int = 0
    render_artifact: SceneArtifact | None = None
    render_frames: list[FrameTelemetry] = Field(default_factory=list)
    render_duration: float | None = None
    render_raw_duration: float | None = None
    # Preserved snapshot of the most recent Gate-A-clean render across failed repair tries.
    last_clean_source: str | None = None
    last_clean_artifact: SceneArtifact | None = None
    last_clean_frames: list[FrameTelemetry] = Field(default_factory=list)
    last_clean_duration: float | None = None
    last_clean_raw_duration: float | None = None
    outcome: Literal["pending", "failed", "approved"] = "pending"
    exhausted: bool = False
    artifact_refs: list[ArtifactVersionRef] = Field(default_factory=list)

    def to_result(self, status: Literal["APPROVED", "ABORTED_AT_RESCUE"]) -> LocaleSceneResult:
        """Freeze this buffer into an immutable `LocaleSceneResult`.

        Args:
            status: Terminal locale outcome (`APPROVED` or `ABORTED_AT_RESCUE`).

        Returns:
            Validated frozen `LocaleSceneResult` for `self.locale`.
        """
        return LocaleSceneResult(
            locale=self.locale,
            status=status,
            artifact=self.render_artifact,
            audio_path=self.audio_path,
            alignment=self.alignment,
            compile_tries=self.compile_tries,
            visual_tries=self.visual_tries,
            audio_tries=self.audio_tries,
            reused_master_code=self.reused_master_code,
            needs_human_visual_spot_check=self.needs_spot_check,
            rescue_reasons=() if status == "APPROVED" else tuple(self.repair_feedback),
            artifact_refs=tuple(self.artifact_refs),
        )


# Complete JSON-safe ADK session state persisted across pauses and process restarts.
class StudioRunState(BaseModel):
    """JSON-serializable ADK `ctx.state` payload for one Studio macro-run."""

    model_config = _STATE_CONFIG

    session_id: str
    brief: SynthesisBrief
    reviews_dir: str
    visual_style: VisualStyle
    aspect_profile: AspectProfile
    profile_id: str
    draft_audio: bool = False
    output_dir: str | None = None
    billing_month: str = ""
    revision: int = 1
    human_notes: list[str] = Field(default_factory=list)
    unclear_items: list[str] = Field(default_factory=list)
    skip_unclear: bool = False
    blueprint: SceneBlueprint | None = None
    locale_packs: dict[str, LocalizedScriptPack] = Field(default_factory=dict)
    review_paths: dict[str, str] = Field(default_factory=dict)
    gate2_decision: Gate2Decision | None = None
    stage_b_pending: list[str] = Field(default_factory=list)
    audio_failed: dict[str, LocaleBuffer] = Field(default_factory=dict)
    stage_c_queue: list[LocaleBuffer] = Field(default_factory=list)
    active: LocaleBuffer | None = None
    master_source_code: str | None = None
    locale_results: dict[str, LocaleSceneResult] = Field(default_factory=dict)
    rescue_rounds: dict[str, int] = Field(default_factory=dict)
    rescue_decision: RescueDecision | None = None
    rescue_locale: str | None = None
    rescue_phase: Literal["audio", "scene"] | None = None
    pending_interrupt: PendingHitlInterrupt | None = None
    final_status: StudioGraphStatus | None = None
    result: StudioGraphResult | None = None
    stage_a_artifacts: list[ArtifactVersionRef] = Field(default_factory=list)


# Load and slice ctx.state dict into a validated StudioRunState.
def load_run_state(raw: Mapping[str, Any]) -> StudioRunState:
    """Validate JSON-safe `ctx.state` dictionary into a `StudioRunState`.

    Args:
        raw: Session state mapping returned by `ctx.state.to_dict()` or ADK storage.

    Returns:
        Validated `StudioRunState` instance.
    """
    filtered = {k: raw[k] for k in StudioRunState.model_fields if k in raw}
    return StudioRunState.model_validate(filtered)


# Diff mutated StudioRunState against pre-step JSON dict for ctx.state.update().
def run_state_delta(before: Mapping[str, Any], run: StudioRunState) -> dict[str, Any]:
    """Compute a JSON-safe delta dictionary of changed `StudioRunState` fields.

    Args:
        before: Snapshot of `ctx.state` before a node step ran.
        run: Mutated `StudioRunState` after the node step ran.

    Returns:
        Dictionary containing only keys whose JSON-serialized values changed.
    """
    after = run.model_dump(mode="json")
    return {key: val for key, val in after.items() if before.get(key) != val}


# Assemble expected narration string in storyboard beat order for Stage B QA.
def expected_narration(blueprint: SceneBlueprint, pack: LocalizedScriptPack) -> str:
    """Assemble expected Stage B narration text in storyboard beat order.

    Args:
        blueprint: Language-neutral `SceneBlueprint` defining beat sequence.
        pack: Localized script pack containing `narration_beats`.

    Returns:
        Space-joined expected narration text for Audio QA alignment scoring.
    """
    nb = pack.narration_beats
    ordered = " ".join(nb[b.beat_id] for b in blueprint.beats if b.beat_id in nb)
    return ordered or " ".join(nb.values())


def find_unclear_items(
    blueprint: SceneBlueprint, packs: Mapping[str, LocalizedScriptPack]
) -> list[str]:
    """Identify missing storyboard beat narrations or string keys across packs.

    Args:
        blueprint: Language-neutral `SceneBlueprint`.
        packs: Mapping of locale tag to `LocalizedScriptPack`.

    Returns:
        Human-readable diagnostics for any missing beat narration or string keys.
    """
    issues: list[str] = []
    # Check beat narrations and string keys in deterministic locale/beat order.
    for loc, pack in packs.items():
        for beat in blueprint.beats:
            if not pack.narration_beats.get(beat.beat_id, "").strip():
                issues.append(f"{loc}: missing narration for beat '{beat.beat_id}'")
            for key in beat.string_keys:
                if not pack.strings.get(key, "").strip():
                    issues.append(f"{loc}: missing string '{key}'")
    return issues


# Render accumulated human notes as a Markdown trailer on regenerated sheets.
def render_review_notes(revision: int, notes: Sequence[str]) -> str:
    """Format accumulated human notes appended to regenerated Gate 2 sheets.

    Args:
        revision: Current Stage A revision counter (`>= 1`).
        notes: Chronological human reviewer notes or clarification answers.

    Returns:
        Markdown section string, or `""` when `notes` is empty.
    """
    if not notes:
        return ""
    lines = [f"- {' '.join(note.splitlines()).strip()}" for note in notes if note.strip()]
    if not lines:
        return ""
    return f"\n\n## Revision r{revision} — Human Reviewer Notes\n\n" + "\n".join(lines) + "\n"


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "HITL_RESPONSE_MODELS",
    "ArtifactVersionRef",
    "ClarificationResponse",
    "Gate2Decision",
    "HitlKind",
    "LocaleBuffer",
    "LocaleSceneResult",
    "PendingHitlInterrupt",
    "RescueDecision",
    "StudioGraphResult",
    "StudioGraphStatus",
    "StudioRunState",
    "expected_narration",
    "find_unclear_items",
    "hitl_kind_for_interrupt",
    "load_run_state",
    "order_locales_french_first",
    "render_review_notes",
    "run_state_delta",
    "write_gate2_review_sheet",
]
