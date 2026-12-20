"""Structured JSON user prompt builder for Scene Coder."""

from __future__ import annotations

import json
from collections.abc import Sequence

from src.studio import models as sm
from src.studio.locale_pack import LocalizedScriptPack


# Assemble JSON user prompt carrying beats, string keys, duration, and line-numbered source.
def build_scene_coder_prompt(
    blueprint: sm.SceneBlueprint,
    script_pack: LocalizedScriptPack,
    alignment: sm.AlignmentTrack,
    *,
    prior_source: str | None = None,
    repair_feedback: Sequence[str] = (),
) -> str:
    """Build the structured JSON user prompt for `scene_coder`.

    Args:
        blueprint: Storyboard blueprint defining beats and visual intent.
        script_pack: Externalized localized strings and typography profile.
        alignment: Monotonic `AlignmentTrack` defining target scene duration and word cues.
        prior_source: Optional previous scene source on retry attempts.
        repair_feedback: Optional static-guard, Gate A, or Gate B diagnostics.

    Returns:
        UTF-8 JSON string containing scene contracts, localized string payloads,
        word timings, and optional numbered prior code.
    """
    keys = sorted(script_pack.strings.keys())
    payload: dict[str, object] = {
        "scene_id": blueprint.scene_id,
        "aspect": blueprint.aspect_profile.value,
        "locale": script_pack.locale,
        "string_keys": keys,
        "strings": {
            k: {"text": v, "length": len(v)} for k, v in sorted(script_pack.strings.items())
        },
        "duration_seconds": alignment.total_duration_seconds,
        "word_timings": [{"word": w.word, "start": w.start, "end": w.end} for w in alignment.words],
        "beats": [b.model_dump(mode="json") for b in blueprint.beats],
        "attribution_footer": script_pack.cc_by_attribution_footer,
        "prior_source": prior_source,
        "repair_feedback": list(repair_feedback),
    }
    # Attach beat boundary timestamps when present so scene_coder avoids word guessing.
    if alignment.beat_spans:
        payload["beat_spans"] = [s.model_dump(mode="json") for s in alignment.beat_spans]
    # Attach 1-based line numbers so SceneCoder locates AST/linter errors accurately.
    if prior_source is not None:
        lines = [f"{i}: {ln}" for i, ln in enumerate(prior_source.splitlines(), 1)]
        payload["numbered_prior_source"] = "\n".join(lines)
    return json.dumps(payload, ensure_ascii=False)


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_scene_coder_prompt"]
