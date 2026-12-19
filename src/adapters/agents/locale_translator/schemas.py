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
        fix_hints.append(
            "Remove Unicode emoji glyphs from on-screen strings "
            "(Noto Sans cannot render them); use plain words only."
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
    return LocalizedScriptPack(
        brief_id=brief.brief_id,
        locale=font_profile.locale,
        script_direction=font_profile.direction,
        font_family=font_profile.font_family,
        code_font_family=font_profile.code_font_family,
        visual_qa_supported=font_profile.visual_qa_supported,
        strings={k: _restore_field(v) for k, v in submission.strings.items()},
        narration_beats={k: _restore_field(submission.narration_beats[k]) for k in ordered_beats},
        phonetic_glossary=submission.phonetic_glossary,
        title=_restore_field(submission.title),
        description=_restore_field(submission.description),
        hashtags=tuple(_restore_field(tag) for tag in submission.hashtags),
        # Preserve mandatory CC-BY-4.0 attribution line on the final script pack.
        cc_by_attribution_footer=" | ".join(brief.cc_by_attribution_lines),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "TranslationSubmission",
    "assemble_pack",
    "build_translator_prompt",
    "verify_submission",
]
