"""Pure WAV stitching, atomic path safety, and phonetic helpers (`src.adapters.wav_stitcher`).

Shared by `chatterbox_tts_adapter.py` and `studio_audio_adapter.py` with zero circular
imports so per-beat TTS synthesis, `0.45s` inter-beat pause cadence, `0.40s` tail
silence, and monotonic `AlignmentTrack` construction share one clean implementation.
"""

from __future__ import annotations

import io
import math
import os
import re
import tempfile
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import validate_bcp47_locale
from src.studio.exceptions import AudioQaError
from src.studio.locale_pack import LocalizedScriptPack, PhoneticEntry
from src.studio.models import AlignmentTrack, BeatSpan, WordTiming

# Cadence defaults: 0.45s pause between beats and 0.40s tail silence after final beat.
DEFAULT_INTER_BEAT_PAUSE_SECONDS: Final[float] = 0.45
DEFAULT_TAIL_SILENCE_SECONDS: Final[float] = 0.40
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


# Validate cadence duration parameters cleanly against bools, negatives, and NaN/Inf.
def validate_cadence_seconds(value: float, name: str) -> float:
    """Validate a non-negative finite cadence duration in seconds.

    Args:
        value: Candidate duration in seconds.
        name: Parameter name included in diagnostic error messages.

    Returns:
        Validated finite non-negative float duration.

    Raises:
        AudioQaError: If `value` is a bool, non-finite, or negative.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AudioQaError(f"{name} must be a non-negative finite float, got {value!r}.")
    if not math.isfinite(value) or value < 0.0:
        raise AudioQaError(f"{name} must be >= 0.0 and finite, got {value!r}.")
    return float(value)


# Match URL spans so TTS technical normalization never rewrites web paths.
_TTS_URL_SPAN_RE = re.compile(r"https?://\S+")
# Match hardware multiplier tokens like `2xPP8` while excluding hex literals (`0xFF`, `0x1A`).
_TTS_MULT_RE = re.compile(r"\b([1-9]\d*)x([A-Z][A-Za-z0-9]*)\b")
# Match model/version decimals (`GLM-5.3`, `GLM 5.3`, `v2.0`) excluding 3-part semver & prose.
_TTS_VERSION_RE = re.compile(
    r"(?<![A-Za-z0-9/\.])"
    r"(?!(?:USD|EUR|GBP|JPY|CAD|AUD|CHF|INR|CNY)\s+)"
    r"([A-Za-z][A-Za-z0-9]{0,12}-|[A-Z]{2,}\s+|v)(\d+)\.(\d+)(?!\.\d|\w)"
)


# Normalize English technical decimal versions and multipliers for local TTS speech clarity.
def normalize_tts_technical_tokens(text: str, *, locale: str = "en-US") -> str:
    """Expand English model decimals (`GLM-5.3`) and multipliers (`2xPP8`) for TTS clarity.

    Strictly gated to `en-*` locales, leaves URLs, hex literals (`0xFF`), 3-part semver
    (`v2.5.1`), ordinary decimal prose, and on-screen `strings` completely untouched.

    Args:
        text: Spoken narration text for one beat.
        locale: Active BCP-47 locale tag (only `en*` locales apply English spoken words).

    Returns:
        NFC-normalized spoken text with technical version/multiplier expansions applied.
    """
    normalized = normalize_unicode_nfc(text)
    if not normalized.strip() or not locale.strip().lower().startswith("en"):
        return normalized

    # Protect URL segments verbatim while applying deterministic regexes only to prose spans.
    parts: list[str] = []
    last = 0
    for um in _TTS_URL_SPAN_RE.finditer(normalized):
        chunk = normalized[last : um.start()]
        chunk = _TTS_MULT_RE.sub(r"\1 times \2", chunk)
        chunk = _TTS_VERSION_RE.sub(r"\1\2 point \3", chunk)
        parts.append(chunk)
        parts.append(um.group(0))
        last = um.end()
    tail = normalized[last:]
    tail = _TTS_MULT_RE.sub(r"\1 times \2", tail)
    tail = _TTS_VERSION_RE.sub(r"\1\2 point \3", tail)
    parts.append(tail)
    return "".join(parts)


# Apply exact-match glossary keys first, deterministic TTS expansion second, then remaining keys.
def _apply_tts_pronunciation(
    text: str,
    glossary: Sequence[PhoneticEntry],
    *,
    locale: str,
) -> str:
    """Combine explicit `phonetic_glossary` entries with deterministic English TTS normalization."""
    pre_entries = [
        e
        for e in glossary
        if any(_TTS_MULT_RE.search(s) or _TTS_VERSION_RE.search(s) for s in (e.term, e.display))
    ]
    post_entries = [e for e in glossary if e not in pre_entries]
    spoken = (
        apply_phonetic_glossary(text, pre_entries) if pre_entries else normalize_unicode_nfc(text)
    )
    spoken = normalize_tts_technical_tokens(spoken, locale=locale)
    return apply_phonetic_glossary(spoken, post_entries) if post_entries else spoken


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


# Extract ordered non-blank `(beat_id, spoken_text)` pairs with phonetic substitutions.
def compose_beat_texts(script_pack: LocalizedScriptPack) -> list[tuple[str, str]]:
    """Build ordered `(beat_id, spoken_text)` pairs from `script_pack.narration_beats`.

    Args:
        script_pack: Validated `LocalizedScriptPack` preserving beat insertion order.

    Returns:
        Non-empty list of `(beat_id, glossary_substituted_text)` pairs.

    Raises:
        AudioQaError: If no non-blank narration beats exist.
    """
    beats = [
        (
            beat_id,
            _apply_tts_pronunciation(
                raw.strip(),
                script_pack.phonetic_glossary,
                locale=script_pack.locale,
            ),
        )
        for beat_id, raw in script_pack.narration_beats.items()
        if raw.strip()
    ]
    if not beats:
        raise AudioQaError(f"LocalizedScriptPack({script_pack.locale!r}) has no narration beats.")
    return beats


# Concatenate ordered localized beats into one glossary-substituted narration string.
def compose_narration_text(script_pack: LocalizedScriptPack) -> str:
    """Assemble glossary-substituted narration prose across all localized beats.

    Args:
        script_pack: Validated `LocalizedScriptPack` for one locale.

    Returns:
        Single narration string ready for usage accounting or legacy checks.

    Raises:
        AudioQaError: If no non-blank narration text is available.
    """
    return " ".join(text for _, text in compose_beat_texts(script_pack))


# Read RIFF WAV header without decoding PCM samples or spawning ffprobe.
def measure_wav_duration_seconds(wav_path: Path) -> float:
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
def atomic_write_bytes(path: Path, root: Path, payload: bytes) -> Path:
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
    if path.is_symlink():
        raise AudioQaError(f"Refusing to write audio artifact through symlink: {path}")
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
def pcm16_to_wav_bytes(pcm_bytes: bytes, *, sample_rate: int = 24000) -> bytes:
    """Wrap raw mono 16-bit PCM bytes into a standard RIFF WAV container.

    Args:
        pcm_bytes: Raw little-endian PCM16 samples (or an existing RIFF WAV header).
        sample_rate: Sampling rate in Hz when wrapping raw PCM.

    Returns:
        Valid RIFF WAV byte payload.

    Raises:
        AudioQaError: If `pcm_bytes` is empty or `sample_rate <= 0`.
    """
    if not pcm_bytes:
        raise AudioQaError("Audio synthesis returned empty audio bytes.")
    if sample_rate <= 0:
        raise AudioQaError(f"sample_rate must be positive, got {sample_rate}.")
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
def estimate_word_alignment(locale: str, spoken_text: str, duration: float) -> AlignmentTrack:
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
def resolve_audio_output_path(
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


# Decode and validate mono 16-bit PCM frames from one beat's RIFF WAV bytes.
def _decode_mono_pcm16(wav_bytes: bytes, beat_id: str) -> tuple[int, bytes, int]:
    """Read mono PCM16 frames and sample rate from a single beat's WAV payload.

    Args:
        wav_bytes: RIFF WAV byte payload for one narration beat.
        beat_id: Beat identifier for diagnostic errors.

    Returns:
        Tuple of `(sample_rate_hz, raw_pcm16_frames, frame_count)`.

    Raises:
        AudioQaError: If the WAV payload is malformed, non-mono, non-PCM16, or empty.
    """
    if not wav_bytes:
        raise AudioQaError(f"Beat {beat_id!r} produced empty WAV bytes.")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate()
            nframes = wf.getnframes()
            frames = wf.readframes(nframes)
    except (OSError, wave.Error, EOFError) as err:
        raise AudioQaError(f"Invalid WAV for beat {beat_id!r}: {err}") from err
    if channels != 1 or sampwidth != 2:
        raise AudioQaError(
            f"Beat {beat_id!r} must be mono PCM16 WAV (got channels={channels}, width={sampwidth})."
        )
    if rate <= 0 or nframes <= 0 or len(frames) != nframes * 2:
        raise AudioQaError(f"Beat {beat_id!r} WAV has invalid rate/frames ({rate}/{nframes}).")
    return rate, frames, nframes


# Stitch per-beat WAV chunks with inter-beat silence, tail padding, and BeatSpans.
def stitch_beat_wavs(
    beat_chunks: Sequence[tuple[str, str, bytes]],
    *,
    locale: str,
    inter_beat_pause_seconds: float = DEFAULT_INTER_BEAT_PAUSE_SECONDS,
    tail_silence_seconds: float = DEFAULT_TAIL_SILENCE_SECONDS,
) -> tuple[bytes, AlignmentTrack]:
    """Concatenate per-beat PCM16 WAVs with pause cadence and build `AlignmentTrack`.

    Args:
        beat_chunks: Ordered `(beat_id, spoken_text, wav_bytes)` tuples.
        locale: Target BCP-47 locale tag for the returned `AlignmentTrack`.
        inter_beat_pause_seconds: Silence inserted between consecutive beats.
        tail_silence_seconds: Silence appended after the final beat.

    Returns:
        Tuple of `(stitched_wav_bytes, monotonic_alignment_track)`.

    Raises:
        AudioQaError: If `beat_chunks` is empty, cadence args are invalid, or WAV
            formats/sample rates mismatch across beats.
        LocaleError: If `locale` fails BCP-47 validation.
    """
    if not beat_chunks:
        raise AudioQaError("beat_chunks must contain at least one beat.")
    canonical_locale = validate_bcp47_locale(locale)
    pause_sec = validate_cadence_seconds(inter_beat_pause_seconds, "inter_beat_pause_seconds")
    tail_sec = validate_cadence_seconds(tail_silence_seconds, "tail_silence_seconds")

    # Decode every beat upfront so sample-rate mismatches fail before assembly.
    decoded = [
        (beat_id, spoken_text, *_decode_mono_pcm16(wav_bytes, beat_id))
        for beat_id, spoken_text, wav_bytes in beat_chunks
    ]
    sample_rate = decoded[0][2]
    for beat_id, _, rate, _, _ in decoded:
        if rate != sample_rate:
            raise AudioQaError(
                f"Beat {beat_id!r} sample rate {rate} Hz does not match {sample_rate} Hz."
            )

    pause_frames = round(pause_sec * sample_rate)
    tail_frames = round(tail_sec * sample_rate)
    pcm_parts: list[bytes] = []
    spans: list[BeatSpan] = []
    words: list[WordTiming] = []
    cursor_frames = 0
    prev_word_end = 0.0

    # Assemble PCM16 frames, BeatSpans, and monotonic WordTimings in beat order.
    for idx, (beat_id, spoken_text, _, frames, nframes) in enumerate(decoded):
        start_sec = round(float(cursor_frames) / float(sample_rate), 6)
        end_sec = round(float(cursor_frames + nframes) / float(sample_rate), 6)
        spans.append(BeatSpan(beat_id=beat_id, start_seconds=start_sec, end_seconds=end_sec))

        tokens = [tok for tok in spoken_text.split() if tok.strip()] or ["lucidia"]
        step = (end_sec - start_sec) / float(len(tokens))
        for w_idx, tok in enumerate(tokens):
            w_start = max(prev_word_end, round(start_sec + float(w_idx) * step, 6))
            w_end = (
                end_sec
                if w_idx == len(tokens) - 1
                else round(start_sec + float(w_idx + 1) * step, 6)
            )
            w_end = max(w_start, w_end)
            words.append(WordTiming(word=tok, start=w_start, end=w_end))
            prev_word_end = w_end

        pcm_parts.append(frames)
        cursor_frames += nframes
        if idx < len(decoded) - 1 and pause_frames > 0:
            pcm_parts.append(b"\x00\x00" * pause_frames)
            cursor_frames += pause_frames

    # Append tail silence to prevent abrupt audio cutoffs at scene end.
    if tail_frames > 0:
        pcm_parts.append(b"\x00\x00" * tail_frames)
        cursor_frames += tail_frames

    total_duration = round(float(cursor_frames) / float(sample_rate), 6)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(sample_rate)
        out_wf.writeframes(b"".join(pcm_parts))

    track = AlignmentTrack(
        locale=canonical_locale,
        words=tuple(words),
        total_duration_seconds=total_duration,
        beat_spans=tuple(spans),
    )
    return buf.getvalue(), track


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_INTER_BEAT_PAUSE_SECONDS",
    "DEFAULT_TAIL_SILENCE_SECONDS",
    "apply_phonetic_glossary",
    "atomic_write_bytes",
    "compose_beat_texts",
    "compose_narration_text",
    "estimate_word_alignment",
    "measure_wav_duration_seconds",
    "pcm16_to_wav_bytes",
    "resolve_audio_output_path",
    "stitch_beat_wavs",
    "validate_cadence_seconds",
]
