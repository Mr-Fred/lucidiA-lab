"""Localized script pack schema, term masking, and HITL Gate 2 renderer (`P2-EC-03`).

Reuses `src.curation.locale_policy` (`validate_bcp47_locale`,
`resolve_locale_font_profile`) and `src.curation.content_normalizer`
(`normalize_unicode_nfc`), protects English technical terms across translation
using opaque `X1000X` tokens, and fails closed on placeholder tampering.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)

from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.exceptions import LocaleError, SchemaValidationError
from src.curation.locale_policy import resolve_locale_font_profile, validate_bcp47_locale
from src.studio.models import SceneBlueprint

# Shared strict Pydantic v2 config preventing extra fields, mutation, and NaN/Inf.
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
# Opaque placeholder format shielded from machine/LLM translation drift.
_PLACEHOLDER_RE = re.compile(r"X\d{4,}X")
# Markdown-active syntax characters escaped in inline Gate 2 review fields.
_MD_ACTIVE_RE = re.compile(r"([\\`\[\]<>])")
# Matches backtick runs so fenced snippets cannot break out of Markdown blocks.
_BACKTICK_RUN_RE = re.compile(r"`+")


# Glossary entry pairing an English term with localized display and TTS pronunciation.
class PhoneticEntry(BaseModel):
    """Pronunciation hint binding a technical term to display and TTS rendering."""

    model_config = _STRICT_CONFIG

    term: str
    display: str
    tts_hint: str

    @field_validator("term", "display", "tts_hint")
    @classmethod
    def _validate_non_blank_nfc(cls, value: str, info: ValidationInfo) -> str:
        """NFC-normalize and reject blank phonetic entry fields.

        Args:
            value: Raw term, display, or TTS hint text.
            info: Pydantic field validation metadata.

        Returns:
            NFC-normalized stripped non-empty string.

        Raises:
            ValueError: If `value` is blank.
        """
        field_name = info.field_name or "field"
        cleaned = normalize_unicode_nfc(value).strip()
        if not cleaned:
            raise ValueError(f"PhoneticEntry.{field_name} must not be blank.")
        return cleaned


# Normalize and copy string mappings with optional deterministic key sorting.
def _normalize_text_map(
    value: Mapping[str, str], field_name: str, *, sort_keys: bool
) -> dict[str, str]:
    """Copy, NFC-normalize, and validate non-blank keys in a string mapping.

    Args:
        value: Input mapping of localization or beat keys to localized text.
        field_name: Schema field name for contextual validation errors.
        sort_keys: When True, sort entries lexicographically by raw key.

    Returns:
        Private `dict[str, str]` copy preserving insertion order unless `sort_keys=True`.

    Raises:
        ValueError: If any key is blank or collides after NFC stripping.
    """
    items = sorted(value.items()) if sort_keys else value.items()
    cleaned: dict[str, str] = {}
    for raw_key, raw_text in items:
        key = normalize_unicode_nfc(raw_key).strip()
        if not key:
            raise ValueError(f"LocalizedScriptPack.{field_name} keys must not be blank.")
        if key in cleaned:
            raise ValueError(f"Duplicate key after normalization in {field_name}: {key!r}")
        cleaned[key] = normalize_unicode_nfc(raw_text)
    return cleaned


# Per-locale script bundle consumed by TTS synthesis and scene code generation.
class LocalizedScriptPack(BaseModel):
    """Per-locale script bundle aligned with `LocaleFontProfile` and CC-BY attribution."""

    model_config = _STRICT_CONFIG

    brief_id: str
    locale: str = Field(min_length=2)
    script_direction: Literal["LTR", "RTL"]
    font_family: str
    code_font_family: str
    visual_qa_supported: StrictBool
    strings: dict[str, str]
    narration_beats: dict[str, str]
    phonetic_glossary: tuple[PhoneticEntry, ...]
    title: str
    description: str
    hashtags: tuple[str, ...]
    cc_by_attribution_footer: str

    @field_validator("locale")
    @classmethod
    def _validate_locale(cls, value: str) -> str:
        """Canonicalize and validate BCP-47 locale tag via `src.curation.locale_policy`.

        Args:
            value: Raw BCP-47 locale string.

        Returns:
            Canonicalized BCP-47 tag.

        Raises:
            ValueError: If `value` fails BCP-47 validation.
        """
        # Reuse curation's BCP-47 validator rather than duplicating locale regexes.
        try:
            return validate_bcp47_locale(value)
        except LocaleError as err:
            raise ValueError(str(err)) from err

    @field_validator(
        "brief_id",
        "font_family",
        "code_font_family",
        "title",
        "description",
        "cc_by_attribution_footer",
    )
    @classmethod
    def _validate_non_blank_text(cls, value: str, info: ValidationInfo) -> str:
        """NFC-normalize and require non-blank text for mandatory metadata fields.

        Args:
            value: Raw string field value.
            info: Pydantic field validation metadata.

        Returns:
            NFC-normalized stripped non-empty string.

        Raises:
            ValueError: If `value` is blank.
        """
        field_name = info.field_name or "field"
        cleaned = normalize_unicode_nfc(value).strip()
        if not cleaned:
            raise ValueError(f"LocalizedScriptPack.{field_name} must not be blank.")
        return cleaned

    @field_validator("strings")
    @classmethod
    def _validate_strings_map(cls, value: dict[str, str]) -> dict[str, str]:
        """Copy, sort, NFC-normalize, and validate non-blank keys in `strings`.

        Args:
            value: Mapping of localization keys to on-screen text.

        Returns:
            Sorted private copy with normalized keys and values.

        Raises:
            ValueError: If any key is blank or collides after stripping.
        """
        # Sort on-screen string keys deterministically for reproducible scene prompts.
        return _normalize_text_map(value, "strings", sort_keys=True)

    @field_validator("narration_beats")
    @classmethod
    def _validate_narration_beats(cls, value: dict[str, str]) -> dict[str, str]:
        """Copy, NFC-normalize, and validate `narration_beats` in insertion order.

        Args:
            value: Mapping of beat IDs to spoken narration lines in storyboard order.

        Returns:
            Private copy preserving `blueprint.beats` insertion order.

        Raises:
            ValueError: If any key is blank or collides after stripping.
        """
        # Preserve chronological beat insertion order so TTS never speaks beats alphabetically.
        return _normalize_text_map(value, "narration_beats", sort_keys=False)

    @field_validator("hashtags")
    @classmethod
    def _validate_hashtags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Normalize hashtags and reject empty entries.

        Args:
            value: Tuple of hashtag strings.

        Returns:
            Tuple of stripped non-empty hashtag strings.

        Raises:
            ValueError: If any hashtag is blank.
        """
        cleaned: list[str] = []
        for raw in value:
            tag = normalize_unicode_nfc(raw).strip()
            if not tag:
                raise ValueError("LocalizedScriptPack.hashtags entries must not be blank.")
            cleaned.append(tag)
        return tuple(cleaned)

    @model_validator(mode="after")
    def _validate_font_profile_alignment(self) -> LocalizedScriptPack:
        """Ensure script direction, fonts, and QA flag match `resolve_locale_font_profile`.

        Returns:
            Validated `LocalizedScriptPack` instance.

        Raises:
            ValueError: If typography or QA support contradicts the canonical locale policy.
        """
        # Cross-check pack typography against `resolve_locale_font_profile(locale)`.
        expected = resolve_locale_font_profile(self.locale)
        if self.script_direction != expected.direction:
            raise ValueError(
                f"script_direction {self.script_direction!r} != expected {expected.direction!r} "
                f"for {self.locale!r}."
            )
        if self.font_family != expected.font_family:
            raise ValueError(
                f"font_family {self.font_family!r} != expected {expected.font_family!r} "
                f"for {self.locale!r}."
            )
        if self.code_font_family != expected.code_font_family:
            raise ValueError(
                f"code_font_family {self.code_font_family!r} != expected "
                f"{expected.code_font_family!r} for {self.locale!r}."
            )
        if self.visual_qa_supported != expected.visual_qa_supported:
            raise ValueError(
                f"visual_qa_supported {self.visual_qa_supported!r} != expected "
                f"{expected.visual_qa_supported!r} for {self.locale!r}."
            )
        return self


