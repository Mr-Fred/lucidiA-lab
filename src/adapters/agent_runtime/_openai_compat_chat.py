"""OpenAI-compatible multi-turn chat adapter (`_openai_compat_chat`).

Supports local loopback vLLM/SGLang servers (keyless optional) and allowlisted
HTTPS Hugging Face Inference Providers / Dedicated Endpoints with strict SSRF
URL validation, DNS IP rejection, Bearer secret redaction, and `StopReason`
normalization. Zero `google.adk` imports.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import posixpath
import re
import socket
import uuid
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from src.adapters.studio_json_transport import redact_secret
from src.curation.exceptions import UrlPolicyError
from src.curation.url_policy import _check_single_ip, _is_ip_literal
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec

if TYPE_CHECKING:
    from src.adapters.agent_runtime.transport import (
        ChatMessage,
        ChatResponse,
        ToolDeclaration,
    )

_logger = logging.getLogger(__name__)
DEFAULT_OPENAI_COMPAT_BASE_URL = "http://127.0.0.1:8000/v1"
# Default remote HTTPS allowlist for Hugging Face Inference Providers router endpoints.
DEFAULT_OPENAI_COMPAT_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"router.huggingface.co", "api-inference.huggingface.co"}
)
_HF_ENDPOINT_SUFFIX = ".endpoints.huggingface.cloud"
_ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f\\]")
_ENCODED_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s\"']+)")
_DEFAULT_MAX_TOKENS = 8192
_MIN_OPENAI_TIMEOUT_S = 180.0
_TOOL_PARSE_MARKERS = ("tool call", "function call", "invalid arguments", "unmarshal")


# Scrub both exact secret strings and Bearer header tokens before logging/raising.
def _scrub_auth(message: str, secret: str) -> str:
    """Redact `secret` and any `Bearer <token>` substring from error text."""
    cleaned = redact_secret(message, secret)
    return _BEARER_RE.sub(r"\1[REDACTED]", cleaned)


# Resolve non-loopback host IPs safely off the event loop via stdlib getaddrinfo.
def _default_dns_resolve(host: str) -> tuple[str, ...]:
    """Resolve `host` TCP/443 addresses into a deduplicated tuple of IP strings."""
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return tuple(dict.fromkeys(str(info[4][0]) for info in infos if info[4]))


# Validate loopback HTTP vs allowlisted HTTPS origin and optional DNS-resolved IPs.
def validate_openai_compat_base_url(
    base_url: str,
    *,
    allowed_remote_hosts: AbstractSet[str] | None = None,
    resolved_ips: Sequence[str] | None = None,
) -> tuple[str, bool]:
    """Validate an OpenAI-compatible base URL against strict SSRF policies.

    Args:
        base_url: Candidate base URL (loopback `http://` or allowlisted `https://`).
        allowed_remote_hosts: Optional extra HTTPS hostnames merged into the allowlist.
        resolved_ips: Optional DNS-resolved IPs checked fail-closed for remote hosts.

    Returns:
        Tuple `(normalized_base_url, is_loopback)` with any trailing slash stripped.

    Raises:
        UrlPolicyError: If the URL violates scheme, allowlist, traversal, port, or IP rules.
    """
    # Reject malformed URLs containing whitespace, control chars, or backslashes.
    cleaned = base_url.strip()
    if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned):
        raise UrlPolicyError(f"Invalid OpenAI-compat base_url: {base_url!r}")
    parsed = urlsplit(cleaned)
    # Parse port eagerly so invalid numeric ports fail closed as UrlPolicyError.
    try:
        port = parsed.port
    except ValueError as err:
        raise UrlPolicyError(f"Invalid port in base_url {base_url!r}: {err}") from err
    # Reject userinfo, query strings, fragments, and encoded traversal sequences.
    has_userinfo = bool(parsed.username or parsed.password or "@" in parsed.netloc)
    has_extra = bool(parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned)
    if has_userinfo or has_extra or _ENCODED_TRAVERSAL_RE.search(parsed.path):
        raise UrlPolicyError(f"Forbidden URL components in base_url {base_url!r}.")
    if ".." in parsed.path.split("/"):
        raise UrlPolicyError(f"Path traversal forbidden in base_url {base_url!r}.")

    # Reject missing or non-ASCII/trailing-dot hostnames before path normalization.
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or host.endswith(".") or not host.isascii():
        raise UrlPolicyError(f"Invalid hostname in base_url {base_url!r}.")
    collapsed = re.sub(r"/+", "/", parsed.path) if parsed.path else ""
    norm_path = posixpath.normpath(collapsed).rstrip("/") if collapsed else ""
    if norm_path == ".":
        norm_path = ""
    norm_netloc = f"[{host}]" if ":" in host else host
    if port is not None and not (scheme == "https" and port == 443):
        norm_netloc = f"{norm_netloc}:{port}"
    normalized = urlunsplit((scheme, norm_netloc, norm_path, "", "")).rstrip("/")

    # Case A: unencrypted HTTP strictly locked to local loopback origins.
    if scheme == "http":
        if host not in _ALLOWED_LOOPBACK_HOSTS:
            raise UrlPolicyError(
                f"http:// OpenAI-compat URLs are restricted to loopback, got {base_url!r}."
            )
        return normalized, True

    # Case B: HTTPS strictly allowlisted, port 443, non-IP hostname, optional DNS IP check.
    if scheme == "https":
        if port not in (None, 443):
            raise UrlPolicyError(f"Non-standard HTTPS port {port} forbidden in {base_url!r}.")
        if _is_ip_literal(host):
            raise UrlPolicyError(f"Literal IP HTTPS host forbidden: {host!r}.")
        extra_hosts = {h.strip().lower() for h in (allowed_remote_hosts or ()) if h.strip()}
        allowlist = DEFAULT_OPENAI_COMPAT_ALLOWED_HOSTS | extra_hosts
        hf_prefix = (
            host.removesuffix(_HF_ENDPOINT_SUFFIX) if host.endswith(_HF_ENDPOINT_SUFFIX) else ""
        )
        is_hf_dedicated = bool(
            hf_prefix
            and not hf_prefix.startswith(".")
            and not hf_prefix.endswith(".")
            and ".." not in hf_prefix
        )
        # Reject unallowlisted remote hosts and non-global DNS-resolved IP addresses.
        if host not in allowlist and not is_hf_dedicated:
            raise UrlPolicyError(f"Remote OpenAI-compat host {host!r} is not allowlisted.")
        if resolved_ips is not None:
            if not resolved_ips:
                raise UrlPolicyError(f"Missing DNS resolved IPs for remote host {host!r}.")
            for ip_str in resolved_ips:
                _check_single_ip(ip_str)
        return normalized, False

    raise UrlPolicyError(f"Unsupported scheme {scheme!r} for OpenAI-compat base_url.")


# Serialize framework-agnostic ChatMessage turns into OpenAI chat completions payloads.
def _to_openai_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    """Convert `ChatMessage` sequence into OpenAI `/chat/completions` message dicts."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user" and msg.images:
            # Encode inline PNG bytes as OpenAI vision `image_url` data URIs.
            parts: list[dict[str, Any]] = []
            if msg.content:
                parts.append({"type": "text", "text": msg.content})
            for img in msg.images:
                b64 = base64.b64encode(img).decode("ascii")
                parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                )
            out.append({"role": "user", "content": parts})
        elif msg.role == "assistant" and msg.tool_calls:
            # Serialize parallel assistant tool invocations as JSON argument strings.
            out.append(
                {
                    "role": "assistant",
                    "content": msg.content or None,
                    "tool_calls": [
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(
                                    dict(tc.arguments), ensure_ascii=False, sort_keys=True
                                ),
                            },
                        }
                        for tc in msg.tool_calls
                    ],
                }
            )
        elif msg.role == "tool":
            row: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": msg.tool_call_id or "",
                "content": msg.content,
            }
            if msg.tool_name:
                row["name"] = msg.tool_name
            out.append(row)
        else:
            out.append({"role": msg.role, "content": msg.content})
    return out


