"""Stateful in-memory fakes satisfying all 6 `src.ports.studio_port` protocols.

Provides deterministic test doubles (`FakeScriptSynthesisPort`, `FakeTtsPort`,
`FakeAudioTranscriptionPort`, `FakeSceneCoderPort`, `FakeRendererPort`,
`FakeVisionCriticPort`) with frozen call-history logs and scripted outcome/error
queues for Phase 2 retry, escalation, and Zero-History critic tests.
"""

from __future__ import annotations

import hashlib
import logging
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from src.curation.locale_policy import (
    LocaleFontProfile,
    resolve_locale_font_profile,
    validate_bcp47_locale,
)
from src.curation.synthesis_brief import SynthesisBrief
from src.ports.studio_port import (
    ArtifactRef,
    AudioTranscriptionResult,
    RenderResult,
    TtsSynthesisResult,
)
from src.studio.exceptions import AudioQaError, PixelQaError, RenderError, StudioError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneArtifact,
    SceneBeatSpec,
    SceneBlueprint,
    VisualCritiqueVerdict,
    VisualStyle,
    WordTiming,
)
from src.studio.pixel_qa import BoundingBox, FrameTelemetry

logger = logging.getLogger(__name__)

# Clean-room Manim Python fallback passing `validate_manim_source`.
_DEFAULT_MANIM_SOURCE = (
    "from __future__ import annotations\n"
    "from manim import Scene, Text\n\n"
    "class GeneratedScene(Scene):\n"
    "    def construct(self) -> None:\n"
    "        self.add(Text('Lucidia Scene'))\n"
)

# Clean-room JS fallback passing `validate_js_scene_source` without banned tokens.
_DEFAULT_JS_SOURCE = "export function renderScene(ctx) {\n  ctx.fillRect(0, 0, 100, 100);\n}\n"

# Clean-room Remotion TSX fallback passing both static_guard and remotion_linter.
_DEFAULT_REMOTION_SOURCE = (
    "import React from 'react';\n"
    "import { Sequence, useCurrentFrame } from 'remotion';\n"
    "import { HeroCallout, StageFrame, createBeatClock, createStringLookup, "
    "resolvePalette } from './kit';\n"
    "import type { SceneInputProps } from './kit';\n\n"
    "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
    "  const frame = useCurrentFrame();\n"
    "  const palette = resolvePalette(props.palette);\n"
    "  const clock = createBeatClock(props.alignment, props.fps);\n"
    "  const t = createStringLookup(props.strings);\n"
    "  const firstKey = Object.keys(props.strings)[0] ?? 'hook.title';\n"
    "  const b1 = clock.beatWindow(props.alignment.beat_spans?.[0]?.beat_id ?? 'beat-1');\n"
    "  return (\n"
    "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
    "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
    "direction={props.direction} fontFamily={props.fontFamily} "
    "progress={clock.progressAtFrame(frame)} attributionFooter={props.attributionFooter}>\n"
    "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
    "icon='cpu' title={t(firstKey)} />\n"
    "      </StageFrame>\n"
    "    </Sequence>\n"
    "  );\n"
    "};\n"
)


# Shared FIFO outcome-queue helper keeping all 6 fakes concise and deterministic.
def _pop_or_default[T](queue: deque[T | Exception], default_factory: Callable[[], T]) -> T:
    """Pop the next scripted outcome/exception or build a deterministic default.

    Args:
        queue: FIFO queue of scripted return values or exceptions to raise.
        default_factory: Zero-arg callable producing a valid deterministic default.

    Returns:
        Popped value or freshly built default instance.

    Raises:
        Exception: Re-raises any scripted `Exception` popped from `queue`.
    """
    # Consume scripted retry/failure entries in FIFO order before falling back.
    if queue:
        outcome = queue.popleft()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    return default_factory()


# Shared fail-closed precondition helper logging blank argument errors lazily.
def _require_non_blank(value: str, field_name: str, err_cls: type[StudioError]) -> str:
    """Validate that a required string argument is non-blank or fail closed.

    Args:
        value: Caller-supplied string argument.
        field_name: Argument name included in warning logs and error messages.
        err_cls: `StudioError` subclass raised when `value` is blank.

    Returns:
        Stripped non-empty string.

    Raises:
        StudioError: Instance of `err_cls` when `value` is empty or whitespace.
    """
    # Use lazy `%s` formatting per repository logging compliance rules.
    cleaned = value.strip()
    if not cleaned:
        logger.warning("Rejected blank %s in Studio fake", field_name)
        raise err_cls(f"{field_name} must not be blank.")
    return cleaned


