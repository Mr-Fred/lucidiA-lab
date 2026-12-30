"""Dynamic Studio JSON & multimodal transport (`src.adapters.studio_json_transport`).

Routes Studio LLM and Vision Critic calls dynamically by `endpoint.provider`
(`"gemini"` via lazy `google.genai` with AFC disabled, or `"ollama"` via
loopback-validated `/api/chat` with optional base64 PNG images) and scrubs API
keys from all logged and raised errors.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

from src.adapters.gemini_triage_adapter import RawLlmResponse
from src.adapters.ollama_transport import DEFAULT_OLLAMA_BASE_URL, OllamaJsonTransport
from src.curation.content_normalizer import (
    fence_untrusted_content,
    filter_grounded_tech_terms,
    strip_related_sections,
)
from src.curation.locale_policy import LocaleFontProfile
from src.curation.synthesis_brief import SynthesisBrief
from src.studio import models as sm
from src.studio.exceptions import ModelRoutingError, StudioError
from src.studio.locale_pack import mask_preserved_terms
from src.studio.model_routing import ModelEndpointSpec

_logger = logging.getLogger(__name__)
# Pattern scrubbing `?key=...` and `api_key=...` query parameters from error strings.
_KEY_QUERY_RE = re.compile(r'(?i)(api[_-]?key|key)=([^\s&"\']+)')
# Cap local Ollama token generation so runaway JSON loops do not hit read timeouts.
_DEFAULT_OLLAMA_NUM_PREDICT: int = 4096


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


# Format Ollama HTTP, timeout, and payload errors without leaving blank trailing colons.
def _format_ollama_error(err: Exception, *, timeout_seconds: float) -> str:
    """Format an Ollama transport or envelope exception with explicit error type details.

    Args:
        err: Caught transport, HTTP status, or JSON parsing exception.
        timeout_seconds: Configured request timeout in seconds for timeout diagnostics.

    Returns:
        Non-empty diagnostic summary naming the exception type and status/timeout context.
    """
    detail = str(err).strip()
    if isinstance(err, httpx.TimeoutException):
        base = f"{type(err).__name__} after {timeout_seconds:.0f}s"
        return f"{base}: {detail}" if detail else base
    if isinstance(err, httpx.HTTPStatusError):
        body = err.response.text.strip()[:240]
        status_note = f"HTTP {err.response.status_code}"
        if body:
            return f"{status_note}: {body}"
        return f"{status_note}: {detail}" if detail else status_note
    return f"{type(err).__name__}: {detail}" if detail else type(err).__name__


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
        base_url = (endpoint.base_url or DEFAULT_OLLAMA_BASE_URL).strip()
        # Reuse OllamaJsonTransport loopback URL validation so non-loopback raises UrlPolicyError.
        OllamaJsonTransport(
            base_url=base_url,
            timeout_seconds=endpoint.timeout_seconds,
            transport=self._ollama_http_transport,
        )
        user_msg: dict[str, object] = {"role": "user", "content": user_prompt}
        if image_png_bytes is not None:
            user_msg["images"] = [base64.b64encode(image_png_bytes).decode("ascii")]

        # Disable Ollama thinking mode and bound num_predict so Stage C JSON does not stall.
        payload: dict[str, object] = {
            "model": endpoint.model_name,
            "messages": [{"role": "system", "content": system_instruction}, user_msg],
            "format": "json",
            "stream": False,
            "think": False,
            "options": {
                "temperature": endpoint.temperature,
                "num_predict": _DEFAULT_OLLAMA_NUM_PREDICT,
            },
        }
        chat_url = f"{base_url.rstrip('/')}/api/chat"
        try:
            async with httpx.AsyncClient(
                transport=self._ollama_http_transport,
                timeout=endpoint.timeout_seconds,
                follow_redirects=False,
            ) as client:
                resp = await client.post(chat_url, json=payload)
                # Fall back once without `think` for non-thinking Ollama models rejecting HTTP 400.
                if resp.status_code == 400 and "think" in resp.text.lower():
                    _logger.info(
                        "Ollama model %s rejected think=false; retrying without think flag.",
                        endpoint.model_name,
                    )
                    fallback = {k: v for k, v in payload.items() if k != "think"}
                    resp = await client.post(chat_url, json=fallback)
                resp.raise_for_status()
                return _parse_ollama_payload(resp.json())
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
            detail = _format_ollama_error(err, timeout_seconds=endpoint.timeout_seconds)
            prefix = (
                "Ollama multimodal call failed"
                if image_png_bytes is not None
                else "Ollama Studio call failed"
            )
            raise StudioError(f"{prefix} for {endpoint.model_name}: {detail}") from err


# Surface local masked excerpts for every X1000X token at the top of fenced article text.
def prepend_masked_token_excerpts(
    masked_article: str, masked_corpus: str, tokens: Sequence[str]
) -> str:
    """Prepend short context excerpts around each `X1000X` placeholder inside fenced text.

    Args:
        masked_article: Masked source markdown before `<untrusted_source_content>` fencing.
        masked_corpus: Combined masked article and beat intents used for token lookup.
        tokens: Ordered sequence of expected `X1000X` placeholder strings.

    Returns:
        Original `masked_article` prefixed with local context snippets for found tokens.
    """
    if not tokens:
        return masked_article
    flat = " ".join(masked_corpus.split())
    # Keep excerpts concise so small local models see every token before long body text.
    ex = [f"- {t}: {flat[max(0, i - 50) : i + 90]}" for t in tokens if (i := flat.find(t)) >= 0]
    hdr = "Masked placeholder excerpts:\n" + "\n".join(ex)
    return f"{hdr}\n\n{masked_article}" if ex else masked_article


# Build grounded user prompt and X1000X token map for `StudioLlmAdapter.localize_script`.
def build_localize_prompt(
    brief: SynthesisBrief, blueprint: sm.SceneBlueprint, fp: LocaleFontProfile
) -> tuple[str, dict[str, str], str]:
    """Assemble masked excerpts, beat summaries, fenced source, and recency checklist.

    Args:
        brief: Source `SynthesisBrief` carrying preserved terms and markdown body.
        blueprint: Storyboard blueprint defining beat IDs, string keys, and intents.
        fp: Canonical `LocaleFontProfile` for the target translation locale.

    Returns:
        Three-tuple `(user_prompt, token_map, tokens_json)` for translation validation.
    """
    sep = f"\n<<BEAT_SEP_{uuid.uuid4().hex}>>\n"
    # Clean related-post trailers & ground terms across article + intents without mutating brief.
    cleaned_md = strip_related_sections(brief.merged_source_markdown)
    src_text = sep.join([cleaned_md, *(b.visual_intent for b in blueprint.beats)])
    grounded_terms = filter_grounded_tech_terms(src_text, brief.preserved_tech_terms)
    # Mask preserved English CS terms across article + beat intents in a single pass.
    masked_all, token_map = mask_preserved_terms(src_text, grounded_terms)
    m_art, *m_ints = masked_all.split(sep)
    toks = sorted(token_map)
    body = prepend_masked_token_excerpts(m_art, masked_all.replace(sep, " "), toks)
    fenced = fence_untrusted_content(brief.brief_id, brief.primary_url, body)
    keys_json = json.dumps([k for b in blueprint.beats for k in b.string_keys])
    beats_id_json = json.dumps([b.beat_id for b in blueprint.beats])
    beats_summary = json.dumps(
        [
            {"beat_id": b.beat_id, "string_keys": list(b.string_keys), "visual_intent": i}
            for b, i in zip(blueprint.beats, m_ints, strict=True)
        ],
        ensure_ascii=False,
    )
    tokens_json = json.dumps(toks)
    # Place `tokens=` on its own line and append a post-fence recency checklist after `{fenced}`.
    prompt = (
        f"locale={fp.locale} direction={fp.direction} "
        f"content_archetype={brief.content_archetype.value}\ntokens={tokens_json}\n"
        f"string_keys={keys_json} beat_ids={beats_id_json}\nbeats={beats_summary}\n{fenced}\n"
        f"CHECKLIST: Call `verify_localized_pack` then `submit_localized_pack` for "
        f"locale={fp.locale} (do NOT print raw JSON text). Pass `title` (non-empty string), "
        f"`description` (non-empty string), `strings` (JSON array of "
        f'{{"key": "<string_key>", "text": "<on-screen string>"}} objects covering every key in '
        f"{keys_json}), and `narration_beats` (JSON array of "
        f'{{"beat_id": "<beat_id>", "text": "<plain spoken string>"}} objects covering every '
        f"beat_id in {beats_id_json}, never nested objects). Include EVERY "
        f"placeholder from {tokens_json} verbatim (exact uppercase X1000X spelling, never "
        "translated, guessed, or omitted, even when locale=en-US) in `narration_beats` or "
        "`strings`."
    )
    return prompt, token_map, tokens_json


# Enumerate missing keys, beats, and X1000X tokens in one retry diagnostic message.
def diagnose_localization_failure(
    raw_json: str,
    err: Exception,
    *,
    expected_keys: Sequence[str],
    expected_beats: Sequence[str],
    token_map: Mapping[str, str],
) -> str:
    """Summarize all missing keys, beats, and `X1000X` placeholders for translator retry.

    Args:
        raw_json: Raw JSON string returned by the translator transport.
        err: Caught Pydantic `ValidationError` or `SchemaValidationError`.
        expected_keys: Expected localization keys from `blueprint.beats`.
        expected_beats: Expected beat IDs from `blueprint.beats`.
        token_map: Mapping from opaque `X1000X` placeholder tokens to preserved terms.

    Returns:
        Concise single-line diagnostic enumerating all actionable omissions alongside `err`.
    """
    hints: list[str] = [str(err)]
    # Parse raw JSON opportunistically so missing keys, beats, and tokens appear together.
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return hints[0]
    if isinstance(parsed, dict):
        s_map, b_map = parsed.get("strings"), parsed.get("narration_beats")
        if isinstance(s_map, dict) and (mk := [k for k in expected_keys if k not in s_map]):
            hints.append(f"missing_string_keys={mk}")
        if isinstance(b_map, dict) and (mb := [b for b in expected_beats if b not in b_map]):
            hints.append(f"missing_beat_ids={mb}")
        if mt := [t for t in sorted(token_map) if t not in raw_json]:
            hints.append(f"missing_tokens={mt}")
    return " | ".join(hints)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DefaultStudioJsonTransport",
    "StudioJsonTransport",
    "build_localize_prompt",
    "diagnose_localization_failure",
    "prepend_masked_token_excerpts",
    "redact_secret",
]
