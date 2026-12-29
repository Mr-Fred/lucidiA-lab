"""Pure Unicode audio-transcript alignment QA (`P2-EC-04`).

Tokenizes expected narration scripts and transcribed TTS output across Latin
diacritics, Arabic, and Ethiopic scripts using Unicode NFC normalization and
`L`/`M`/`N` character categories, then scores ordered `SequenceMatcher` recall,
precision, and consecutive unknown-word runs.
"""

from __future__ import annotations

import difflib
import math
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from src.curation.content_normalizer import normalize_unicode_nfc
from src.studio.exceptions import AudioQaError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import AlignmentTrack, BeatSpan, SceneBlueprint, WordTiming

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


# Frozen scorecard returned by `score_transcript_alignment` for retry/accept logic.
class AudioQaMetrics(BaseModel):
    """Frozen transcript round-trip QA scorecard for a synthesized audio track."""

    model_config = _STRICT_CONFIG

    passed: StrictBool
    recall: StrictFloat = Field(ge=0.0, le=1.0)
    precision: StrictFloat = Field(ge=0.0, le=1.0)
    expected_token_count: StrictInt = Field(ge=0)
    transcribed_token_count: StrictInt = Field(ge=0)
    matched_token_count: StrictInt = Field(ge=0)
    max_unknown_word_run: StrictInt = Field(ge=0)
    reasons: tuple[str, ...] = ()


# Unicode NFC word tokenizer supporting Latin diacritics, Arabic, and Ethiopic scripts.
def tokenize_unicode_words(text: str) -> tuple[str, ...]:
    """Tokenize NFC-normalized text using Unicode letter, mark, and digit categories.

    Preserves accented Latin (`é`, `è`, `ç`, `œ`), Arabic letters/diacritics, and
    Ethiopic syllables without ASCII-only stripping while dropping isolated marks.

    Args:
        text: Raw narration script or transcribed speech text.

    Returns:
        Ordered tuple of casefolded NFC word tokens.
    """
    normalized = normalize_unicode_nfc(text).casefold()
    tokens: list[str] = []
    buf: list[str] = []
    has_letter_or_digit = False

    # Walk char-by-char so combining marks (`M*`) stay attached to base letters (`L*`).
    for ch in normalized:
        major = unicodedata.category(ch)[0]
        if major in {"L", "M", "N"}:
            buf.append(ch)
            if major in {"L", "N"}:
                has_letter_or_digit = True
        elif buf:
            # Drop orphan combining marks lacking any base letter or digit.
            if has_letter_or_digit:
                tokens.append("".join(buf))
            buf.clear()
            has_letter_or_digit = False

    # Flush trailing token buffer at end of string.
    if buf and has_letter_or_digit:
        tokens.append("".join(buf))
    return tuple(tokens)