# Build valid monotonic WordTiming intervals for deterministic fake alignments.
def _build_monotonic_alignment(locale: str, tokens: Sequence[str]) -> AlignmentTrack:
    """Build a valid `AlignmentTrack` with 0.5s `StrictFloat`-safe intervals.

    Args:
        locale: Validated BCP-47 locale tag.
        tokens: Non-empty spoken words to sequence monotonically.

    Returns:
        Frozen `AlignmentTrack` with strictly monotonic non-overlapping timings.
    """
    # Use explicit float() arithmetic so Pydantic StrictFloat never sees int values.
    words = tuple(
        WordTiming(word=tok, start=float(idx) * 0.5, end=float(idx + 1) * 0.5)
        for idx, tok in enumerate(tokens)
    )
    # Clamp total duration >= 1.0s so downstream Gate A checks stay strictly positive.
    total_dur = max(1.0, float(len(words)) * 0.5)
    return AlignmentTrack(locale=locale, words=words, total_duration_seconds=total_dur)


# Frozen call-record dataclasses enabling exact per-attempt assertions in tests.
@dataclass(frozen=True)
class ScriptSynthesisCall:
    """Recorded invocation on `FakeScriptSynthesisPort`."""

    operation: Literal["blueprint", "locale_pack"]
    brief_id: str
    locale: str | None
    visual_style: VisualStyle
    aspect_profile: AspectProfile
    endpoint: ModelEndpointSpec
    blueprint_scene_id: str | None = None
    human_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class TtsCall:
    """Recorded invocation on `FakeTtsPort`."""

    brief_id: str
    locale: str
    endpoint: ModelEndpointSpec
    output_dir: str | None
    phonetic_terms: tuple[str, ...]


@dataclass(frozen=True)
class AudioTranscriptionCall:
    """Recorded invocation on `FakeAudioTranscriptionPort`."""

    audio_path: str
    locale: str


@dataclass(frozen=True)
class SceneCoderCall:
    """Recorded invocation on `FakeSceneCoderPort`."""

    scene_id: str
    locale: str
    visual_style: VisualStyle
    aspect_profile: AspectProfile
    endpoint: ModelEndpointSpec
    prior_source: str | None
    repair_feedback: tuple[str, ...]


@dataclass(frozen=True)
class RendererCall:
    """Recorded invocation on `FakeRendererPort`."""

    scene_id: str
    locale: str
    visual_style: VisualStyle
    source_code: str
    audio_path: str
    output_dir: str | None
    preview_quality: bool | None = None


@dataclass(frozen=True)
class VisionCriticCall:
    """Recorded Zero-History Gate B invocation on `FakeVisionCriticPort`."""

    contact_sheet_path: str
    blueprint: SceneBlueprint
    font_profile: LocaleFontProfile
    endpoint: ModelEndpointSpec


# Shared base owning FIFO outcome queue and call telemetry for single-method fakes.
class _QueueFakeBase[OutcomeT, CallT]:
    """Shared FIFO outcome queue and call-history log for Studio fakes."""

    def __init__(self, outcomes: Sequence[OutcomeT | Exception] | None = None) -> None:
        """Initialize optional scripted outcome/exception queue and call log.

        Args:
            outcomes: Optional scripted return values or exceptions to raise.
        """
        # Deque enables O(1) FIFO consumption across multi-attempt retry tests.
        self._outcomes: deque[OutcomeT | Exception] = deque(outcomes or ())
        self.calls: list[CallT] = []

    @property
    def call_count(self) -> int:
        """Return total number of recorded port invocations."""
        return len(self.calls)


