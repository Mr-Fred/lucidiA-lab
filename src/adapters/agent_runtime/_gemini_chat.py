"""Internal Gemini multi-turn chat adapter helper (`_gemini_chat`).

Isolates lazy `google.genai` SDK imports, `AutomaticFunctionCallingConfig`
disabling, parallel `FunctionCall`/`FunctionResponse` mapping, and secret
redaction behind `DefaultStudioChatTransport`. Zero `google.adk` imports.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from src.adapters.studio_json_transport import redact_secret
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec

if TYPE_CHECKING:
    from src.adapters.agent_runtime.transport import (
        ChatMessage,
        ChatResponse,
        StopReason,
        ToolDeclaration,
    )

_logger = logging.getLogger(__name__)
_SAFETY_REASONS = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"})


# Convert tool outputs into JSON objects so Gemini FunctionResponse validates cleanly.
def _parse_tool_payload(raw_content: str) -> dict[str, Any]:
    """Parse tool message text into a JSON object for Gemini `FunctionResponse`."""
    try:
        parsed = json.loads(raw_content)
        if isinstance(parsed, dict):
            return parsed
        return {"result": parsed}
    except (json.JSONDecodeError, TypeError):
        return {"result": raw_content}


# Normalize Gemini candidate finish_reason strings into canonical StopReason values.
def _normalize_finish_reason(raw_reason: str, has_calls: bool) -> StopReason:
    """Map Gemini candidate `finish_reason` string into `StopReason`."""
    from src.adapters.agent_runtime.transport import StopReason

    upper = raw_reason.rsplit(".", maxsplit=1)[-1].upper()
    if upper == "MALFORMED_FUNCTION_CALL":
        return StopReason.MALFORMED_TOOL_CALL
    if upper == "MAX_TOKENS":
        return StopReason.MAX_TOKENS
    if upper in _SAFETY_REASONS:
        return StopReason.SAFETY
    if upper == "RECITATION":
        return StopReason.RECITATION
    if upper in ("STOP", ""):
        return StopReason.TOOL_USE if has_calls else StopReason.END_TURN
    return StopReason.TOOL_USE if has_calls else StopReason.UNKNOWN


# Build Gemini `system_instruction` and `Content` list from framework-agnostic messages.
def _build_gemini_contents(
    types: Any, messages: Sequence[ChatMessage]
) -> tuple[str | None, list[Any]]:
    """Convert `ChatMessage` sequence into `(system_instruction, gemini_contents)`."""
    sys_parts: list[str] = []
    contents: list[Any] = []
    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        # Join system instructions separately rather than embedding them as user turns.
        if msg.role == "system":
            if msg.content.strip():
                sys_parts.append(msg.content)
            idx += 1
            continue
        if msg.role == "tool":
            # Group consecutive tool results into a single user turn as Gemini requires.
            fr_parts: list[Any] = []
            while idx < len(messages) and messages[idx].role == "tool":
                tmsg = messages[idx]
                fr = types.FunctionResponse(
                    id=tmsg.tool_call_id,
                    name=tmsg.tool_name or "",
                    response=_parse_tool_payload(tmsg.content),
                )
                fr_parts.append(types.Part(function_response=fr))
                idx += 1
            contents.append(types.Content(role="user", parts=fr_parts))
            continue
        # Convert plain user or model parts including optional inline PNG bytes.
        parts: list[Any] = []
        if msg.content:
            parts.append(types.Part(text=msg.content))
        for png in msg.images:
            parts.append(types.Part.from_bytes(data=png, mime_type="image/png"))
        for tc in msg.tool_calls:
            parts.append(
                types.Part(
                    function_call=types.FunctionCall(
                        id=tc.call_id, name=tc.name, args=dict(tc.arguments)
                    )
                )
            )
        role = "model" if msg.role == "assistant" else "user"
        contents.append(types.Content(role=role, parts=parts or [types.Part(text="")]))
        idx += 1
    return ("\n\n".join(sys_parts) if sys_parts else None), contents


# Execute one multi-turn Gemini `generate_content` call with AFC disabled and redaction.
async def call_gemini_chat(
    *,
    api_key: str | None,
    endpoint: ModelEndpointSpec,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolDeclaration],
    json_mode: bool,
    think: bool | None = None,
    thinking_token_budget: int | None = None,
) -> ChatResponse:
    """Invoke `google.genai` async chat completion and normalize into `ChatResponse`.

    Args:
        api_key: Optional explicit Gemini API key overriding env vars.
        endpoint: Resolved Gemini `ModelEndpointSpec`.
        messages: Multi-turn conversation messages.
        tools: Tool declarations available to the model.
        json_mode: Whether to request JSON MIME type when `tools` is empty.
        think: Optional thinking flag enabling bounded thinking on cloud Gemini.
        thinking_token_budget: Optional `0..8192` thinking token cap applied when `think=True`.

    Returns:
        Normalized `ChatResponse`.

    Raises:
        StudioError: If API key is absent, SDK is unavailable, or RPC fails.
    """
    # Resolve API key lazily so offline/Ollama paths do not require Gemini credentials.
    env_key = os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
    key = (api_key or "").strip() or env_key.strip()
    if not key:
        raise StudioError("Missing GEMINI_API_KEY or GOOGLE_API_KEY environment variable.")
    try:
        from google import genai
        from google.genai import types
    except ImportError as err:
        raise StudioError(f"google-genai package is unavailable: {err}") from err

    sys_instr, contents = _build_gemini_contents(types, messages)
    cfg_kw: dict[str, Any] = {"temperature": endpoint.temperature}
    if sys_instr:
        cfg_kw["system_instruction"] = sys_instr
    # Disable automatic function calling so runtime/ADK owns tool execution strictly.
    if (afc_cls := getattr(types, "AutomaticFunctionCallingConfig", None)) is not None:
        cfg_kw["automatic_function_calling"] = afc_cls(disable=True)
    # Wire bounded ThinkingConfig only on cloud Gemini when think=True and budget is provided.
    if (
        think is True
        and thinking_token_budget is not None
        and (thinking_cls := getattr(types, "ThinkingConfig", None)) is not None
    ):
        bounded_budget = max(0, min(8192, int(thinking_token_budget)))
        cfg_kw["thinking_config"] = thinking_cls(thinking_budget=bounded_budget)
    if tools:
        decls = [
            types.FunctionDeclaration(
                name=t.name, description=t.description, parameters_json_schema=t.parameters
            )
            for t in tools
        ]
        cfg_kw["tools"] = [types.Tool(function_declarations=decls)]
    elif json_mode:
        cfg_kw["response_mime_type"] = "application/json"

    # Build client per call and always close aio session cleanly on exit.
    client = genai.Client(api_key=key)
    try:
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=endpoint.model_name,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kw),
            ),
            timeout=endpoint.timeout_seconds,
        )
    except TimeoutError as err:
        _logger.warning("Gemini chat call timed out on model %s", endpoint.model_name)
        raise StudioError(f"Gemini chat call timed out for {endpoint.model_name}.") from err
    except Exception as err:
        safe = redact_secret(str(err), key)
        _logger.warning("Gemini chat call failed on %s: %s", endpoint.model_name, safe)
        raise StudioError(f"Gemini chat call failed: {safe}") from err
    finally:
        # Always close async SDK HTTP resources cleanly.
        await client.aio.aclose()

    return _parse_gemini_response(resp)


# Parse raw Gemini SDK response into ChatResponse, failing closed on empty candidates.
def _parse_gemini_response(resp: Any) -> ChatResponse:
    """Normalize a raw Gemini SDK response into a `ChatResponse`.

    Args:
        resp: Raw response object returned by `client.aio.models.generate_content`.

    Returns:
        Normalized `ChatResponse` with fail-closed `StopReason` when candidates are empty.
    """
    from src.adapters.agent_runtime.transport import ChatResponse, StopReason, ToolCallRequest

    candidates = getattr(resp, "candidates", None) or []
    first = candidates[0] if candidates else None
    usage = getattr(resp, "usage_metadata", None)
    in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
    if first is None:
        # Never treat empty candidates as END_TURN; inspect prompt_feedback instead.
        feedback = getattr(resp, "prompt_feedback", None)
        block_raw = str(getattr(feedback, "block_reason", "") or "")
        suffix = block_raw.upper().rsplit(".", 1)[-1]
        stop_reason = StopReason.SAFETY if suffix in _SAFETY_REASONS else StopReason.UNKNOWN
        return ChatResponse(
            text="",
            tool_calls=(),
            stop_reason=stop_reason,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason=block_raw or "empty_candidates",
        )

    raw_reason = str(getattr(first, "finish_reason", "") or "")
    cand_parts = getattr(getattr(first, "content", None), "parts", None) or []
    texts = [str(p.text) for p in cand_parts if getattr(p, "text", None)]
    calls: list[ToolCallRequest] = []
    for idx, part in enumerate(cand_parts):
        if (fc := getattr(part, "function_call", None)) is not None:
            cid = str(getattr(fc, "id", None) or f"call_{idx}_{uuid.uuid4().hex[:8]}")
            calls.append(
                ToolCallRequest(
                    call_id=cid,
                    name=str(getattr(fc, "name", "")),
                    arguments=dict(getattr(fc, "args", None) or {}),
                )
            )
    return ChatResponse(
        text="".join(texts),
        tool_calls=tuple(calls),
        stop_reason=_normalize_finish_reason(raw_reason, bool(calls)),
        input_tokens=in_tok,
        output_tokens=out_tok,
        raw_stop_reason=raw_reason,
    )


__all__ = ["call_gemini_chat"]
