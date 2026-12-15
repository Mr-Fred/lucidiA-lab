"""Dynamic Studio JSON & multimodal transport (`src.adapters.studio_json_transport`).

Routes Studio LLM and Vision Critic calls dynamically by `endpoint.provider`
(`"gemini"` via lazy `google.genai` with AFC disabled, or `"ollama"` via
loopback-validated `/api/chat` with optional base64 PNG images) and scrubs API
keys from all logged and raised errors.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from typing import Any, Protocol, runtime_checkable

import httpx

from src.adapters.gemini_triage_adapter import RawLlmResponse
from src.adapters.ollama_transport import DEFAULT_OLLAMA_BASE_URL, OllamaJsonTransport
from src.studio.exceptions import ModelRoutingError, StudioError
from src.studio.model_routing import ModelEndpointSpec

_logger = logging.getLogger(__name__)
# Pattern scrubbing `?key=...` and `api_key=...` query parameters from error strings.
_KEY_QUERY_RE = re.compile(r'(?i)(api[_-]?key|key)=([^\s&"\']+)')


# Injectable async transport seam isolating Gemini SDK and Ollama HTTP calls.
@runtime_checkable
class StudioJsonTransport(Protocol):
    """Injectable async transport seam isolating Gemini SDK and Ollama HTTP calls."""

    async def generate(
        self,
        *,
        endpoint: ModelEndpointSpec,
        system_instruction: str,
        user_prompt: str,
        image_png_bytes: bytes | None = None,
    ) -> RawLlmResponse:
        """Execute a structured JSON completion with optional PNG image input.

        Args:
            endpoint: Resolved `ModelEndpointSpec` specifying provider and model.
            system_instruction: System prompt enforcing schema and IPI rules.
            user_prompt: User prompt text.
            image_png_bytes: Optional raw PNG bytes for multimodal Gate B vision calls.

        Returns:
            `RawLlmResponse` carrying JSON text and token usage counters.
        """
        ...


# Scrub exact API keys and query-string secrets from exception text before logging.
def redact_secret(message: str, secret: str) -> str:
    """Scrub API keys and query-string key parameters from error text.

    Args:
        message: Raw exception message string.
        secret: Active API key to mask if present.

    Returns:
        Sanitized message with credentials replaced by `[REDACTED]`.
    """
    # Replace exact key occurrences first, then mask URL query parameters.
    cleaned = message.replace(secret, "[REDACTED]") if secret else message
    return _KEY_QUERY_RE.sub(r"\1=[REDACTED]", cleaned)


# Validate Ollama `/api/chat` envelope types and non-boolean token metrics.
def _parse_ollama_payload(data: Any) -> RawLlmResponse:
    """Extract JSON content and token counters from an Ollama `/api/chat` payload.

    Args:
        data: Parsed JSON response object from Ollama.

    Returns:
        Validated `RawLlmResponse`.

    Raises:
        ValueError: If message content is missing/blank or token counts are invalid.
        TypeError: If payload types or boolean token counters are malformed.
    """
    if not isinstance(data, dict) or not isinstance(msg := data.get("message"), dict):
        raise TypeError("Ollama response must contain a JSON object with 'message'.")
    content = msg.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Ollama response message content must be a non-empty string.")
    raw_in, raw_out = data.get("prompt_eval_count"), data.get("eval_count")
    # Reject bools explicitly because `isinstance(True, int)` is True in Python.
    if isinstance(raw_in, bool) or isinstance(raw_out, bool):
        raise TypeError("Ollama token counters must not be boolean.")
    in_tok, out_tok = int(raw_in or 0), int(raw_out or 0)
    if in_tok < 0 or out_tok < 0:
        raise ValueError("Ollama token counters must be non-negative.")
    return RawLlmResponse(json_text=content, input_tokens=in_tok, output_tokens=out_tok)


# Production transport routing dynamically between Gemini SDK and loopback Ollama.
class DefaultStudioJsonTransport:
    """Production `StudioJsonTransport` routing dynamically to Gemini or loopback Ollama."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        ollama_http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Configure optional Gemini API key override and Ollama HTTP test transport.

        Args:
            api_key: Optional explicit Gemini API key overriding environment vars.
            ollama_http_transport: Optional `httpx.AsyncBaseTransport` for Ollama tests.
        """
        # Store optional overrides; real SDK/HTTP clients are opened per call.
        self._api_key = api_key
        self._ollama_http_transport = ollama_http_transport

    async def generate(
        self,
        *,
        endpoint: ModelEndpointSpec,
        system_instruction: str,
        user_prompt: str,
        image_png_bytes: bytes | None = None,
    ) -> RawLlmResponse:
        """Dispatch a structured JSON request to Gemini or loopback Ollama.

        Args:
            endpoint: Resolved `ModelEndpointSpec` dictating provider, model, timeout.
            system_instruction: System instruction enforcing schema and IPI isolation.
            user_prompt: Prompt text sent to the backend.
            image_png_bytes: Optional PNG bytes for multimodal Gate B critique.

        Returns:
            `RawLlmResponse` carrying raw JSON text and token counts.

        Raises:
            ModelRoutingError: If `endpoint.provider` is not `"gemini"` or `"ollama"`.
            UrlPolicyError: If an Ollama `base_url` violates loopback policy.
            StudioError: If credentials are missing or the backend RPC fails.
        """
        # Route strictly by `endpoint.provider` resolved by `ModelRoutingProfile`.
        if endpoint.provider == "gemini":
            return await self._call_gemini(
                endpoint, system_instruction, user_prompt, image_png_bytes
            )
        if endpoint.provider == "ollama":
            return await self._call_ollama(
                endpoint, system_instruction, user_prompt, image_png_bytes
            )
        raise ModelRoutingError(f"Unsupported Studio LLM provider: {endpoint.provider!r}.")

    async def _call_gemini(
        self,
        endpoint: ModelEndpointSpec,
        system_instruction: str,
        user_prompt: str,
        image_png_bytes: bytes | None,
    ) -> RawLlmResponse:
        """Execute a Gemini JSON RPC with AFC disabled and secret redaction.

        Args:
            endpoint: Gemini `ModelEndpointSpec`.
            system_instruction: System prompt instruction.
            user_prompt: User prompt payload.
            image_png_bytes: Optional PNG image bytes for Gate B critique.

        Returns:
            `RawLlmResponse` with JSON string and token counters.

        Raises:
            StudioError: If API key is absent, SDK fails, or response is empty.
        """
        env_key = os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
        key = (self._api_key or "").strip() or env_key.strip()
        if not key:
            raise StudioError("Missing GEMINI_API_KEY or GOOGLE_API_KEY environment variable.")
        # Lazy SDK import keeps lightweight Context A installs free of heavy imports.
        try:
            from google import genai
            from google.genai import types
        except ImportError as err:
            raise StudioError(f"google-genai package is unavailable: {err}") from err

        client = genai.Client(api_key=key)
        try:
            # Disable automatic function calling so untrusted inputs cannot invoke tools.
            afc_cls = getattr(types, "AutomaticFunctionCallingConfig", None)
            cfg_kw: dict[str, Any] = {
                "system_instruction": system_instruction,
                "response_mime_type": "application/json",
                "temperature": endpoint.temperature,
            }
            if afc_cls is not None:
                cfg_kw["automatic_function_calling"] = afc_cls(disable=True)
            cfg = types.GenerateContentConfig(**cfg_kw)
            # Attach inline PNG image bytes when running Zero-History Gate B critique.
            contents: Any = (
                [user_prompt, types.Part.from_bytes(data=image_png_bytes, mime_type="image/png")]
                if image_png_bytes is not None
                else user_prompt
            )
            resp = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=endpoint.model_name, contents=contents, config=cfg
                ),
                timeout=endpoint.timeout_seconds,
            )
        except TimeoutError as err:
            _logger.warning("Gemini Studio call timed out on model %s", endpoint.model_name)
            raise StudioError(f"Gemini Studio call timed out for {endpoint.model_name}.") from err
        except Exception as err:
            # Scrub secret tokens before emitting warning logs or raising StudioError.
            safe_err = redact_secret(str(err), key)
            _logger.warning("Gemini Studio call failed on %s: %s", endpoint.model_name, safe_err)
            raise StudioError(f"Gemini Studio call failed: {safe_err}") from err
        finally:
            # Always close the async SDK HTTP session regardless of RPC outcome.
            await client.aio.aclose()

        raw_text = resp.text if isinstance(resp.text, str) else ""
        if not raw_text.strip():
            raise StudioError(f"Gemini model {endpoint.model_name} returned empty response.")
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        return RawLlmResponse(json_text=raw_text, input_tokens=in_tok, output_tokens=out_tok)

    async def _call_ollama(
        self,
        endpoint: ModelEndpointSpec,
        system_instruction: str,
        user_prompt: str,
        image_png_bytes: bytes | None,
    ) -> RawLlmResponse:
        """Execute a loopback-validated Ollama `/api/chat` JSON or multimodal call.

        Args:
            endpoint: Loopback Ollama `ModelEndpointSpec`.
            system_instruction: System prompt instruction.
            user_prompt: User prompt payload.
            image_png_bytes: Optional PNG image bytes for multimodal Gate B critique.

        Returns:
            `RawLlmResponse` with JSON string and token counters.

        Raises:
            UrlPolicyError: If `endpoint.base_url` violates loopback-only policy.
            StudioError: If the Ollama HTTP call or JSON envelope fails.
        """
        base_url = endpoint.base_url or DEFAULT_OLLAMA_BASE_URL
        # Reuse OllamaJsonTransport loopback URL validation so non-loopback raises UrlPolicyError.
        text_transport = OllamaJsonTransport(
            base_url=base_url,
            timeout_seconds=endpoint.timeout_seconds,
            transport=self._ollama_http_transport,
        )
        if image_png_bytes is None:
            try:
                return await text_transport.generate_json(
                    model_name=endpoint.model_name,
                    system_instruction=system_instruction,
                    user_prompt=user_prompt,
                )
            except Exception as err:
                raise StudioError(f"Ollama Studio call failed: {err}") from err

        # Send multimodal PNG as base64 in Ollama `/api/chat` with redirects disabled.
        b64_png = base64.b64encode(image_png_bytes).decode("ascii")
        payload: dict[str, object] = {
            "model": endpoint.model_name,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_prompt, "images": [b64_png]},
            ],
            "format": "json",
            "stream": False,
            "options": {"temperature": endpoint.temperature},
        }
        try:
            async with httpx.AsyncClient(
                transport=self._ollama_http_transport,
                timeout=endpoint.timeout_seconds,
                follow_redirects=False,
            ) as client:
                resp = await client.post(f"{base_url.rstrip('/')}/api/chat", json=payload)
                resp.raise_for_status()
                return _parse_ollama_payload(resp.json())
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
            raise StudioError(f"Ollama multimodal call failed: {err}") from err


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DefaultStudioJsonTransport",
    "StudioJsonTransport",
    "redact_secret",
]