# Fake 1: Script synthesis and per-locale packing double.
class FakeScriptSynthesisPort:
    """In-memory `ScriptSynthesisPort` recording blueprint and localization calls."""

    def __init__(
        self,
        *,
        blueprint_outcomes: Sequence[SceneBlueprint | Exception] | None = None,
        locale_pack_outcomes: Sequence[LocalizedScriptPack | Exception] | None = None,
    ) -> None:
        """Initialize optional FIFO outcome queues for blueprint and locale calls.

        Args:
            blueprint_outcomes: Optional scripted `SceneBlueprint` or exception queue.
            locale_pack_outcomes: Optional scripted `LocalizedScriptPack` or exception queue.
        """
        # Separate queues isolate blueprint synthesis from per-locale fan-out retries.
        self._bp_q: deque[SceneBlueprint | Exception] = deque(blueprint_outcomes or ())
        self._lp_q: deque[LocalizedScriptPack | Exception] = deque(locale_pack_outcomes or ())
        self.calls: list[ScriptSynthesisCall] = []
        self.blueprint_calls: list[ScriptSynthesisCall] = []
        self.locale_pack_calls: list[ScriptSynthesisCall] = []

    @property
    def call_count(self) -> int:
        """Return total number of recorded `ScriptSynthesisPort` invocations."""
        return len(self.calls)

    async def synthesize_blueprint(
        self,
        brief: SynthesisBrief,
        visual_style: VisualStyle,
        aspect_profile: AspectProfile,
        endpoint: ModelEndpointSpec,
        *,
        human_notes: Sequence[str] = (),
    ) -> SceneBlueprint:
        """Record call metadata and return a scripted or default `SceneBlueprint`.

        Args:
            brief: Immutable `SynthesisBrief` v1 handoff.
            visual_style: Target rendering style.
            aspect_profile: Target aspect ratio profile.
            endpoint: Endpoint specification for `BLUEPRINT_ARCHITECT`.
            human_notes: Optional HITL reviewer notes forwarded to synthesis.

        Returns:
            Scripted or deterministic default `SceneBlueprint`.
        """
        rec = ScriptSynthesisCall(
            "blueprint",
            brief.brief_id,
            None,
            visual_style,
            aspect_profile,
            endpoint,
            human_notes=tuple(human_notes),
        )
        # Log attempt before popping so scripted failures remain observable in telemetry.
        self.calls.append(rec)
        self.blueprint_calls.append(rec)
        beat = SceneBeatSpec(beat_id="beat-1", string_keys=("beat.1",), visual_intent="Explain")
        return _pop_or_default(
            self._bp_q,
            lambda: SceneBlueprint(
                brief_id=brief.brief_id,
                scene_id=f"{brief.brief_id}-scene-1",
                visual_style=visual_style,
                aspect_profile=aspect_profile,
                beats=(beat,),
                target_duration_seconds=30.0,
            ),
        )

    async def localize_script(
        self,
        brief: SynthesisBrief,
        blueprint: SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
        *,
        human_notes: Sequence[str] = (),
    ) -> LocalizedScriptPack:
        """Record call metadata and build a policy-aligned `LocalizedScriptPack`.

        Args:
            brief: Source `SynthesisBrief` with attributions and learner angles.
            blueprint: Storyboard blueprint defining beat and string keys.
            font_profile: Expected `LocaleFontProfile` for the target locale.
            endpoint: Endpoint specification for `LOCALE_TRANSLATOR`.
            human_notes: Optional HITL reviewer notes forwarded to localization.

        Returns:
            Scripted or policy-aligned `LocalizedScriptPack`.
        """
        rec = ScriptSynthesisCall(
            "locale_pack",
            brief.brief_id,
            font_profile.locale,
            blueprint.visual_style,
            blueprint.aspect_profile,
            endpoint,
            blueprint.scene_id,
            tuple(human_notes),
        )
        # Track both unified calls and locale-specific calls for fan-out assertions.
        self.calls.append(rec)
        self.locale_pack_calls.append(rec)

        def _build_default() -> LocalizedScriptPack:
            """Construct a `LocalizedScriptPack` matching canonical font policy."""
            # Re-resolve font policy so LocalizedScriptPack validator always passes.
            exp = resolve_locale_font_profile(font_profile.locale)
            strings = {k: f"[{exp.locale}] {k}" for b in blueprint.beats for k in b.string_keys}
            beats = {b.beat_id: f"[{exp.locale}] {b.visual_intent}" for b in blueprint.beats}
            desc = brief.learner_angles_by_locale.get(exp.locale, f"Guide for {brief.brief_id}")
            return LocalizedScriptPack(
                brief_id=brief.brief_id,
                locale=exp.locale,
                script_direction=exp.direction,
                font_family=exp.font_family,
                code_font_family=exp.code_font_family,
                visual_qa_supported=exp.visual_qa_supported,
                strings=strings,
                narration_beats=beats,
                phonetic_glossary=(),
                title=f"{brief.brief_id} ({exp.locale})",
                description=desc,
                hashtags=("#LucidiaLab",),
                cc_by_attribution_footer=" | ".join(brief.cc_by_attribution_lines),
            )

        return _pop_or_default(self._lp_q, _build_default)


