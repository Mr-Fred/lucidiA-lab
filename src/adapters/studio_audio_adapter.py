"""Concrete Studio TTS & Whisper ASR adapters (`src.adapters.studio_audio_adapter`).

Implements `TtsPort` (`PiperTtsAdapter` via scrubbed `shell=False` subprocess +
`StudioTtsAdapter` routing `"piper"` or lazy `google.genai` TTS with phonetic
glossary substitution and budget logging) and `AudioTranscriptionPort`
(`LocalFasterWhisperAdapter` with injectable transcriber seam).
"""

from __future__ import annotations

import asyncio
import importlib
import io
import logging
import os
import re
import tempfile
import uuid
import wave
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.adapters.manim_renderer_adapter import (
    DefaultSubprocessRunner,
    SubprocessRunner,
    build_scrubbed_env,
)
from src.adapters.studio_json_transport import redact_secret
from src.curation.content_models import BudgetUsageEntry
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.storage_port import StoragePort
from src.ports.studio_port import AudioTranscriptionResult, TtsSynthesisResult
from src.studio.exceptions import AudioQaError, ModelRoutingError
from src.studio.locale_pack import LocalizedScriptPack, PhoneticEntry
from src.studio.model_routing import ModelEndpointSpec
from src.studio.models import AlignmentTrack, WordTiming

_logger = logging.getLogger(__name__)
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_GEMINI_TTS_USD_PER_CHAR = 0.000015
# Default per-language Piper ONNX voice stems overriding hardcoded French default.
_DEFAULT_PIPER_VOICES: dict[str, str] = {
    "fr": "fr_FR-siwis-medium",
    "en": "en_US-lessac-medium",
    "es": "es_ES-davefx-medium",
    "pt": "pt_BR-faber-medium",
    "ar": "ar_JO-kareem-medium",
    "de": "de_DE-thorsten-medium",
}

# Injectable callback types supporting `< 2s` hermetic unit tests.
type GeminiTtsSynthFn = Callable[[str, ModelEndpointSpec], Awaitable[bytes]]
type WhisperTranscriberFn = Callable[[str, str], tuple[str, Sequence[WordTiming], float]]


# Apply longest-first phonetic substitutions before TTS narration synthesis.
def apply_phonetic_glossary(text: str, glossary: Sequence[PhoneticEntry]) -> str:
    """Apply deterministic longest-first phonetic substitutions for TTS clarity.

    Args:
        text: Localized narration prose normalized to Unicode NFC.
        glossary: Sequence of `PhoneticEntry(term, display, tts_hint)` entries.

    Returns:
        NFC-normalized text with matching technical terms replaced by `tts_hint`.
    """
    normalized = normalize_unicode_nfc(text)
    if not glossary or not normalized.strip():
        return normalized
    # Map both canonical English `term` and localized `display` longest-first.
    replacements = {
        cleaned: entry.tts_hint
        for entry in glossary
        for surface in (entry.term, entry.display)
        if (cleaned := normalize_unicode_nfc(surface).strip())
    }
    if not replacements:
        return normalized
    # Compile single-pass regex preserving word boundaries around alphanumeric terms.
    ordered = sorted(replacements, key=lambda s: (-len(s), s))
    pats = [
        (r"(?<!\w)" if re.match(r"\w", k[0]) else "")
        + re.escape(k)
        + (r"(?!\w)" if re.match(r"\w", k[-1]) else "")
        for k in ordered
    ]
    return re.compile("|".join(pats)).sub(lambda m: replacements[m.group(0)], normalized)


# Concatenate sorted localized beats and substitute phonetic glossary entries.
def _compose_narration_text(script_pack: LocalizedScriptPack) -> str:
    """Assemble glossary-substituted narration prose across all localized beats.

    Args:
        script_pack: Validated `LocalizedScriptPack` for one locale.

    Returns:
        Single narration string ready for TTS synthesis.

    Raises:
        AudioQaError: If no non-blank narration text is available.
    """
    joined = " ".join(
        v.strip() for _, v in sorted(script_pack.narration_beats.items()) if v.strip()
    )
    if not joined:
        raise AudioQaError(f"LocalizedScriptPack({script_pack.locale!r}) has no narration beats.")
    return apply_phonetic_glossary(joined, script_pack.phonetic_glossary)


