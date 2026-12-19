"""Local Graceful Tool Failure JSON tools for Locale Translator."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from src.adapters.agent_runtime import ToolSpec, graceful_tool_error, wrap_graceful_tool
from src.adapters.agents.locale_translator.schemas import (
    TranslationSubmission,
    assemble_pack,
    verify_submission,
)
from src.curation.exceptions import SchemaValidationError
from src.curation.locale_policy import LocaleFontProfile
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm
from src.studio.exceptions import StudioError
from src.studio.locale_pack import LocalizedScriptPack


# Coerce list-of-entries or mapping arguments into a flat dict for Pydantic validation.
def _coerce_keyed_text_map(
    raw: list[dict[str, str]] | dict[str, Any],
    *,
    key_fields: tuple[str, ...],
) -> dict[str, Any] | list[dict[str, str]]:
    """Convert `[{key/beat_id, text}]` arrays or dicts into `{id: text}` mappings.

    Accepting list-of-objects keeps dynamic `string_keys`/`beat_id` values (including
    dotted or hyphenated IDs) as JSON string values rather than object keys, avoiding
    Ollama Gemma 4 unquoted-key tool-call parser HTTP 500s while keeping legacy dicts valid.
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, list):
        return raw
    out: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            return raw
        key = next((item[k] for k in key_fields if k in item), None)
        val = item.get("text", item.get("value"))
        if not isinstance(key, str) or not key.strip() or val is None:
            return raw
        out[key.strip()] = val
    return out


# Shared deterministic validator converting candidate fields into errors or LocalizedScriptPack.
def _validate_and_assemble(
    payload: dict[str, Any],
    brief: SynthesisBrief,
    blueprint: sm.SceneBlueprint,
    font_profile: LocaleFontProfile,
    token_map: Mapping[str, str],
) -> tuple[LocalizedScriptPack | None, dict[str, Any] | None]:
    """Validate translation dict and return either a `LocalizedScriptPack` or error dict."""
    try:
        sub = TranslationSubmission.model_validate(payload)
    except ValidationError as err:
        # Format field-level schema issues so model repairs without exiting the tool loop.
        issues = [
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in err.errors()
        ]
        return None, graceful_tool_error(
            "TRANSLATION_SCHEMA_INVALID",
            issues or [str(err)],
            [
                "Pass non-empty title and description strings, strings as "
                '[{"key": "<string_key>", "text": "<on-screen string>"}], and narration_beats as '
                '[{"beat_id": "<beat_id>", "text": "<plain spoken string>"}] '
                "(plain spoken string values, never nested dicts).",
            ],
        )
    # Run key, beat, and X1000X checks before allowing pack assembly.
    issues, hints = verify_submission(sub, blueprint, token_map)
    if issues:
        return None, graceful_tool_error("LOCALIZATION_INVALID", issues, hints)
    # Only return assembled pack once all required keys and placeholders validate cleanly.
    return assemble_pack(
        sub,
        brief,
        font_profile,
        token_map,
        beat_order=[b.beat_id for b in blueprint.beats],
    ), None


# Build verify_localized_pack and terminal submit_localized_pack ToolSpecs.
def build_translator_tools(
    brief: SynthesisBrief,
    blueprint: sm.SceneBlueprint,
    font_profile: LocaleFontProfile,
    token_map: Mapping[str, str],
) -> tuple[ToolSpec, ToolSpec]:
    """Create verification and submission `ToolSpec`s for `locale_translator`.

    Args:
        brief: Source `SynthesisBrief` with CC-BY attribution lines.
        blueprint: Target `SceneBlueprint` specifying string keys and beats.
        font_profile: Canonical `LocaleFontProfile` for target locale.
        token_map: `X1000X` token map built alongside the prompt.

    Returns:
        Two-tuple `(verify_tool, submit_tool)` wrapped for Graceful Tool Failure JSON.
    """

    def _run_check(
        strings: list[dict[str, str]] | dict[str, Any],
        narration_beats: list[dict[str, str]] | dict[str, Any],
        title: str,
        description: str,
        hashtags: list[str] | None = None,
        phonetic_glossary: list[dict[str, str]] | None = None,
    ) -> tuple[LocalizedScriptPack | None, dict[str, Any] | None]:
        """Normalize optional args and validate into a `LocalizedScriptPack` or error dict."""
        return _validate_and_assemble(
            {
                "strings": _coerce_keyed_text_map(strings, key_fields=("key", "string_key", "id")),
                "narration_beats": _coerce_keyed_text_map(
                    narration_beats, key_fields=("beat_id", "key", "id")
                ),
                "title": title,
                "description": description,
                "hashtags": hashtags or [],
                "phonetic_glossary": phonetic_glossary or [],
            },
            brief,
            blueprint,
            font_profile,
            token_map,
        )

    def _verify(
        strings: list[dict[str, str]],
        narration_beats: list[dict[str, str]],
        title: str,
        description: str,
        hashtags: list[str] | None = None,
        phonetic_glossary: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Verify keys, beats, and X1000X placeholders without terminating."""
        # Non-terminal verify lets the translator inspect missing tokens before submitting.
        _, err = _run_check(
            strings, narration_beats, title, description, hashtags, phonetic_glossary
        )
        return err if err is not None else {"ok": True, "verified": True}

    def _submit(
        strings: list[dict[str, str]],
        narration_beats: list[dict[str, str]],
        title: str,
        description: str,
        hashtags: list[str] | None = None,
        phonetic_glossary: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Re-verify localization pack and return serialized `LocalizedScriptPack` on pass."""
        # Enforce the same strict gate on submit so skipping verify cannot leak bad tokens.
        pack, err = _run_check(
            strings, narration_beats, title, description, hashtags, phonetic_glossary
        )
        if err is not None:
            return err
        assert pack is not None
        return {
            "ok": True,
            "terminal": "submission",
            "pack": pack.model_dump(mode="json"),
        }

    # Wrap both tools to convert unexpected domain validation exceptions to JSON errors.
    caught = (ValueError, StudioError, SchemaValidationError)
    return (
        ToolSpec(
            name="verify_localized_pack",
            description=(
                "Check X1000X placeholders, required beat_ids, and string_keys "
                '(strings=[{"key", "text"}], narration_beats=[{"beat_id", "text"}]).'
            ),
            handler=wrap_graceful_tool(_verify, catch=caught),
            is_terminal=False,
        ),
        ToolSpec(
            name="submit_localized_pack",
            description=(
                "Validate and submit the finalized localized script pack "
                '(strings=[{"key", "text"}], narration_beats=[{"beat_id", "text"}]).'
            ),
            handler=wrap_graceful_tool(_submit, catch=caught),
            is_terminal=True,
        ),
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["build_translator_tools"]
