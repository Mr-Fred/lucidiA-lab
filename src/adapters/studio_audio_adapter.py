"""Concrete Studio TTS & Whisper ASR adapters (`src.adapters.studio_audio_adapter`).

Implements `TtsPort` (`PiperTtsAdapter` via scrubbed `shell=False` subprocess +
`StudioTtsAdapter` routing `"kokoro"`, `"piper"`, or lazy `google.genai` TTS
with per-beat stitching, phonetic glossary substitution, and budget logging)
and `AudioTranscriptionPort` (`LocalFasterWhisperAdapter`).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.adapters.chatterbox_tts_adapter import ChatterboxTtsAdapter
from src.adapters.gpu_resource_lock import GpuResourceLock
from src.adapters.kokoro_tts_adapter import KokoroTtsAdapter
from src.adapters.manim_renderer_adapter import (
    DefaultSubprocessRunner,
    SubprocessRunner,
    build_scrubbed_env,
)
from src.adapters.studio_json_transport import redact_secret
from src.adapters.wav_stitcher import (
    DEFAULT_INTER_BEAT_PAUSE_SECONDS,
    DEFAULT_TAIL_SILENCE_SECONDS,
    apply_phonetic_glossary,
    atomic_write_bytes,
    compose_beat_texts,
    compose_narration_text,
    estimate_word_alignment,
    measure_wav_duration_seconds,
    pcm16_to_wav_bytes,
    resolve_audio_output_path,
    stitch_beat_wavs,
    validate_cadence_seconds,
)
from src.curation.content_models import BudgetUsageEntry
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.storage_port import StoragePort
from src.ports.studio_port import AudioTranscriptionResult, TtsPort, TtsSynthesisResult
from src.studio.exceptions import AudioQaError, ModelRoutingError
from src.studio.locale_pack import LocalizedScriptPack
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

# Legacy private helper aliases preserved for backward compatibility.
_atomic_write_bytes = atomic_write_bytes
_compose_narration_text = compose_narration_text
_estimate_word_alignment = estimate_word_alignment
_measure_wav_duration_seconds = measure_wav_duration_seconds
_pcm16_to_wav_bytes = pcm16_to_wav_bytes
_resolve_audio_output_path = resolve_audio_output_path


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

    # Validate timeout and cadence bounds; configure optional model directory/voice map.
    def __init__(
        self,
        *,
        runner: SubprocessRunner | None = None,
        default_output_dir: str = "data/studio/audio",
        piper_bin: str = "piper",
        timeout_seconds: float = 60.0,
        models_dir: str | Path | None = None,
        locale_voices: Mapping[str, str] | None = None,
        inter_beat_pause_seconds: float = DEFAULT_INTER_BEAT_PAUSE_SECONDS,
        tail_silence_seconds: float = DEFAULT_TAIL_SILENCE_SECONDS,
        gpu_lock: GpuResourceLock | None = None,
    ) -> None:
        """Initialize the sandboxed local Piper TTS adapter.

        Args:
            runner: Optional injectable `SubprocessRunner` for hermetic testing.
            default_output_dir: Default root directory for synthesized `.wav` files.
            piper_bin: Executable name/path for the local Piper CLI binary.
            timeout_seconds: Subprocess timeout cap (`<= 60.0` seconds).
            models_dir: Optional directory containing `<voice>.onnx` Piper models.
            locale_voices: Optional locale/language to Piper voice stem overrides.
            inter_beat_pause_seconds: Silence inserted between consecutive beats.
            tail_silence_seconds: Silence appended after the final narration beat.
            gpu_lock: Optional uniform TTS adapter lock param (no-op for CPU-only Piper).

        Raises:
            AudioQaError: If `timeout_seconds` is outside `(0.0, 60.0]` or cadence is invalid.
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
        self._inter_beat_pause_seconds = validate_cadence_seconds(
            inter_beat_pause_seconds, "inter_beat_pause_seconds"
        )
        self._tail_silence_seconds = validate_cadence_seconds(
            tail_silence_seconds, "tail_silence_seconds"
        )

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Synthesize per-beat narration locally using scrubbed `piper` subprocesses.

        Args:
            script_pack: Validated `LocalizedScriptPack` with beats and phonetic hints.
            endpoint: Resolved `ModelEndpointSpec` (`provider == "piper"`).
            output_dir: Optional directory prefix for the generated `.wav` file.

        Returns:
            `TtsSynthesisResult` carrying the stitched WAV path and `AlignmentTrack`.

        Raises:
            AudioQaError: If `piper` exits non-zero or produces an invalid WAV file.
        """
        # Extract ordered per-beat texts and resolve traversal-safe destination path.
        beats = compose_beat_texts(script_pack)
        base_dir, wav_path = resolve_audio_output_path(
            script_pack, output_dir, self._default_output_dir
        )
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        model_arg = _resolve_piper_model_arg(
            script_pack.locale, endpoint.model_name, self._models_dir, self._locale_voices
        )

        # Synthesize each beat individually via shell=False subprocesses before stitching.
        beat_chunks: list[tuple[str, str, bytes]] = []
        for beat_id, beat_spoken in beats:
            tmp_wav = wav_path.with_name(f".tmp-{uuid.uuid4().hex[:8]}.wav")
            try:
                argv = [self._piper_bin, "--model", model_arg, "--output_file", str(tmp_wav)]
                res = await self._runner.run(
                    argv,
                    cwd=wav_path.parent,
                    env=build_scrubbed_env(),
                    timeout_seconds=self._timeout_seconds,
                    input_text=beat_spoken,
                )
                if res.returncode != 0:
                    raise AudioQaError(f"Piper TTS failed (rc={res.returncode}): {res.stderr}")
                if not tmp_wav.is_file():
                    raise AudioQaError(f"Piper TTS did not emit output WAV at {tmp_wav}.")
                beat_chunks.append((beat_id, beat_spoken, tmp_wav.read_bytes()))
            except OSError as err:
                raise AudioQaError(f"Failed reading Piper beat WAV {tmp_wav}: {err}") from err
            finally:
                tmp_wav.unlink(missing_ok=True)

        # Stitch beat WAVs with 0.45s pauses + 0.40s tail silence and write atomically.
        stitched_wav, alignment = stitch_beat_wavs(
            beat_chunks,
            locale=script_pack.locale,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
        )
        written = atomic_write_bytes(wav_path, base_dir, stitched_wav)
        return TtsSynthesisResult(str(written), alignment)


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
                return pcm16_to_wav_bytes(bytes(data))
    raise AudioQaError(f"Gemini TTS {endpoint.model_name} returned no audio bytes.")


# Unified TtsPort adapter routing Kokoro, Piper, or cloud Gemini TTS with budget logging.
class StudioTtsAdapter:
    """Unified `TtsPort` routing `"kokoro"`, `"piper"`, or `"gemini"` with ledger."""

    def __init__(
        self,
        *,
        piper_adapter: PiperTtsAdapter | None = None,
        kokoro_adapter: TtsPort | None = None,
        chatterbox_adapter: TtsPort | None = None,
        gemini_tts_fn: GeminiTtsSynthFn | None = None,
        storage: StoragePort | None = None,
        billing_month_fn: Callable[[], str] | None = None,
        default_output_dir: str = "data/studio/audio",
        inter_beat_pause_seconds: float = DEFAULT_INTER_BEAT_PAUSE_SECONDS,
        tail_silence_seconds: float = DEFAULT_TAIL_SILENCE_SECONDS,
        gpu_lock: GpuResourceLock | None = None,
    ) -> None:
        """Configure local Kokoro/Piper delegation, Gemini TTS hook, and budget ledger.

        Args:
            piper_adapter: Optional `PiperTtsAdapter` instance for local TTS/fallback.
            kokoro_adapter: Optional `KokoroTtsAdapter` (or `TtsPort`) for final TTS.
            gemini_tts_fn: Optional injectable async TTS synthesis callback.
            storage: Optional `StoragePort` receiving `BudgetUsageEntry` rows.
            billing_month_fn: Optional callable returning `YYYY-MM` billing period.
            default_output_dir: Default root directory for synthesized audio files.
            inter_beat_pause_seconds: Silence inserted between consecutive beats.
            tail_silence_seconds: Silence appended after the final narration beat.

        Raises:
            AudioQaError: If cadence durations are invalid.
        """
        self._inter_beat_pause_seconds = validate_cadence_seconds(
            inter_beat_pause_seconds, "inter_beat_pause_seconds"
        )
        self._tail_silence_seconds = validate_cadence_seconds(
            tail_silence_seconds, "tail_silence_seconds"
        )
        self._piper = piper_adapter or PiperTtsAdapter(
            default_output_dir=default_output_dir,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
        )
        self._kokoro: TtsPort = kokoro_adapter or KokoroTtsAdapter(
            piper_fallback=self._piper,
            default_output_dir=default_output_dir,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
            cache_dir=Path(default_output_dir) / ".kokoro_cache",
            gpu_lock=gpu_lock,
        )
        self._chatterbox: TtsPort = chatterbox_adapter or ChatterboxTtsAdapter(
            default_output_dir=default_output_dir,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
            gpu_lock=gpu_lock,
        )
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
        # Record local Kokoro/Piper usage at USD 0.0 or Gemini usage by character count.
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
        """Apply `phonetic_glossary` and dispatch per-beat TTS synthesis.

        Args:
            script_pack: Validated `LocalizedScriptPack` with narration beats.
            endpoint: Resolved `ModelEndpointSpec` (`"kokoro"`, `"piper"`, or `"gemini"`).
            output_dir: Optional directory prefix for output `.wav` files.

        Returns:
            `TtsSynthesisResult` containing the `.wav` path and monotonic alignment.

        Raises:
            ModelRoutingError: If `endpoint.provider` is not a supported TTS provider.
            AudioQaError: If synthesis or WAV validation fails.
        """
        beats = compose_beat_texts(script_pack)
        char_count = sum(len(text) for _, text in beats)
        # Route local Kokoro/Piper TTS at $0.00 or per-beat cloud Gemini TTS.
        if endpoint.provider == "chatterbox":
            result = await self._chatterbox.synthesize_narration(
                script_pack, endpoint, output_dir=output_dir
            )
            self._record_tts_usage(endpoint, char_count)
            return result
        if endpoint.provider == "kokoro":
            result = await self._kokoro.synthesize_narration(
                script_pack, endpoint, output_dir=output_dir
            )
            self._record_tts_usage(endpoint, char_count)
            return result
        if endpoint.provider == "piper":
            result = await self._piper.synthesize_narration(
                script_pack, endpoint, output_dir=output_dir
            )
            self._record_tts_usage(endpoint, char_count)
            return result
        if endpoint.provider != "gemini":
            raise ModelRoutingError(f"Unsupported TTS provider: {endpoint.provider!r}.")

        # Synthesize per-beat Gemini audio with bounded concurrency preserving beat order.
        sem = asyncio.Semaphore(4)

        async def _synth_one(beat_id: str, beat_spoken: str) -> tuple[str, str, bytes]:
            """Synthesize one beat via Gemini TTS under the shared concurrency semaphore."""
            async with sem:
                raw_audio = await self._gemini_tts_fn(beat_spoken, endpoint)
            return (beat_id, beat_spoken, pcm16_to_wav_bytes(raw_audio))

        beat_chunks = list(
            await asyncio.gather(*(_synth_one(bid, spoken) for bid, spoken in beats))
        )

        stitched_wav, alignment = stitch_beat_wavs(
            beat_chunks,
            locale=script_pack.locale,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
        )
        base_dir, wav_path = resolve_audio_output_path(
            script_pack, output_dir, self._default_output_dir
        )
        written = atomic_write_bytes(wav_path, base_dir, stitched_wav)
        self._record_tts_usage(endpoint, char_count)
        return TtsSynthesisResult(str(written), alignment)


# Local CPU forced-alignment adapter using lazy `faster_whisper` or test seam.
class LocalFasterWhisperAdapter:
    """Local CPU `AudioTranscriptionPort` backed by lazy `faster_whisper` loading."""

    def __init__(
        self,
        *,
        model_size: str = "base",
        transcriber: WhisperTranscriberFn | None = None,
        device: str = "cpu",
        compute_type: str = "int8",
        gpu_lock: GpuResourceLock | None = None,
        force_gpu_lock: bool = False,
    ) -> None:
        """Initialize the local forced-alignment transcription adapter.

        Args:
            model_size: Whisper model size passed to `WhisperModel` when no fake is injected.
            transcriber: Optional injectable `(audio_path, locale) -> (text, words, duration)`
                callable for `< 2s` hermetic unit tests.
            device: Target CTranslate2 device (`"cpu"` default; non-CPU acquires GPU mutex).
            compute_type: CTranslate2 quantization mode (default `"int8"`).
            gpu_lock: Optional cross-process `GpuResourceLock` when running CUDA Whisper.
            force_gpu_lock: Optional test flag forcing GPU lock acquisition on CPU/fakes.
        """
        self._model_size = model_size
        self._transcriber = transcriber
        self._device = device.strip() or "cpu"
        self._compute_type = compute_type.strip() or "int8"
        self._gpu_lock = gpu_lock
        self._force_gpu_lock = bool(force_gpu_lock)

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

        use_lock = self._gpu_lock is not None and (
            self._device.lower() != "cpu" or self._force_gpu_lock
        )
        # Use injected test seam when supplied so CI runs without CTranslate2 wheels.
        if self._transcriber is not None:
            if use_lock and self._gpu_lock is not None:
                cb = self._transcriber
                gpu_lck = self._gpu_lock

                def _run_fake_locked() -> tuple[str, Sequence[WordTiming], float]:
                    # Acquire sync GPU lock inside thread so CancelledError never releases early.
                    with gpu_lck.acquire_sync("whisper_asr"):
                        return cb(cleaned_path, canonical)

                text, words, dur = await asyncio.to_thread(_run_fake_locked)
            else:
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
            # Acquire GPU lock inside the worker thread only when Whisper targets non-CPU CUDA.
            lock_ctx = (
                self._gpu_lock.acquire_sync("whisper_asr")
                if use_lock and self._gpu_lock is not None
                else nullcontext()
            )
            with lock_ctx:
                model = fw_mod.WhisperModel(
                    self._model_size, device=self._device, compute_type=self._compute_type
                )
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
