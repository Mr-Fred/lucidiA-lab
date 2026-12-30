"""Zero-cost headless `agy` CLI triage transport and Context A backend auto-resolver.

Satisfies `GeminiJsonTransport` by delegating subprocess execution, ephemeral
`TemporaryDirectory` isolation, `--disable-slash-commands`, strict `--json-schema`
enforcement, token redaction, and POSIX process-group reaping to
`src.adapters.agent_runtime._agy_cli_chat.call_agy_cli_chat`.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
from collections.abc import Callable
from typing import Any, Literal

from src.adapters.agent_runtime._agy_cli_chat import (
    AgyCliUnavailableError,
    call_agy_cli_chat,
    resolve_agy_bin,
)
from src.adapters.agent_runtime.transport import ChatMessage
from src.adapters.gemini_triage_adapter import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_OLLAMA_MODEL,
    BudgetGuardProtocol,
    GeminiBatchTriageAdapter,
    RawLlmResponse,
)
from src.adapters.ollama_transport import (
    OllamaJsonTransport,
    probe_ollama_health,
    validate_loopback_base_url,
)
from src.curation.content_models import ContentArchetype
from src.curation.exceptions import LlmError
from src.ports.llm_port import BatchTriageLlmPort
from src.ports.storage_port import StoragePort
from src.studio.model_routing import ModelEndpointSpec, ModelTier

_logger = logging.getLogger(__name__)
# Default zero-cost Google One model for Context A batch editorial triage.
DEFAULT_AGY_TRIAGE_MODEL = "gemini-4-carbon-low"
# Stay strictly below Linux 128 KiB MAX_ARG_STRLEN when passing `-p <prompt>` on argv.
_MAX_AGY_PROMPT_BYTES = 100_000
# Strict JSON Schema mirroring `src.curation.triage_scoring.parse_llm_triage_batch()`.
_AXIS: dict[str, Any] = {"type": "integer", "minimum": 0, "maximum": 100}
_SCORE_KEYS = (
    "conceptual_depth",
    "visual_explainability",
    "learner_relevance",
    "language_gap",
    "hook_strength",
)
TRIAGE_BATCH_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "item_id": {"type": "string", "minLength": 1},
                    "scores": {
                        "type": "object",
                        "properties": {k: _AXIS for k in _SCORE_KEYS},
                        "required": list(_SCORE_KEYS),
                        "additionalProperties": False,
                    },
                    "learner_angles_by_locale": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "rationale": {"type": "string", "minLength": 1},
                    "content_archetype": {
                        "type": "string",
                        "enum": [a.value for a in ContentArchetype],
                    },
                },
                "required": [
                    "item_id",
                    "scores",
                    "learner_angles_by_locale",
                    "rationale",
                    "content_archetype",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


# Transport adapter bridging Context A GeminiJsonTransport to headless `agy` CLI.
class AgyJsonTransport:
    """Zero-cost `agy` CLI JSON transport satisfying `GeminiJsonTransport`."""

    def __init__(
        self,
        *,
        agy_bin: str | None = None,
        timeout_seconds: float = 120.0,
        subprocess_exec: Callable[..., Any] | None = None,
    ) -> None:
        """Store `agy` CLI transport config without spawning subprocesses.

        Args:
            agy_bin: Optional explicit executable path override.
            timeout_seconds: Positive finite per-RPC timeout in seconds.
            subprocess_exec: Optional async subprocess factory for hermetic tests.

        Raises:
            ValueError: If `timeout_seconds` is boolean, non-finite, or `<= 0.0`.
        """
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0.0
        ):
            raise ValueError("timeout_seconds must be finite and > 0.0.")
        self._agy_bin = agy_bin
        self._timeout_seconds = float(timeout_seconds)
        self._subprocess_exec = subprocess_exec

    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse:
        """Invoke headless `agy` CLI with strict triage JSON Schema inside a temp cwd.

        Args:
            model_name: Target `agy` model identifier.
            system_instruction: Triage rubric and IPI isolation prompt.
            user_prompt: Prompt containing `<untrusted_source_content>` fenced blocks.

        Returns:
            `RawLlmResponse` carrying strict JSON text and non-negative token counts.

        Raises:
            LlmError: If prompt bytes exceed argv cap, `agy` fails/times out, or output is blank.
        """
        resolved_model = model_name.strip() or DEFAULT_AGY_TRIAGE_MODEL
        # Fail closed before exec if serialized prompt bytes would risk Linux MAX_ARG_STRLEN.
        prompt_bytes = len(system_instruction.encode("utf-8")) + len(user_prompt.encode("utf-8"))
        if prompt_bytes > _MAX_AGY_PROMPT_BYTES:
            raise LlmError(
                f"Triage prompt size ({prompt_bytes} bytes) exceeds safe agy argv limit "
                f"({_MAX_AGY_PROMPT_BYTES} bytes); reduce --batch-size."
            )
        # Bind a zero-cost LITE_FAST endpoint matching Stage-1 batch triage routing.
        endpoint = ModelEndpointSpec(
            provider="agy_cli",
            model_name=resolved_model,
            tier=ModelTier.LITE_FAST,
            zero_cost_local=True,
            timeout_seconds=self._timeout_seconds,
        )
        # Preserve system instructions and IPI-fenced article blocks intact as ordered messages.
        messages = (
            ChatMessage(role="system", content=system_instruction),
            ChatMessage(role="user", content=user_prompt),
        )
        # Delegate subprocess isolation, schema staging, redaction, and reaping to _agy_cli_chat.
        try:
            chat_resp = await call_agy_cli_chat(
                endpoint=endpoint,
                messages=messages,
                json_mode=True,
                json_schema=TRIAGE_BATCH_JSON_SCHEMA,
                agy_bin=self._agy_bin,
                subprocess_exec=self._subprocess_exec,
            )
        except AgyCliUnavailableError as err:
            raise LlmError(f"agy CLI triage call failed for {resolved_model}: {err}") from err
        # Reject empty responses fail-closed before handing off to Pydantic schema parsing.
        json_text = chat_resp.text.strip()
        if not json_text:
            raise LlmError(f"agy CLI returned empty JSON payload for {resolved_model}.")
        return RawLlmResponse(
            json_text=json_text,
            input_tokens=chat_resp.input_tokens,
            output_tokens=chat_resp.output_tokens,
        )


# Non-throwing availability check used by Context A auto backend resolution.
def is_agy_available(*, agy_bin: str | None = None) -> bool:
    """Return True when `resolve_agy_bin()` locates a runnable `agy` executable."""
    try:
        resolve_agy_bin(agy_bin)
        return True
    except AgyCliUnavailableError:
        return False


# Pure deterministic backend selector keeping CLI routing 100% unit-testable.
def resolve_triage_backend(
    requested: str,
    *,
    agy_available: bool,
    ollama_reachable: bool,
    gemini_key_present: bool,
) -> Literal["agy", "ollama", "gemini"]:
    """Resolve Context A triage backend deterministically from availability flags.

    Args:
        requested: Requested CLI backend (`"auto"`, `"agy"`, `"ollama"`, or `"gemini"`).
        agy_available: Whether `resolve_agy_bin()` found a runnable `agy` binary.
        ollama_reachable: Whether `--ollama-url` answered HTTP 200 on `GET /api/tags`.
        gemini_key_present: Whether `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) is set.

    Returns:
        Concrete triage backend identifier (`"agy"`, `"ollama"`, or `"gemini"`).

    Raises:
        LlmError: If `requested` is unknown or required backend prerequisites are absent.
    """
    # Normalize user input once before honoring explicit overrides or auto precedence.
    mode = requested.strip().lower()
    if mode == "agy":
        if not agy_available:
            raise LlmError(
                "Requested --llm-backend agy, but no runnable `agy` binary was found on "
                "PATH or AGY_BIN. Install/login `agy` or pass --llm-backend ollama|gemini."
            )
        return "agy"
    if mode == "ollama":
        if not ollama_reachable:
            raise LlmError(
                "Requested --llm-backend ollama, but the local Ollama server was not "
                "reachable at /api/tags. Start Ollama or pass --llm-backend agy|gemini."
            )
        return "ollama"
    if mode == "gemini":
        if not gemini_key_present:
            raise LlmError(
                "Requested --llm-backend gemini, but GEMINI_API_KEY is not set. Export "
                "GEMINI_API_KEY or pass --llm-backend agy|ollama."
            )
        return "gemini"
    if mode != "auto":
        raise LlmError(
            f"Unsupported --llm-backend {requested!r}; expected auto, agy, ollama, or gemini."
        )
    # Auto precedence: zero-cost agy CLI -> zero-cost local Ollama -> paid Gemini API.
    if agy_available:
        return "agy"
    if ollama_reachable:
        return "ollama"
    if gemini_key_present:
        return "gemini"
    raise LlmError(
        "No Context A triage LLM backend is available for --llm-backend auto. Configure one "
        "of: (1) install and login `agy` CLI (or set AGY_BIN) for $0.00 Google One triage, "
        "(2) start local Ollama on --ollama-url, or (3) set GEMINI_API_KEY for Gemini Flash."
    )


# Composition helper wiring resolved triage backend while keeping lucidia_tool.py <= 350 LOC.
async def build_triage_adapter_from_cli(
    args: argparse.Namespace,
    repo: StoragePort,
    *,
    billing_month_fn: Callable[[], str] | None = None,
    budget_guard_factory: Callable[[StoragePort], BudgetGuardProtocol] | None = None,
    ollama_transport_cls: Callable[..., Any] = OllamaJsonTransport,
    agy_bin: str | None = None,
) -> tuple[BatchTriageLlmPort, BudgetGuardProtocol | None, str, bool]:
    """Resolve backend and wire concrete Context A triage adapter from parsed CLI args.

    Args:
        args: Parsed `triage` CLI namespace (`llm_backend`, `model`, `ollama_url`, etc.).
        repo: Active `StoragePort` receiving budget ledger rows.
        billing_month_fn: Optional deterministic `YYYY-MM` clock callback.
        budget_guard_factory: Factory building `BudgetGuardProtocol` for paid Gemini runs.
        ollama_transport_cls: Injectable `OllamaJsonTransport` constructor for hermetic tests.
        agy_bin: Optional explicit `agy` executable override for tests.

    Returns:
        Four-tuple `(llm_adapter, budget_guard, model_name, record_fallback_cost)`.

    Raises:
        LlmError: If no eligible backend is available or explicit `agy` is missing.
        UrlPolicyError: If `--ollama-url` is non-loopback when Ollama is probed or chosen.
    """
    requested = str(getattr(args, "llm_backend", "auto") or "auto").strip().lower()
    if requested == "auto":
        # Probe lazily so agy hits zero sockets and Ollama is probed only when agy is absent.
        agy_ok = is_agy_available(agy_bin=agy_bin)
        ollama_ok = False if agy_ok else await probe_ollama_health(str(args.ollama_url))
        env_key = (os.environ.get("GEMINI_API_KEY") or "").strip() or (
            os.environ.get("GOOGLE_API_KEY") or ""
        ).strip()
        gemini_ok = False if (agy_ok or ollama_ok) else bool(env_key.strip())
        backend = resolve_triage_backend(
            "auto",
            agy_available=agy_ok,
            ollama_reachable=ollama_ok,
            gemini_key_present=gemini_ok,
        )
        _logger.info("Context A triage --llm-backend=auto resolved to %s", backend)
    elif requested == "agy":
        backend = resolve_triage_backend(
            "agy",
            agy_available=is_agy_available(agy_bin=agy_bin),
            ollama_reachable=False,
            gemini_key_present=False,
        )
    elif requested == "ollama":
        # Validate loopback policy fail-closed even before first RPC.
        validate_loopback_base_url(str(args.ollama_url), label="Ollama")
        backend = "ollama"
    elif requested == "gemini":
        backend = "gemini"
    else:
        backend = resolve_triage_backend(
            requested, agy_available=False, ollama_reachable=False, gemini_key_present=False
        )

    # Wire zero-cost agy CLI transport with budget guard disabled and $0.00 ledger rows.
    if backend == "agy":
        model = (args.model or DEFAULT_AGY_TRIAGE_MODEL).strip()
        llm = GeminiBatchTriageAdapter(
            transport=AgyJsonTransport(agy_bin=agy_bin),
            storage=repo,
            budget_guard=None,
            model_name=model,
            billing_month_fn=billing_month_fn,
            provider_name="agy_cli",
            zero_cost_local=True,
        )
        return llm, None, model, False
    # Wire zero-cost local loopback Ollama transport with $0.00 ledger rows.
    if backend == "ollama":
        model = (args.model or DEFAULT_OLLAMA_MODEL).strip()
        llm = GeminiBatchTriageAdapter(
            transport=ollama_transport_cls(base_url=args.ollama_url),
            storage=repo,
            budget_guard=None,
            model_name=model,
            billing_month_fn=billing_month_fn,
            provider_name="ollama",
            zero_cost_local=True,
        )
        return llm, None, model, False
    # Paid Gemini Flash path enforces MonthlyBudgetGuard and fallback cost recording.
    model = (args.model or DEFAULT_GEMINI_MODEL).strip()
    guard = budget_guard_factory(repo) if budget_guard_factory is not None else None
    llm = GeminiBatchTriageAdapter(
        storage=repo,
        budget_guard=guard,
        model_name=model,
        billing_month_fn=billing_month_fn,
        provider_name="gemini",
        zero_cost_local=False,
        allow_soft_override=bool(args.allow_soft_override),
    )
    return llm, guard, model, True


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_AGY_TRIAGE_MODEL",
    "TRIAGE_BATCH_JSON_SCHEMA",
    "AgyJsonTransport",
    "build_triage_adapter_from_cli",
    "is_agy_available",
    "resolve_triage_backend",
]
