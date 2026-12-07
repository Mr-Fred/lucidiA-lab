"""Pure BCP-47 locale policy, LTR/RTL typography, and audience registry (`EC-15`).

Validates and canonicalizes BCP-47 tags safely for downstream `locales/<bcp47>.json`
bundle filenames, resolves script direction and fonts (`Noto Sans Arabic` RTL,
`Noto Sans Ethiopic`, `Noto Sans`), flags low-resource visual QA coverage, and
serves configured `AudienceProfile` rubrics.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from src.curation.exceptions import LocaleError

logger = logging.getLogger(__name__)

# Strict BCP-47 subset: 2-3 letter language, optional 4-letter script, optional region.
_BCP47_RE = re.compile(
    r"^(?P<lang>[A-Za-z]{2,3})(?:-(?P<script>[A-Za-z]{4}))?(?:-(?P<region>[A-Za-z]{2}|\d{3}))?$"
)
_RTL_LANGS: frozenset[str] = frozenset({"ar", "he", "fa", "ur"})
_ETHIOPIC_LANGS: frozenset[str] = frozenset({"am", "ti"})
# Arabic is excluded until a native Arabic visual reviewer is configured.
_ARABIC_SCRIPT_LANGS: frozenset[str] = frozenset({"ar", "fa", "ur"})
_HIGH_RESOURCE_QA_LANGS: frozenset[str] = frozenset({"fr", "en", "es", "pt", "de"})
_DEFAULT_CODE_FONT = "DejaVu Sans Mono"


@dataclass(frozen=True)
class AudienceProfile:
    """5-axis editorial scoring rubric weights for a target learner cohort."""

    profile_id: str
    default_target_locales: tuple[str, ...]
    weight_depth: float
    weight_visual: float
    weight_learner_relevance: float
    weight_language_gap: float
    weight_hook: float

    def __post_init__(self) -> None:
        """Validate finite, non-negative rubric weights summing to 1.0 within tolerance.

        Raises:
            ValueError: If any weight is NaN/Inf/negative or weights do not sum to 1.0.
        """
        weights = (
            self.weight_depth,
            self.weight_visual,
            self.weight_learner_relevance,
            self.weight_language_gap,
            self.weight_hook,
        )
        # Reject NaN/Inf and negative weights before weighted scoring runs.
        if any(not math.isfinite(weight) or weight < 0.0 for weight in weights):
            raise ValueError("AudienceProfile weights must be finite and non-negative.")
        if abs(sum(weights) - 1.0) > 1e-6:
            raise ValueError("AudienceProfile weights must sum to 1.0.")


@dataclass(frozen=True)
class LocaleFontProfile:
    """Typography, script direction, and visual QA capability for a locale."""

    locale: str
    direction: Literal["LTR", "RTL"]
    font_family: str
    code_font_family: str
    visual_qa_supported: bool


# Built-in audience profiles aligned with docs/ARCHITECTURE.md §4.
_AUDIENCE_PROFILES: dict[str, AudienceProfile] = {
    "francophone_africa_v1": AudienceProfile(
        profile_id="francophone_africa_v1",
        default_target_locales=("fr-FR", "en-US"),
        weight_depth=0.30,
        weight_visual=0.25,
        weight_learner_relevance=0.25,
        weight_language_gap=0.10,
        weight_hook=0.10,
    ),
    "global_stem_v1": AudienceProfile(
        profile_id="global_stem_v1",
        default_target_locales=("en-US", "fr-FR", "es-ES", "pt-BR"),
        weight_depth=0.35,
        weight_visual=0.25,
        weight_learner_relevance=0.20,
        weight_language_gap=0.10,
        weight_hook=0.10,
    ),
}


def validate_bcp47_locale(locale: str) -> str:
    """Validate and canonicalize a BCP-47 locale tag for safe bundle naming.

    Args:
        locale: Raw BCP-47 locale identifier (e.g., `"fr-FR"`, `"ar-ma"`).

    Returns:
        Canonicalized BCP-47 string (`lang` lowercase, `Script` titlecase,
        `REGION` uppercase).

    Raises:
        LocaleError: If `locale` is empty, uses underscores, contains path
            separators/traversal characters, or violates BCP-47 syntax.
    """
    cleaned = locale.strip()
    # Explicitly reject path traversal or underscore separators before regex check.
    if not cleaned or any(bad in cleaned for bad in ("_", "/", "\\", "..", "\x00")):
        raise LocaleError(f"Invalid or unsafe BCP-47 locale: {locale!r}")
    match = _BCP47_RE.fullmatch(cleaned)
    if match is None:
        raise LocaleError(f"Malformed BCP-47 locale tag: {locale!r}")

    # Canonicalize BCP-47 subtag casing: lang lower, Script title, REGION upper.
    parts = [match.group("lang").lower()]
    if script := match.group("script"):
        parts.append(script.title())
    if region := match.group("region"):
        parts.append(region.upper())
    return "-".join(parts)


def resolve_locale_font_profile(locale: str) -> LocaleFontProfile:
    """Resolve typography, directionality, and visual QA support for a locale.

    Args:
        locale: BCP-47 locale tag to resolve.

    Returns:
        Frozen `LocaleFontProfile` carrying LTR/RTL direction, font family,
        monospace code font, and `visual_qa_supported` flag.

    Raises:
        LocaleError: If `locale` fails BCP-47 validation.
    """
    canonical = validate_bcp47_locale(locale)
    lang = canonical.split("-", 1)[0]
    # Select RTL bidi direction and script-specific Noto font for native Manim renders.
    direction: Literal["LTR", "RTL"] = "RTL" if lang in _RTL_LANGS else "LTR"
    if lang in _ARABIC_SCRIPT_LANGS:
        font_family = "Noto Sans Arabic"
    elif lang == "he":
        font_family = "Noto Sans Hebrew"
    elif lang in _ETHIOPIC_LANGS:
        font_family = "Noto Sans Ethiopic"
    else:
        font_family = "Noto Sans"
    # Low-resource locales default to draft/unlisted until manually spot-checked.
    qa_supported = lang in _HIGH_RESOURCE_QA_LANGS
    return LocaleFontProfile(
        locale=canonical,
        direction=direction,
        font_family=font_family,
        code_font_family=_DEFAULT_CODE_FONT,
        visual_qa_supported=qa_supported,
    )


def resolve_target_locales(locales: Sequence[str]) -> tuple[LocaleFontProfile, ...]:
    """Validate, deduplicate (preserving order), and resolve a fan-out locale list.

    Args:
        locales: Non-empty sequence of target BCP-47 locale tags.

    Returns:
        Ordered tuple of unique `LocaleFontProfile` objects.

    Raises:
        LocaleError: If `locales` is empty or contains any invalid BCP-47 tag.
    """
    if not locales:
        raise LocaleError("target_locales must contain at least one BCP-47 locale.")
    seen: set[str] = set()
    resolved: list[LocaleFontProfile] = []
    # Deduplicate after canonicalization so `fr-fr` and `FR-FR` collapse cleanly.
    for raw in locales:
        profile = resolve_locale_font_profile(raw)
        if profile.locale not in seen:
            seen.add(profile.locale)
            resolved.append(profile)
    return tuple(resolved)


def get_audience_profile(profile_id: str) -> AudienceProfile:
    """Look up a registered `AudienceProfile` by identifier.

    Args:
        profile_id: Unique profile key (e.g., `"francophone_africa_v1"`).

    Returns:
        The matching frozen `AudienceProfile`.

    Raises:
        LocaleError: If `profile_id` is not registered.
    """
    key = profile_id.strip()
    profile = _AUDIENCE_PROFILES.get(key)
    if profile is None:
        logger.warning("Unknown AudienceProfile requested: %s", profile_id)
        raise LocaleError(f"Unknown audience profile: {profile_id!r}")
    return profile