# Validate and normalize non-boolean token counter fields from OpenAI usage payloads.
def _read_token_count(usage: Mapping[str, Any], key: str) -> int:
    """Return non-negative integer usage counter or raise `StudioError` on bool values."""
    raw = usage.get(key)
    if isinstance(raw, bool):
        raise StudioError(f"OpenAI-compat usage.{key} must not be a boolean.")
    val = int(raw or 0)
    return max(0, val)


# Parse OpenAI `/chat/completions` JSON payload into normalized ChatResponse.
def _parse_openai_compat_payload(data: Any) -> ChatResponse:
    """Parse OpenAI-compatible JSON completion response into `ChatResponse`."""
    from src.adapters.agent_runtime.transport import ChatResponse, StopReason, ToolCallRequest

    if not isinstance(data, Mapping):
        raise StudioError("OpenAI-compat response must be a JSON object.")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise StudioError("OpenAI-compat response missing non-empty 'choices' array.")
    choice = choices[0]
    msg = choice.get("message")
    if not isinstance(msg, Mapping):
        raise StudioError("OpenAI-compat choice missing 'message' object.")

    raw_usage = data.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    in_tok = _read_token_count(usage, "prompt_tokens")
    out_tok = _read_token_count(usage, "completion_tokens")
    raw_reason = str(choice.get("finish_reason") or "").strip().lower()

    # Extract text from str, None, or structured content block arrays.
    raw_content = msg.get("content")
    if raw_content is None:
        text = ""
    elif isinstance(raw_content, str):
        text = raw_content
    elif isinstance(raw_content, list):
        text = "".join(
            str(b.get("text") or "")
            for b in raw_content
            if isinstance(b, Mapping) and b.get("type") == "text"
        )
    else:
        text = str(raw_content)

    # Parse tool calls strictly, returning MALFORMED_TOOL_CALL on broken JSON arguments.
    raw_calls = msg.get("tool_calls")
    if raw_calls is not None and not isinstance(raw_calls, list):
        return ChatResponse(
            text=text,
            stop_reason=StopReason.MALFORMED_TOOL_CALL,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason=raw_reason or "malformed_tool_calls",
        )
    calls: list[ToolCallRequest] = []
    for idx, item in enumerate(raw_calls or ()):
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
        raw_args = fn.get("arguments", {})
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = None
        else:
            args = raw_args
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

    # Map OpenAI finish_reason strings onto canonical StopReason values.
    if raw_reason == "length":
        stop = StopReason.MAX_TOKENS
    elif raw_reason == "content_filter":
        stop = StopReason.SAFETY
    elif raw_reason in ("tool_calls", "function_call"):
        stop = StopReason.TOOL_USE if calls else StopReason.MALFORMED_TOOL_CALL
    elif raw_reason in ("stop", ""):
        stop = StopReason.TOOL_USE if calls else StopReason.END_TURN
    else:
        stop = StopReason.TOOL_USE if calls else StopReason.UNKNOWN
    return ChatResponse(
        text=text,
        tool_calls=tuple(calls),
        stop_reason=stop,
        input_tokens=in_tok,
        output_tokens=out_tok,
        raw_stop_reason=raw_reason,
    )


