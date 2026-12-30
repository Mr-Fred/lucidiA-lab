"""Pure immutable domain models for Phase 2 Studio Core (`P2-EC-05`, `P2-EC-06`).

Defines strict Pydantic v2 value objects (`extra="forbid"`, `frozen=True`,
`allow_inf_nan=False`) for visual styles, aspect profiles, word-level TTS
alignment tracks, scene blueprints, Gate B visual critiques, and scene artifacts.
"""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    ValidationInfo,
    field_validator,
    model_validator,
)

from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.exceptions import LocaleError
from src.curation.locale_policy import validate_bcp47_locale
from src.studio.exceptions import AudioQaError

# Shared strict Pydantic v2 configuration across all Studio domain models.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


# Enumerate clean-room Context B visual rendering backends.
class VisualStyle(StrEnum):
    """Supported clean-room visual rendering engines for Context B scenes."""

    # Technical diagrams, math formulas, and step-by-step code scenes via Manim.
    MANIM_TECHNICAL = "MANIM_TECHNICAL"
    # Canvas 2D animated explanatory theater rendered headless in Chromium.
    CANVAS_THEATER = "CANVAS_THEATER"
    # React/Remotion motion graphics rendered deterministically in Node/Chromium.
    REMOTION_MOTION = "REMOTION_MOTION"


# Enumerate dual-funnel aspect ratios for long-form and short-form publishing.
class AspectProfile(StrEnum):
    """Supported aspect ratio profiles for dual-format video publishing."""

    # Standard 16:9 widescreen format for 5-8 minute deep-dive videos.
    LANDSCAPE_16X9 = "LANDSCAPE_16X9"
    # Vertical 9:16 format for 60-90 second Shorts hooks.
    PORTRAIT_9X16 = "PORTRAIT_9X16"


# Shared string helper enforcing non-whitespace domain identifiers.
def _require_non_blank(value: str, field_name: str) -> str:
    """Validate that a string contains non-whitespace characters and return it stripped.

    Args:
        value: Raw input string to validate.
        field_name: Model field name used in validation error messages.

    Returns:
        Stripped non-empty string.

    Raises:
        ValueError: If `value` is empty or whitespace-only.
    """
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned


# Normalize alignment tokens consistently across Unicode scripts and punctuation.
def _normalize_word_token(raw: str) -> str:
    """Normalize a word token for case-insensitive alignment lookup (`P2-EC-05`).

    Args:
        raw: Word string from an alignment track or caller query.

    Returns:
        NFC-normalized casefolded token with outer punctuation stripped when a
        non-empty core remains (preserving internal symbols like `KV-Cache` or `C++`).
    """
    # Normalize to NFC and casefold before stripping outer punctuation marks.
    cleaned = normalize_unicode_nfc(raw).strip().casefold()
    if not cleaned:
        return ""
    # Strip outer Unicode punctuation only so internal hyphens and math operators stay intact.
    start = 0
    end = len(cleaned)
    while start < end and unicodedata.category(cleaned[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(cleaned[end - 1]).startswith("P"):
        end -= 1
    stripped = cleaned[start:end]
    return stripped if stripped else cleaned


# Forced-alignment interval for a single spoken word.
class WordTiming(BaseModel):
    """Single word timing interval produced by forced audio alignment."""

    model_config = _STRICT_CONFIG

    word: str
    start: StrictFloat = Field(ge=0.0)
    end: StrictFloat = Field(ge=0.0)

    @field_validator("word")
    @classmethod
    def _validate_word(cls, value: str) -> str:
        """Reject empty or whitespace-only aligned words.

        Args:
            value: Raw aligned word string.

        Returns:
            Stripped non-empty word string.

        Raises:
            ValueError: If `value` is blank.
        """
        return _require_non_blank(value, "word")

    @model_validator(mode="after")
    def _validate_interval(self) -> WordTiming:
        """Ensure end timestamp is not earlier than start timestamp.

        Returns:
            Validated `WordTiming` instance.

        Raises:
            ValueError: If `end < start`.
        """
        # Zero-length intervals are permitted (`start == end`), negative spans are not.
        if self.end < self.start:
            raise ValueError("WordTiming.end must be >= WordTiming.start.")
        return self


# Immutable per-beat audio span enabling BeatClock.spend_beat() synchronization.
class BeatSpan(BaseModel):
    """Contiguous start/end timestamp window for one storyboard beat."""

    model_config = _STRICT_CONFIG

    beat_id: str = Field(min_length=1)
    start_seconds: StrictFloat = Field(ge=0.0)
    end_seconds: StrictFloat = Field(ge=0.0)

    @field_validator("beat_id")
    @classmethod
    def _validate_beat_id(cls, value: str) -> str:
        """Ensure `beat_id` is non-blank after trimming."""
        return _require_non_blank(value, "beat_id")

    @model_validator(mode="after")
    def _validate_span(self) -> BeatSpan:
        """Ensure `end_seconds >= start_seconds`."""
        if self.end_seconds < self.start_seconds:
            raise ValueError("BeatSpan.end_seconds must be >= BeatSpan.start_seconds.")
        return self


# Ordered audio-alignment track enabling BeatClock synchronization (`P2-EC-05`).
class AlignmentTrack(BaseModel):
    """Monotonic word-level alignment timeline for synchronizing scene beats."""

    model_config = _STRICT_CONFIG

    locale: str = Field(min_length=2)
    words: tuple[WordTiming, ...]
    total_duration_seconds: StrictFloat = Field(ge=0.0)
    beat_spans: tuple[BeatSpan, ...] = ()

    @field_validator("locale")
    @classmethod
    def _validate_locale(cls, value: str) -> str:
        """Validate and canonicalize the track's BCP-47 locale tag.

        Args:
            value: Raw BCP-47 locale string.

        Returns:
            Canonicalized BCP-47 locale identifier.

        Raises:
            ValueError: If `value` fails BCP-47 validation.
        """
        # Delegate BCP-47 validation to `src.curation.locale_policy` without duplication.
        try:
            return validate_bcp47_locale(value)
        except LocaleError as err:
            raise ValueError(str(err)) from err

    @model_validator(mode="after")
    def _validate_monotonic_timings(self) -> AlignmentTrack:
        """Verify strictly monotonic non-overlapping timings within total duration.

        Returns:
            Validated `AlignmentTrack` instance.

        Raises:
            ValueError: If any word exceeds `total_duration_seconds` or overlaps
                the preceding word beyond the `1e-6` floating-point tolerance.
        """
        # Enforce bounds and non-overlapping monotonic order across all word timings.
        for idx, curr in enumerate(self.words):
            if curr.end > self.total_duration_seconds + 1e-6:
                raise ValueError(
                    f"Word {curr.word!r} end ({curr.end}) exceeds "
                    f"total_duration_seconds ({self.total_duration_seconds})."
                )
            if idx > 0:
                prev = self.words[idx - 1]
                # Allow 1e-6 float rounding jitter between consecutive boundaries.
                if prev.start > curr.start or prev.end > curr.start + 1e-6:
                    raise ValueError(
                        f"Non-monotonic or overlapping timing between "
                        f"{prev.word!r} and {curr.word!r}."
                    )
        # Enforce bounds and monotonicity across optional storyboard beat spans.
        for idx, span in enumerate(self.beat_spans):
            if span.end_seconds > self.total_duration_seconds + 1e-6:
                raise ValueError(
                    f"BeatSpan {span.beat_id!r} end ({span.end_seconds}) exceeds "
                    f"total_duration_seconds ({self.total_duration_seconds})."
                )
            if idx > 0:
                prev_span = self.beat_spans[idx - 1]
                if (
                    prev_span.start_seconds > span.start_seconds
                    or prev_span.end_seconds > span.start_seconds + 1e-6
                ):
                    raise ValueError(
                        f"Non-monotonic or overlapping BeatSpan between "
                        f"{prev_span.beat_id!r} and {span.beat_id!r}."
                    )
        return self

    def at_word(self, word: str, occurrence: int = 1) -> float:
        """Return the start timestamp in seconds for the Nth matching word (`P2-EC-05`).

        Args:
            word: Target word to locate (case-insensitive, outer punctuation ignored).
            occurrence: 1-based occurrence index to resolve.

        Returns:
            Start timestamp in seconds for the requested occurrence.

        Raises:
            AudioQaError: If `occurrence < 1` (or bool), `word` is blank, or fewer
                than `occurrence` matches exist in the track.
        """
        # Reject bools explicitly because `isinstance(True, int)` is True in Python.
        if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 1:
            raise AudioQaError(f"occurrence must be an integer >= 1, got {occurrence!r}.")
        target = _normalize_word_token(word)
        if not target:
            raise AudioQaError("Target word for AlignmentTrack.at_word must not be blank.")
        # Scan linearly to preserve exact occurrence order across repeated terms.
        seen = 0
        for timing in self.words:
            if _normalize_word_token(timing.word) == target:
                seen += 1
                if seen == occurrence:
                    return float(timing.start)
        raise AudioQaError(
            f"Word {word!r} (occurrence={occurrence}) not found in alignment track "
            f"(matched {seen} time(s))."
        )


# Optional Stage A art-direction hint for Phase 3 Track B multi-modal enrichment.
class BeatMediaCue(BaseModel):
    """Optional media generation hint attached to a single storyboard beat."""

    model_config = _STRICT_CONFIG

    kind: Literal["keyframe", "broll", "sfx"] = "keyframe"
    prompt: str = ""
    mode: Literal["pip_card", "cutaway", "backdrop"] = "pip_card"
    ken_burns: StrictBool = False
    opacity: StrictFloat = Field(default=1.0, gt=0.0, le=1.0)
    broll_preset_id: str | None = None
    # Optional PR #52 bounded per-beat policy; None preserves legacy cue semantics.
    media_mode: Literal["none", "keyframe", "broll_hero"] | None = None

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, value: str) -> str:
        """Strip whitespace and enforce the 400-character art-direction prompt ceiling.

        Args:
            value: Raw prompt string for the media worker.

        Returns:
            Stripped prompt string (`<= 400` chars; empty allowed only for `media_mode='none'`).

        Raises:
            ValueError: If `value` exceeds 400 characters.
        """
        cleaned = value.strip()
        if len(cleaned) > 400:
            raise ValueError("BeatMediaCue.prompt must be <= 400 characters.")
        return cleaned

    @field_validator("broll_preset_id")
    @classmethod
    def _validate_broll_preset_id(cls, value: str | None) -> str | None:
        """Validate optional Bucket B optical preset slug (`[a-z0-9_]{2,64}`)."""
        if value is None:
            return None
        if value != value.strip() or any(ord(ch) < 32 for ch in value):
            raise ValueError(
                "BeatMediaCue.broll_preset_id must not contain control/whitespace chars, "
                f"got {value!r}."
            )
        cleaned = value.lower()
        if not cleaned or re.fullmatch(r"[a-z0-9][a-z0-9_]{1,63}", cleaned) is None:
            raise ValueError(
                f"BeatMediaCue.broll_preset_id must be a lowercase slug, got {value!r}."
            )
        return cleaned

    @model_validator(mode="after")
    def _validate_cue_constraints(self) -> BeatMediaCue:
        """Enforce prompt presence, media_mode compatibility, backdrop opacity, and SFX rules.

        Returns:
            Validated `BeatMediaCue` instance.

        Raises:
            ValueError: If prompt is blank when required, SFX sets a visual `media_mode`
                or `ken_burns`, or backdrop opacity exceeds 0.5.
        """
        # Audio SFX cues cannot declare visual media_mode overrides.
        if self.kind == "sfx" and self.media_mode in ("keyframe", "broll_hero"):
            raise ValueError(
                "BeatMediaCue kind='sfx' cannot set visual media_mode ('keyframe' or 'broll_hero')."
            )
        # Non-suppressed cues (and all SFX cues) require a non-blank prompt string.
        if (self.kind == "sfx" or self.media_mode != "none") and not self.prompt:
            raise ValueError("BeatMediaCue.prompt must not be blank unless media_mode='none'.")
        # Guard against opaque backdrops obscuring base rendered scenes.
        if self.mode == "backdrop" and self.opacity > 0.5:
            raise ValueError("BeatMediaCue backdrop opacity must be <= 0.5.")
        # Ken Burns motion applies only to visual keyframes/cutaways, never audio SFX.
        if self.kind == "sfx" and self.ken_burns:
            raise ValueError("BeatMediaCue kind='sfx' cannot enable ken_burns.")
        return self


# Storyboard beat referencing localization keys rather than raw natural language.
class SceneBeatSpec(BaseModel):
    """Single storyboard beat binding localized narration keys to visual intent."""

    model_config = _STRICT_CONFIG

    beat_id: str
    string_keys: tuple[str, ...]
    visual_intent: str
    code_snippet: str | None = None
    math_tex: str | None = None
    # Optional choreography hints preserved backward-compatibly as None by default.
    visual_archetype: (
        Literal["cards", "dag", "code", "equation", "timeline", "diagram", "callout", "comparison"]
        | None
    ) = None
    camera_action: Literal["static", "focus_zoom", "dock_and_zoom", "step_reveal"] | None = None
    # Optional Track B art-direction hint; None preserves existing blueprints unchanged.
    media_cue: BeatMediaCue | None = None

    @field_validator("beat_id", "visual_intent")
    @classmethod
    def _validate_required_text(cls, value: str, info: ValidationInfo) -> str:
        """Ensure required beat identifier and visual intent are non-blank.

        Args:
            value: Raw field value.
            info: Pydantic field validation metadata.

        Returns:
            Stripped non-empty string.

        Raises:
            ValueError: If `value` is blank.
        """
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("string_keys")
    @classmethod
    def _validate_string_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Strip and reject blank entries inside `string_keys`.

        Args:
            value: Tuple of localization keys referenced by the beat.

        Returns:
            Tuple of stripped non-blank localization keys.

        Raises:
            ValueError: If any key is empty or whitespace-only.
        """
        # Empty `string_keys` tuple is allowed for purely visual/math beats.
        return tuple(_require_non_blank(item, "string_keys[]") for item in value)


# Language-neutral scene blueprint shared across all target BCP-47 locales.
class SceneBlueprint(BaseModel):
    """Language-neutral scene storyboard blueprint authored before scene coding."""

    model_config = _STRICT_CONFIG

    brief_id: str
    scene_id: str
    visual_style: VisualStyle
    aspect_profile: AspectProfile
    beats: tuple[SceneBeatSpec, ...] = Field(min_length=1)
    target_duration_seconds: StrictFloat = Field(gt=0.0)

    @field_validator("brief_id", "scene_id")
    @classmethod
    def _validate_ids(cls, value: str, info: ValidationInfo) -> str:
        """Reject blank `brief_id` or `scene_id`.

        Args:
            value: Raw identifier string.
            info: Pydantic field validation metadata.

        Returns:
            Stripped identifier string.

        Raises:
            ValueError: If `value` is blank.
        """
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("beats")
    @classmethod
    def _validate_unique_beat_ids(
        cls, value: tuple[SceneBeatSpec, ...]
    ) -> tuple[SceneBeatSpec, ...]:
        """Reject duplicate `beat_id` entries within a single scene blueprint.

        Args:
            value: Non-empty tuple of `SceneBeatSpec` entries.

        Returns:
            Validated tuple of beats.

        Raises:
            ValueError: If duplicate `beat_id` values are present.
        """
        # Enforce unique beat IDs so narration beat lookup remains unambiguous.
        seen: set[str] = set()
        for beat in value:
            if beat.beat_id in seen:
                raise ValueError(f"Duplicate beat_id in SceneBlueprint: {beat.beat_id!r}")
            seen.add(beat.beat_id)
        return value


# Independent Gate B vision critic verdict enforcing strict `extra="forbid"` (`P2-EC-06`).
class VisualCritiqueVerdict(BaseModel):
    """Structured Gate B vision-critic verdict (`P2-EC-06`)."""

    model_config = _STRICT_CONFIG

    verdict: Literal["APPROVE", "REVISE"]
    issues: tuple[str, ...]
    suggested_fixes: tuple[str, ...]
    confidence: StrictFloat = Field(ge=0.0, le=1.0)


# Immutable rendered output record tracking scene source and media artifact paths.
class SceneArtifact(BaseModel):
    """Rendered scene code and media artifact references for a single locale."""

    model_config = _STRICT_CONFIG

    scene_id: str
    locale: str = Field(min_length=2)
    visual_style: VisualStyle
    source_code: str
    preview_path: str | None = None
    contact_sheet_path: str | None = None
    final_mp4_path: str | None = None

    @field_validator("scene_id")
    @classmethod
    def _validate_scene_id(cls, value: str) -> str:
        """Reject blank `scene_id`.

        Args:
            value: Raw scene identifier.

        Returns:
            Stripped non-empty `scene_id`.

        Raises:
            ValueError: If `value` is blank.
        """
        return _require_non_blank(value, "scene_id")

    @field_validator("locale")
    @classmethod
    def _validate_locale(cls, value: str) -> str:
        """Canonicalize and validate BCP-47 locale identifier.

        Args:
            value: Raw BCP-47 locale string.

        Returns:
            Canonicalized BCP-47 tag.

        Raises:
            ValueError: If `value` is not a valid BCP-47 locale.
        """
        # Canonicalize locale tag casing via shared curation policy.
        try:
            return validate_bcp47_locale(value)
        except LocaleError as err:
            raise ValueError(str(err)) from err

    @field_validator("source_code")
    @classmethod
    def _validate_source_code(cls, value: str) -> str:
        """Require non-blank `source_code` while preserving exact indentation.

        Args:
            value: Raw Manim or JS scene source code.

        Returns:
            Unmodified `source_code` string.

        Raises:
            ValueError: If `source_code` contains only whitespace.
        """
        # Keep source_code verbatim so Python indentation is never altered.
        if not value.strip():
            raise ValueError("source_code must not be blank.")
        return value


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "AlignmentTrack",
    "AspectProfile",
    "BeatMediaCue",
    "BeatSpan",
    "SceneArtifact",
    "SceneBeatSpec",
    "SceneBlueprint",
    "VisualCritiqueVerdict",
    "VisualStyle",
    "WordTiming",
]
