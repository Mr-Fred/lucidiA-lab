"""Hexagonal Studio ports and transport DTOs isolating external AI and media I/O.

Defines pure `@runtime_checkable` async `Protocol` contracts for script
synthesis, TTS narration, forced audio transcription, scene coding, headless
rendering, and Zero-History Gate B visual critique (`src.ports.studio_port`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from src.curation.locale_policy import LocaleFontProfile, validate_bcp47_locale
from src.curation.synthesis_brief import SynthesisBrief
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneArtifact,
    SceneBlueprint,
    VisualCritiqueVerdict,
    VisualStyle,
)
from src.studio.pixel_qa import FrameTelemetry


# Immutable port DTO pairing synthesized TTS audio path with word-level alignment.
@dataclass(frozen=True)
class TtsSynthesisResult:
    """Output returned by `TtsPort.synthesize_narration`."""

    audio_path: str
    alignment: AlignmentTrack

    def __post_init__(self) -> None:
        """Validate that `audio_path` is a non-blank path string.

        Raises:
            ValueError: If `audio_path` is empty or whitespace-only.
        """
        # Reject blank audio paths before downstream transcription or muxing runs.
        if not self.audio_path.strip():
            raise ValueError("TtsSynthesisResult.audio_path must not be blank.")


# Immutable port DTO pairing ASR transcript text with forced-alignment timings.
@dataclass(frozen=True)
class AudioTranscriptionResult:
    """Output returned by `AudioTranscriptionPort.transcribe_audio`."""

    locale: str
    transcript: str
    alignment: AlignmentTrack

    def __post_init__(self) -> None:
        """Validate and canonicalize `locale` as a BCP-47 tag.

        Raises:
            LocaleError: If `locale` fails BCP-47 validation.
        """
        # Canonicalize BCP-47 tag casing while allowing empty transcript for failed ASR.
        canonical = validate_bcp47_locale(self.locale)
        object.__setattr__(self, "locale", canonical)


# Immutable port DTO pairing rendered media artifacts with Gate A frame telemetry.
@dataclass(frozen=True)
class RenderResult:
    """Output returned by `RendererPort.render_scene` for Gate A/B verification."""

    artifact: SceneArtifact
    frame_telemetry: tuple[FrameTelemetry, ...]
    scene_duration_seconds: float
    raw_duration_seconds: float | None = None

    def __post_init__(self) -> None:
        """Validate that durations are positive finite floats.

        Raises:
            ValueError: If `scene_duration_seconds` or `raw_duration_seconds` is invalid.
        """
        # Reject bools explicitly because `isinstance(True, int)` is True in Python.
        for name, val in (
            ("scene_duration_seconds", self.scene_duration_seconds),
            ("raw_duration_seconds", self.raw_duration_seconds),
        ):
            if val is None and name == "raw_duration_seconds":
                continue
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"RenderResult.{name} must be a finite float > 0.0.")
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"RenderResult.{name} must be a finite float > 0.0.")


# Port 1: Language-neutral blueprint synthesis and per-locale script localization.
@runtime_checkable
class ScriptSynthesisPort(Protocol):
    """Structural protocol for storyboard authoring and localized script packing."""

    async def synthesize_blueprint(
        self,
        brief: SynthesisBrief,
        visual_style: VisualStyle,
        aspect_profile: AspectProfile,
        endpoint: ModelEndpointSpec,
        *,
        human_notes: Sequence[str] = (),
    ) -> SceneBlueprint:
        """Synthesize a language-neutral `SceneBlueprint` from a curated brief.

        Args:
            brief: Immutable `SynthesisBrief` v1 handoff from Context A.
            visual_style: Clean-room visual rendering backend for the scene.
            aspect_profile: Target aspect ratio profile (`16:9` or `9:16`).
            endpoint: Resolved `ModelEndpointSpec` for `BLUEPRINT_ARCHITECT`.
            human_notes: Optional reviewer guidance from prior HITL clarification/Gate 2.

        Returns:
            Validated immutable `SceneBlueprint`.
        """
        ...

    async def localize_script(
        self,
        brief: SynthesisBrief,
        blueprint: SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
        *,
        human_notes: Sequence[str] = (),
    ) -> LocalizedScriptPack:
        """Localize storyboard keys and narration beats for a single target locale.

        Args:
            brief: Source `SynthesisBrief` carrying preserved terms and attributions.
            blueprint: Language-neutral `SceneBlueprint` defining beat and string keys.
            font_profile: Canonical `LocaleFontProfile` dictating direction and fonts.
            endpoint: Resolved `ModelEndpointSpec` for `LOCALE_TRANSLATOR`.
            human_notes: Optional reviewer guidance from prior HITL clarification/Gate 2.

        Returns:
            Typography-validated `LocalizedScriptPack` for `font_profile.locale`.
        """
        ...


# Port 2: Draft and final TTS synthesis returning audio path and word timings.
@runtime_checkable
class TtsPort(Protocol):
    """Structural protocol for localized narration synthesis (Piper or Gemini TTS)."""

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Synthesize spoken narration audio and initial alignment metadata.

        Args:
            script_pack: Validated `LocalizedScriptPack` with beats and phonetic hints.
            endpoint: Resolved `ModelEndpointSpec` for draft or final TTS narration.
            output_dir: Optional directory path for generated audio artifacts.

        Returns:
            `TtsSynthesisResult` containing the audio path and word alignment track.
        """
        ...