# Read RIFF WAV header without decoding PCM samples or spawning ffprobe.
def _measure_wav_duration_seconds(wav_path: Path) -> float:
    """Measure WAV audio duration safely using Python's stdlib `wave` module.

    Args:
        wav_path: Path to an existing RIFF WAV file.

    Returns:
        Positive finite duration in seconds.

    Raises:
        AudioQaError: If the WAV file is missing, unreadable, or has zero duration.
    """
    try:
        with wave.open(str(wav_path), "rb") as wav_file:
            rate, frames = wav_file.getframerate(), wav_file.getnframes()
    except (OSError, wave.Error, EOFError) as err:
        raise AudioQaError(f"Invalid WAV artifact at {wav_path}: {err}") from err
    if rate <= 0 or frames <= 0:
        raise AudioQaError(f"WAV artifact {wav_path} has non-positive duration.")
    return round(float(frames) / float(rate), 6)


# Atomically write audio bytes inside `root` after traversal containment verification.
def _atomic_write_bytes(path: Path, root: Path, payload: bytes) -> Path:
    """Atomically write binary audio bytes inside `root` with containment checks.

    Args:
        path: Destination path inside `root`.
        root: Allowed directory boundary.
        payload: Non-empty binary audio bytes.

    Returns:
        Resolved written `Path`.

    Raises:
        AudioQaError: If `path` escapes `root`, `payload` is empty, or write fails.
    """
    # Keep only safe regular files within allowed root boundaries.
    if not payload:
        raise AudioQaError("Audio synthesis returned empty audio bytes.")
    base, target = root.resolve(), path.resolve()
    if not target.is_relative_to(base):
        raise AudioQaError(f"Audio output path {target} escapes output_dir {base}.")
    tmp_name: str | None = None
    # Write to a closed same-directory temporary file before atomic os.replace.
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "wb", dir=target.parent, prefix=".tmp-", delete=False
        ) as f:
            tmp_name = f.name
            f.write(payload)
            f.flush()
        os.replace(tmp_name, target)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise AudioQaError(f"Failed writing audio artifact {target}: {err}") from err
    return target


# Wrap raw mono 24 kHz PCM16 bytes only when a RIFF WAV header is absent.
def _pcm16_to_wav_bytes(pcm_bytes: bytes, *, sample_rate: int = 24000) -> bytes:
    """Wrap raw mono 16-bit PCM bytes into a standard RIFF WAV container.

    Args:
        pcm_bytes: Raw little-endian PCM16 samples (or an existing RIFF WAV header).
        sample_rate: Sampling rate in Hz when wrapping raw PCM.

    Returns:
        Valid RIFF WAV byte payload.
    """
    if pcm_bytes.startswith(b"RIFF"):
        return pcm_bytes
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


# Build a uniform monotonic AlignmentTrack across spoken tokens and WAV duration.
def _estimate_word_alignment(locale: str, spoken_text: str, duration: float) -> AlignmentTrack:
    """Distribute spoken words uniformly across `duration` into a monotonic track.

    Args:
        locale: Canonical BCP-47 locale tag.
        spoken_text: Substituted narration prose.
        duration: Measured WAV duration in seconds (`> 0.0`).

    Returns:
        Frozen `AlignmentTrack` bounded by `duration`.
    """
    tokens = [tok for tok in spoken_text.split() if tok.strip()] or ["lucidia"]
    step = float(duration) / float(len(tokens))
    words: list[WordTiming] = []
    # Clamp consecutive boundaries so rounding never violates strict monotonic order.
    for idx, tok in enumerate(tokens):
        start = round(float(idx) * step, 6)
        end = float(duration) if idx == len(tokens) - 1 else round(float(idx + 1) * step, 6)
        words.append(WordTiming(word=tok, start=start, end=max(start, end)))
    return AlignmentTrack(locale=locale, words=tuple(words), total_duration_seconds=float(duration))


