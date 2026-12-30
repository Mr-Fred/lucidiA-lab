"""Multi-turn provider transport and `StopReason` normalization (`transport`).

Implements framework-agnostic multi-turn chat DTOs and `DefaultStudioChatTransport`
supporting loopback-validated Ollama `/api/chat` (omitting `format="json"` when
tools are active) and Gemini `google-genai` (with AFC disabled). Zero `google.adk`.
"""

from __future__ import annotations

import base64
import json
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AsyncExitStack
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

from src.adapters.agent_runtime._agy_cli_chat import (
    AgyCliUnavailableError,
    call_agy_cli_chat,
)
from src.adapters.agent_runtime._gemini_chat import call_gemini_chat
from src.adapters.agent_runtime._openai_compat_chat import call_openai_compat_chat
from src.adapters.gpu_resource_lock import GpuResourceLock
from src.adapters.ollama_transport import DEFAULT_OLLAMA_BASE_URL, OllamaJsonTransport
from src.studio.exceptions import ModelRoutingError, StudioError
from src.studio.model_routing import ModelEndpointSpec

_logger = logging.getLogger(__name__)
# Cap Ollama generation length and ensure at least 180s for multi-turn tool calls.
_DEFAULT_OLLAMA_NUM_PREDICT: int = 8192
_MIN_OLLAMA_CHAT_TIMEOUT_S: float = 180.0


# Normalized multi-turn stop reasons shared across providers and agent backends.
class StopReason(StrEnum):
    """Canonical stop reason normalized from Gemini or Ollama responses."""

    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    SAFETY = "safety"
    RECITATION = "recitation"
    MALFORMED_TOOL_CALL = "malformed_tool_call"
    UNKNOWN = "unknown"


# Provider-agnostic tool call payload emitted by multi-turn model turns.
@dataclass(frozen=True)
class ToolCallRequest:
    """Single tool invocation requested by an LLM turn."""

    call_id: str
    name: str
    arguments: dict[str, Any]


# JSON-Schema function declaration registered with Gemini or Ollama.
@dataclass(frozen=True)
class ToolDeclaration:
    """JSON-Schema tool declaration sent to a multi-turn provider."""

    name: str
    description: str
    parameters: dict[str, Any]


# Single message turn exchanged across system, user, assistant, and tool roles.
@dataclass(frozen=True)
class ChatMessage:
    """Framework-agnostic multi-turn chat message."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    images: tuple[bytes, ...] = ()
    tool_calls: tuple[ToolCallRequest, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None


# Normalized model response capturing text, parallel tool calls, and token usage.
@dataclass(frozen=True)
class ChatResponse:
    """Normalized multi-turn model turn output and token usage."""

    text: str
    tool_calls: tuple[ToolCallRequest, ...] = ()
    stop_reason: StopReason = StopReason.END_TURN
    input_tokens: int = 0
    output_tokens: int = 0
    raw_stop_reason: str = ""


# Protocol enabling ADK and non-ADK backends to share one transport implementation.
@runtime_checkable
class StudioChatTransport(Protocol):
    """Multi-turn chat completion seam shared across agent framework backends."""

    async def chat(
        self,
        *,
        endpoint: ModelEndpointSpec,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Execute one multi-turn chat completion against `endpoint`."""
        ...


# Serialize multi-turn messages into Ollama `/api/chat` wire dictionaries.
def _to_ollama_messages(messages: Sequence[ChatMessage]) -> list[dict[str, object]]:
    """Serialize `ChatMessage` sequence into Ollama `/api/chat` message dicts."""
    out: list[dict[str, object]] = []
    for msg in messages:
        row: dict[str, object] = {"role": msg.role, "content": msg.content}
        if msg.images:
            row["images"] = [base64.b64encode(img).decode("ascii") for img in msg.images]
        if msg.role == "assistant" and msg.tool_calls:
            # Strip leaked thinking/channel text while preserving call IDs for Ollama renderers.
            row["content"] = ""
            serialized_calls: list[dict[str, object]] = []
            for tc in msg.tool_calls:
                entry: dict[str, object] = {
                    "function": {"name": tc.name, "arguments": dict(tc.arguments)}
                }
                if tc.call_id:
                    entry["id"] = tc.call_id
                serialized_calls.append(entry)
            row["tool_calls"] = serialized_calls
        if msg.role == "tool":
            if msg.tool_name:
                row["tool_name"] = msg.tool_name
            if msg.tool_call_id:
                row["tool_call_id"] = msg.tool_call_id
        out.append(row)
    return out


