"""Structured JSON user prompt builder for Remotion Coder."""

from __future__ import annotations

import json
from collections.abc import Sequence

from src.studio import models as sm
from src.studio.locale_pack import LocalizedScriptPack

_MAX_FEEDBACK_ITEM_CHARS = 400
_MAX_ICON_OR_RENDER_ITEM_CHARS = 800
_MAX_HUMAN_GUIDANCE_CHARS = 1200
_HUMAN_GUIDANCE_PREFIX = "Human guidance:"


# Pick per-category truncation cap so human guidance and icon lists stay intact.
def _feedback_item_cap(text: str) -> int:
    """Return max character limit for a single repair feedback entry.

    Args:
        text: Trimmed feedback entry text.

    Returns:
        Maximum permitted character count for that feedback category.
    """
    if text.startswith(_HUMAN_GUIDANCE_PREFIX):
        return _MAX_HUMAN_GUIDANCE_CHARS
    if text.startswith("RenderError:") or "Unknown Lucide icon" in text:
        return _MAX_ICON_OR_RENDER_ITEM_CHARS
    return _MAX_FEEDBACK_ITEM_CHARS


# Bound and deduplicate repair_feedback lines across Remotion Coder drafts and retries.
def cap_repair_feedback(
    feedback: Sequence[str],
    *,
    max_items: int = 10,
    max_chars: int = 3200,
) -> list[str]:
    """Deduplicate and bound `repair_feedback` while preserving latest human guidance.

    Args:
        feedback: Diagnostic or guidance strings passed to `remotion_coder`.
        max_items: Maximum number of feedback items retained.
        max_chars: Maximum total character budget across all retained items.

    Returns:
        Chronologically ordered bounded feedback list.
    """
    if max_items <= 0 or max_chars <= 0:
        return []
    # Normalize whitespace and apply category-aware per-item character caps.
    cleaned: list[str] = []
    for raw in feedback:
        text = str(raw).strip()
        if not text:
            continue
        cap = _feedback_item_cap(text)
        if len(text) > cap:
            text = f"{text[: cap - 3]}..."
        cleaned.append(text)
    # Deduplicate keeping the latest occurrence of each diagnostic string.
    seen: set[str] = set()
    deduped_rev: list[str] = []
    for item in reversed(cleaned):
        if item not in seen:
            seen.add(item)
            deduped_rev.append(item)
    deduped = list(reversed(deduped_rev))

    selected_by_idx: dict[int, str] = {}
    used_chars = 0
    # Retain ONLY the latest Human guidance entry so stale rounds never conflict.
    for idx in range(len(deduped) - 1, -1, -1):
        item = deduped[idx]
        if not item.startswith(_HUMAN_GUIDANCE_PREFIX):
            continue
        fitted = item[:max_chars] if len(item) > max_chars else item
        selected_by_idx[idx] = fitted
        used_chars += len(fitted)
        break
    # Retain newest non-guidance diagnostic items within remaining item and char caps.
    for idx in range(len(deduped) - 1, -1, -1):
        if idx in selected_by_idx:
            continue
        item = deduped[idx]
        if item.startswith(_HUMAN_GUIDANCE_PREFIX):
            continue
        if len(selected_by_idx) >= max_items:
            break
        if used_chars + len(item) > max_chars:
            if not selected_by_idx and used_chars == 0:
                selected_by_idx[idx] = item[:max_chars]
            break
        selected_by_idx[idx] = item
        used_chars += len(item)
    return [selected_by_idx[idx] for idx in sorted(selected_by_idx)]


# Assemble JSON user prompt carrying typography, keys, timing cues, and numbered TSX source.
def build_remotion_coder_prompt(
    blueprint: sm.SceneBlueprint,
    script_pack: LocalizedScriptPack,
    alignment: sm.AlignmentTrack,
    *,
    prior_source: str | None = None,
    repair_feedback: Sequence[str] = (),
) -> str:
    """Build the structured JSON user prompt for `remotion_coder`.

    Args:
        blueprint: Storyboard blueprint defining beats, visual style, and aspect profile.
        script_pack: Externalized localized strings, direction, and typography profile.
        alignment: Monotonic `AlignmentTrack` defining duration, words, and beat spans.
        prior_source: Optional previous TSX scene source on repair attempts.
        repair_feedback: Optional static-guard, lint, Gate A, or Gate B diagnostics.

    Returns:
        UTF-8 JSON string containing scene contracts, localized string payloads,
        typography metadata, word timings, and optional numbered prior TSX source.
    """
    keys = sorted(script_pack.strings.keys())
    payload: dict[str, object] = {
        "scene_id": blueprint.scene_id,
        "aspect": blueprint.aspect_profile.value,
        "locale": script_pack.locale,
        "direction": script_pack.script_direction,
        "font_family": script_pack.font_family,
        "code_font_family": script_pack.code_font_family,
        "string_keys": keys,
        "strings": {
            k: {"text": v, "length": len(v)} for k, v in sorted(script_pack.strings.items())
        },
        "duration_seconds": alignment.total_duration_seconds,
        "word_timings": [{"word": w.word, "start": w.start, "end": w.end} for w in alignment.words],
        "beats": [b.model_dump(mode="json") for b in blueprint.beats],
        "attribution_footer": script_pack.cc_by_attribution_footer,
        "repair_feedback": cap_repair_feedback(repair_feedback),
    }
    # Attach beat boundary timestamps when present so Sequence windows match audio.
    if alignment.beat_spans:
        payload["beat_spans"] = [s.model_dump(mode="json") for s in alignment.beat_spans]
    # Attach 1-based line numbers only (omit duplicate unnumbered prior_source text).
    if prior_source is None:
        payload["prior_source"] = None
    else:
        lines = [f"{i}: {ln}" for i, ln in enumerate(prior_source.splitlines(), 1)]
        payload["numbered_prior_source"] = "\n".join(lines)
    return json.dumps(payload, ensure_ascii=False)


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_remotion_coder_prompt", "cap_repair_feedback"]
