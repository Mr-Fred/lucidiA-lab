"""Deterministic punctuation-aware `.srt` caption generation (`lucidia_manim_kit.captions`).

Splits monotonic `AlignmentTrack` word timings into readable `.srt` subtitle cues
bounded by `words_per_cue`, `max_chars_per_cue`, and natural clause/sentence punctuation
while preserving Unicode NFC across Latin, French, and RTL Arabic scripts.
"""

from __future__ import annotations

from src.curation.content_normalizer import normalize_unicode_nfc
from src.studio.models import AlignmentTrack, WordTiming

# Terminal and strong clause punctuation characters ending a cue immediately.
_HARD_BREAK_PUNCT = (".", "!", "?", ";", ":", "،", "؟", "।")
_MIN_WORDS_FOR_COMMA_BREAK = 3


# Validate strictly positive non-bool integer bounds for SRT cue limits.
def _require_positive_int(value: int, name: str) -> int:
    """Validate that an integer parameter is non-bool and strictly positive.

    Args:
        value: Integer candidate to validate.
        name: Parameter name for error diagnostics.

    Returns:
        Validated integer `> 0`.

    Raises:
        ValueError: If `value` is a bool, non-int, or `<= 0`.
    """
    # Reject bools explicitly because `isinstance(True, int)` evaluates True in Python.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be an integer > 0, got {value!r}.")
    return value


# Format millisecond-accurate SRT cue timestamps (`HH:MM:SS,mmm`).
def _format_srt_timestamp(seconds: float) -> str:
    """Format a non-negative timestamp in seconds as `HH:MM:SS,mmm` for `.srt` cues.

    Args:
        seconds: Non-negative timestamp in seconds.

    Returns:
        Deterministic SRT timestamp string with millisecond precision.
    """
    # Convert fractional seconds to rounded integer milliseconds cleanly.
    total_ms = max(0, round(seconds * 1000.0))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


# Emit deterministic UTF-8 `.srt` subtitle cues with punctuation and character limits.
def srt_from_alignment(
    alignment: AlignmentTrack,
    *,
    words_per_cue: int = 7,
    max_chars_per_cue: int = 56,
) -> str:
    """Emit deterministic UTF-8 `.srt` subtitles from an `AlignmentTrack`.

    Flushes cues cleanly when `words_per_cue` is reached, adding the next word
    would exceed `max_chars_per_cue`, or a word ends with terminal/clause
    punctuation (`(".", "!", "?", ";", ":", "،", "؟", "।")`, or `","` once
    at least 3 words are buffered).

    Args:
        alignment: Monotonic word-level `AlignmentTrack`.
        words_per_cue: Maximum spoken words grouped into each subtitle cue (`>= 1`).
        max_chars_per_cue: Maximum character width per subtitle cue (`>= 1`).

    Returns:
        UTF-8 `.srt` subtitle payload (or empty string if `alignment.words` is empty).

    Raises:
        ValueError: If `words_per_cue` or `max_chars_per_cue` is bool, non-int, or `< 1`.
    """
    word_limit = _require_positive_int(words_per_cue, "words_per_cue")
    char_limit = _require_positive_int(max_chars_per_cue, "max_chars_per_cue")
    if not alignment.words:
        return ""

    blocks: list[str] = []
    buf: list[tuple[WordTiming, str]] = []
    char_len = 0

    def _flush() -> None:
        """Emit one numbered `.srt` block from buffered words and reset buffer state."""
        nonlocal char_len
        if not buf:
            return
        start_ts = _format_srt_timestamp(buf[0][0].start)
        end_ts = _format_srt_timestamp(max(buf[-1][0].end, buf[0][0].start))
        caption_line = " ".join(word_txt for _, word_txt in buf)
        blocks.append(f"{len(blocks) + 1}\n{start_ts} --> {end_ts}\n{caption_line}")
        buf.clear()
        char_len = 0

    # Group contiguous aligned words respecting character width and punctuation boundaries.
    for item in alignment.words:
        word_txt = normalize_unicode_nfc(item.word)
        if buf and char_len + 1 + len(word_txt) > char_limit:
            _flush()
        buf.append((item, word_txt))
        char_len = len(word_txt) if len(buf) == 1 else char_len + 1 + len(word_txt)
        # Flush on max word count, sentence/clause punctuation, or comma after >= 3 words.
        ends_hard = word_txt.endswith(_HARD_BREAK_PUNCT)
        ends_comma = word_txt.endswith(",") and len(buf) >= _MIN_WORDS_FOR_COMMA_BREAK
        if len(buf) >= word_limit or ends_hard or ends_comma:
            _flush()

    _flush()
    return "\n\n".join(blocks) + "\n"


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["srt_from_alignment"]