# Parse Ollama `/api/chat` JSON payload and detect malformed tool calls fail-closed.
def _parse_ollama_chat_payload(data: Any) -> ChatResponse:
    """Parse Ollama `/api/chat` JSON payload into normalized `ChatResponse`."""
    if not isinstance(data, Mapping):
        raise StudioError("Ollama chat response must be a JSON object.")
    msg = data.get("message")
    if not isinstance(msg, Mapping):
        raise StudioError("Ollama chat response missing 'message' object.")
    text = str(msg.get("content") or "")
    raw_reason = str(data.get("done_reason") or "").strip().lower()
    in_tok = int(data.get("prompt_eval_count") or 0)
    out_tok = int(data.get("eval_count") or 0)

    raw_calls = msg.get("tool_calls") or []
    if not isinstance(raw_calls, list):
        return ChatResponse(
            text=text,
            stop_reason=StopReason.MALFORMED_TOOL_CALL,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason=raw_reason or "malformed_tool_calls",
        )

    calls: list[ToolCallRequest] = []
    for idx, item in enumerate(raw_calls):
        fn = item.get("function") if isinstance(item, Mapping) else None
        if not isinstance(fn, Mapping):
            return ChatResponse(
                text=text,
                stop_reason=StopReason.MALFORMED_TOOL_CALL,
                input_tokens=in_tok,
                output_tokens=out_tok,
                raw_stop_reason="malformed_tool_call",
            )
        name = str(fn.get("name") or "").strip()
        args = fn.get("arguments", {})
        # Surface malformed stringified tool arguments cleanly for model reflection.
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = None
        if not name or not isinstance(args, dict):
            return ChatResponse(
                text=text,
                stop_reason=StopReason.MALFORMED_TOOL_CALL,
                input_tokens=in_tok,
                output_tokens=out_tok,
                raw_stop_reason="malformed_tool_args",
            )
        cid = str(item.get("id") or f"call_{idx}_{uuid.uuid4().hex[:8]}")
        calls.append(ToolCallRequest(call_id=cid, name=name, arguments=dict(args)))

    # Normalize Ollama done_reason and parsed tool calls into StopReason.
    if raw_reason == "length":
        stop = StopReason.MAX_TOKENS
    elif calls:
        stop = StopReason.TOOL_USE
    elif raw_reason in ("stop", ""):
        stop = StopReason.END_TURN
    else:
        stop = StopReason.UNKNOWN
    return ChatResponse(
        text=text,
        tool_calls=tuple(calls),
        stop_reason=stop,
        input_tokens=in_tok,
        output_tokens=out_tok,
        raw_stop_reason=raw_reason,
    )


# Normalize Ollama base URLs consistently for endpoint tracking and requests.
def _normalize_ollama_url(base_url: str | None) -> str:
    """Normalize an Ollama base URL by applying default, stripping, and removing trailing slash."""
    return (base_url or DEFAULT_OLLAMA_BASE_URL).strip().rstrip("/")