# Resolve API key for remote Hugging Face / OpenAI-compatible hosts or optional local keys.
def _resolve_api_key(explicit: str | None, *, is_loopback: bool) -> str:
    """Resolve Bearer API key from override or env, failing closed for remote endpoints."""
    key = (explicit or "").strip() or os.environ.get("OPENAI_API_KEY", "").strip()
    if not key and not is_loopback:
        key = (
            os.environ.get("HF_TOKEN", "").strip()
            or os.environ.get("HUGGINGFACE_HUB_TOKEN", "").strip()
        )
    if not key and not is_loopback:
        raise StudioError(
            "Missing API key for remote openai_compat endpoint "
            "(set OPENAI_API_KEY, HF_TOKEN, or HUGGINGFACE_HUB_TOKEN)."
        )
    return key


# Execute one multi-turn OpenAI-compatible `/chat/completions` request safely.
async def call_openai_compat_chat(
    *,
    endpoint: ModelEndpointSpec,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolDeclaration] = (),
    json_mode: bool = False,
    think: bool | None = None,
    api_key: str | None = None,
    base_url_override: str | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    allowed_remote_hosts: AbstractSet[str] | None = None,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
) -> ChatResponse:
    """Invoke an OpenAI-compatible `/chat/completions` server and return `ChatResponse`.

    Args:
        endpoint: Resolved `ModelEndpointSpec` (`provider="openai_compat"`).
        messages: Ordered multi-turn `ChatMessage` sequence.
        tools: Optional tool declarations exposed to the model.
        json_mode: When True and `tools` is empty, request JSON object output.
        think: Optional thinking toggle (`False` sends `enable_thinking=False` on loopback).
        api_key: Optional explicit Bearer key override.
        base_url_override: Optional CLI/runtime URL override for `endpoint.base_url`.
        http_transport: Optional `httpx.AsyncBaseTransport` for hermetic testing.
        allowed_remote_hosts: Optional extra HTTPS hostnames permitted remotely.
        dns_resolver: Optional injectable host->IPs callable for SSRF tests.

    Returns:
        Normalized `ChatResponse`.

    Raises:
        UrlPolicyError: If URL or resolved IPs violate SSRF policies.
        StudioError: If credentials are missing or the HTTP/payload step fails.
    """
    from src.adapters.agent_runtime.transport import ChatResponse, StopReason

    raw_url = (base_url_override or endpoint.base_url or DEFAULT_OPENAI_COMPAT_BASE_URL).strip()
    norm_url, is_loopback = validate_openai_compat_base_url(
        raw_url, allowed_remote_hosts=allowed_remote_hosts
    )
    # Prevent $0 local profiles from bypassing MonthlyBudgetGuard via remote URL overrides.
    if endpoint.zero_cost_local and not is_loopback:
        raise UrlPolicyError(
            f"zero_cost_local endpoint {endpoint.model_name!r} cannot target remote host "
            f"{norm_url!r}; use a paid remote profile (e.g. 'hf_inference_v1') so "
            "MonthlyBudgetGuard is enforced."
        )
    # Resolve and verify DNS IPs for remote HTTPS hosts (skip live DNS when mocked).
    if not is_loopback and (dns_resolver is not None or http_transport is None):
        host = (urlsplit(norm_url).hostname or "").lower()
        try:
            ips = (
                tuple(dns_resolver(host))
                if dns_resolver is not None
                else await asyncio.to_thread(_default_dns_resolve, host)
            )
        except OSError as err:
            raise UrlPolicyError(
                f"DNS lookup failed for OpenAI-compat host {host!r}: {err}"
            ) from err
        norm_url, is_loopback = validate_openai_compat_base_url(
            norm_url, allowed_remote_hosts=allowed_remote_hosts, resolved_ips=ips
        )

    key = _resolve_api_key(api_key, is_loopback=is_loopback)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    timeout = (
        max(float(endpoint.timeout_seconds), _MIN_OPENAI_TIMEOUT_S)
        if is_loopback
        else float(endpoint.timeout_seconds)
    )
    payload: dict[str, Any] = {
        "model": endpoint.model_name,
        "messages": _to_openai_messages(messages),
        "temperature": endpoint.temperature,
        "max_tokens": _DEFAULT_MAX_TOKENS,
        "stream": False,
    }
    # Never mix response_format with active tool schemas on OpenAI-compatible servers.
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
        payload["tool_choice"] = "auto"
    elif json_mode:
        payload["response_format"] = {"type": "json_object"}
    # Pass vLLM/SGLang non-thinking chat template kwarg only on local loopback endpoints.
    if think is False and is_loopback:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    chat_url = (
        norm_url if norm_url.endswith("/chat/completions") else f"{norm_url}/chat/completions"
    )
    try:
        async with httpx.AsyncClient(
            transport=http_transport, timeout=timeout, follow_redirects=False
        ) as client:
            resp = await client.post(chat_url, json=payload, headers=headers)
            err_low = resp.text.lower()
            if (
                "chat_template_kwargs" in payload
                and resp.status_code in (400, 422)
                and ("chat_template_kwargs" in err_low or "enable_thinking" in err_low)
            ):
                _logger.info(
                    "OpenAI-compat model %s rejected chat_template_kwargs; retrying without it.",
                    endpoint.model_name,
                )
                retry_payload = {k: v for k, v in payload.items() if k != "chat_template_kwargs"}
                resp = await client.post(chat_url, json=retry_payload, headers=headers)
                err_low = resp.text.lower()
            # Map tool-parse 400/500 errors to MALFORMED_TOOL_CALL for model reflection.
            if (
                tools
                and resp.status_code in (400, 500)
                and any(m in err_low for m in _TOOL_PARSE_MARKERS)
            ):
                _logger.warning(
                    "OpenAI-compat tool parse HTTP %d for %s", resp.status_code, endpoint.model_name
                )
                # Scrub any echoed Bearer tokens before storing the retry diagnostic.
                snippet = _scrub_auth(resp.text.strip(), key)[:200]
                return ChatResponse(
                    text="",
                    stop_reason=StopReason.MALFORMED_TOOL_CALL,
                    raw_stop_reason=f"openai_tool_parse_{resp.status_code}: {snippet}",
                )
            # Fail closed with UrlPolicyError on any 3xx redirect without leaking Location targets.
            if 300 <= resp.status_code < 400:
                raise UrlPolicyError(
                    f"HTTP redirect ({resp.status_code}) forbidden for OpenAI-compat endpoint."
                )
            resp.raise_for_status()
            return _parse_openai_compat_payload(resp.json())
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
        safe = _scrub_auth(f"{type(err).__name__}: {err}", key)
        _logger.warning("OpenAI-compat chat call failed for %s: %s", endpoint.model_name, safe)
        raise StudioError(
            f"OpenAI-compat chat call failed for {endpoint.model_name}: {safe}"
        ) from err


__all__ = [
    "DEFAULT_OPENAI_COMPAT_ALLOWED_HOSTS",
    "DEFAULT_OPENAI_COMPAT_BASE_URL",
    "call_openai_compat_chat",
    "validate_openai_compat_base_url",
]