# Resolve traversal-safe WAV output paths per locale and brief slug.
def _resolve_audio_output_path(
    script_pack: LocalizedScriptPack, output_dir: str | None, default_dir: str
) -> tuple[Path, Path]:
    """Resolve and containment-check the destination WAV path for a locale pack.

    Args:
        script_pack: Source `LocalizedScriptPack` supplying `brief_id` and `locale`.
        output_dir: Optional caller-supplied directory path.
        default_dir: Adapter default output directory.

    Returns:
        Tuple of `(resolved_root_dir, resolved_wav_path)`.

    Raises:
        AudioQaError: If `brief_id` fails slug safety or path escapes `output_dir`.
    """
    # Enforce strict slug safety and root-relative containment for audio files.
    if _SAFE_SLUG_RE.fullmatch(script_pack.brief_id) is None or ".." in script_pack.brief_id:
        raise AudioQaError(f"Unsafe brief_id for audio artifact: {script_pack.brief_id!r}")
    locale = validate_bcp47_locale(script_pack.locale)
    base_dir = Path((output_dir or default_dir).strip()).resolve()
    wav_path = (base_dir / locale / f"{script_pack.brief_id}.wav").resolve()
    if not wav_path.is_relative_to(base_dir):
        raise AudioQaError(f"Audio output path {wav_path} escapes {base_dir}.")
    return base_dir, wav_path


# Resolve locale-appropriate Piper `.onnx` model path safely within `models_dir`.
def _resolve_piper_model_arg(
    locale: str, endpoint_model: str, models_dir: Path, locale_voices: Mapping[str, str]
) -> str:
    """Resolve a locale-matched `.onnx` Piper voice path from `endpoint_model`.

    Args:
        locale: Canonical BCP-47 locale tag of the active `LocalizedScriptPack`.
        endpoint_model: Model identifier or `.onnx` path from `ModelEndpointSpec`.
        models_dir: Base directory containing local Piper `.onnx` voice files.
        locale_voices: Mapping from BCP-47 locale or language code to voice stem.

    Returns:
        Resolved `.onnx` voice file path passed to `piper --model`.

    Raises:
        AudioQaError: If the voice identifier fails slug/traversal checks.
    """
    cleaned = endpoint_model.strip()
    if cleaned.endswith(".onnx"):
        return cleaned
    lang = locale.split("-", 1)[0]
    mapped = locale_voices.get(locale) or locale_voices.get(lang)
    # Override mismatched language defaults (e.g., fr_FR-siwis-medium on en-US).
    stem = mapped if (mapped and not cleaned.lower().startswith(f"{lang}_")) else cleaned
    if _SAFE_SLUG_RE.fullmatch(stem) is None or ".." in stem:
        raise AudioQaError(f"Unsafe Piper voice identifier: {stem!r}")
    base = models_dir.resolve()
    onnx_path = (base / f"{stem}.onnx").resolve()
    if not onnx_path.is_relative_to(base):
        raise AudioQaError(f"Piper voice path {onnx_path} escapes {base}.")
    return str(onnx_path)


