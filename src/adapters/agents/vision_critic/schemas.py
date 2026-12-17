"""Validated PNG reader, blind metadata prompt builder, and verdict parser."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from pydantic import ValidationError

from src.adapters.agent_runtime import AgentExecutionResult
from src.curation.exceptions import SchemaValidationError
from src.curation.locale_policy import LocaleFontProfile
from src.studio import models as sm
from src.studio.exceptions import PixelQaError

_MAX_CONTACT_SHEET_BYTES = 5 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


# Enforce regular-file, PNG magic-header, and 5 MB payload cap before Vision RPC.
def read_validated_png(contact_sheet_path: str) -> bytes:
    """Read and validate a local PNG contact sheet within the 5 MB payload cap.

    Args:
        contact_sheet_path: Filesystem path to the rendered 2x2 contact sheet PNG.

    Returns:
        Raw PNG file bytes.

    Raises:
        PixelQaError: If the path is blank, not a regular file, empty, `> 5 MB`,
            or lacks a valid PNG file signature.
    """
    cleaned = contact_sheet_path.strip()
    if not cleaned:
        raise PixelQaError("contact_sheet_path must not be blank.")
    path = Path(cleaned)
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise PixelQaError(f"Contact sheet is not a regular file: {path}")
        if st.st_size <= 0 or st.st_size > _MAX_CONTACT_SHEET_BYTES:
            raise PixelQaError(f"Contact sheet size {st.st_size} exceeds (0, 5 MB].")
        raw = path.read_bytes()
    except OSError as err:
        raise PixelQaError(f"Failed to read contact sheet {path}: {err}") from err
    # Re-verify byte length and PNG header to guard against TOCTOU file swaps.
    if len(raw) > _MAX_CONTACT_SHEET_BYTES or not raw.startswith(_PNG_SIGNATURE):
        raise PixelQaError(f"Contact sheet {path} is not a valid PNG <= 5 MB.")
    return raw


# Build strict Zero-History blind metadata prompt (zero scene source or prior history).
def build_critic_prompt(
    blueprint: sm.SceneBlueprint,
    font_profile: LocaleFontProfile,
) -> str:
    """Serialize storyboard intent and typography profile without scene source code.

    Args:
        blueprint: Language-neutral `SceneBlueprint` specifying visual intent.
        font_profile: Expected `LocaleFontProfile` for typography/RTL checks.

    Returns:
        JSON string containing strictly storyboard metadata and typography expectations.
    """
    beats = [{"beat_id": b.beat_id, "visual_intent": b.visual_intent} for b in blueprint.beats]
    meta = {
        "scene_id": blueprint.scene_id,
        "aspect_profile": blueprint.aspect_profile.value,
        "locale": font_profile.locale,
        "direction": font_profile.direction,
        "font_family": font_profile.font_family,
        "beats": beats,
    }
    meta_json = json.dumps(meta, ensure_ascii=False)
    return (
        "Inspect the attached 2x2 contact sheet PNG against these storyboard expectations:\n"
        f"{meta_json}\n"
        "Do NOT echo these metadata fields. Reply strictly with the Gate B JSON verdict "
        'containing keys "verdict" ("APPROVE" or "REVISE"), "issues", '
        '"suggested_fixes", and "confidence".'
    )


# Validate structured_output strictly into VisualCritiqueVerdict(extra="forbid").
def parse_verdict(res: AgentExecutionResult) -> sm.VisualCritiqueVerdict:
    """Validate `AgentExecutionResult.structured_output` as a `VisualCritiqueVerdict`.

    Args:
        res: Result emitted by single-pass Zero-History `vision_critic` execution.

    Returns:
        Validated immutable `VisualCritiqueVerdict`.

    Raises:
        SchemaValidationError: If `structured_output` is missing or fails schema validation.
    """
    if res.structured_output is None:
        raise SchemaValidationError(
            f"vision_critic returned no JSON object (final_text={res.final_text[:200]!r})."
        )
    try:
        return sm.VisualCritiqueVerdict.model_validate(res.structured_output)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid VisualCritiqueVerdict JSON: {err}") from err


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_critic_prompt", "parse_verdict", "read_validated_png"]
