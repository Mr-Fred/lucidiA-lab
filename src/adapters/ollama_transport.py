"""Ollama transport adapter for zero-dependency local JSON generation."""
from __future__ import annotations

import math
from urllib.parse import urlparse

import httpx

from src.adapters.gemini_triage_adapter import RawLlmResponse
from src.curation.exceptions import LlmError, UrlPolicyError

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"

class OllamaJsonTransport:
    """Loopback-only SSRF-safe HTTPX transport for Ollama JSON API."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Initialize the transport, validating the URL strictly.

        Args:
            base_url: The Ollama API base URL.
            timeout_seconds: Request timeout in seconds.
            transport: Optional mocked transport for testing.

        Raises:
            UrlPolicyError: If the URL violates loopback policies.
            ValueError: If the timeout is invalid.
        """
        parsed = urlparse(base_url.strip())
        if parsed.scheme != "http":
            raise UrlPolicyError("Only HTTP scheme is allowed")
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise UrlPolicyError("Only loopback hosts are allowed")
        if parsed.username or parsed.password:
            raise UrlPolicyError("Userinfo not allowed")
        if parsed.path not in {"", "/"}:
            raise UrlPolicyError("Path must be empty or root")
        if parsed.query or parsed.fragment:
            raise UrlPolicyError("Query and fragment not allowed")

        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0.0:
            raise ValueError("Timeout must be positive and finite")

        self._base_url = base_url.strip().rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse:
        """Generate a JSON response from Ollama.

        Args:
            model_name: The model to use.
            system_instruction: The system prompt.
            user_prompt: The user prompt.

        Returns:
            RawLlmResponse containing the generated text and token counts.

        Raises:
            LlmError: On any transport or API error.
        """
        url = f"{self._base_url}/api/chat"
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_prompt},
            ],
            "format": "json",
            "stream": False,
            "options": {"temperature": 0.1},
        }

        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()

                content = data["message"]["content"]
                if not content or not isinstance(content, str):
                    raise ValueError("Empty or invalid content")

                return RawLlmResponse(
                    json_text=content,
                    input_tokens=int(data.get("prompt_eval_count") or 0),
                    output_tokens=int(data.get("eval_count") or 0),
                )
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
            raise LlmError(f"Ollama API call failed for {model_name}: {err}") from err
