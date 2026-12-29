"""Loader and safe Bucket B optical template renderer for `motion_grammar_v2.json`.

Provides cached read-only access to the PR #47 Motion Grammar v2 catalog
(3 physics tiers, Bucket A preset metadata, 13 text-free Bucket B optical
camera templates, and 5 Director Mood Playbooks) without `str.format` injection.
"""

from __future__ import annotations

import functools
import json
import logging
from pathlib import Path
from typing import Any

from src.studio.exceptions import StudioError

_logger = logging.getLogger(__name__)

# Canonical location of the committed Motion Grammar v2 JSON catalog.
_MOTION_GRAMMAR_V2_PATH = (
    Path(__file__).resolve().parent
    / "agents"
    / "blueprint_architect"
    / "skills"
    / "blueprint-architect"
    / "references"
    / "motion_grammar_v2.json"
)


# Load and cache the committed PR #47 Motion Grammar v2 JSON catalog.
@functools.lru_cache(maxsize=1)
def load_motion_grammar_v2() -> dict[str, Any]:
    """Load and parse `motion_grammar_v2.json` as an immutable-by-convention dict.

    Returns:
        Parsed JSON catalog dictionary containing `physics_tiers`,
        `bucket_a_presets`, `bucket_b_broll_templates`, and `mood_playbooks`.

    Raises:
        StudioError: If the catalog file is missing, unreadable, or malformed JSON.
    """
    try:
        raw = _MOTION_GRAMMAR_V2_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as err:
        raise StudioError(f"Failed loading motion_grammar_v2.json: {err}") from err
    if not isinstance(data, dict):
        raise StudioError("motion_grammar_v2.json top-level payload must be a JSON object.")
    return data


# Build a lookup map of Bucket B `broll_preset_id -> template record`.
@functools.lru_cache(maxsize=1)
def get_broll_preset_templates() -> dict[str, dict[str, str]]:
    """Return mapping of all 13 Bucket B `broll_preset_id` keys to template specs.

    Returns:
        Dictionary mapping each lowercase `broll_preset_id` to its string metadata
        (`palette_fit`, `prompt_template`, `scrim_note`).
    """
    catalog = load_motion_grammar_v2()
    raw_list = catalog.get("bucket_b_broll_templates")
    if not isinstance(raw_list, list):
        return {}
    out: dict[str, dict[str, str]] = {}
    # Validate and index each template entry defensively.
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("broll_preset_id", "")).strip().lower()
        tpl = str(item.get("prompt_template", "")).strip()
        if pid and tpl:
            out[pid] = {
                "broll_preset_id": pid,
                "palette_fit": str(item.get("palette_fit", "both")).strip(),
                "prompt_template": tpl,
                "scrim_note": str(item.get("scrim_note", "")).strip(),
            }
    return out


# Safely interpolate `{subject_metaphor}` using literal string replacement (zero str.format).
def render_broll_preset_prompt(
    broll_preset_id: str | None,
    subject_metaphor: str,
) -> str | None:
    """Render a Bucket B optical template for `broll_preset_id` with `subject_metaphor`.

    Uses literal `.replace("{subject_metaphor}", ...)` rather than `str.format(...)`
    so untrusted braces (e.g. `{0.__class__}`) inside `subject_metaphor` can never
    trigger format-string injection or `KeyError`/`IndexError`.

    Args:
        broll_preset_id: Optional Bucket B preset ID from `motion_grammar_v2.json`.
        subject_metaphor: Sanitized technical metaphor text to embed in the shot.

    Returns:
        Rendered optical prompt string when `broll_preset_id` exists, else `None`.
    """
    if broll_preset_id is None:
        return None
    key = broll_preset_id.strip().lower()
    if not key:
        return None
    entry = get_broll_preset_templates().get(key)
    if entry is None:
        _logger.warning("Unknown broll_preset_id %r; falling back to base media prompt.", key)
        return None
    # Strip curly braces from subject text so residual template markers never leak to FLUX.
    safe_subject = (
        " ".join(subject_metaphor.replace("{", " ").replace("}", " ").split()).strip()
        or "precision architectural hardware mechanism"
    )
    return entry["prompt_template"].replace("{subject_metaphor}", safe_subject)


# Deterministic dark-only -> light-harmonious Bucket B remap for `editorial_light` default.
_DARK_TO_LIGHT_BROLL_MAP: dict[str, str] = {
    "macro_silicon_flyover": "isometric_chip_cutaway",
    "dark_glass_caustics": "cellular_network_drift",
    "server_rack_dolly_in": "factory_belt_isometric",
    "fiber_optic_surge": "isometric_chip_cutaway",
    "neon_wireframe_tunnel": "blueprint_grid_pan",
}


# Resolve palette-appropriate Bucket B preset ID (light-first on editorial_light, verbatim on dark).
def resolve_palette_broll_preset(
    broll_preset_id: str | None,
    palette_mood: str = "editorial_light",
) -> str | None:
    """Map dark-only `broll_preset_id` to a bright editorial equivalent on `editorial_light`.

    Args:
        broll_preset_id: Optional Bucket B preset ID from `motion_grammar_v2.json`.
        palette_mood: Active studio palette (`"editorial_light"` or `"studio_dark"`).

    Returns:
        Palette-compatible Bucket B preset ID, or `None` when input is empty or unknown.
    """
    if broll_preset_id is None:
        return None
    key = broll_preset_id.strip().lower()
    if not key:
        return None
    templates = get_broll_preset_templates()
    entry = templates.get(key)
    if entry is None:
        _logger.warning("Unknown broll_preset_id %r; falling back to base media prompt.", key)
        return None
    if palette_mood.strip().lower() != "studio_dark" and entry.get("palette_fit") == "studio_dark":
        mapped = _DARK_TO_LIGHT_BROLL_MAP.get(key, "isometric_chip_cutaway")
        _logger.info(
            "Remapped dark-only broll_preset_id %r -> %r for editorial_light palette.",
            key,
            mapped,
        )
        return mapped
    return key


__all__ = [
    "get_broll_preset_templates",
    "load_motion_grammar_v2",
    "render_broll_preset_prompt",
    "resolve_palette_broll_preset",
]
