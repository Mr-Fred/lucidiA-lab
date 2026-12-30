"""Strict schemas, prompt builder, verification, and assembly for Locale Translator."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.adapters import studio_json_transport as sjt
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.exceptions import SchemaValidationError
from src.curation.locale_policy import LocaleFontProfile
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm
from src.studio.locale_pack import (
    LocalizedScriptPack,
    PhoneticEntry,
    restore_preserved_terms,
)

# Shared strict Pydantic v2 config preventing unexpected keys or NaN/Inf floats.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Pictograph/emoji Unicode ranges dropped silently by Noto Sans.
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
_SHORT_SLOT_SUFFIXES = ("_title", "_label", ".title", ".label")
_TITLE_LABEL_MAX_CHARS = 80
_CARD_STRING_MAX_CHARS = 120
_DEDUP_MIN_CHARS = 4
_CARD_LEAK_MIN_WORDS = 5
_CARD_LEAK_MIN_CHARS = 30
_INTRO_HOOK_BEAT_ID = "b1_intro_hook"
_INTRO_HOOK_MAX_CHARS = 300
_INTRO_HOOK_MAX_SENTENCES = 2
_SHORTS_INTRO_HOOK_MAX_SPOKEN_WORDS = 15
_TOTAL_WORD_BUDGET_MIN_TARGET_SECONDS = 25.0
_TECHNICAL_TARGET_WPS = 2.0
_TECHNICAL_MAX_WPS = 2.4
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_SPOKEN_WORD_SPLIT_RE = re.compile(r"[\s\-/]+")
_URL_RE = re.compile(r"https?://\S+")
_LEADING_SOURCE_RE = re.compile(r"^\s*sources?\s*:\s*", re.IGNORECASE)
_PAREN_LICENSE_RE = re.compile(r"\(([^()]+)\)")
_SNAKE_SLUG_RE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")
_PLACEHOLDER_TOKEN_RE = re.compile(r"X\d{4,}X")
# Human-readable brand mappings for known Context A source_id slugs.
_SOURCE_SLUG_LABELS: dict[str, str] = {
    "android_ai": "Android Developers",
    "android_dev": "Android Developers",
    "chrome_blog": "Chrome for Developers",
    "chrome_new": "Chrome for Developers",
    "google_dev": "Google Developers Blog",
    "google_developers_blog": "Google Developers Blog",
}


# Normalize raw attribution lines into a clean human-readable footer without URLs or slugs.
def format_attribution_footer(lines: Sequence[str]) -> str:
    """Format raw attribution lines into a clean, compact video footer string.

    Strips raw URLs, converts known ``snake_case`` source slugs to brand names
    (falling back to Title Case for unknown slugs), turns parenthesized license
    labels like ``(CC-BY-4.0)`` into ``· CC-BY-4.0``, deduplicates entries in
    order, and prefixes with ``Source: ``.

    Args:
        lines: Raw attribution strings from ``SynthesisBrief.cc_by_attribution_lines``.

    Returns:
        Compact single-line footer string suitable for persistent stage chrome.
    """
    cleaned_parts: list[str] = []
    seen: set[str] = set()
    for raw_line in lines:
        text = normalize_unicode_nfc(raw_line).strip()
        if not text:
            continue
        # Remove redundant leading "Source:" prefixes and raw HTTP(S) URLs.
        text = _LEADING_SOURCE_RE.sub("", text)
        text = _URL_RE.sub("", text)

        # Convert parenthesized license labels (e.g. "(CC-BY-4.0)") into dot separators.
        def _replace_license(match: re.Match[str]) -> str:
            inner = match.group(1).strip()
            return f" \u00b7 {inner}" if inner else ""

        text = _PAREN_LICENSE_RE.sub(_replace_license, text)

        # Replace known source_id slugs with clean names; Title-Case unknown snake_case slugs.
        def _replace_slug(match: re.Match[str]) -> str:
            slug = match.group(1)
            return _SOURCE_SLUG_LABELS.get(slug, slug.replace("_", " ").title())

        text = _SNAKE_SLUG_RE.sub(_replace_slug, text)
        # Collapse stray separator punctuation and extra whitespace cleanly.
        text = re.sub(r"\s*[\u2014\u2013|•]+\s*", " \u00b7 ", text)
        text = re.sub(r"\s*\u00b7\s*", " \u00b7 ", text)
        text = re.sub(r"\s+", " ", text).strip(" \u00b7-|,;:")
        # Deduplicate publisher segments and drop redundant "<Publisher> Attribution" suffixes.
        dedup_segs: list[str] = []
        seen_segs: set[str] = set()
        for raw_seg in text.split(" \u00b7 "):
            seg = raw_seg.strip(" \u00b7-|,;:")
            if not seg:
                continue
            base_seg = re.sub(r"\s+attribution$", "", seg, flags=re.IGNORECASE).strip()
            if base_seg and base_seg.casefold() in seen_segs:
                continue
            if seg.casefold() in seen_segs:
                continue
            # Prefer clean publisher label when trailing "Attribution" is the sole difference.
            chosen = base_seg if (base_seg and base_seg != seg and not seen_segs) else seg
            seen_segs.add(chosen.casefold())
            if base_seg:
                seen_segs.add(base_seg.casefold())
            dedup_segs.append(chosen)
        final_line = " \u00b7 ".join(dedup_segs)
        if final_line and final_line.casefold() not in seen:
            seen.add(final_line.casefold())
            cleaned_parts.append(final_line)

    if not cleaned_parts:
        return "Source: CC-BY-4.0"
    return f"Source: {' | '.join(cleaned_parts)}"


# Restore valid placeholders for budget/dedup validation without mutating submission.
def _restore_for_validation(text: str, token_map: Mapping[str, str]) -> str:
    """Restore valid `X1000X` placeholders in `text` for non-mutating QA checks."""
    sub_map = {tok: term for tok, term in token_map.items() if tok in text}
    try:
        return normalize_unicode_nfc(restore_preserved_terms(text, sub_map))
    except SchemaValidationError:
        return normalize_unicode_nfc(text)


# Strict structured submission schema validated before pack assembly.
class TranslationSubmission(BaseModel):
    """Strict submission schema authored by `locale_translator`."""

    model_config = _STRICT_CONFIG

    strings: dict[str, str]
    narration_beats: dict[str, str]
    phonetic_glossary: tuple[PhoneticEntry, ...] = ()
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    hashtags: tuple[str, ...] = ()


# Build grounded localization prompt reusing X1000X masking and excerpts helpers.
def build_translator_prompt(
    brief: SynthesisBrief,
    blueprint: sm.SceneBlueprint,
    font_profile: LocaleFontProfile,
    human_notes: Sequence[str] = (),
) -> tuple[str, dict[str, str]]:
    """Build grounded translation prompt and `X1000X` restoration map.

    Args:
        brief: Source `SynthesisBrief` carrying preserved terms and markdown.
        blueprint: Storyboard blueprint defining required beat IDs and string keys.
        font_profile: Canonical `LocaleFontProfile` for the target locale.
        human_notes: Optional HITL clarification or Gate 2 guidance notes.

    Returns:
        Tuple of `(user_prompt, token_map)` where `token_map` maps `X1000X` to terms.
    """
    prompt, token_map, _ = sjt.build_localize_prompt(brief, blueprint, font_profile)
    # Give explicit spoken-word budget so TTS tracks blueprint.target_duration_seconds.
    target_s = float(blueprint.target_duration_seconds)
    if target_s >= _TOTAL_WORD_BUDGET_MIN_TARGET_SECONDS:
        target_words = max(45, round(target_s * _TECHNICAL_TARGET_WPS))
        max_words = max(60, round(target_s * _TECHNICAL_MAX_WPS))
        prompt = (
            f"{prompt}\nspoken_word_budget=target ~{target_words} words "
            f"(hard cap <= {max_words} hyphen-split spoken words across all narration_beats "
            f"so voiceover lands near {target_s:.0f}s)"
        )
    cleaned_notes = [n.strip() for n in human_notes if n.strip()]
    if cleaned_notes:
        notes_json = json.dumps(cleaned_notes, ensure_ascii=False)
        prompt = f"{prompt}\nhuman_notes={notes_json}"
    return prompt, token_map


# Check required string keys, beat IDs, and deterministic X1000X placeholder preservation.
def verify_submission(
    submission: TranslationSubmission,
    blueprint: sm.SceneBlueprint,
    token_map: Mapping[str, str],
) -> tuple[list[str], list[str]]:
    """Validate translation completeness and `X1000X` placeholder integrity.

    Args:
        submission: Parsed `TranslationSubmission` candidate.
        blueprint: Target `SceneBlueprint` defining required keys and beats.
        token_map: Mapping from `X1000X` tokens to preserved English technical terms.

    Returns:
        Pair `(issues, fix_hints)` suitable for `graceful_tool_error()`.
    """
    issues: list[str] = []
    fix_hints: list[str] = []
    expected_keys = [k for beat in blueprint.beats for k in beat.string_keys]
    expected_beats = [beat.beat_id for beat in blueprint.beats]

    # Enforce mandatory Beat 1 topic intro hook (`b1_intro_hook`) contract.
    if not blueprint.beats or blueprint.beats[0].beat_id != _INTRO_HOOK_BEAT_ID:
        actual_first = blueprint.beats[0].beat_id if blueprint.beats else "<empty>"
        issues.append(
            f"Blueprint Beat 1 must be '{_INTRO_HOOK_BEAT_ID}' for the topic intro hook "
            f"(got {actual_first!r})."
        )
        fix_hints.append(
            f"Ensure Beat 1 uses beat_id='{_INTRO_HOOK_BEAT_ID}' with a crisp 1-sentence "
            "topic introduction before Beat 2's problem statement."
        )

    # Fail loudly inside tool feedback when any blueprint string key or beat ID was omitted.
    missing_keys = [k for k in expected_keys if k not in submission.strings]
    if missing_keys:
        issues.append(f"Missing string keys in `strings`: {missing_keys}")
        fix_hints.append(f"Populate all required string_keys in `strings`: {missing_keys}")

    missing_beats = [b for b in expected_beats if b not in submission.narration_beats]
    if missing_beats:
        issues.append(f"Missing beat IDs in `narration_beats`: {missing_beats}")
        fix_hints.append(f"Populate all required beat_ids in `narration_beats`: {missing_beats}")

    # Verify every X1000X placeholder appears cleanly and restores without stray tokens.
    vals = [submission.title, submission.description, *submission.hashtags]
    joined = "\n".join([*vals, *submission.strings.values(), *submission.narration_beats.values()])
    missing_tokens = [tok for tok in sorted(token_map) if tok not in joined]
    if missing_tokens:
        issues.append(f"Missing preserved placeholder tokens: {missing_tokens}")
        for tok in missing_tokens:
            fix_hints.append(f"Include {tok} verbatim in narration_beats or strings.")
    try:
        restore_preserved_terms(joined, token_map)
    except SchemaValidationError as err:
        msg = str(err)
        if msg not in issues:
            issues.append(msg)
        fix_hints.append(
            "Keep every X1000X placeholder exact uppercase with no stray X...X tokens."
        )

    # Reject Unicode emojis in on-screen strings (Noto Sans drops them silently).
    emoji_keys = [k for k, v in submission.strings.items() if _EMOJI_RE.search(v)]
    if emoji_keys:
        issues.append(f"Unicode emoji glyphs in on-screen `strings`: {emoji_keys}")
        for key in emoji_keys:
            fix_hints.append(
                f"Remove Unicode emoji glyphs from strings[{key!r}] "
                "(Noto Sans cannot render them); use plain words only."
            )

    # Restore placeholders once for non-mutating length, dedup, and anti-card-leak checks.
    restored_strings = {
        k: _restore_for_validation(v, token_map) for k, v in submission.strings.items()
    }
    restored_beats = {
        k: _restore_for_validation(v, token_map) for k, v in submission.narration_beats.items()
    }

    # Validate Beat 1 intro hook (`b1_intro_hook`) spoken length/conciseness and non-blank strings.
    if _INTRO_HOOK_BEAT_ID in restored_beats:
        intro_text = restored_beats[_INTRO_HOOK_BEAT_ID].strip()
        if not intro_text:
            issues.append(
                f"Beat 1 ('{_INTRO_HOOK_BEAT_ID}') narration_beats entry must not be blank."
            )
            fix_hints.append(
                "Write a crisp 1-sentence topic introduction for "
                f"narration_beats['{_INTRO_HOOK_BEAT_ID}']."
            )
        else:
            if len(intro_text) > _INTRO_HOOK_MAX_CHARS:
                issues.append(
                    f"Beat 1 ('{_INTRO_HOOK_BEAT_ID}') narration exceeds {_INTRO_HOOK_MAX_CHARS} "
                    f"chars ({len(intro_text)} > {_INTRO_HOOK_MAX_CHARS})."
                )
                fix_hints.append(
                    f"Keep narration_beats['{_INTRO_HOOK_BEAT_ID}'] to a crisp 1-sentence topic "
                    f"introduction (<= {_INTRO_HOOK_MAX_CHARS} chars, "
                    f"<= {_INTRO_HOOK_MAX_SENTENCES} sentences)."
                )
            sentences = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(intro_text) if seg.strip()]
            if len(sentences) > _INTRO_HOOK_MAX_SENTENCES:
                issues.append(
                    f"Beat 1 ('{_INTRO_HOOK_BEAT_ID}') narration exceeds "
                    f"{_INTRO_HOOK_MAX_SENTENCES} sentences "
                    f"({len(sentences)} > {_INTRO_HOOK_MAX_SENTENCES})."
                )
                fix_hints.append(
                    f"Shorten narration_beats['{_INTRO_HOOK_BEAT_ID}'] to 1 clear intro sentence "
                    f"(at most {_INTRO_HOOK_MAX_SENTENCES} sentences) before Beat 2's problem."
                )
            # Enforce tight 5-6s spoken window on 9:16 Shorts (counting hyphenated sub-words).
            if blueprint.aspect_profile is sm.AspectProfile.PORTRAIT_9X16:
                spoken_words = [
                    tok for tok in _SPOKEN_WORD_SPLIT_RE.split(intro_text) if tok.strip()
                ]
                if len(spoken_words) > _SHORTS_INTRO_HOOK_MAX_SPOKEN_WORDS:
                    issues.append(
                        f"Beat 1 ('{_INTRO_HOOK_BEAT_ID}') on 9:16 Shorts exceeds "
                        f"{_SHORTS_INTRO_HOOK_MAX_SPOKEN_WORDS} spoken words "
                        f"({len(spoken_words)} > {_SHORTS_INTRO_HOOK_MAX_SPOKEN_WORDS})."
                    )
                    fix_hints.append(
                        f"Tighten narration_beats['{_INTRO_HOOK_BEAT_ID}'] to 10-14 crisp spoken "
                        f"words (<= {_SHORTS_INTRO_HOOK_MAX_SPOKEN_WORDS} hyphen-split words, "
                        "~4.5-6.5s) on 9:16 Shorts so Beat 2 enters quickly."
                    )

    if blueprint.beats:
        blank_intro_keys = [
            k
            for k in blueprint.beats[0].string_keys
            if k in restored_strings and not restored_strings[k].strip()
        ]
        if blank_intro_keys:
            issues.append(
                f"Beat 1 ('{_INTRO_HOOK_BEAT_ID}') on-screen strings must not be blank: "
                f"{blank_intro_keys}"
            )
            fix_hints.append(
                f"Provide concise non-blank title/hook copy for Beat 1 strings: {blank_intro_keys}"
            )

    # Enforce per-slot on-screen character budgets (<= 80 title/label, <= 120 other keys).
    oversized: list[str] = []
    oversized_entries: list[tuple[str, int, int]] = []
    for key, val in restored_strings.items():
        limit = (
            _TITLE_LABEL_MAX_CHARS
            if key == "title" or key.endswith(_SHORT_SLOT_SUFFIXES)
            else _CARD_STRING_MAX_CHARS
        )
        char_len = len(val.strip())
        if char_len > limit:
            oversized.append(f"{key} ({char_len} > {limit})")
            oversized_entries.append((key, char_len, limit))
    if oversized:
        issues.append(f"On-screen `strings` exceed character budget: {oversized}")
        for key, char_len, limit in oversized_entries:
            fix_hints.append(
                f"Shorten strings[{key!r}] from {char_len} to <= {limit} chars "
                "(after X1000X term restoration)."
            )

    # Reject distinct string keys sharing identical normalized casefolded text (len >= 4).
    if len(submission.strings) >= 2:
        by_norm: dict[str, list[str]] = {}
        for key, val in restored_strings.items():
            norm = " ".join(val.split()).casefold()
            if len(norm) >= _DEDUP_MIN_CHARS:
                by_norm.setdefault(norm, []).append(key)
        dup_groups = [keys for keys in by_norm.values() if len(keys) >= 2]
        if dup_groups:
            issues.append(f"Duplicate on-screen text across distinct `strings` keys: {dup_groups}")
            for keys in dup_groups:
                fix_hints.append(
                    f"Give distinct on-screen copy to duplicate keys {keys} "
                    "instead of repeating identical text."
                )

    # Reject multi-word on-screen phrases copied verbatim inside narration_beats.
    norm_beats = [
        (beat_id, " ".join(beat_text.split()).casefold())
        for beat_id, beat_text in restored_beats.items()
    ]
    leaks: list[str] = []
    leak_entries: list[tuple[str, list[str]]] = []
    for key, val in restored_strings.items():
        compact = " ".join(val.split())
        if len(compact.split()) >= _CARD_LEAK_MIN_WORDS and len(compact) >= _CARD_LEAK_MIN_CHARS:
            needle = compact.casefold()
            matched_beats = [bid for bid, btxt in norm_beats if needle in btxt]
            if matched_beats:
                leaks.append(f"{key} -> {matched_beats}")
                leak_entries.append((key, matched_beats))
    if leaks:
        issues.append(
            f"Multi-word on-screen `strings` appear verbatim inside `narration_beats`: {leaks}"
        )
        for key, matched_beats in leak_entries:
            fix_hints.append(
                f"Rewrite strings[{key!r}] as a short visual label (<= 4 words) instead of "
                f"copying narration_beats {matched_beats} verbatim."
            )

    # Enforce spoken-word ceiling on >=25s scenes so chapters never balloon 2x over target.
    target_s = float(blueprint.target_duration_seconds)
    if target_s >= _TOTAL_WORD_BUDGET_MIN_TARGET_SECONDS and restored_beats:
        max_total_words = max(60, round(target_s * _TECHNICAL_MAX_WPS))
        target_total_words = max(45, round(target_s * _TECHNICAL_TARGET_WPS))
        total_spoken = sum(
            len([tok for tok in _SPOKEN_WORD_SPLIT_RE.split(txt.strip()) if tok.strip()])
            for txt in restored_beats.values()
        )
        if total_spoken > max_total_words:
            issues.append(
                f"Total narration_beats word count ({total_spoken} spoken words) exceeds "
                f"{max_total_words}-word ceiling for target_duration_seconds={target_s:.0f}s."
            )
            fix_hints.append(
                f"Tighten narration across all beats to ~{target_total_words} spoken words "
                f"(<= {max_total_words} hyphen-split words total) so TTS finishes near "
                f"{target_s:.0f}s without overshooting chapter duration."
            )

    return issues, fix_hints


# Restore X1000X placeholders per field and bind canonical typography & CC-BY-4.0 footer.
def assemble_pack(
    submission: TranslationSubmission,
    brief: SynthesisBrief,
    font_profile: LocaleFontProfile,
    token_map: Mapping[str, str],
    *,
    beat_order: Sequence[str] = (),
) -> LocalizedScriptPack:
    """Restore preserved technical terms and build immutable `LocalizedScriptPack`.

    Args:
        submission: Verified `TranslationSubmission`.
        brief: Source `SynthesisBrief` providing attribution lines.
        font_profile: Canonical `LocaleFontProfile` matching target locale.
        token_map: Mapping from `X1000X` tokens to preserved technical terms.
        beat_order: Optional storyboard `beat_id` order canonicalizing `narration_beats`.

    Returns:
        Validated immutable `LocalizedScriptPack`.
    """

    def _restore_field(text: str) -> str:
        """Restore tokens present in `text` and normalize to Unicode NFC."""
        sub_map = {tok: term for tok, term in token_map.items() if tok in text}
        return normalize_unicode_nfc(restore_preserved_terms(text, sub_map))

    # Preserve canonical storyboard beat order even if an LLM emits array items reversed.
    ordered_beats = [b for b in beat_order if b in submission.narration_beats]
    ordered_beats.extend(k for k in submission.narration_beats if k not in ordered_beats)
    # Drop any opaque X1000X placeholder entries an LLM tried to sound out verbatim.
    cleaned_glossary = tuple(
        entry
        for entry in submission.phonetic_glossary
        if entry.term not in token_map and not _PLACEHOLDER_TOKEN_RE.fullmatch(entry.term.strip())
    )
    return LocalizedScriptPack(
        brief_id=brief.brief_id,
        locale=font_profile.locale,
        script_direction=font_profile.direction,
        font_family=font_profile.font_family,
        code_font_family=font_profile.code_font_family,
        visual_qa_supported=font_profile.visual_qa_supported,
        strings={k: _restore_field(v) for k, v in submission.strings.items()},
        narration_beats={k: _restore_field(submission.narration_beats[k]) for k in ordered_beats},
        phonetic_glossary=cleaned_glossary,
        title=_restore_field(submission.title),
        description=_restore_field(submission.description),
        hashtags=tuple(_restore_field(tag) for tag in submission.hashtags),
        # Format clean human-readable CC-BY-4.0 attribution footer without URLs or slugs.
        cc_by_attribution_footer=format_attribution_footer(brief.cc_by_attribution_lines),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "TranslationSubmission",
    "assemble_pack",
    "build_translator_prompt",
    "format_attribution_footer",
    "verify_submission",
]