# Validate numeric QA thresholds without permitting `bool` or non-finite values.
def _validate_ratio(value: float, name: str) -> None:
    """Ensure a QA threshold ratio is a finite numeric value within `[0.0, 1.0]`.

    Args:
        value: Threshold value to check.
        name: Parameter name for error context.

    Raises:
        AudioQaError: If `value` is a bool, non-numeric, non-finite, or outside `[0.0, 1.0]`.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AudioQaError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}.")
    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        raise AudioQaError(f"{name} must be in [0.0, 1.0], got {value!r}.")


# Compare expected narration against Whisper/ASR transcript (`P2-EC-04`).
def score_transcript_alignment(
    expected_text: str,
    transcribed_text: str,
    *,
    min_recall: float = 0.55,
    min_precision: float = 0.40,
    max_unknown_run: int = 3,
) -> AudioQaMetrics:
    """Compare expected narration text against transcribed TTS audio (`P2-EC-04`).

    Args:
        expected_text: Reference localized narration script.
        transcribed_text: Speech-to-text transcript of synthesized TTS audio.
        min_recall: Minimum ordered-alignment recall required to pass.
        min_precision: Minimum ordered-alignment precision required to pass.
        max_unknown_run: Maximum allowed consecutive unknown tokens in transcript.

    Returns:
        Frozen `AudioQaMetrics` detailing recall, precision, unknown run, and verdict.

    Raises:
        AudioQaError: If thresholds are invalid or `expected_text` yields zero tokens.
    """
    _validate_ratio(min_recall, "min_recall")
    _validate_ratio(min_precision, "min_precision")
    # Reject bools explicitly because `isinstance(True, int)` is True in Python.
    if (
        isinstance(max_unknown_run, bool)
        or not isinstance(max_unknown_run, int)
        or max_unknown_run < 0
    ):
        raise AudioQaError(f"max_unknown_run must be an integer >= 0, got {max_unknown_run!r}.")

    expected_tokens = tokenize_unicode_words(expected_text)
    if not expected_tokens:
        raise AudioQaError("expected_text must contain at least one Unicode word token.")

    transcribed_tokens = tokenize_unicode_words(transcribed_text)
    if not transcribed_tokens:
        # Empty transcription fails QA without raising so TTS retry loops can recover.
        return AudioQaMetrics(
            passed=False,
            recall=0.0,
            precision=0.0,
            expected_token_count=len(expected_tokens),
            transcribed_token_count=0,
            matched_token_count=0,
            max_unknown_word_run=0,
            reasons=("Empty transcribed audio output.",),
        )

    # Score ordered monotonic alignment so scrambled/reversed narration fails recall.
    matcher = difflib.SequenceMatcher(a=expected_tokens, b=transcribed_tokens, autojunk=False)
    matched_count = sum(block.size for block in matcher.get_matching_blocks())
    recall = round(matched_count / len(expected_tokens), 6)
    precision = round(matched_count / len(transcribed_tokens), 6)

    # Track longest unknown-word streak; recognize ASR splits of alphanumeric tokens (TP8 -> tp 8).
    expected_vocab = set(expected_tokens)
    for tok in expected_tokens:
        if any(ch.isdigit() for ch in tok) and any(ch.isalpha() for ch in tok):
            expected_vocab.update(re.findall(r"[^\W\d_]+|\d+", tok))
            if (mx := re.fullmatch(r"([1-9]\d*)x([a-z]{2,})(\d*)", tok)) is not None:
                expected_vocab.update({"x", "times", mx.group(2)})
    max_run = 0
    current_run = 0
    for token in transcribed_tokens:
        if token in expected_vocab:
            current_run = 0
        else:
            current_run += 1
            if current_run > max_run:
                max_run = current_run

    # Collect human-readable failure reasons for retry feedback.
    reasons: list[str] = []
    if recall < min_recall:
        reasons.append(f"Recall {recall:.4f} below minimum {min_recall:.4f}.")
    if precision < min_precision:
        reasons.append(f"Precision {precision:.4f} below minimum {min_precision:.4f}.")
    if max_run > max_unknown_run:
        reasons.append(f"Unknown-word run {max_run} exceeds maximum allowed {max_unknown_run}.")

    return AudioQaMetrics(
        passed=len(reasons) == 0,
        recall=recall,
        precision=precision,
        expected_token_count=len(expected_tokens),
        transcribed_token_count=len(transcribed_tokens),
        matched_token_count=matched_count,
        max_unknown_word_run=max_run,
        reasons=tuple(reasons),
    )


# Linearly distribute `count` word timings monotonically within `[start, end]`.
def _interpolate_span(
    words: list[str], start: float, end: float, total_dur: float, prev_end: float
) -> list[WordTiming]:
    """Spread `words` evenly across `[start, end]`, clamped strictly monotonic."""
    t0 = max(prev_end, min(start, total_dur))
    t1 = max(t0, min(end, total_dur))
    count = len(words)
    step = (t1 - t0) / count if count else 0.0
    out: list[WordTiming] = []
    cur = t0
    for idx, word in enumerate(words):
        w_start = round(max(cur, min(t0 + idx * step, total_dur)), 6)
        raw_end = t1 if idx == count - 1 else t0 + (idx + 1) * step
        w_end = round(max(w_start, min(raw_end, total_dur)), 6)
        out.append(WordTiming(word=word, start=w_start, end=w_end))
        cur = w_end
    return out


# Project ASR word timestamps monotonically onto authoritative localized script beats.
def project_script_alignment(
    blueprint: SceneBlueprint,
    script_pack: LocalizedScriptPack,
    asr_alignment: AlignmentTrack,
) -> AlignmentTrack:
    """Align ground-truth script words and beat boundaries onto ASR timestamps.

    Matches normalized script tokens monotonically against `asr_alignment.words`
    via `difflib.SequenceMatcher`, keeping original script spelling/compounds
    (e.g. `real-world`, `evals`, `JAX`) so `.srt` captions avoid ASR homophones.

    Args:
        blueprint: Storyboard blueprint defining canonical beat order.
        script_pack: Authoritative localized script providing `narration_beats`.
        asr_alignment: Monotonic Whisper/ASR alignment track for the audio file.

    Returns:
        New `AlignmentTrack` with ground-truth script `words` and contiguous
        `beat_spans` spanning `[0.0, total_duration_seconds]`.
    """
    display_words: list[str] = []
    beat_ranges: list[tuple[str, int, int]] = []
    # Collect display tokens strictly in storyboard `blueprint.beats` order.
    for beat in blueprint.beats:
        raw_text = normalize_unicode_nfc(script_pack.narration_beats.get(beat.beat_id, "")).strip()
        tokens = raw_text.split()
        beat_ranges.append((beat.beat_id, len(display_words), len(display_words) + len(tokens)))
        display_words.extend(tokens)
    if not display_words:
        return asr_alignment

    def _norm_key(token: str) -> str:
        """Build punctuation-insensitive comparison key for SequenceMatcher."""
        parts = tokenize_unicode_words(token)
        return "".join(parts) if parts else token.casefold()

    script_keys = [_norm_key(tok) for tok in display_words]
    asr_words = asr_alignment.words
    asr_keys = [_norm_key(w.word) for w in asr_words]
    total_dur = float(asr_alignment.total_duration_seconds)

    projected: list[WordTiming] = []
    prev_end = 0.0
    # Walk monotonic SequenceMatcher opcodes so matched words keep exact ASR timings.
    matcher = difflib.SequenceMatcher(a=script_keys, b=asr_keys, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if i1 == i2:
            continue
        if tag == "equal":
            for s_idx, a_idx in zip(range(i1, i2), range(j1, j2), strict=True):
                src = asr_words[a_idx]
                w_start = round(max(prev_end, min(src.start, total_dur)), 6)
                w_end = round(max(w_start, min(src.end, total_dur)), 6)
                projected.append(WordTiming(word=display_words[s_idx], start=w_start, end=w_end))
                prev_end = w_end
        elif j1 < j2:
            # Replace spans absorb split/homophone ASR tokens (e.g. `real` `-world`).
            placed = _interpolate_span(
                display_words[i1:i2],
                asr_words[j1].start,
                asr_words[j2 - 1].end,
                total_dur,
                prev_end,
            )
            projected.extend(placed)
            prev_end = placed[-1].end
        else:
            # Delete spans interpolate up to the next matched ASR anchor or audio end.
            next_start = asr_words[j1].start if j1 < len(asr_words) else total_dur
            placed = _interpolate_span(
                display_words[i1:i2], prev_end, next_start, total_dur, prev_end
            )
            projected.extend(placed)
            prev_end = placed[-1].end

    # Build contiguous beat spans ending beat k at the next non-empty beat's start.
    spans: list[BeatSpan] = []
    cursor = 0.0
    last_idx = len(beat_ranges) - 1
    for idx, (beat_id, start_i, end_i) in enumerate(beat_ranges):
        if idx == last_idx:
            span_end = total_dur
        elif start_i == end_i:
            span_end = cursor
        else:
            next_first = next((s for _, s, e in beat_ranges[idx + 1 :] if s < e), None)
            raw_end = (
                projected[next_first].start if next_first is not None else projected[end_i - 1].end
            )
            span_end = round(max(cursor, min(raw_end, total_dur)), 6)
        spans.append(BeatSpan(beat_id=beat_id, start_seconds=cursor, end_seconds=span_end))
        cursor = span_end

    return AlignmentTrack(
        locale=asr_alignment.locale,
        words=tuple(projected),
        total_duration_seconds=asr_alignment.total_duration_seconds,
        beat_spans=tuple(spans),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "AudioQaMetrics",
    "project_script_alignment",
    "score_transcript_alignment",
    "tokenize_unicode_words",
]