# Sandboxed local Piper TTS adapter running `piper` via `shell=False` subprocesses.
class PiperTtsAdapter:
    """Local zero-cost Piper TTS adapter invoking `piper` via scrubbed `shell=False`."""

    # Validate timeout bounds and configure optional model directory/voice map.
    def __init__(
        self,
        *,
        runner: SubprocessRunner | None = None,
        default_output_dir: str = "data/studio/audio",
        piper_bin: str = "piper",
        timeout_seconds: float = 60.0,
        models_dir: str | Path | None = None,
        locale_voices: Mapping[str, str] | None = None,
    ) -> None:
        """Initialize the sandboxed local Piper TTS adapter.

        Args:
            runner: Optional injectable `SubprocessRunner` for hermetic testing.
            default_output_dir: Default root directory for synthesized `.wav` files.
            piper_bin: Executable name/path for the local Piper CLI binary.
            timeout_seconds: Subprocess timeout cap (`<= 60.0` seconds).
            models_dir: Optional directory containing `<voice>.onnx` Piper models.
            locale_voices: Optional locale/language to Piper voice stem overrides.

        Raises:
            AudioQaError: If `timeout_seconds` is outside `(0.0, 60.0]`.
        """
        # Reject bools, NaN/Inf, and timeouts exceeding the 60s sandbox ceiling.
        if isinstance(timeout_seconds, bool) or not (0.0 < timeout_seconds <= 60.0):
            raise AudioQaError(f"timeout_seconds must be in (0, 60], got {timeout_seconds!r}.")
        self._runner: SubprocessRunner = runner or DefaultSubprocessRunner()
        self._default_output_dir, self._piper_bin = default_output_dir, piper_bin
        self._timeout_seconds = float(timeout_seconds)
        env_dir = os.environ.get("PIPER_MODELS_DIR") or "data/models/piper"
        self._models_dir = Path(models_dir if models_dir is not None else env_dir)
        self._locale_voices = {**_DEFAULT_PIPER_VOICES, **(locale_voices or {})}

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Synthesize spoken narration locally using scrubbed `piper` subprocesses.

        Args:
            script_pack: Validated `LocalizedScriptPack` with beats and phonetic hints.
            endpoint: Resolved `ModelEndpointSpec` (`provider == "piper"`).
            output_dir: Optional directory prefix for the generated `.wav` file.

        Returns:
            `TtsSynthesisResult` carrying the WAV path and initial `AlignmentTrack`.

        Raises:
            AudioQaError: If `piper` exits non-zero or produces an invalid WAV file.
        """
        # Build localized narration string and resolve traversal-safe WAV path.
        spoken = _compose_narration_text(script_pack)
        base_dir, wav_path = _resolve_audio_output_path(
            script_pack, output_dir, self._default_output_dir
        )
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_wav = wav_path.with_name(f".tmp-{uuid.uuid4().hex[:8]}.wav")
        model_arg = _resolve_piper_model_arg(
            script_pack.locale, endpoint.model_name, self._models_dir, self._locale_voices
        )
        # Spawn Piper with shell=False, <= 60s timeout, and scrubbed child env.
        try:
            argv = [self._piper_bin, "--model", model_arg, "--output_file", str(tmp_wav)]
            res = await self._runner.run(
                argv,
                cwd=wav_path.parent,
                env=build_scrubbed_env(),
                timeout_seconds=self._timeout_seconds,
                input_text=spoken,
            )
            if res.returncode != 0:
                raise AudioQaError(f"Piper TTS failed (rc={res.returncode}): {res.stderr}")
            if not tmp_wav.is_file():
                raise AudioQaError(f"Piper TTS did not emit output WAV at {tmp_wav}.")
            os.replace(tmp_wav, wav_path)
        except OSError as err:
            raise AudioQaError(f"Failed moving Piper WAV {wav_path}: {err}") from err
        finally:
            tmp_wav.unlink(missing_ok=True)
        if not wav_path.resolve().is_relative_to(base_dir):
            raise AudioQaError(f"Audio output path {wav_path} escaped {base_dir}.")
        # Measure emitted WAV duration and synthesize uniform word timings.
        dur = _measure_wav_duration_seconds(wav_path)
        return TtsSynthesisResult(
            str(wav_path), _estimate_word_alignment(script_pack.locale, spoken, dur)
        )


# Lazy `google.genai` TTS helper with AFC disabled and secret redaction.
async def _default_gemini_tts_synth(spoken_text: str, endpoint: ModelEndpointSpec) -> bytes:
    """Invoke `google.genai` TTS lazily with AFC disabled and secret redaction.

    Args:
        spoken_text: Phonetic-glossary-substituted narration prose.
        endpoint: Resolved Gemini TTS `ModelEndpointSpec`.

    Returns:
        Valid RIFF WAV audio bytes.

    Raises:
        AudioQaError: If API key is missing, SDK is absent, or RPC fails.
    """
    # Resolve API key lazily at call time; never embed credentials in code.
    key = (os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")).strip()
    if not key:
        raise AudioQaError("Missing GEMINI_API_KEY or GOOGLE_API_KEY environment variable.")
    try:
        from google import genai
        from google.genai import types
    except ImportError as err:
        raise AudioQaError(f"google-genai package is unavailable: {err}") from err

    # Disable AFC and enforce endpoint timeout before awaiting Gemini audio parts.
    client = genai.Client(api_key=key)
    try:
        afc_cls = getattr(types, "AutomaticFunctionCallingConfig", None)
        cfg_kw: dict[str, Any] = {"response_modalities": ["AUDIO"]}
        if afc_cls is not None:
            cfg_kw["automatic_function_calling"] = afc_cls(disable=True)
        coro = client.aio.models.generate_content(
            model=endpoint.model_name,
            contents=spoken_text,
            config=types.GenerateContentConfig(**cfg_kw),
        )
        resp = await asyncio.wait_for(coro, timeout=endpoint.timeout_seconds)
    except Exception as err:
        safe_err = redact_secret(str(err), key)
        _logger.warning("Gemini TTS failed on %s: %s", endpoint.model_name, safe_err)
        raise AudioQaError(f"Gemini TTS call failed: {safe_err}") from err
    finally:
        # Always close SDK async HTTP client even when synthesis times out or fails.
        await client.aio.aclose()

    # Extract inline PCM or WAV audio bytes from the first non-empty response part.
    for cand in getattr(resp, "candidates", ()) or ():
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", ()) or ():
            data = getattr(getattr(part, "inline_data", None), "data", None)
            if isinstance(data, (bytes, bytearray)) and data:
                return _pcm16_to_wav_bytes(bytes(data))
    raise AudioQaError(f"Gemini TTS {endpoint.model_name} returned no audio bytes.")


# Unified TtsPort adapter routing local Piper or cloud Gemini TTS with budget logging.
class StudioTtsAdapter:
    """Unified `TtsPort` routing `"piper"` or `"gemini"` with phonetic glossary and ledger."""

    def __init__(
        self,
        *,
        piper_adapter: PiperTtsAdapter | None = None,
        gemini_tts_fn: GeminiTtsSynthFn | None = None,
        storage: StoragePort | None = None,
        billing_month_fn: Callable[[], str] | None = None,
        default_output_dir: str = "data/studio/audio",
    ) -> None:
        """Configure local Piper delegation, Gemini TTS hook, and budget ledger logging.

        Args:
            piper_adapter: Optional `PiperTtsAdapter` instance for local TTS.
            gemini_tts_fn: Optional injectable async TTS synthesis callback.
            storage: Optional `StoragePort` receiving `BudgetUsageEntry` rows.
            billing_month_fn: Optional callable returning `YYYY-MM` billing period.
            default_output_dir: Default root directory for synthesized audio files.
        """
        self._piper = piper_adapter or PiperTtsAdapter(default_output_dir=default_output_dir)
        self._gemini_tts_fn: GeminiTtsSynthFn = gemini_tts_fn or _default_gemini_tts_synth
        self._storage = storage
        self._billing_month_fn = billing_month_fn or (lambda: datetime.now(UTC).strftime("%Y-%m"))
        self._default_output_dir = default_output_dir

    def _record_tts_usage(self, endpoint: ModelEndpointSpec, char_count: int) -> None:
        """Log TTS character volume and cost to `StoragePort` when configured.

        Args:
            endpoint: Resolved TTS `ModelEndpointSpec`.
            char_count: Number of synthesized narration characters.
        """
        if self._storage is None:
            return
        # Record local Piper usage at USD 0.0 or Gemini TTS usage by character count.
        usd = 0.0 if endpoint.zero_cost_local else round(char_count * _GEMINI_TTS_USD_PER_CHAR, 6)
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        entry = BudgetUsageEntry(
            f"tts-{uuid.uuid4().hex}",
            self._billing_month_fn(),
            endpoint.provider,
            "tts_narration",
            usd,
            now_iso,
            tts_chars=char_count,
        )
        self._storage.record_budget_usage(entry)

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Apply `phonetic_glossary` and dispatch TTS synthesis to Piper or Gemini.

        Args:
            script_pack: Validated `LocalizedScriptPack` with narration beats.
            endpoint: Resolved `ModelEndpointSpec` (`"piper"` or `"gemini"`).
            output_dir: Optional directory prefix for output `.wav` files.

        Returns:
            `TtsSynthesisResult` containing the `.wav` path and monotonic alignment.

        Raises:
            ModelRoutingError: If `endpoint.provider` is neither `"piper"` nor `"gemini"`.
            AudioQaError: If synthesis or WAV validation fails.
        """
        # Build localized narration string and resolve traversal-safe WAV path.
        spoken = _compose_narration_text(script_pack)
        # Route local Piper synthesis via scrubbed subprocesses or cloud Gemini TTS.
        if endpoint.provider == "piper":
            result = await self._piper.synthesize_narration(
                script_pack, endpoint, output_dir=output_dir
            )
            self._record_tts_usage(endpoint, len(spoken))
            return result
        if endpoint.provider != "gemini":
            raise ModelRoutingError(f"Unsupported TTS provider: {endpoint.provider!r}.")

        raw_audio = await self._gemini_tts_fn(spoken, endpoint)
        wav_bytes = _pcm16_to_wav_bytes(raw_audio)
        base_dir, wav_path = _resolve_audio_output_path(
            script_pack, output_dir, self._default_output_dir
        )
        written = _atomic_write_bytes(wav_path, base_dir, wav_bytes)
        dur = _measure_wav_duration_seconds(written)
        self._record_tts_usage(endpoint, len(spoken))
        return TtsSynthesisResult(
            str(written), _estimate_word_alignment(script_pack.locale, spoken, dur)
        )


