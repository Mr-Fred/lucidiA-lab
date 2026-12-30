"""Pure Python layout, timing, localization, and SRT primitives (`lucidia_manim_kit.layout`).

Provides clean-room `CanvasLayout` safe-zone math (`16:9` and `9:16`), monotonic
`BeatClock` narration synchronization, fail-closed `LocaleStringTable`,
Unicode NFC/RTL-safe `wrap_localized_text`, and deterministic `.srt` caption
generation with zero `manim` import at module load.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from lucidia_manim_kit.captions import srt_from_alignment
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import (
    LocaleFontProfile,
    resolve_locale_font_profile,
    validate_bcp47_locale,
)
from src.studio.exceptions import AudioQaError, RenderError, StudioError
from src.studio.models import AlignmentTrack, AspectProfile, BeatSpan


# Validate strictly positive non-bool integer bounds across layout and SRT options.
def _require_positive_int(value: int, name: str) -> int:
    """Validate that an integer parameter is non-bool and strictly positive.

    Args:
        value: Integer candidate to check.
        name: Parameter name for error diagnostics.

    Returns:
        Validated integer `> 0`.

    Raises:
        ValueError: If `value` is a bool, non-int, or `<= 0`.
    """
    # Reject bools explicitly because `isinstance(True, int)` is True in Python.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be an integer > 0, got {value!r}.")
    return value


# Reject bools, NaN/Inf, and negative or zero numeric bounds uniformly.
def _require_finite_float(value: float, name: str, *, allow_zero: bool = False) -> float:
    """Validate that a numeric parameter is a non-bool finite float.

    Args:
        value: Numeric candidate to validate.
        name: Parameter name for error diagnostics.
        allow_zero: When True, accept `0.0`; otherwise require `> 0.0`.

    Returns:
        Validated finite `float`.

    Raises:
        ValueError: If `value` is bool, non-numeric, non-finite, or out of bounds.
    """
    # Validate finite non-bool bounds before rejecting negative or zero values.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    num = float(value)
    if (allow_zero and num < 0.0) or (not allow_zero and num <= 0.0):
        bound = ">= 0.0" if allow_zero else "> 0.0"
        raise ValueError(f"{name} must be {bound}, got {value!r}.")
    return num


# Frozen aspect-ratio geometry specification with 4% safe-zone containment math.
@dataclass(frozen=True)
class CanvasLayout:
    """Immutable Manim coordinate and pixel layout with safe-margin bounds."""

    aspect_profile: AspectProfile
    pixel_width: int
    pixel_height: int
    frame_width: float
    frame_height: float
    safe_margin: float = 0.04

    def __post_init__(self) -> None:
        """Validate dimensions, finite Manim frame units, and `(0.0, 0.5)` safe margin.

        Raises:
            ValueError: If any dimension or safe margin is invalid.
        """
        # Enforce positive pixel/frame dimensions and (0.0, 0.5) border margin.
        _require_positive_int(self.pixel_width, "pixel_width")
        _require_positive_int(self.pixel_height, "pixel_height")
        fw = _require_finite_float(self.frame_width, "frame_width")
        fh = _require_finite_float(self.frame_height, "frame_height")
        margin = _require_finite_float(self.safe_margin, "safe_margin")
        if not (0.0 < margin < 0.5):
            raise ValueError(f"safe_margin must be in (0.0, 0.5), got {margin!r}.")
        object.__setattr__(self, "frame_width", fw)
        object.__setattr__(self, "frame_height", fh)
        object.__setattr__(self, "safe_margin", margin)

    @classmethod
    def for_aspect(
        cls, aspect_profile: AspectProfile, *, safe_margin: float = 0.04
    ) -> CanvasLayout:
        """Build the canonical `CanvasLayout` for `16:9` landscape or `9:16` portrait.

        Args:
            aspect_profile: Target `AspectProfile` (`LANDSCAPE_16X9` or `PORTRAIT_9X16`).
            safe_margin: Normalized edge border fraction kept clear (default `0.04`).

        Returns:
            Frozen `CanvasLayout` matching the requested `aspect_profile`.

        Raises:
            ValueError: If `aspect_profile` is unsupported or `safe_margin` is invalid.
        """
        # Standard Manim CE 16:9 (14.222 x 8.0) and 9:16 (4.5 x 8.0) coordinate frames.
        specs = {
            AspectProfile.LANDSCAPE_16X9: (1920, 1080, 14.222, 8.0),
            AspectProfile.PORTRAIT_9X16: (1080, 1920, 4.5, 8.0),
        }
        dims = specs.get(aspect_profile)
        if dims is None:
            raise ValueError(f"Unsupported AspectProfile: {aspect_profile!r}")
        pw, ph, fw, fh = dims
        return cls(
            aspect_profile=aspect_profile,
            pixel_width=pw,
            pixel_height=ph,
            frame_width=fw,
            frame_height=fh,
            safe_margin=safe_margin,
        )

    # Compute safe horizontal/vertical spans and bounds inside 4% safe margins.
    @property
    def safe_width(self) -> float:
        """Return usable horizontal span inside left and right safe margins."""
        # Compute canonical 4%-padded width, height, and centered axis limits.
        return round(self.frame_width * (1.0 - 2.0 * self.safe_margin), 6)

    @property
    def safe_height(self) -> float:
        """Return usable vertical span inside top and bottom safe margins."""
        return round(self.frame_height * (1.0 - 2.0 * self.safe_margin), 6)

    @property
    def x_min_safe(self) -> float:
        """Return minimum Manim X coordinate inside the left safe margin."""
        return round(-self.safe_width / 2.0, 6)

    @property
    def x_max_safe(self) -> float:
        """Return maximum Manim X coordinate inside the right safe margin."""
        return round(self.safe_width / 2.0, 6)

    @property
    def y_min_safe(self) -> float:
        """Return minimum Manim Y coordinate inside the bottom safe margin."""
        return round(-self.safe_height / 2.0, 6)

    @property
    def y_max_safe(self) -> float:
        """Return maximum Manim Y coordinate inside the top safe margin."""
        return round(self.safe_height / 2.0, 6)

    def clamp_box(
        self, x_center: float, y_center: float, width: float, height: float
    ) -> tuple[float, float, float, float]:
        """Scale and clamp a box `(x_center, y_center, width, height)` into the safe zone.

        Args:
            x_center: Requested box center X coordinate in Manim frame units.
            y_center: Requested box center Y coordinate in Manim frame units.
            width: Positive requested box width in Manim units.
            height: Positive requested box height in Manim units.

        Returns:
            Four-tuple `(clamped_x, clamped_y, fitted_width, fitted_height)` wholly
            contained inside the layout safe zone.

        Raises:
            ValueError: If coordinates are non-finite or dimensions are `<= 0.0`.
        """
        # Validate center coordinates and positive box dimensions before clamping.
        cx = float(x_center)
        cy = float(y_center)
        if (
            isinstance(x_center, bool)
            or isinstance(y_center, bool)
            or not math.isfinite(cx)
            or not math.isfinite(cy)
        ):
            raise ValueError("Box center coordinates must be finite numbers.")
        w = _require_finite_float(width, "width")
        h = _require_finite_float(height, "height")
        # Uniformly shrink oversized boxes so aspect ratio stays intact inside safe margins.
        scale = min(1.0, self.safe_width / w, self.safe_height / h)
        fitted_w = round(w * scale, 6)
        fitted_h = round(h * scale, 6)
        # Clamp center coordinates so fitted box edges never cross safe margins.
        half_w = fitted_w / 2.0
        half_h = fitted_h / 2.0
        clamped_x = round(min(max(cx, self.x_min_safe + half_w), self.x_max_safe - half_w), 6)
        clamped_y = round(min(max(cy, self.y_min_safe + half_h), self.y_max_safe - half_h), 6)
        return (clamped_x, clamped_y, fitted_w, fitted_h)


# Monotonic synchronization clock wrapping `AlignmentTrack` for Manim `self.wait(...)`.
class BeatClock:
    """Monotonic cursor over an `AlignmentTrack` preventing negative `wait()` deltas."""

    def __init__(self, alignment: AlignmentTrack) -> None:
        """Initialize the monotonic clock cursor at `0.0` seconds.

        Args:
            alignment: Validated word-level `AlignmentTrack` for the active locale.
        """
        self._alignment = alignment
        self._cursor: float = 0.0

    @property
    def cursor(self) -> float:
        """Return current monotonic playback cursor in seconds.

        Returns:
            Current clock cursor position in seconds.
        """
        return self._cursor

    @property
    def locale(self) -> str:
        """Return canonical BCP-47 locale tag of the underlying alignment track.

        Returns:
            Canonical BCP-47 locale string.
        """
        return self._alignment.locale

    @classmethod
    def from_json_file(cls, path: Path | str = "alignment.json") -> BeatClock:
        """Load and validate a `BeatClock` from a word-level alignment JSON file.

        Args:
            path: Filesystem path to `alignment.json` (default `"alignment.json"`).

        Returns:
            Validated `BeatClock` initialized at `0.0` seconds.

        Raises:
            AudioQaError: If the file cannot be read or fails `AlignmentTrack` validation.
        """
        # Read alignment JSON as UTF-8 and validate strictly via AlignmentTrack.
        file_path = Path(path)
        try:
            raw_json = file_path.read_text(encoding="utf-8")
            alignment = AlignmentTrack.model_validate_json(raw_json)
        except (OSError, ValueError) as err:
            raise AudioQaError(f"Failed to load alignment JSON {file_path}: {err}") from err
        return cls(alignment)

    @property
    def total_duration(self) -> float:
        """Return total narration alignment duration in seconds.

        Returns:
            Total track duration in seconds.
        """
        return float(self._alignment.total_duration_seconds)

    def at(self, word: str, occurrence: int = 1) -> float:
        """Resolve the start timestamp in seconds for the Nth matching spoken word.

        Args:
            word: Target word to locate (case-insensitive, outer punctuation ignored).
            occurrence: 1-based occurrence index.

        Returns:
            Start timestamp in seconds from `AlignmentTrack.at_word`.

        Raises:
            AudioQaError: If `occurrence < 1` or the word occurrence is absent.
        """
        try:
            return self._alignment.at_word(word, occurrence=occurrence)
        except AudioQaError:
            # Resolve exact beat_id tokens gracefully if caller confused clock.at with beat_start.
            if occurrence == 1 and any(sp.beat_id == word for sp in self._alignment.beat_spans):
                return self.beat_start(word)
            raise

    def spend(self, target_time: float) -> float:
        """Advance the monotonic cursor toward `target_time` clamped to `total_duration`.

        Args:
            target_time: Target timeline timestamp in seconds (`>= 0.0`), clamped at
                `self.total_duration` so scene timelines do not overshoot narration.

        Returns:
            Non-negative delta `max(0.0, min(target_time, total_duration) - previous_cursor)`
            safe to pass to `Scene.wait(delta)`. Never moves the cursor backward.

        Raises:
            AudioQaError: If `target_time` is bool, non-finite, or `< 0.0`.
        """
        try:
            target = _require_finite_float(target_time, "target_time", allow_zero=True)
        except ValueError as err:
            raise AudioQaError(str(err)) from err
        # Clamp target to total_duration so scene timelines never overshoot narration audio.
        clamped = min(target, self.total_duration)
        # Clamp already-elapsed target timestamps to a 0.0s wait without rewinding cursor.
        if clamped <= self._cursor:
            return 0.0
        # Advance cursor monotonically forward and compute exact wait duration.
        delta = round(clamped - self._cursor, 6)
        self._cursor = clamped
        return delta

    def remaining(self) -> float:
        """Return remaining non-negative narration duration after the current cursor.

        Returns:
            `max(0.0, total_duration - cursor)` in seconds.
        """
        return round(max(0.0, self.total_duration - self._cursor), 6)

    def _beat_span(self, beat_id: str) -> BeatSpan:
        """Locate the `BeatSpan` matching `beat_id` or raise `AudioQaError`."""
        # Match exact beat_id on validated alignment track or fail closed.
        target = beat_id.strip()
        spans = self._alignment.beat_spans
        if not spans:
            raise AudioQaError("AlignmentTrack contains no beat_spans.")
        for span in spans:
            if span.beat_id == target:
                return span
        available = [s.beat_id for s in spans]
        raise AudioQaError(f"Unknown beat_id {beat_id!r}; available={available}")

    def beat_start(self, beat_id: str) -> float:
        """Return the start timestamp in seconds for `beat_id`.

        Args:
            beat_id: Canonical storyboard beat identifier.

        Returns:
            Start timestamp in seconds from `AlignmentTrack.beat_spans`.

        Raises:
            AudioQaError: If `beat_spans` is empty or `beat_id` is unknown.
        """
        return float(self._beat_span(beat_id).start_seconds)

    def beat_end(self, beat_id: str) -> float:
        """Return the end timestamp in seconds for `beat_id`.

        Args:
            beat_id: Canonical storyboard beat identifier.

        Returns:
            End timestamp in seconds from `AlignmentTrack.beat_spans`.

        Raises:
            AudioQaError: If `beat_spans` is empty or `beat_id` is unknown.
        """
        return float(self._beat_span(beat_id).end_seconds)

    def spend_beat(self, beat_id: str) -> float:
        """Advance the monotonic cursor to the end of `beat_id` and return the delta.

        Args:
            beat_id: Canonical storyboard beat identifier.

        Returns:
            Non-negative wait duration in seconds up to `beat_end(beat_id)`.

        Raises:
            AudioQaError: If `beat_spans` is empty or `beat_id` is unknown.
        """
        return self.spend(self.beat_end(beat_id))

    def spend_remaining(self) -> float:
        """Advance the monotonic cursor to `total_duration` and return the delta.

        Returns:
            Non-negative wait duration covering the remainder of the narration.
        """
        return self.spend(self.total_duration)


# Fail-closed loader and lookup table for externalized `locales/<bcp47>.json` strings.
class LocaleStringTable:
    """Immutable NFC-normalized string table preventing hardcoded scene prose."""

    def __init__(self, locale: str, strings: Mapping[str, str]) -> None:
        """Validate BCP-47 `locale` and normalize all string keys and values to NFC.

        Args:
            locale: BCP-47 locale tag associated with the table.
            strings: Mapping from localization key to localized display string.

        Raises:
            LocaleError: If `locale` fails BCP-47 validation.
            StudioError: If any key is blank or collides after normalization.
        """
        # Validate canonical BCP-47 tag and normalize all keys/values to NFC.
        self._locale = validate_bcp47_locale(locale)
        cleaned: dict[str, str] = {}
        for raw_key, raw_val in strings.items():
            key = normalize_unicode_nfc(raw_key).strip()
            if not key:
                raise StudioError("LocaleStringTable keys must not be blank.")
            if key in cleaned:
                raise StudioError(f"Duplicate key in LocaleStringTable: {key!r}")
            cleaned[key] = normalize_unicode_nfc(raw_val)
        self._strings = cleaned

    @property
    def locale(self) -> str:
        """Return canonicalized BCP-47 locale tag for this table.

        Returns:
            Canonical BCP-47 locale string.
        """
        return self._locale

    @classmethod
    def from_json_file(cls, path: Path | str, *, locale: str | None = None) -> LocaleStringTable:
        """Load a `LocaleStringTable` from a JSON bundle on disk.

        Args:
            path: Path to `locales/<bcp47>.json` containing either
                `{"locale": "...", "strings": {...}}` or a flat `{key: value}` map.
            locale: Optional BCP-47 locale override when loading flat JSON maps.

        Returns:
            Validated `LocaleStringTable` instance.

        Raises:
            RenderError: If the file cannot be read or contains invalid JSON structure.
            LocaleError: If the resolved locale fails BCP-47 validation.
            StudioError: If keys are invalid or duplicate.
        """
        # Support both structured {"locale": ..., "strings": {...}} and flat JSON maps.
        file_path = Path(path)
        try:
            raw_data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as err:
            raise RenderError(f"Failed to load locale JSON {file_path}: {err}") from err
        if not isinstance(raw_data, dict):
            raise RenderError(f"Locale JSON {file_path} must be a JSON object.")

        # Support both structured `{"locale": ..., "strings": {...}}` and flat string maps.
        if "strings" in raw_data and isinstance(raw_data["strings"], dict):
            raw_strings = raw_data["strings"]
            resolved_locale = locale or (
                str(raw_data["locale"]) if isinstance(raw_data.get("locale"), str) else ""
            )
        else:
            raw_strings = raw_data
            resolved_locale = locale or file_path.stem
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_strings.items()):
            raise RenderError(f"Locale JSON {file_path} strings must map str -> str.")
        return cls(resolved_locale, raw_strings)

    def get(self, key: str) -> str:
        """Look up a localized string by key, failing closed on missing or blank keys.

        Args:
            key: Localization key referenced by a `SceneBeatSpec`.

        Returns:
            NFC-normalized localized string for `key`.

        Raises:
            StudioError: If `key` is blank or absent from `self`.
        """
        # Fail closed when any required scene key is absent from the JSON bundle.
        cleaned_key = normalize_unicode_nfc(key).strip()
        if not cleaned_key or cleaned_key not in self._strings:
            raise StudioError(
                f"Missing localization key {key!r} in LocaleStringTable({self._locale!r})."
            )
        return self._strings[cleaned_key]

    # Support `strings["key"]` subscript access identically to fail-closed `strings.get("key")`.
    def __getitem__(self, key: str) -> str:
        """Delegate subscript `strings[key]` lookup to fail-closed `self.get(key)`."""
        return self.get(key)


# Wrap localized NFC prose cleanly across both LTR and RTL scripts.
def wrap_localized_text(
    text: str,
    max_chars: int,
    *,
    direction: Literal["LTR", "RTL"] = "LTR",
) -> str:
    """Wrap NFC-normalized localized prose cleanly within `max_chars` per line.

    Preserves Latin diacritics (`é`, `è`, `ç`, `œ`) and RTL scripts (`ar-MA`,
    `he`, etc.) in logical word order without reversing glyphs or ASCII-stripping.

    Args:
        text: Source localized text to wrap.
        max_chars: Positive maximum character width per line.
        direction: Script directionality (`"LTR"` or `"RTL"`).

    Returns:
        Newline-joined wrapped string in logical Unicode NFC form.

    Raises:
        ValueError: If `max_chars <= 0` or `direction` is neither `"LTR"` nor `"RTL"`.
    """
    # Validate positive line width and directionality before NFC normalization.
    limit = _require_positive_int(max_chars, "max_chars")
    if direction not in {"LTR", "RTL"}:
        raise ValueError(f"direction must be 'LTR' or 'RTL', got {direction!r}.")
    normalized = normalize_unicode_nfc(text)
    if not normalized.strip():
        return ""

    wrapped_paragraphs: list[str] = []
    # Preserve explicit paragraph line breaks while wrapping overlong lines word-by-word.
    for paragraph in normalized.splitlines():
        words = paragraph.split()
        if not words:
            wrapped_paragraphs.append("")
            continue
        current = words[0]
        for word in words[1:]:
            if len(current) + 1 + len(word) <= limit:
                current = f"{current} {word}"
            else:
                wrapped_paragraphs.append(current)
                current = word
        wrapped_paragraphs.append(current)
    return "\n".join(wrapped_paragraphs)


# Backward-compatible 4-tuple returned by load_scene_workspace with media_assets metadata.
class SceneWorkspace(tuple[Any, ...]):
    """Four-tuple `(layout, clock, strings, font_profile)` with Track B `media_assets`."""

    layout: CanvasLayout
    clock: BeatClock
    strings: LocaleStringTable
    font_profile: LocaleFontProfile
    media_assets: dict[str, dict[str, Any]]
    episode_progress_range: tuple[float, float] | None

    def __new__(
        cls,
        layout: CanvasLayout,
        clock: BeatClock,
        strings: LocaleStringTable,
        font_profile: LocaleFontProfile,
        *,
        media_assets: dict[str, dict[str, Any]] | None = None,
        episode_progress_range: tuple[float, float] | None = None,
    ) -> SceneWorkspace:
        """Create a 4-tuple preserving legacy unpacking while attaching workspace metadata."""
        obj = super().__new__(cls, (layout, clock, strings, font_profile))
        obj.layout = layout
        obj.clock = clock
        obj.strings = strings
        obj.font_profile = font_profile
        obj.media_assets = dict(media_assets or {})
        obj.episode_progress_range = episode_progress_range
        return obj


# Sandbox-safe workspace loader bundling layout, clock, strings, and typography.
def load_scene_workspace(
    locale: str | None = None,
    aspect: str = "LANDSCAPE_16X9",
    *,
    work_dir: Path | str | None = None,
) -> SceneWorkspace:
    """Load `CanvasLayout`, `BeatClock`, `LocaleStringTable`, and `LocaleFontProfile`.

    Designed for sandboxed Manim scenes that must avoid `os`/`pathlib` imports.
    When `locale` is `None`, auto-discovers the active canonical locale from
    `alignment.json` so master scene scripts reuse cleanly across locales.

    Args:
        locale: Optional explicit BCP-47 locale override (validated upfront).
        aspect: Target aspect (`"LANDSCAPE_16X9"`, `"PORTRAIT_9X16"`, `"16:9"`, `"9:16"`).
        work_dir: Optional workspace directory containing `alignment.json` and
            `locales/<bcp47>.json` (defaults to current working directory).

    Returns:
        Tuple `(layout, clock, strings, font_profile)` ready for scene builders.

    Raises:
        LocaleError: If `locale` or `alignment.json` locale fails BCP-47 validation.
        AudioQaError: If `alignment.json` is missing or fails validation.
        RenderError: If workspace paths escape `work_dir`, `aspect` is unsupported,
            or `locales/<bcp47>.json` cannot be loaded.
        StudioError: If localized string keys are invalid or duplicate.
    """
    base = Path(work_dir).resolve() if work_dir is not None else Path.cwd().resolve()
    # Reset any previous scene palette so each workspace load starts isolated.
    from lucidia_manim_kit.palettes import set_active_palette

    set_active_palette(None)
    # Validate explicit locale upfront so traversal tags fail before filesystem reads.
    explicit_locale = validate_bcp47_locale(locale) if locale is not None else None

    # Enforce workspace containment on alignment.json before loading BeatClock.
    align_path = (base / "alignment.json").resolve()
    if not align_path.is_relative_to(base):
        raise RenderError(f"Alignment path escapes workspace: {align_path}")
    clock = BeatClock.from_json_file(align_path)

    # Resolve canonical locale from explicit override or alignment track for master reuse.
    canonical = (
        explicit_locale if explicit_locale is not None else validate_bcp47_locale(clock.locale)
    )
    locales_path = (base / "locales" / f"{canonical}.json").resolve()
    if not locales_path.is_relative_to(base):
        raise RenderError(f"Locale bundle path escapes workspace: {locales_path}")
    strings = LocaleStringTable.from_json_file(locales_path, locale=canonical)

    # Normalize aspect aliases ("16:9", "9:16") and map to AspectProfile fail-closed.
    aspect_aliases = {"16:9": "LANDSCAPE_16X9", "9:16": "PORTRAIT_9X16"}
    cleaned_aspect = aspect.strip().upper()
    cleaned_aspect = aspect_aliases.get(cleaned_aspect, cleaned_aspect)
    try:
        aspect_enum = AspectProfile[cleaned_aspect]
    except KeyError as err:
        raise RenderError(f"Unsupported scene aspect: {aspect!r}") from err

    layout = CanvasLayout.for_aspect(aspect_enum)
    font_profile = resolve_locale_font_profile(canonical)
    # Load optional Track B media assets and episode progress range from scene_workspace.json.
    from lucidia_manim_kit.media import (
        load_workspace_media_assets,
        load_workspace_palette,
        load_workspace_progress_range,
        set_active_workspace_context,
    )

    media_assets = load_workspace_media_assets(base)
    ep_progress = load_workspace_progress_range(base)
    ws_palette = load_workspace_palette(base)
    if ws_palette is not None:
        set_active_palette(ws_palette)
    set_active_workspace_context(
        media_assets=media_assets,
        episode_progress_range=ep_progress,
        work_dir=base,
    )
    # Install fail-safe Gate A mobject telemetry hook when Manim is active.
    from lucidia_manim_kit.telemetry import install_manim_telemetry_hook

    install_manim_telemetry_hook(layout=layout, work_dir=base)
    return SceneWorkspace(
        layout,
        clock,
        strings,
        font_profile,
        media_assets=media_assets,
        episode_progress_range=ep_progress,
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "BeatClock",
    "CanvasLayout",
    "LocaleStringTable",
    "SceneWorkspace",
    "load_scene_workspace",
    "srt_from_alignment",
    "wrap_localized_text",
]