# Shield English technical terms with opaque placeholders before LLM translation.
def mask_preserved_terms(text: str, terms: Sequence[str]) -> tuple[str, dict[str, str]]:
    """Replace preserved technical terms with opaque `X1000X` placeholders (`P2-EC-03`).

    Args:
        text: Source narration or label text prior to translation.
        terms: English technical terms to shield from translation.

    Returns:
        Tuple of `(masked_text, token_map)` where `token_map` maps each emitted
        `X1000X`-style token back to its exact preserved term.
    """
    nfc_text = normalize_unicode_nfc(text)
    # Sort longest-first so compound terms (e.g. `KV-Cache`) win over substrings (`KV`).
    # Normalize and strip before filtering so invisible-char-only terms are discarded.
    unique_terms = sorted(
        {norm for term in terms if (norm := normalize_unicode_nfc(term).strip())},
        key=lambda item: (-len(item), item),
    )
    if not unique_terms:
        return nfc_text, {}

    # Guard word boundaries only on sides that start/end with word characters so
    # symbols like `C++` or `.NET` still match while `"AI"` cannot split `"FAISS"`.
    patterns: list[str] = []
    for term in unique_terms:
        escaped = re.escape(term)
        prefix = r"(?<!\w)" if re.match(r"\w", term[0]) else ""
        suffix = r"(?!\w)" if re.match(r"\w", term[-1]) else ""
        patterns.append(f"{prefix}{escaped}{suffix}")
    combined_re = re.compile("|".join(patterns))

    # Reserve any pre-existing `X\d{4,}X` literals so new tokens never collide.
    reserved = set(_PLACEHOLDER_RE.findall(nfc_text))
    term_to_token: dict[str, str] = {}
    token_map: dict[str, str] = {}
    counter = 1000

    def _replace(match: re.Match[str]) -> str:
        """Allocate or reuse an opaque placeholder token for a single regex match.

        Args:
            match: Regex match covering one preserved technical term.

        Returns:
            Opaque placeholder token such as `X1000X`.
        """
        nonlocal counter
        matched_term = match.group(0)
        existing = term_to_token.get(matched_term)
        if existing is not None:
            return existing
        # Advance past any reserved placeholder token already present in source text.
        while f"X{counter}X" in reserved:
            counter += 1
        token = f"X{counter}X"
        counter += 1
        reserved.add(token)
        term_to_token[matched_term] = token
        token_map[token] = matched_term
        return token

    # Single-pass regex substitution prevents double-masking earlier replacements.
    masked_text = combined_re.sub(_replace, nfc_text)
    return masked_text, token_map


