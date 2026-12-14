"""Pure Unicode audio-transcript alignment QA (`P2-EC-04`).

Tokenizes expected narration scripts and transcribed TTS output across Latin
diacritics, Arabic, and Ethiopic scripts using Unicode NFC normalization and
`L`/`M`/`N` character categories, then scores multiset recall, precision, and
consecutive unknown-word runs.
"""

from __future__ import annotations

import math
import unicodedata
from collections import Counter

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from src.curation.content_normalizer import normalize_unicode_nfc
from src.studio.exceptions import AudioQaError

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
        min_recall: Minimum multiset recall required to pass.
        min_precision: Minimum multiset precision required to pass.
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

    # Use multiset intersection so hallucinated word repetition lowers precision.
    matched_count = sum((Counter(expected_tokens) & Counter(transcribed_tokens)).values())
    recall = round(matched_count / len(expected_tokens), 6)
    precision = round(matched_count / len(transcribed_tokens), 6)

    # Track the longest streak of hallucinated/unknown tokens in transcript order.
    expected_vocab = set(expected_tokens)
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


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "AudioQaMetrics",
    "score_transcript_alignment",
    "tokenize_unicode_words",
]