# Production multi-turn transport routing dynamically by endpoint.provider.
class DefaultStudioChatTransport:
    """Multi-turn `StudioChatTransport` dispatching to Gemini, Ollama, or `openai_compat`."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        ollama_http_transport: httpx.AsyncBaseTransport | None = None,
        openai_api_key: str | None = None,
        openai_base_url: str | None = None,
        openai_http_transport: httpx.AsyncBaseTransport | None = None,
        openai_allowed_hosts: AbstractSet[str] | None = None,
        agy_bin: str | None = None,
        agy_subprocess_exec: Callable[..., Any] | None = None,
        gpu_lock: GpuResourceLock | None = None,
    ) -> None:
        """Configure optional Gemini, Ollama, and OpenAI-compatible transport overrides.

        Args:
            api_key: Optional explicit Gemini API key overriding environment variables.
            ollama_http_transport: Optional `httpx.AsyncBaseTransport` for Ollama tests.
            openai_api_key: Optional Bearer key override for `openai_compat` endpoints.
            openai_base_url: Optional URL override for `openai_compat` endpoints.
            openai_http_transport: Optional `httpx.AsyncBaseTransport` for `openai_compat` tests.
            openai_allowed_hosts: Optional extra HTTPS hostnames permitted for `openai_compat`.
        """
        self._api_key = api_key
        self._ollama_http_transport = ollama_http_transport
        self._openai_api_key = openai_api_key
        self._openai_base_url = openai_base_url
        self._openai_http_transport = openai_http_transport
        self._openai_allowed_hosts = openai_allowed_hosts
        self._agy_bin = agy_bin
        self._agy_subprocess_exec = agy_subprocess_exec
        # Track active (normalized_base_url, model_name) to flush VRAM on switches only.
        self._gpu_lock = gpu_lock
        self._last_ollama_target: tuple[str, str] | None = None

    async def _unload_ollama_model_unlocked(self, cleaned_model: str, norm_base_url: str) -> None:
        """Execute loopback Ollama unload assuming caller already holds `gpu_lock`."""
        # Clear cached target inside lock so concurrent switches never duplicate unloads.
        if self._last_ollama_target == (norm_base_url, cleaned_model):
            self._last_ollama_target = None
        unload_url = f"{norm_base_url}/api/generate"
        try:
            async with httpx.AsyncClient(
                transport=self._ollama_http_transport,
                timeout=10.0,
                follow_redirects=False,
            ) as client:
                resp = await client.post(
                    unload_url,
                    json={"model": cleaned_model, "keep_alive": 0},
                )
            if resp.status_code >= 400:
                _logger.warning(
                    "Ollama VRAM unload returned HTTP %d for %s",
                    resp.status_code,
                    cleaned_model,
                )
            else:
                _logger.debug("Unloaded Ollama model %s from %s", cleaned_model, norm_base_url)
        except httpx.HTTPError as err:
            # Never abort the pipeline if the model is already evicted or unload hiccups.
            _logger.warning("Ollama VRAM unload failed for %s: %s", cleaned_model, err)

    async def unload_ollama_model(
        self, model_name: str, *, base_url: str = DEFAULT_OLLAMA_BASE_URL
    ) -> None:
        """Evict a loaded Ollama model from VRAM via `POST /api/generate` with `keep_alive=0`.

        Args:
            model_name: Ollama model tag to unload; blank names are ignored.
            base_url: Loopback Ollama server URL hosting the model.

        Raises:
            UrlPolicyError: If `base_url` fails loopback SSRF validation.
        """
        cleaned_model = model_name.strip()
        if not cleaned_model:
            return
        norm_base_url = _normalize_ollama_url(base_url)
        # Validate loopback-only host policy before acquiring GPU lock or sending requests.
        OllamaJsonTransport(
            base_url=norm_base_url,
            timeout_seconds=10.0,
            transport=self._ollama_http_transport,
        )
        async with AsyncExitStack() as stack:
            if self._gpu_lock is not None:
                await stack.enter_async_context(self._gpu_lock.acquire_async("ollama_llm"))
            await self._unload_ollama_model_unlocked(cleaned_model, norm_base_url)

    async def flush_active_ollama_model(self) -> None:
        """Unload the most recently used loopback Ollama model if one is cached."""
        # Skip GPU lock acquisition completely on pure agy/Gemini runs with no active Ollama model.
        if self._last_ollama_target is None:
            return
        async with AsyncExitStack() as stack:
            if self._gpu_lock is not None:
                await stack.enter_async_context(self._gpu_lock.acquire_async("ollama_llm"))
            if self._last_ollama_target is not None:
                prev_url, prev_model = self._last_ollama_target
                await self._unload_ollama_model_unlocked(prev_model, prev_url)

    async def chat(
        self,
        *,
        endpoint: ModelEndpointSpec,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Dispatch a multi-turn completion to Gemini, Ollama, or `openai_compat`.

        Args:
            endpoint: Resolved `ModelEndpointSpec` specifying provider and model.
            messages: Ordered multi-turn `ChatMessage` sequence.
            tools: Optional tool declarations exposed to the model.
            json_mode: When True and `tools` is empty, request strict JSON formatting.
            think: Optional thinking flag (forced `False` on local Ollama when `True`;
                forwarded to Gemini when enabled).
            thinking_token_budget: Optional bounded thinking token budget (`0..8192`)
                applied only on cloud Gemini when `think=True`.

        Returns:
            Normalized `ChatResponse`.

        Raises:
            ModelRoutingError: If `endpoint.provider` is unsupported.
            UrlPolicyError: If an Ollama or `openai_compat` `base_url` fails validation.
            StudioError: If the provider call fails.
        """
        # Route strictly by endpoint provider; reject unknown providers fail-closed.
        if endpoint.provider == "gemini":
            return await call_gemini_chat(
                api_key=self._api_key,
                endpoint=endpoint,
                messages=messages,
                tools=tools,
                json_mode=json_mode,
                think=think,
                thinking_token_budget=thinking_token_budget,
            )
        if endpoint.provider == "ollama":
            return await self._call_ollama(endpoint, messages, tools, json_mode, think=think)
        if endpoint.provider == "openai_compat":
            return await call_openai_compat_chat(
                endpoint=endpoint,
                messages=messages,
                tools=tools,
                json_mode=json_mode,
                think=think,
                api_key=self._openai_api_key,
                base_url_override=self._openai_base_url,
                http_transport=self._openai_http_transport,
                allowed_remote_hosts=self._openai_allowed_hosts,
            )
        if endpoint.provider == "agy_cli":
            try:
                return await call_agy_cli_chat(
                    endpoint=endpoint,
                    messages=messages,
                    tools=tools,
                    json_mode=json_mode,
                    agy_bin=self._agy_bin,
                    subprocess_exec=self._agy_subprocess_exec,
                )
            except AgyCliUnavailableError as err:
                # Transparently degrade to single-hop fallback (e.g. local Ollama) when configured.
                if endpoint.fallback is None:
                    raise
                _logger.warning(
                    "agy_cli unavailable (%s); falling back to %s/%s",
                    err,
                    endpoint.fallback.provider,
                    endpoint.fallback.model_name,
                )
                return await self.chat(
                    endpoint=endpoint.fallback,
                    messages=messages,
                    tools=tools,
                    json_mode=json_mode,
                    think=think,
                    thinking_token_budget=thinking_token_budget,
                )
        raise ModelRoutingError(f"Unsupported Studio chat provider: {endpoint.provider!r}.")

    async def _call_ollama(
        self,
        endpoint: ModelEndpointSpec,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration],
        json_mode: bool,
        *,
        think: bool | None = None,
    ) -> ChatResponse:
        """Execute a loopback-validated Ollama `/api/chat` multi-turn call."""
        norm_base_url = _normalize_ollama_url(endpoint.base_url)
        timeout = max(float(endpoint.timeout_seconds), _MIN_OLLAMA_CHAT_TIMEOUT_S)
        # Validate NEW endpoint's loopback policy BEFORE checking/unloading previous model.
        OllamaJsonTransport(
            base_url=norm_base_url,
            timeout_seconds=timeout,
            transport=self._ollama_http_transport,
        )
        current_target = (norm_base_url, endpoint.model_name)
        options: dict[str, object] = {
            "temperature": endpoint.temperature,
            "num_predict": _DEFAULT_OLLAMA_NUM_PREDICT,
        }
        # Scale Ollama context window strictly when GPU-tier profile specifies num_ctx.
        if endpoint.num_ctx is not None:
            options["num_ctx"] = endpoint.num_ctx
        payload: dict[str, object] = {
            "model": endpoint.model_name,
            "messages": _to_ollama_messages(messages),
            "stream": False,
            "options": options,
        }
        # Omit format='json' whenever tools are active to preserve tool parsing.
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        elif json_mode:
            payload["format"] = "json"
        # Force think=False on local Ollama whenever think=True is requested (R1 guardrail).
        effective_think = False if think is True else think
        if think is True:
            _logger.debug("Forcing think=False on local Ollama endpoint %s", endpoint.model_name)
        if effective_think is not None:
            payload["think"] = effective_think
        elif not tools:
            payload["think"] = False

        chat_url = f"{norm_base_url}/api/chat"
        try:
            # Acquire GPU lock once around switch-unload + chat POST (zero self-deadlock).
            async with AsyncExitStack() as stack:
                if self._gpu_lock is not None:
                    await stack.enter_async_context(self._gpu_lock.acquire_async("ollama_llm"))
                if (
                    self._last_ollama_target is not None
                    and self._last_ollama_target != current_target
                ):
                    prev_url, prev_model = self._last_ollama_target
                    await self._unload_ollama_model_unlocked(prev_model, prev_url)
                self._last_ollama_target = current_target
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=self._ollama_http_transport,
                        timeout=timeout,
                        follow_redirects=False,
                    )
                )
                resp = await client.post(chat_url, json=payload)
                # Fall back once without think=false if Ollama model rejects HTTP 400.
                if resp.status_code == 400 and "think" in resp.text.lower():
                    _logger.info(
                        "Ollama model %s rejected think=false; retrying without think flag.",
                        endpoint.model_name,
                    )
                    resp = await client.post(
                        chat_url, json={k: v for k, v in payload.items() if k != "think"}
                    )
                # Map Ollama tool-call parse 500s to MALFORMED_TOOL_CALL for model reflection.
                if tools and resp.status_code == 500:
                    err_low = resp.text.lower()
                    if any(k in err_low for k in ("tool call", "invalid arguments", "unmarshal")):
                        _logger.warning("Ollama tool parse 500 for %s", endpoint.model_name)
                        return ChatResponse(
                            text="",
                            stop_reason=StopReason.MALFORMED_TOOL_CALL,
                            raw_stop_reason=f"ollama_tool_parse_500: {resp.text.strip()[:200]}",
                        )
                resp.raise_for_status()
                return _parse_ollama_chat_payload(resp.json())
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
            raise StudioError(
                f"Ollama chat call failed for {endpoint.model_name}: {type(err).__name__}: {err}"
            ) from err


__all__ = [
    "ChatMessage",
    "ChatResponse",
    "DefaultStudioChatTransport",
    "StopReason",
    "StudioChatTransport",
    "ToolCallRequest",
    "ToolDeclaration",
]