# Fail-closed placeholder restoration checking both missing and hallucinated tokens.
def restore_preserved_terms(translated_text: str, token_map: Mapping[str, str]) -> str:
    """Restore `X1000X` placeholders and fail closed on missing or stray tokens (`P2-EC-03`).

    Args:
        translated_text: Translated text returned by an LLM containing placeholders.
        token_map: Mapping from placeholder token (`X1000X`) to preserved term.

    Returns:
        Restored NFC-normalized text with all placeholders replaced.

    Raises:
        SchemaValidationError: If any `token_map` key is malformed, any expected
            placeholder is missing/corrupted, or stray `X\\d{4,}X` tokens appear.
    """
    nfc_text = normalize_unicode_nfc(translated_text)
    # Reject malformed caller token_map keys before scanning translated output.
    for token in token_map:
        if not _PLACEHOLDER_RE.fullmatch(token):
            raise SchemaValidationError(f"Malformed placeholder key in token_map: {token!r}")

    seen: set[str] = set()

    def _restore(match: re.Match[str]) -> str:
        """Replace a validated placeholder token or fail closed on stray tokens.

        Args:
            match: Regex match for an `X\\d{4,}X` placeholder token.

        Returns:
            Original preserved technical term.

        Raises:
            SchemaValidationError: If the matched token is not in `token_map`.
        """
        token = match.group(0)
        if token not in token_map:
            raise SchemaValidationError(f"Stray or corrupted placeholder token: {token!r}")
        seen.add(token)
        return token_map[token]

    restored = _PLACEHOLDER_RE.sub(_restore, nfc_text)
    # Fail closed if the translator dropped or mangled any expected placeholder.
    missing = sorted(set(token_map) - seen)
    if missing:
        raise SchemaValidationError(
            f"Missing expected placeholder tokens after translation: {missing}"
        )
    return restored


# Neutralize untrusted LLM strings before embedding into Gate 2 Markdown headings/bullets.
def _sanitize_inline(text: str) -> str:
    """Escape Markdown-active characters and flatten control/line breaks for review docs.

    Args:
        text: Untrusted string embedded in a single-line Markdown context.

    Returns:
        Sanitized single-line Markdown-safe string.
    """
    nfc = normalize_unicode_nfc(text)
    # Replace control and Unicode line/paragraph separator characters with spaces.
    flattened = "".join(" " if unicodedata.category(ch) in {"Cc", "Zl", "Zp"} else ch for ch in nfc)
    return _MD_ACTIVE_RE.sub(r"\\\1", " ".join(flattened.split()))