# Fake 2: TTS narration synthesis double.
class FakeTtsPort(_QueueFakeBase[TtsSynthesisResult, TtsCall]):
    """In-memory `TtsPort` returning deterministic audio paths and alignments."""

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Simulate narration synthesis with monotonic word-level timings.

        Args:
            script_pack: Validated `LocalizedScriptPack` to voice.
            endpoint: Resolved TTS `ModelEndpointSpec`.
            output_dir: Optional directory prefix for the synthesized audio path.

        Returns:
            Scripted or deterministic `TtsSynthesisResult`.

        Raises:
            AudioQaError: If `output_dir` is provided as a blank string.
        """
        terms = tuple(entry.term for entry in script_pack.phonetic_glossary)
        self.calls.append(
            TtsCall(script_pack.brief_id, script_pack.locale, endpoint, output_dir, terms)
        )
        # Validate optional output_dir fail-closed while preserving None default.
        base_dir = f"audio/{script_pack.locale}"
        if output_dir is not None:
            base_dir = _require_non_blank(output_dir, "output_dir", AudioQaError).rstrip("/")

        def _build_default() -> TtsSynthesisResult:
            """Create deterministic audio path and monotonic alignment track."""
            spoken = [tok for text in script_pack.narration_beats.values() for tok in text.split()]
            track = _build_monotonic_alignment(script_pack.locale, spoken or ("lucidia", "audio"))
            return TtsSynthesisResult(f"{base_dir}/{script_pack.brief_id}.wav", track)

        return _pop_or_default(self._outcomes, _build_default)


# Fake 3: Forced audio transcription double.
class FakeAudioTranscriptionPort(_QueueFakeBase[AudioTranscriptionResult, AudioTranscriptionCall]):
    """In-memory `AudioTranscriptionPort` returning monotonic ASR alignments."""

    async def transcribe_audio(self, audio_path: str, locale: str) -> AudioTranscriptionResult:
        """Record call metadata and return scripted or deterministic ASR output.

        Args:
            audio_path: Synthesized narration audio path.
            locale: Target BCP-47 locale tag.

        Returns:
            Scripted or deterministic `AudioTranscriptionResult`.

        Raises:
            AudioQaError: If `audio_path` is blank.
            LocaleError: If `locale` fails BCP-47 validation.
        """
        # Record invocation before fail-closed validation so bad inputs stay auditable.
        self.calls.append(AudioTranscriptionCall(audio_path=audio_path, locale=locale))
        _require_non_blank(audio_path, "audio_path", AudioQaError)
        canonical = validate_bcp47_locale(locale)

        def _build_default() -> AudioTranscriptionResult:
            """Produce deterministic transcript tokens and monotonic alignment."""
            tokens = ("bonjour", "monde") if canonical.startswith("fr") else ("hello", "world")
            return AudioTranscriptionResult(
                canonical, " ".join(tokens), _build_monotonic_alignment(canonical, tokens)
            )

        return _pop_or_default(self._outcomes, _build_default)


# Fake 4: Scene code generator double supporting repair and Attempt-3 escalation.
class FakeSceneCoderPort(_QueueFakeBase[str, SceneCoderCall]):
    """In-memory `SceneCoderPort` emitting static-guard-clean Manim/JS defaults."""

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
        """Record call metadata and emit valid Manim or JS scene source code.

        Args:
            blueprint: Storyboard blueprint to realize.
            script_pack: Localized strings and typography profile.
            alignment: Synchronized narration alignment track.
            endpoint: Resolved `ModelEndpointSpec` (initial or escalated).
            prior_source: Optional prior source for repair loops.
            repair_feedback: Optional static, Gate A, or Gate B feedback items.

        Returns:
            Scripted or static-guard-compliant Manim Python or JS scene code.

        Raises:
            StudioError: If `script_pack.locale` differs from `alignment.locale`.
        """
        self.calls.append(
            SceneCoderCall(
                blueprint.scene_id,
                script_pack.locale,
                blueprint.visual_style,
                blueprint.aspect_profile,
                endpoint,
                prior_source,
                tuple(repair_feedback),
            )
        )
        # Fail closed when script and audio alignment belong to different locale branches.
        if script_pack.locale != alignment.locale:
            logger.warning(
                "Locale mismatch in FakeSceneCoderPort: script=%s alignment=%s",
                script_pack.locale,
                alignment.locale,
            )
            raise StudioError(
                f"Locale mismatch: script={script_pack.locale!r}, alignment={alignment.locale!r}."
            )
        # Select clean-room Manim Python, Remotion TSX, or Canvas JS template.
        if blueprint.visual_style == VisualStyle.MANIM_TECHNICAL:
            default_src = _DEFAULT_MANIM_SOURCE
        elif blueprint.visual_style == VisualStyle.REMOTION_MOTION:
            default_src = _DEFAULT_REMOTION_SOURCE
        else:
            default_src = _DEFAULT_JS_SOURCE
        return _pop_or_default(self._outcomes, lambda: default_src)


# Fake 5: Sandboxed media renderer double emitting Gate-A-passing telemetry.
class FakeRendererPort(_QueueFakeBase[RenderResult, RendererCall]):
    """In-memory `RendererPort` returning artifacts and Gate-A-passing telemetry."""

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
        """Record call metadata and return scripted or Gate-A-passing render output.

        Args:
            source_code: Statically validated scene code.
            blueprint: Target storyboard blueprint.
            script_pack: Localized script bundle.
            alignment: Narration alignment track determining expected duration.
            audio_path: Synthesized narration audio path.
            output_dir: Optional directory prefix for output artifact paths.
            preview_quality: Optional quality override (`True` for `-ql`, `False` for `-qh`).

        Returns:
            Scripted or Gate-A-compliant `RenderResult`.

        Raises:
            RenderError: If `source_code`, `audio_path`, or non-None `output_dir` is blank.
        """
        self.calls.append(
            RendererCall(
                blueprint.scene_id,
                script_pack.locale,
                blueprint.visual_style,
                source_code,
                audio_path,
                output_dir,
                preview_quality=preview_quality,
            )
        )
        # Enforce non-blank inputs before building artifact paths or popping outcomes.
        _require_non_blank(source_code, "source_code", RenderError)
        _require_non_blank(audio_path, "audio_path", RenderError)
        base_dir = f"renders/{script_pack.locale}"
        if output_dir is not None:
            base_dir = _require_non_blank(output_dir, "output_dir", RenderError).rstrip("/")

        def _build_default() -> RenderResult:
            """Create artifact paths and Gate-A-clean bounding-box telemetry."""
            # Match alignment duration so Gate A duration drift defaults to zero.
            dur = alignment.total_duration_seconds or blueprint.target_duration_seconds
            artifact = SceneArtifact(
                scene_id=blueprint.scene_id,
                locale=script_pack.locale,
                visual_style=blueprint.visual_style,
                source_code=source_code,
                preview_path=f"{base_dir}/{blueprint.scene_id}_preview.mp4",
                contact_sheet_path=f"{base_dir}/{blueprint.scene_id}_sheet.png",
                final_mp4_path=f"{base_dir}/{blueprint.scene_id}.mp4",
            )
            # Keep bounding box well inside 4% safe margin with explicit float literals.
            box = BoundingBox(x_min=0.1, y_min=0.1, x_max=0.9, y_max=0.9, label="main")
            frame = FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(box,),
                is_blank=False,
                frame_hash="frame-0",
                active_pixel_ratio=0.25,
            )
            return RenderResult(artifact, (frame,), float(dur))

        return _pop_or_default(self._outcomes, _build_default)


# Fake 6: Zero-History Gate B visual critic double.
class FakeVisionCriticPort(_QueueFakeBase[VisualCritiqueVerdict, VisionCriticCall]):
    """In-memory `VisionCriticPort` enforcing 4-argument Zero-History isolation."""

    async def critique_contact_sheet(
        self,
        contact_sheet_path: str,
        blueprint: SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
    ) -> VisualCritiqueVerdict:
        """Record the 4 isolated inputs and return scripted or APPROVE verdict.

        Args:
            contact_sheet_path: Rendered contact sheet image path.
            blueprint: Storyboard blueprint defining visual intent.
            font_profile: Expected locale typography and direction profile.
            endpoint: Resolved `VISION_CRITIC_GATE_B` model endpoint.

        Returns:
            Scripted or default `VisualCritiqueVerdict(verdict="APPROVE")`.

        Raises:
            PixelQaError: If `contact_sheet_path` is blank.
        """
        # Capture all 4 Zero-History inputs before validating contact_sheet_path.
        self.calls.append(VisionCriticCall(contact_sheet_path, blueprint, font_profile, endpoint))
        _require_non_blank(contact_sheet_path, "contact_sheet_path", PixelQaError)
        # Return float confidence literal so Pydantic StrictFloat validation always passes.
        return _pop_or_default(
            self._outcomes,
            lambda: VisualCritiqueVerdict(
                verdict="APPROVE", issues=(), suggested_fixes=(), confidence=0.95
            ),
        )


# Frozen telemetry entry recorded by FakeArtifactStorePort.save_bytes.
@dataclass(frozen=True)
class ArtifactSaveCall:
    """Recorded save invocation on `FakeArtifactStorePort`."""

    session_id: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    version: int
    metadata: tuple[tuple[str, str], ...]


# Validate session_id and POSIX filename segments inside hermetic FakeArtifactStorePort.
def _check_fake_artifact_key(session_id: str, filename: str) -> None:
    """Reject blank, traversal, backslash, or NUL artifact identifiers."""
    if not session_id.strip() or any(c in session_id for c in ("/", "\\", "\x00", "..")):
        raise StudioError(f"Invalid fake artifact session_id: {session_id!r}")
    if (
        not filename.strip()
        or filename.startswith("/")
        or filename.endswith("/")
        or any(c in filename for c in ("\\", "\x00"))
        or any(seg in {"", ".", ".."} for seg in filename.split("/"))
    ):
        raise StudioError(f"Invalid fake artifact filename: {filename!r}")


# Fake 7: Stateful in-memory versioned artifact store double.
class FakeArtifactStorePort:
    """In-memory `ArtifactStorePort` keeping monotonic 0-based versions and call log."""

    def __init__(self) -> None:
        """Initialize empty versioned blob store and call-history list."""
        self._blobs: dict[
            tuple[str, str], list[tuple[bytes, str, tuple[tuple[str, str], ...]]]
        ] = {}
        self.calls: list[ArtifactSaveCall] = []

    async def save_bytes(
        self,
        *,
        session_id: str,
        filename: str,
        data: bytes,
        mime_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> ArtifactRef:
        """Store `data` as the next version and return an `ArtifactRef`."""
        _check_fake_artifact_key(session_id, filename)
        mime = mime_type.strip().lower()
        if not mime:
            raise StudioError("FakeArtifactStorePort.save_bytes requires non-blank mime_type.")
        meta = tuple(sorted((str(k), str(v)) for k, v in (metadata or {}).items()))
        bucket = self._blobs.setdefault((session_id, filename), [])
        ver = len(bucket)
        digest = hashlib.sha256(data).hexdigest()
        bucket.append((bytes(data), mime, meta))
        self.calls.append(
            ArtifactSaveCall(session_id, filename, mime, len(data), digest, ver, meta)
        )
        return ArtifactRef(session_id, filename, ver, mime, len(data), digest, meta)

    async def load_bytes(
        self,
        *,
        session_id: str,
        filename: str,
        version: int | None = None,
    ) -> tuple[bytes, str] | None:
        """Return `(bytes, mime_type)` for latest or explicit `version`, else `None`."""
        _check_fake_artifact_key(session_id, filename)
        if version is not None and (isinstance(version, bool) or version < 0):
            raise StudioError(f"Invalid artifact version: {version!r}")
        bucket = self._blobs.get((session_id, filename))
        if not bucket:
            return None
        idx = len(bucket) - 1 if version is None else version
        if idx >= len(bucket):
            return None
        payload, mime, _ = bucket[idx]
        return payload, mime

    async def list_artifacts(self, *, session_id: str) -> tuple[str, ...]:
        """Return sorted logical artifact filenames stored under `session_id`."""
        _check_fake_artifact_key(session_id, "placeholder")
        return tuple(sorted(fname for sid, fname in self._blobs if sid == session_id))

    async def list_versions(self, *, session_id: str, filename: str) -> tuple[int, ...]:
        """Return sorted 0-based version integers saved for `(session_id, filename)`."""
        _check_fake_artifact_key(session_id, filename)
        bucket = self._blobs.get((session_id, filename), [])
        return tuple(range(len(bucket)))


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "ArtifactSaveCall",
    "AudioTranscriptionCall",
    "FakeArtifactStorePort",
    "FakeAudioTranscriptionPort",
    "FakeRendererPort",
    "FakeSceneCoderPort",
    "FakeScriptSynthesisPort",
    "FakeTtsPort",
    "FakeVisionCriticPort",
    "RendererCall",
    "SceneCoderCall",
    "ScriptSynthesisCall",
    "TtsCall",
    "VisionCriticCall",
]