# Port 3: Local CPU forced audio transcription (`faster-whisper`) for Audio QA.
@runtime_checkable
class AudioTranscriptionPort(Protocol):
    """Structural protocol for speech transcription and word-level forced alignment."""

    async def transcribe_audio(
        self,
        audio_path: str,
        locale: str,
    ) -> AudioTranscriptionResult:
        """Transcribe narration audio and extract word-level timing intervals.

        Args:
            audio_path: Path to the synthesized narration audio file.
            locale: Target BCP-47 locale tag guiding ASR decoding.

        Returns:
            `AudioTranscriptionResult` carrying transcript text and `AlignmentTrack`.
        """
        ...


# Port 4: Scene code synthesis and Gate A/B repair generation.
@runtime_checkable
class SceneCoderPort(Protocol):
    """Structural protocol for generating Manim Python or Canvas/Remotion JS code."""

    async def generate_scene_code(
        self,
        blueprint: SceneBlueprint,
        script_pack: LocalizedScriptPack,
        alignment: AlignmentTrack,
        endpoint: ModelEndpointSpec,
        *,
        prior_source: str | None = None,
        repair_feedback: Sequence[str] = (),
    ) -> str:
        """Generate or repair scene source code synchronized to `alignment`.

        Args:
            blueprint: Storyboard blueprint defining beats and visual intent.
            script_pack: Localized strings and typography profile for the locale.
            alignment: Monotonic `AlignmentTrack` used for BeatClock word timings.
            endpoint: Resolved `ModelEndpointSpec` (initial or Attempt-3 escalated).
            prior_source: Optional previous scene source for repair attempts.
            repair_feedback: Optional static-guard, Gate A, or Gate B issue messages.

        Returns:
            Raw scene source string validated downstream via `validate_scene_source`.
        """
        ...


# Port 5: Sandboxed Manim / Chromium / FFmpeg media renderer producing Gate A telemetry.
@runtime_checkable
class RendererPort(Protocol):
    """Structural protocol for rendering validated scene scripts into video artifacts."""

    async def render_scene(
        self,
        source_code: str,
        blueprint: SceneBlueprint,
        script_pack: LocalizedScriptPack,
        alignment: AlignmentTrack,
        audio_path: str,
        *,
        output_dir: str | None = None,
        preview_quality: bool | None = None,
    ) -> RenderResult:
        """Render a statically verified scene script with synchronized narration audio.

        Args:
            source_code: Scene source approved by `validate_scene_source`.
            blueprint: Storyboard blueprint matching `source_code`.
            script_pack: Locale bundle supplying fonts and directionality.
            alignment: Word-level `AlignmentTrack` synchronized with `audio_path`.
            audio_path: Path to the narration audio file to mux or align against.
            output_dir: Optional directory for rendered video and contact-sheet outputs.
            preview_quality: Optional quality override (`True` for `-ql`, `False` for `-qh`).

        Returns:
            `RenderResult` carrying `SceneArtifact`, sampled frames, and duration.
        """
        ...


# Port 6: Zero-History Gate B vision critic isolated from code and prior chat history.
@runtime_checkable
class VisionCriticPort(Protocol):
    """Structural protocol enforcing Zero-History 4-argument Gate B visual critique."""

    # Strict 4-parameter signature isolates the critic from author code and history.
    async def critique_contact_sheet(
        self,
        contact_sheet_path: str,
        blueprint: SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
    ) -> VisualCritiqueVerdict:
        """Inspect a rendered contact sheet independently of prior coding context.

        Args:
            contact_sheet_path: Path to the sampled frame contact sheet image.
            blueprint: Language-neutral `SceneBlueprint` specifying visual intent.
            font_profile: Expected `LocaleFontProfile` for typography/RTL checks.
            endpoint: Cross-family `ModelEndpointSpec` for `VISION_CRITIC_GATE_B`.

        Returns:
            Strict `VisualCritiqueVerdict` (`APPROVE` or `REVISE`).
        """
        ...


