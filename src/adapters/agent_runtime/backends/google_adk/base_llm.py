"""Quarantined ADK `BaseLlm` adapter bridging `LlmRequest`/`LlmResponse` to transport.

Strictly enforces the `StopReason` contract:
- `END_TURN` -> `FinishReason.STOP`
- `TOOL_USE` -> single `LlmResponse` with all parallel `function_call` parts
- `MALFORMED_TOOL_CALL` -> `error_code` + `MALFORMED_FUNCTION_CALL` for retry plugin
- `MAX_TOKENS`/`SAFETY`/`RECITATION`/`UNKNOWN` -> fail closed with `StudioError`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import Any, Literal

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, PrivateAttr

from src.adapters.agent_runtime.transport import (
    ChatMessage,
    StopReason,
    ToolCallRequest,
    ToolDeclaration,
)
from src.studio.exceptions import StudioError


# Normalize GenAI uppercase schema type strings (e.g. STRING -> string) recursively.
def _lowercase_schema_types(node: Any) -> Any:
    """Recursively normalize uppercase GenAI Schema type names to JSON Schema lowercase."""
    if isinstance(node, list):
        return [_lowercase_schema_types(item) for item in node]
    if isinstance(node, Mapping):
        out: dict[str, Any] = {}
        for key, val in node.items():
            if key == "type" and isinstance(val, str):
                out[key] = val.lower()
            else:
                out[key] = _lowercase_schema_types(val)
        return out
    return node


# Extract system instruction text regardless of ADK string/Content wrapper shape.
def _extract_system_instruction(raw_sys: Any) -> str:
    """Normalize ADK `LlmRequest.config.system_instruction` into a plain string."""
    if raw_sys is None:
        return ""
    if isinstance(raw_sys, str):
        return raw_sys
    parts = getattr(raw_sys, "parts", None)
    if parts is not None:
        return "\n".join(str(p.text) for p in parts if getattr(p, "text", None))
    if isinstance(raw_sys, Sequence):
        return "\n".join(str(item) for item in raw_sys if item)
    return str(raw_sys)


# Convert ADK LlmRequest history and tool responses into provider-neutral messages.
def _convert_contents(llm_request: LlmRequest) -> list[ChatMessage]:
    """Convert ADK `LlmRequest` system instruction and contents into `ChatMessage`s."""
    messages: list[ChatMessage] = []
    sys_text = _extract_system_instruction(
        getattr(llm_request.config, "system_instruction", None) if llm_request.config else None
    )
    if sys_text.strip():
        messages.append(ChatMessage(role="system", content=sys_text))

    for content in llm_request.contents or []:
        role = getattr(content, "role", "user") or "user"
        parts = getattr(content, "parts", None) or []
        texts: list[str] = []
        images: list[bytes] = []
        tool_calls: list[ToolCallRequest] = []
        tool_responses: list[ChatMessage] = []
        for idx, part in enumerate(parts):
            if getattr(part, "text", None):
                texts.append(str(part.text))
            inline = getattr(part, "inline_data", None)
            if inline is not None and getattr(inline, "data", None):
                images.append(bytes(inline.data))
            fc = getattr(part, "function_call", None)
            if fc is not None:
                cid = str(getattr(fc, "id", None) or f"call_{idx}_{uuid.uuid4().hex[:8]}")
                tool_calls.append(
                    ToolCallRequest(
                        call_id=cid,
                        name=str(getattr(fc, "name", "")),
                        arguments=dict(getattr(fc, "args", None) or {}),
                    )
                )
            fr = getattr(part, "function_response", None)
            if fr is not None:
                # Thread each FunctionResponse as a distinct tool message preserving call_id.
                payload = json.dumps(
                    getattr(fr, "response", None) or {}, ensure_ascii=False, sort_keys=True
                )
                tool_responses.append(
                    ChatMessage(
                        role="tool",
                        content=payload,
                        tool_call_id=getattr(fr, "id", None),
                        tool_name=str(getattr(fr, "name", "") or ""),
                    )
                )
        if tool_responses:
            messages.extend(tool_responses)
        if texts or images or tool_calls or not tool_responses:
            # Thread non-tool messages (user text/PNG or assistant tool requests).
            msg_role: Literal["assistant", "user"] = "assistant" if role == "model" else "user"
            messages.append(
                ChatMessage(
                    role=msg_role,
                    content="".join(texts),
                    images=tuple(images),
                    tool_calls=tuple(tool_calls),
                )
            )
    return messages


# Extract JSON-Schema tool declarations from ADK LlmRequest.config.tools.
def _extract_tool_declarations(llm_request: LlmRequest) -> list[ToolDeclaration]:
    """Extract JSON-Schema `ToolDeclaration` objects from `LlmRequest.config.tools`."""
    decls: list[ToolDeclaration] = []
    raw_tools = getattr(llm_request.config, "tools", None) if llm_request.config else None
    for tool_obj in raw_tools or []:
        for fd in getattr(tool_obj, "function_declarations", None) or []:
            schema = getattr(fd, "parameters_json_schema", None)
            if schema is None and getattr(fd, "parameters", None) is not None:
                schema = _lowercase_schema_types(
                    fd.parameters.model_dump(mode="json", exclude_none=True)
                )
            decls.append(
                ToolDeclaration(
                    name=str(getattr(fd, "name", "")),
                    description=str(getattr(fd, "description", "") or ""),
                    parameters=dict(schema or {"type": "object", "properties": {}}),
                )
            )
    return decls


# ADK BaseLlm implementation delegating to multi-turn `StudioChatTransport`.
class StudioAdkBaseLlm(BaseLlm):
    """ADK `2.16.1` `BaseLlm` wrapper over `StudioChatTransport` (Gemma 4+ native tools)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    transport: Any
    endpoint: Any
    json_mode: bool = False
    think: bool | None = None
    thinking_token_budget: int | None = None
    _turns: int = PrivateAttr(default=0)

    @property
    def turns(self) -> int:
        """Return total number of `generate_content_async` turns executed."""
        return self._turns

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        """Translate ADK `LlmRequest` to `StudioChatTransport` and map `StopReason`.

        Args:
            llm_request: ADK request carrying system instruction, contents, and tools.
            stream: Ignored flag retained to satisfy the `BaseLlm` abstract signature.

        Yields:
            Single `LlmResponse` reflecting text, parallel tool calls, or retryable errors.

        Raises:
            StudioError: On non-retryable fail-closed stops (`SAFETY`,
                `RECITATION`, or `UNKNOWN`).
        """
        # Convert ADK request payload, increment turn count, and invoke shared transport.
        del stream
        messages = _convert_contents(llm_request)
        decls = _extract_tool_declarations(llm_request)
        self._turns += 1
        resp = await self.transport.chat(
            endpoint=self.endpoint,
            messages=messages,
            tools=decls,
            json_mode=self.json_mode and not decls,
            think=self.think,
            thinking_token_budget=self.thinking_token_budget,
        )
        # Map normalized StopReason onto ADK LlmResponse or fail closed.
        usage = types.GenerateContentResponseUsageMetadata(
            prompt_token_count=resp.input_tokens,
            candidates_token_count=resp.output_tokens,
        )
        if resp.stop_reason is StopReason.END_TURN:
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text=resp.text)]),
                finish_reason=types.FinishReason.STOP,
                usage_metadata=usage,
            )
            return
        if resp.stop_reason is StopReason.TOOL_USE:
            # Emit all parallel tool calls in one model response so ADK batches responses.
            parts: list[types.Part] = [types.Part(text=resp.text)] if resp.text else []
            for tc in resp.tool_calls:
                parts.append(
                    types.Part(
                        function_call=types.FunctionCall(
                            id=tc.call_id, name=tc.name, args=dict(tc.arguments)
                        )
                    )
                )
            yield LlmResponse(
                content=types.Content(role="model", parts=parts),
                finish_reason=types.FinishReason.STOP,
                usage_metadata=usage,
            )
            return
        if resp.stop_reason is StopReason.MALFORMED_TOOL_CALL:
            # Populate error_code + MALFORMED_FUNCTION_CALL for ReflectAndRetryModelPlugin.
            yield LlmResponse(
                error_code="MALFORMED_FUNCTION_CALL",
                error_message=resp.raw_stop_reason or "Malformed tool call returned by model.",
                finish_reason=types.FinishReason.MALFORMED_FUNCTION_CALL,
                usage_metadata=usage,
            )
            return
        if resp.stop_reason is StopReason.MAX_TOKENS:
            # Yield retryable MAX_TOKENS response so ReflectAndRetryModelPlugin asks for brevity.
            yield LlmResponse(
                error_code="MAX_TOKENS",
                error_message=(
                    f"Response truncated at the output token limit (raw={resp.raw_stop_reason!r}). "
                    "Reply again far more concisely: keep code complete and concise; "
                    "omit comments, explanations, and prose."
                ),
                finish_reason=types.FinishReason.MAX_TOKENS,
                usage_metadata=usage,
            )
            return
        # Fail closed on SAFETY, RECITATION, or UNKNOWN stop reasons.
        raise StudioError(
            f"Agent LLM halted fail-closed on stop_reason={resp.stop_reason.value} "
            f"(raw={resp.raw_stop_reason!r})."
        )


__all__ = ["StudioAdkBaseLlm"]