# Local CPU forced-alignment adapter using lazy `faster_whisper` or test seam.
class LocalFasterWhisperAdapter:
    """Local CPU `AudioTranscriptionPort` backed by lazy `faster_whisper` loading."""

    def __init__(
        self, *, model_size: str = "base", transcriber: WhisperTranscriberFn | None = None
    ) -> None:
        """Initialize the local forced-alignment transcription adapter.

        Args:
            model_size: Whisper model size passed to `WhisperModel` when no fake is injected.
            transcriber: Optional injectable `(audio_path, locale) -> (text, words, duration)`
                callable for `< 2s` hermetic unit tests.
        """
        self._model_size = model_size
        self._transcriber = transcriber

    async def transcribe_audio(self, audio_path: str, locale: str) -> AudioTranscriptionResult:
        """Transcribe `audio_path` and extract monotonic word-level `WordTiming` spans.

        Args:
            audio_path: Path to the synthesized narration audio file.
            locale: Target BCP-47 locale tag guiding ASR decoding.

        Returns:
            `AudioTranscriptionResult` carrying normalized transcript and `AlignmentTrack`.

        Raises:
            AudioQaError: If `audio_path` is blank or `faster_whisper` cannot run.
            LocaleError: If `locale` fails BCP-47 validation.
        """
        # Validate non-blank audio path and canonical BCP-47 locale before ASR.
        cleaned_path = audio_path.strip()
        if not cleaned_path:
            raise AudioQaError("audio_path must not be blank.")
        canonical = validate_bcp47_locale(locale)

        # Use injected test seam when supplied so CI runs without CTranslate2 wheels.
        if self._transcriber is not None:
            text, words, dur = self._transcriber(cleaned_path, canonical)
            track = AlignmentTrack(
                locale=canonical, words=tuple(words), total_duration_seconds=float(dur)
            )
            return AudioTranscriptionResult(canonical, normalize_unicode_nfc(text), track)

        # Lazily load `faster_whisper` so lightweight installs stay free of native deps.
        try:
            fw_mod = importlib.import_module("faster_whisper")
        except ImportError as err:
            raise AudioQaError("faster-whisper is unavailable; install extra `.[media]`.") from err

        def _run_whisper() -> AudioTranscriptionResult:
            """Execute local CPU Whisper transcription off the asyncio event loop.

            Returns:
                `AudioTranscriptionResult` built from segment word timestamps.
            """
            lang_code = canonical.split("-", 1)[0]
            model = fw_mod.WhisperModel(self._model_size, device="cpu", compute_type="int8")
            segments, info = model.transcribe(
                cleaned_path, language=lang_code, word_timestamps=True
            )
            collected: list[WordTiming] = []
            parts: list[str] = []
            cursor = 0.0
            # Collect monotonic WordTiming intervals across Whisper segments.
            for seg in segments:
                if seg_text := normalize_unicode_nfc(str(getattr(seg, "text", ""))).strip():
                    parts.append(seg_text)
                for w in getattr(seg, "words", ()) or ():
                    if not (token := normalize_unicode_nfc(str(getattr(w, "word", ""))).strip()):
                        continue
                    w_start = max(cursor, float(getattr(w, "start", cursor)))
                    w_end = max(w_start, float(getattr(w, "end", w_start)))
                    collected.append(WordTiming(word=token, start=w_start, end=w_end))
                    cursor = w_end
            total_dur = round(max(cursor, float(getattr(info, "duration", 0.0) or 0.0), 0.1), 6)
            track = AlignmentTrack(
                locale=canonical, words=tuple(collected), total_duration_seconds=total_dur
            )
            return AudioTranscriptionResult(canonical, " ".join(parts), track)

        return await asyncio.to_thread(_run_whisper)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "GeminiTtsSynthFn",
    "LocalFasterWhisperAdapter",
    "PiperTtsAdapter",
    "StudioTtsAdapter",
    "WhisperTranscriberFn",
    "apply_phonetic_glossary",
]