# Port 7: Monthly USD spend circuit breaker structurally matching `MonthlyBudgetGuard`.
@runtime_checkable
class StudioBudgetGuardPort(Protocol):
    """Structural protocol matching `MonthlyBudgetGuard` spend checks."""

    # Enforces USD 25 soft stop / USD 30 hard cap before non-local RPCs execute.
    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float:
        """Verify projected monthly spend remains within configured budget caps.

        Args:
            billing_month: Billing period (`YYYY-MM`).
            estimated_next_usd: Non-negative finite USD estimate for the next call.
            allow_soft_override: Permit spend above soft stop up to hard cap.

        Returns:
            Remaining USD budget under the active cap.
        """
        # Implemented structurally by `MonthlyBudgetGuard` without importing adapters.
        ...


# Compiled 64-character lowercase SHA-256 hex digest validator.
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


# Immutable descriptor returned by `ArtifactStorePort.save_bytes`.
@dataclass(frozen=True)
class ArtifactRef:
    """Compact versioned reference to a persisted binary Studio artifact."""

    session_id: str
    filename: str
    version: int
    mime_type: str
    size_bytes: int
    sha256: str
    metadata: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Validate non-blank identifiers, non-negative ints, and SHA-256 format.

        Raises:
            ValueError: If any field violates basic integrity invariants.
        """
        # Reject blank identifier or MIME strings before references enter session state.
        if not self.session_id.strip():
            raise ValueError("ArtifactRef.session_id must not be blank.")
        if not self.filename.strip():
            raise ValueError("ArtifactRef.filename must not be blank.")
        if not self.mime_type.strip():
            raise ValueError("ArtifactRef.mime_type must not be blank.")
        # Guard against booleans because bool subclasses int in Python.
        if isinstance(self.version, bool) or self.version < 0:
            raise ValueError("ArtifactRef.version must be a non-negative integer.")
        if isinstance(self.size_bytes, bool) or self.size_bytes < 0:
            raise ValueError("ArtifactRef.size_bytes must be a non-negative integer.")
        if _SHA256_HEX_RE.fullmatch(self.sha256) is None:
            raise ValueError("ArtifactRef.sha256 must be a 64-char lowercase hex digest.")


# Port 8: Versioned binary artifact storage isolating ADK/GCS/local filesystem I/O.
@runtime_checkable
class ArtifactStorePort(Protocol):
    """Async protocol for saving, loading, and listing versioned Studio artifacts."""

    async def save_bytes(
        self,
        *,
        session_id: str,
        filename: str,
        data: bytes,
        mime_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> ArtifactRef:
        """Persist raw artifact bytes as a new immutable version for `filename`.

        Args:
            session_id: Owning Studio workflow session identifier.
            filename: Logical artifact key (e.g., `"fr-FR/scene.py"`).
            data: Raw payload bytes to store.
            mime_type: Content MIME type (e.g., `"text/x-python"`).
            metadata: Optional flat string metadata tags stored alongside the version.

        Returns:
            Immutable `ArtifactRef` carrying assigned version and SHA-256 digest.
        """
        ...

    async def load_bytes(
        self,
        *,
        session_id: str,
        filename: str,
        version: int | None = None,
    ) -> tuple[bytes, str] | None:
        """Load stored bytes and MIME type for a specific or latest artifact version.

        Args:
            session_id: Owning Studio workflow session identifier.
            filename: Logical artifact key.
            version: Optional 0-based version integer; `None` loads the latest version.

        Returns:
            `(data, mime_type)` tuple when present, or `None` if absent.
        """
        ...

    async def list_artifacts(self, *, session_id: str) -> tuple[str, ...]:
        """List sorted logical artifact keys saved under `session_id`.

        Args:
            session_id: Owning Studio workflow session identifier.

        Returns:
            Sorted tuple of logical artifact filenames.
        """
        ...

    async def list_versions(self, *, session_id: str, filename: str) -> tuple[int, ...]:
        """List sorted 0-based version integers persisted for `(session_id, filename)`.

        Args:
            session_id: Owning Studio workflow session identifier.
            filename: Logical artifact key.

        Returns:
            Sorted tuple of available version integers.
        """
        ...


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "ArtifactRef",
    "ArtifactStorePort",
    "AudioTranscriptionPort",
    "AudioTranscriptionResult",
    "RenderResult",
    "RendererPort",
    "SceneCoderPort",
    "ScriptSynthesisPort",
    "StudioBudgetGuardPort",
    "TtsPort",
    "TtsSynthesisResult",
    "VisionCriticPort",
]
