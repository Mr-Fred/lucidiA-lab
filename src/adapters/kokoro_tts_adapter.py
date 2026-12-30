"""Local Kokoro-82M TTS adapter with beat cadence & Piper fallback (`kokoro_tts_adapter`).

Implements `TtsPort` using Apache 2.0 Kokoro-82M voices (`af_heart` for `en-*`,
`ff_siwis` for `fr-*`), per-beat synthesis with `0.45s` inter-beat pauses and
`0.40s` tail silence via `wav_stitcher.py`, and transparent fallback to Piper.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import inspect
import io
import logging
import struct
import threading
import wave
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from src.adapters.gpu_resource_lock import GpuResourceLock
from src.adapters.wav_stitcher import (
    DEFAULT_INTER_BEAT_PAUSE_SECONDS,
    DEFAULT_TAIL_SILENCE_SECONDS,
    atomic_write_bytes,
    compose_beat_texts,
    pcm16_to_wav_bytes,
    resolve_audio_output_path,
    stitch_beat_wavs,
    validate_cadence_seconds,
)
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.studio_port import TtsPort, TtsSynthesisResult
from src.studio.exceptions import AudioQaError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec

_logger = logging.getLogger(__name__)

# Default Apache 2.0 Kokoro-82M voices for English and French locales.
DEFAULT_KOKORO_VOICES: dict[str, str] = {
    "en-US": "af_heart",
    "en": "af_heart",
    "fr-FR": "ff_siwis",
    "fr": "ff_siwis",
}
_KOKORO_SAMPLE_RATE = 24000

# Injectable per-beat callback `(spoken_text, voice, locale, endpoint) -> WAV/PCM bytes`.
type KokoroBeatSynthFn = Callable[
    [str, str, str, ModelEndpointSpec],
    Awaitable[bytes] | bytes,
]


# Map canonical BCP-47 locale tags to Kokoro KPipeline language codes.
def _resolve_kokoro_lang_code(locale: str) -> str:
    """Resolve Kokoro `KPipeline` `lang_code` from a canonical BCP-47 locale.

    Args:
        locale: Canonical BCP-47 locale tag (`en-US`, `en-GB`, `fr-FR`, etc.).

    Returns:
        Single-character Kokoro language code (`"a"`, `"b"`, or `"f"`).
    """
    # Map UK English to 'b', French to 'f', and all other English variants to 'a'.
    if locale.lower() == "en-gb":
        return "b"
    lang = locale.split("-", 1)[0].lower()
    return "f" if lang == "fr" else "a"


# Convert float [-1.0, 1.0] tensors, ndarrays, or iterables into PCM16 bytes.
def _float_audio_to_pcm16(audio_chunk: Any) -> bytes:
    """Convert float audio samples from Kokoro `KPipeline` into little-endian PCM16.

    Args:
        audio_chunk: Torch tensor, NumPy array, or iterable of float samples.

    Returns:
        Raw little-endian 16-bit signed PCM bytes.
    """
    # Unwrap Torch tensors or NumPy arrays before converting to signed 16-bit PCM.
    raw = audio_chunk
    if hasattr(raw, "detach"):
        raw = raw.detach()
    if hasattr(raw, "cpu"):
        raw = raw.cpu()
    if hasattr(raw, "tolist"):
        raw = raw.tolist()
    samples: list[float] = [float(x) for x in raw] if isinstance(raw, Iterable) else []
    if not samples:
        return b""
    # Clamp samples into [-1.0, 1.0] before scaling into signed 16-bit range.
    int_samples = [
        max(-32767, min(32767, round(max(-1.0, min(1.0, s)) * 32767.0))) for s in samples
    ]
    return struct.pack(f"<{len(int_samples)}h", *int_samples)


# Verify cached WAV bytes decode cleanly as mono 16-bit PCM with complete frame payload.
def _is_valid_cached_wav(raw: bytes) -> bool:
    """Return True only when `raw` is a complete mono PCM16 RIFF WAV payload.

    Args:
        raw: Candidate WAV file bytes read from the per-beat Kokoro cache.

    Returns:
        True when WAV headers and frame payload match mono 16-bit PCM cleanly.
    """
    with wave.open(io.BytesIO(raw), "rb") as wf:
        nframes = wf.getnframes()
        ok_hdr = (
            wf.getnchannels() == 1
            and wf.getsampwidth() == 2
            and wf.getframerate() > 0
            and nframes > 0
        )
        return ok_hdr and len(wf.readframes(nframes)) == nframes * 2


# Compute traversal-safe SHA-256 WAV cache path keyed by `(locale, voice, beat_spoken)`.
def _beat_cache_path(cache_root: Path, locale: str, voice: str, beat_spoken: str) -> Path:
    """Return a containment-verified `.wav` cache file path for one synthesized beat.

    Args:
        cache_root: Resolved directory holding per-beat cached WAV files.
        locale: Canonical BCP-47 locale tag.
        voice: Resolved Kokoro voice identifier.
        beat_spoken: Final phonetic-glossary-substituted beat narration text.

    Returns:
        Resolved `.wav` path guaranteed to remain inside `cache_root`.

    Raises:
        AudioQaError: If the resolved path escapes `cache_root`.
    """
    digest = hashlib.sha256(f"{locale}\x00{voice}\x00{beat_spoken}".encode()).hexdigest()
    target = (cache_root / f"{digest}.wav").resolve()
    if not target.is_relative_to(cache_root):
        raise AudioQaError(f"Kokoro cache path {target} escapes cache root {cache_root}.")
    return target


# Local Kokoro-82M TtsPort adapter with per-beat cadence and Piper fallback.
# Lazily detect PyTorch CUDA availability without importing torch on CPU/test hosts.
def _is_cuda_available() -> bool:
    """Return True when `torch.cuda.is_available()` succeeds, else False."""
    try:
        torch_mod: Any = importlib.import_module("torch")
        return bool(torch_mod.cuda.is_available())
    except (ImportError, RuntimeError):
        return False


class KokoroTtsAdapter:
    """Local zero-cost Kokoro-82M `TtsPort` adapter with transparent Piper fallback."""

    def __init__(
        self,
        *,
        piper_fallback: TtsPort | None = None,
        synth_fn: KokoroBeatSynthFn | None = None,
        default_output_dir: str = "data/studio/audio",
        locale_voices: Mapping[str, str] | None = None,
        inter_beat_pause_seconds: float = DEFAULT_INTER_BEAT_PAUSE_SECONDS,
        tail_silence_seconds: float = DEFAULT_TAIL_SILENCE_SECONDS,
        cache_dir: str | Path | None = None,
        gpu_lock: GpuResourceLock | None = None,
        force_gpu_lock: bool = False,
    ) -> None:
        """Initialize the local Kokoro-82M TTS adapter.

        Args:
            piper_fallback: Optional `TtsPort` used when Kokoro cannot serve a locale
                or fails to load (`ImportError`/`OSError`/`RuntimeError`/`AttributeError`).
            synth_fn: Optional injectable `(spoken_text, voice, locale, endpoint)`
                callback for `< 2s` hermetic unit tests.
            default_output_dir: Default root directory for synthesized `.wav` files.
            locale_voices: Optional mapping overriding/extending Kokoro voice IDs.
            inter_beat_pause_seconds: Silence inserted between consecutive beats.
            tail_silence_seconds: Silence appended after the final narration beat.
            cache_dir: Optional directory caching synthesized per-beat RIFF WAV files
                by SHA-256 of `(locale, voice, beat_spoken)`.

        Raises:
            AudioQaError: If cadence durations are invalid.
        """
        # Validate cadence settings upfront so invalid delays fail before synthesis.
        self._piper_fallback: TtsPort | None = piper_fallback
        self._synth_fn = synth_fn
        self._default_output_dir = default_output_dir
        self._locale_voices = {**DEFAULT_KOKORO_VOICES, **(locale_voices or {})}
        self._inter_beat_pause_seconds = validate_cadence_seconds(
            inter_beat_pause_seconds, "inter_beat_pause_seconds"
        )
        self._tail_silence_seconds = validate_cadence_seconds(
            tail_silence_seconds, "tail_silence_seconds"
        )
        self._cache_dir: Path | None = Path(cache_dir).resolve() if cache_dir is not None else None
        self._pipelines: dict[str, Any] = {}
        self._pipeline_lock = threading.Lock()
        self._gpu_lock = gpu_lock
        self._force_gpu_lock = bool(force_gpu_lock)

    def _get_piper_fallback(self) -> TtsPort:
        """Resolve `PiperTtsAdapter` lazily without top-level circular imports.

        Returns:
            Configured `TtsPort` fallback instance.
        """
        if self._piper_fallback is None:
            # Lazy import keeps kokoro_tts_adapter decoupled from studio_audio_adapter.
            from src.adapters.studio_audio_adapter import PiperTtsAdapter

            self._piper_fallback = PiperTtsAdapter(
                default_output_dir=self._default_output_dir,
                inter_beat_pause_seconds=self._inter_beat_pause_seconds,
                tail_silence_seconds=self._tail_silence_seconds,
            )
        return self._piper_fallback

    def _resolve_voice(self, locale: str) -> str | None:
        """Return the configured Kokoro voice ID for `locale` or `None` if unsupported.

        Args:
            locale: Canonical BCP-47 locale tag.

        Returns:
            Voice identifier (e.g., `"af_heart"` or `"ff_siwis"`) or `None`.
        """
        # Prefer exact BCP-47 locale override before falling back to base language code.
        lang = locale.split("-", 1)[0]
        return self._locale_voices.get(locale) or self._locale_voices.get(lang)

    async def _synthesize_via_kokoro_lib(self, spoken_text: str, voice: str, locale: str) -> bytes:
        """Synthesize one beat via lazy `importlib.import_module('kokoro')` in a thread.

        Args:
            spoken_text: Phonetic-glossary-substituted beat narration prose.
            voice: Kokoro voice identifier (`af_heart`, `ff_siwis`, etc.).
            locale: Canonical BCP-47 locale tag.

        Returns:
            Valid mono 24 kHz PCM16 RIFF WAV bytes.

        Raises:
            ImportError: If `kokoro` is not installed.
            OSError: If model weight loading fails on disk/network.
            RuntimeError: If Kokoro pipeline inference fails or returns no audio.
            AttributeError: If an incompatible PyTorch/dependency build (e.g., missing
                `torch.jit.script`) fails during model initialization or inference.
        """

        def _run_kokoro() -> bytes:
            """Execute synchronous `kokoro.KPipeline` inference off the event loop.

            Returns:
                RIFF WAV bytes for the synthesized beat.
            """
            # Acquire GPU lock inside the worker thread so CancelledError never leaks VRAM.
            use_lock = self._gpu_lock is not None and (self._force_gpu_lock or _is_cuda_available())
            lock_ctx = (
                self._gpu_lock.acquire_sync("kokoro_tts")
                if use_lock and self._gpu_lock is not None
                else nullcontext()
            )
            with lock_ctx:
                # Cache KPipeline instances per language code safely across threads.
                kokoro_mod = importlib.import_module("kokoro")
                lang_code = _resolve_kokoro_lang_code(locale)
                with self._pipeline_lock:
                    pipeline = self._pipelines.get(lang_code)
                    if pipeline is None:
                        pipeline = kokoro_mod.KPipeline(lang_code=lang_code)
                        self._pipelines[lang_code] = pipeline
                pcm_chunks: list[bytes] = []
                for _, _, audio_chunk in pipeline(spoken_text, voice=voice):
                    chunk_bytes = _float_audio_to_pcm16(audio_chunk)
                    if chunk_bytes:
                        pcm_chunks.append(chunk_bytes)
                combined_pcm = b"".join(pcm_chunks)
                if not combined_pcm:
                    raise RuntimeError(
                        f"Kokoro KPipeline produced no audio samples for {locale!r}."
                    )
                return pcm16_to_wav_bytes(combined_pcm, sample_rate=_KOKORO_SAMPLE_RATE)

        return await asyncio.to_thread(_run_kokoro)

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Synthesize narration per beat with Kokoro-82M and fall back to Piper on miss/error.

        Args:
            script_pack: Validated `LocalizedScriptPack` with beats and phonetic hints.
            endpoint: Resolved TTS `ModelEndpointSpec`.
            output_dir: Optional directory prefix for output `.wav` files.

        Returns:
            `TtsSynthesisResult` containing stitched WAV path and monotonic `AlignmentTrack`.

        Raises:
            AudioQaError: If narration beats are empty, path safety fails, or WAV stitching fails.
            LocaleError: If `script_pack.locale` fails BCP-47 validation.
        """
        # Normalize locale tag and extract non-blank beats before voice resolution.
        locale = validate_bcp47_locale(script_pack.locale)
        beats = compose_beat_texts(script_pack)
        voice = self._resolve_voice(locale)
        if voice is None:
            _logger.warning("Kokoro TTS does not support locale %s; falling back to Piper.", locale)
            return await self._get_piper_fallback().synthesize_narration(
                script_pack, endpoint, output_dir=output_dir
            )

        beat_chunks: list[tuple[str, str, bytes]] = []
        # Synthesize each beat in insertion order; reuse valid cached WAVs when enabled.
        try:
            for beat_id, beat_spoken in beats:
                cache_path = (
                    _beat_cache_path(self._cache_dir, locale, voice, beat_spoken)
                    if self._cache_dir is not None
                    else None
                )
                if cache_path is not None and cache_path.is_file():
                    # Validate cached WAV bytes strictly; corrupt entries regenerate via Kokoro.
                    try:
                        cached_bytes = cache_path.read_bytes()
                        cache_valid = _is_valid_cached_wav(cached_bytes)
                    except (OSError, wave.Error, EOFError) as cache_err:
                        _logger.warning(
                            "Ignoring unreadable Kokoro cache %s (%s); regenerating.",
                            cache_path,
                            cache_err,
                        )
                        cache_valid = False
                    else:
                        if cache_valid:
                            beat_chunks.append((beat_id, beat_spoken, cached_bytes))
                            continue
                        _logger.warning(
                            "Ignoring corrupt Kokoro cache %s; regenerating via Kokoro.",
                            cache_path,
                        )
                if self._synth_fn is not None:
                    # Honor force_gpu_lock on injectable synth_fn seams for hermetic lock tests.
                    if self._gpu_lock is not None and self._force_gpu_lock:
                        if inspect.iscoroutinefunction(self._synth_fn):
                            async with self._gpu_lock.acquire_async("kokoro_tts"):
                                raw = await self._synth_fn(beat_spoken, voice, locale, endpoint)
                        else:
                            synth_cb = self._synth_fn
                            gpu_lck = self._gpu_lock

                            def _call_locked(
                                lock: GpuResourceLock,
                                fn: KokoroBeatSynthFn,
                                text_arg: str,
                            ) -> bytes | Awaitable[bytes]:
                                with lock.acquire_sync("kokoro_tts"):
                                    return fn(text_arg, voice, locale, endpoint)

                            raw = await asyncio.to_thread(
                                _call_locked, gpu_lck, synth_cb, beat_spoken
                            )
                            if inspect.isawaitable(raw):
                                raw = await raw
                    else:
                        raw = self._synth_fn(beat_spoken, voice, locale, endpoint)
                        if inspect.isawaitable(raw):
                            raw = await raw
                    if not isinstance(raw, (bytes, bytearray)) or not raw:
                        raise AudioQaError(f"Kokoro synth_fn returned empty audio for {beat_id!r}.")
                    beat_wav = pcm16_to_wav_bytes(bytes(raw), sample_rate=_KOKORO_SAMPLE_RATE)
                else:
                    beat_wav = await self._synthesize_via_kokoro_lib(beat_spoken, voice, locale)
                if cache_path is not None and self._cache_dir is not None:
                    # Cache write failures must never abort valid audio synthesis.
                    try:
                        atomic_write_bytes(cache_path, self._cache_dir, beat_wav)
                    except (OSError, AudioQaError) as cache_err:
                        _logger.warning(
                            "Failed writing Kokoro cache %s (%s); continuing without cache.",
                            cache_path,
                            cache_err,
                        )
                beat_chunks.append((beat_id, beat_spoken, beat_wav))
        except (ImportError, OSError, RuntimeError, AttributeError) as err:
            _logger.warning("Kokoro TTS failed for %s (%s); falling back to Piper.", locale, err)
            return await self._get_piper_fallback().synthesize_narration(
                script_pack, endpoint, output_dir=output_dir
            )

        # Stitch per-beat WAV chunks with 0.45s pauses and 0.40s tail silence.
        stitched_wav, alignment = stitch_beat_wavs(
            beat_chunks,
            locale=locale,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
        )
        base_dir, wav_path = resolve_audio_output_path(
            script_pack, output_dir, self._default_output_dir
        )
        written = atomic_write_bytes(wav_path, base_dir, stitched_wav)
        return TtsSynthesisResult(str(written), alignment)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_KOKORO_VOICES",
    "KokoroBeatSynthFn",
    "KokoroTtsAdapter",
]
