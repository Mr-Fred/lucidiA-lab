"""Ollama transport adapter for zero-dependency local JSON generation."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx


class UrlPolicyError(Exception):
    """Raised when the URL violates the loopback-only policy."""


class LlmError(Exception):
    """Base exception for transport failures."""


class RawLlmResponse:
    """Response structure matching Gemini's output."""

    def __init__(self, content: str, input_tokens: int, output_tokens: int):
        # Assign content
        self.content = content
        # Assign input tokens
        self.input_tokens = input_tokens
        # Assign output tokens
        self.output_tokens = output_tokens


class OllamaJsonTransport:
    """Loopback-only SSRF-safe HTTPX transport for Ollama JSON API."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        """Initialize the transport, validating the URL strictly.

        Args:
            base_url: The Ollama API base URL.
            timeout_seconds: Request timeout in seconds.
            transport: Optional mocked transport for testing.
        """
        parsed = urlparse(base_url)
        # Fail closed on non-HTTP
        if parsed.scheme != "http":
            raise UrlPolicyError("Only HTTP scheme is allowed")
        # Enforce loopback
        if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise UrlPolicyError("Only loopback hosts are allowed")
        # No credentials in URL
        if parsed.username or parsed.password:
            raise UrlPolicyError("Userinfo not allowed")

        self.base_url = base_url
        # Force follow_redirects=False for safety
        self.client = httpx.AsyncClient(
            transport=transport, timeout=timeout_seconds, follow_redirects=False
        )

    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse:
        """Generate a JSON response from Ollama."""
        url = f"{self.base_url}/api/chat"
        # Build payload with system and user messages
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
            # Make POST request
            resp = await self.client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            # Return mapped RawLlmResponse
            return RawLlmResponse(
                content=data["message"]["content"],
                input_tokens=data.get("prompt_eval_count", 0),
                output_tokens=data.get("eval_count", 0),
            )
        except Exception as e:
            # Wrap in LlmError
            raise LlmError("Ollama transport error: %s", e) from e
