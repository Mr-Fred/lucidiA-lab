"""Local loopback Ollama JSON transport satisfying `GeminiJsonTransport`.

Restricts outbound requests strictly to unauthenticated `http://` loopback URLs
(`127.0.0.1`, `localhost`, `::1`) without redirects and enforces per-call
`httpx.AsyncClient` lifetimes for zero-leak async execution.
"""

from __future__ import annotations

import math
from contextlib import AsyncExitStack
from urllib.parse import urlparse

import httpx

from src.adapters.gemini_triage_adapter import RawLlmResponse
from src.adapters.gpu_resource_lock import GpuResourceLock
from src.curation.exceptions import LlmError, UrlPolicyError

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
# Only loopback addresses are permitted; prevents SSRF to LAN or cloud metadata hosts.
_ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_OLLAMA_BASE_URL",
    "OllamaJsonTransport",
    "probe_ollama_health",
    "validate_loopback_base_url",
]


def validate_loopback_base_url(base_url: str, *, label: str = "Ollama") -> str:
    """Validate that `base_url` is a clean HTTP loopback origin and strip trailing slash.

    Args:
        base_url: Candidate loopback base URL supplied by CLI or caller.
        label: Human-readable service name included in validation errors.

    Returns:
        Normalized base URL string without a trailing `/`.

    Raises:
        UrlPolicyError: If the URL is non-HTTP, non-loopback, contains credentials,
            or includes non-root path, params, query, fragment, or invalid port.
    """
    cleaned = base_url.strip()
    parsed = urlparse(cleaned)
    # Force port parsing now so invalid numeric ports fail closed as UrlPolicyError.
    try:
        _ = parsed.port
    except ValueError as err:
        raise UrlPolicyError(f"Invalid {label} port in URL {base_url!r}: {err}") from err
    # Reject empty/malformed userinfo (`http://@localhost`), query (`?`), or fragment (`#`).
    has_userinfo = bool(parsed.username or parsed.password or "@" in parsed.netloc)
    has_extra_parts = bool(
        parsed.params or parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned
    )
    # Enforce unencrypted local loopback only; external/TLS/path origins belong to FetcherPort.
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _ALLOWED_LOOPBACK_HOSTS
        or has_userinfo
        or parsed.path not in {"", "/"}
        or has_extra_parts
    ):
        raise UrlPolicyError(
            f"{label} base_url must be a clean http:// loopback origin, got {base_url!r}."
        )
    # Strip any single trailing root slash so callers can append API routes cleanly.
    return cleaned.rstrip("/")


# Backward-compatible private alias used by existing hermetic tests.
_validate_loopback_base_url = validate_loopback_base_url


async def probe_ollama_health(
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    *,
    timeout_seconds: float = 1.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Probe a local loopback Ollama daemon via `GET /api/tags` (`timeout=1.0s`).

    Args:
        base_url: Loopback HTTP origin for the local Ollama daemon.
        timeout_seconds: Positive finite request timeout in seconds.
        transport: Optional `httpx.AsyncBaseTransport` override for hermetic testing.

    Returns:
        True when `/api/tags` responds with HTTP 200, else False on network/non-200 failure.

    Raises:
        UrlPolicyError: Fail-closed when `base_url` is non-loopback or malformed.
        ValueError: If `timeout_seconds` is boolean, non-finite, or `<= 0.0`.
    """
    # Validate loopback policy before opening any HTTP client; never swallow SSRF errors.
    origin = validate_loopback_base_url(base_url, label="Ollama")
    if (
        isinstance(timeout_seconds, bool)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0.0
    ):
        raise ValueError("timeout_seconds must be finite and > 0.0.")
    try:
        # Disable redirects to guarantee probes never bounce off loopback.
        async with httpx.AsyncClient(
            transport=transport,
            timeout=timeout_seconds,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"{origin}/api/tags")
            return resp.status_code == 200
    except (httpx.HTTPError, OSError, TimeoutError):
        return False


class OllamaJsonTransport:
    """Async JSON transport targeting a local loopback Ollama `/api/chat` server."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        gpu_lock: GpuResourceLock | None = None,
    ) -> None:
        """Validate loopback policy and store transport configuration without opening sockets.

        Args:
            base_url: Loopback HTTP origin for the local Ollama daemon.
            timeout_seconds: Per-RPC timeout in seconds (must be finite and `> 0.0`).
            transport: Optional `httpx.AsyncBaseTransport` override for hermetic testing.

        Raises:
            UrlPolicyError: If `base_url` violates strict HTTP loopback rules.
            ValueError: If `timeout_seconds` is non-finite, boolean, or `<= 0.0`.
        """
        self._base_url = validate_loopback_base_url(base_url, label="Ollama")
        # Reject booleans (int subclass) and NaN/Inf/non-positive timeouts up front.
        if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds):
            raise ValueError("timeout_seconds must be finite and > 0.0.")
        if timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be finite and > 0.0.")
        self._timeout_seconds = timeout_seconds
        # Keep only the transport config here; open/close AsyncClient per generate_json call.
        self._transport = transport
        self._gpu_lock = gpu_lock

    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse:
        """Execute a structured JSON chat completion against the local Ollama server.

        Args:
            model_name: Local Ollama model tag (e.g., `gemma4`).
            system_instruction: Rubric and IPI isolation instructions.
            user_prompt: Prompt containing `<untrusted_source_content>` fenced blocks.

        Returns:
            `RawLlmResponse` containing non-empty JSON text and token usage counts.

        Raises:
            LlmError: If the HTTP request fails, returns non-2xx, or emits invalid JSON.
        """
        # Request deterministic JSON output with streaming disabled for single-shot schema parsing.
        payload: dict[str, object] = {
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
            # Serialize local Ollama GPU inference against FLUX/Chatterbox when gpu_lock is wired.
            async with AsyncExitStack() as stack:
                if self._gpu_lock is not None:
                    await stack.enter_async_context(self._gpu_lock.acquire_async("ollama_llm"))
                # Open a fresh per-call client with redirects disabled to keep loopback closed.
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=self._transport,
                        timeout=self._timeout_seconds,
                        follow_redirects=False,
                    )
                )
                resp = await client.post(f"{self._base_url}/api/chat", json=payload)
                resp.raise_for_status()
                data = resp.json()
            # Validate expected Ollama `/api/chat` envelope structure before reading content.
            if not isinstance(data, dict):
                raise TypeError("Ollama response payload must be a JSON object.")
            message = data.get("message")
            if not isinstance(message, dict):
                raise TypeError("Ollama response missing 'message' object.")
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Ollama response message content must be a non-empty string.")
            # Guard against bool values (subclass of int) or negative token metrics.
            raw_in = data.get("prompt_eval_count")
            raw_out = data.get("eval_count")
            if isinstance(raw_in, bool) or isinstance(raw_out, bool):
                raise TypeError("Ollama token counters must not be boolean.")
            in_tok = int(raw_in or 0)
            out_tok = int(raw_out or 0)
            if in_tok < 0 or out_tok < 0:
                raise ValueError("Ollama token counters must be non-negative.")
            return RawLlmResponse(json_text=content, input_tokens=in_tok, output_tokens=out_tok)
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
            # Wrap transport, HTTP status, and payload errors in Lucidia's domain LlmError.
            raise LlmError(f"Ollama API call failed for {model_name}: {err}") from err