# Wrap preformatted code/TeX blocks with a fence longer than any inner backtick run.
def _fence_block(text: str, lang: str = "") -> str:
    """Wrap preformatted snippet text inside a dynamically sized backtick fence.

    Args:
        text: Code or TeX snippet text.
        lang: Optional Markdown fence language tag.

    Returns:
        Fenced Markdown block resistant to inner backtick escape.
    """
    cleaned = normalize_unicode_nfc(text).replace("\r\n", "\n").replace("\x00", "")
    longest = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(cleaned)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{cleaned}\n{fence}"


# Render deterministic HITL Gate 2 review sheet combining pack and storyboard blueprint.
def render_hitl_gate2_review_markdown(pack: LocalizedScriptPack, blueprint: SceneBlueprint) -> str:
    """Render a deterministic HITL Gate 2 Markdown review sheet for human sign-off.

    Args:
        pack: Validated `LocalizedScriptPack` for one target locale.
        blueprint: Associated language-neutral `SceneBlueprint`.

    Returns:
        Markdown review document highlighting typography, QA support, narration
        beats, phonetic glossary, storyboard beats, and CC-BY-4.0 attribution.
    """
    lines = [
        f"# HITL Gate 2 — Localized Script Review (`{pack.locale}`)",
        "",
        f"- **Brief ID:** `{_sanitize_inline(pack.brief_id)}` | "
        f"**Scene ID:** `{_sanitize_inline(blueprint.scene_id)}`",
        f"- **Style / Aspect:** `{blueprint.visual_style.value}` / "
        f"`{blueprint.aspect_profile.value}` | "
        f"**Target Duration:** {blueprint.target_duration_seconds:.2f}s",
        f"- **Direction / Fonts:** `{pack.script_direction}` | "
        f"`{_sanitize_inline(pack.font_family)}` / `{_sanitize_inline(pack.code_font_family)}`",
        f"- **Visual QA Supported:** `{pack.visual_qa_supported}`",
    ]
    # Surface an explicit warning when a low-resource locale lacks automated Gate B QA.
    if not pack.visual_qa_supported:
        lines.append("- **Warning:** Low-resource locale — human visual spot-check required.")
    hashtag_list = ", ".join(f"`{_sanitize_inline(tag)}`" for tag in pack.hashtags) or "none"
    lines.extend(
        [
            "",
            f"## Title & Description\n- **Title:** {_sanitize_inline(pack.title)}",
            f"- **Description:** {_sanitize_inline(pack.description)}",
            f"- **Hashtags:** {hashtag_list}",
            "",
            "## Strings",
        ]
    )
    # Sort localization string keys, but preserve chronological narration beat order.
    for key, val in sorted(pack.strings.items()):
        lines.append(f"- `{_sanitize_inline(key)}`: {_sanitize_inline(val)}")
    lines.append("\n## Narration Beats")
    for key, val in pack.narration_beats.items():
        lines.append(f"- `{_sanitize_inline(key)}`: {_sanitize_inline(val)}")
    if pack.phonetic_glossary:
        lines.append("\n## Phonetic Glossary")
        for entry in pack.phonetic_glossary:
            lines.append(
                f"- `{_sanitize_inline(entry.term)}` -> `{_sanitize_inline(entry.display)}` "
                f"(TTS: `{_sanitize_inline(entry.tts_hint)}`)"
            )
    # Render each storyboard beat with fenced code/TeX snippets when present.
    lines.append("\n## Storyboard Beats")
    for beat in blueprint.beats:
        keys = ", ".join(f"`{_sanitize_inline(k)}`" for k in beat.string_keys) or "none"
        lines.append(f"### Beat `{_sanitize_inline(beat.beat_id)}` (keys: {keys})")
        lines.append(f"- **Visual Intent:** {_sanitize_inline(beat.visual_intent)}")
        if beat.code_snippet is not None:
            lines.append(_fence_block(beat.code_snippet, "python"))
        if beat.math_tex is not None:
            lines.append(_fence_block(beat.math_tex, "tex"))
    # Always preserve the mandatory CC-BY-4.0 attribution footer.
    lines.extend(
        [
            "",
            "## Attribution",
            f"- {_sanitize_inline(pack.cc_by_attribution_footer)}",
            "",
        ]
    )
    return "\n".join(lines)


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "LocalizedScriptPack",
    "PhoneticEntry",
    "mask_preserved_terms",
    "render_hitl_gate2_review_markdown",
    "restore_preserved_terms",
]
