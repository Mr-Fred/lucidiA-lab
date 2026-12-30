"""Hermetic tests for `agy` binary validation, Ollama probe, and `AgyJsonTransport`.

Covers `AGY_BIN` `X_OK` fail-closed resolution, loopback `/api/tags` SSRF enforcement,
Context A `agy` CLI triage transport, and auto backend resolution.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest

from src.adapters.agent_runtime._agy_cli_chat import AgyCliUnavailableError, resolve_agy_bin
from src.adapters.ollama_transport import probe_ollama_health
from src.curation.exceptions import UrlPolicyError


# 1. Verify AGY_BIN env var honors valid executables and fails closed otherwise.
def test_resolve_agy_bin_env_override_and_exec_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirm `AGY_BIN` accepts executable files and fails closed on missing/non-exec."""
    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake_bin, 0o755)
    monkeypatch.setenv("AGY_BIN", str(fake_bin))
    assert resolve_agy_bin() == str(fake_bin)

    # Non-executable file pointed to by AGY_BIN must fail closed.
    non_exec = tmp_path / "agy_noexec"
    non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(non_exec, 0o644)
    monkeypatch.setenv("AGY_BIN", str(non_exec))
    with pytest.raises(AgyCliUnavailableError, match="AGY_BIN"):
        resolve_agy_bin()

    # Missing AGY_BIN path must fail closed instead of falling back silently.
    monkeypatch.setenv("AGY_BIN", str(tmp_path / "does_not_exist"))
    with pytest.raises(AgyCliUnavailableError, match="AGY_BIN"):
        resolve_agy_bin()


# 2. Verify Ollama /api/tags health probe status handling and SSRF enforcement.
def test_probe_ollama_health_loopback_status_and_ssrf() -> None:
    """Verify `probe_ollama_health` returns True on 200, False on 302/500/error, raises on SSRF."""
    ok_t = httpx.MockTransport(lambda req: httpx.Response(200, json={"models": []}))
    assert asyncio.run(probe_ollama_health("http://127.0.0.1:11434", transport=ok_t)) is True

    # Non-200 status codes including redirects must return False cleanly.
    for status in (302, 404, 500):
        bad_t = httpx.MockTransport(lambda req, st=status: httpx.Response(st))
        assert asyncio.run(probe_ollama_health("http://localhost:11434/", transport=bad_t)) is False

    def _raise_connect(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    err_t = httpx.MockTransport(_raise_connect)
    assert asyncio.run(probe_ollama_health("http://127.0.0.1:11434", transport=err_t)) is False

    # Non-loopback SSRF URLs must propagate UrlPolicyError fail-closed (never False).
    for unsafe_url in (
        "https://evil.example.com",
        "http://169.254.169.254",
        "http://10.0.0.1:11434",
    ):
        with pytest.raises(UrlPolicyError):
            asyncio.run(probe_ollama_health(unsafe_url, transport=ok_t))

    # Non-positive timeout fails closed before creating an HTTP client.
    with pytest.raises(ValueError, match="timeout_seconds"):
        asyncio.run(probe_ollama_health("http://127.0.0.1:11434", timeout_seconds=0.0))


# Build a schema-valid batch response dictionary shared across transport unit tests.
def _valid_batch_payload(item_id: str = "item-a") -> dict[str, object]:
    """Return a valid Stage-1 triage batch dictionary matching `parse_llm_triage_batch`."""
    return {
        "items": [
            {
                "item_id": item_id,
                "scores": {
                    "conceptual_depth": 86,
                    "visual_explainability": 84,
                    "learner_relevance": 90,
                    "language_gap": 82,
                    "hook_strength": 88,
                },
                "learner_angles_by_locale": {"fr-FR": "Angle FR clair", "en-US": "Clear EN angle"},
                "rationale": "High visual clarity and strong technical value for learners.",
            }
        ]
    }


# 3. Verify pure resolve_triage_backend auto precedence and explicit fail-closed paths.
def test_resolve_triage_backend_priority_and_fail_closed() -> None:
    """Verify pure `resolve_triage_backend()` auto precedence and explicit fail-closed checks."""
    from src.adapters.agy_triage_transport import resolve_triage_backend
    from src.curation.exceptions import LlmError

    # Auto precedence: agy -> ollama -> gemini -> LlmError listing all three options.
    assert (
        resolve_triage_backend(
            "auto", agy_available=True, ollama_reachable=True, gemini_key_present=True
        )
        == "agy"
    )
    assert (
        resolve_triage_backend(
            "auto", agy_available=False, ollama_reachable=True, gemini_key_present=True
        )
        == "ollama"
    )
    assert (
        resolve_triage_backend(
            "auto", agy_available=False, ollama_reachable=False, gemini_key_present=True
        )
        == "gemini"
    )
    with pytest.raises(LlmError) as exc_none:
        resolve_triage_backend(
            "auto", agy_available=False, ollama_reachable=False, gemini_key_present=False
        )
    msg = str(exc_none.value)
    assert "agy" in msg and "Ollama" in msg and "GEMINI_API_KEY" in msg

    # Explicit overrides honor requested backend or fail closed on missing prerequisites.
    assert (
        resolve_triage_backend(
            "agy", agy_available=True, ollama_reachable=False, gemini_key_present=False
        )
        == "agy"
    )
    assert (
        resolve_triage_backend(
            "ollama", agy_available=False, ollama_reachable=True, gemini_key_present=False
        )
        == "ollama"
    )
    assert (
        resolve_triage_backend(
            "gemini", agy_available=False, ollama_reachable=False, gemini_key_present=True
        )
        == "gemini"
    )
    for req, kw, needle in (
        (
            "agy",
            {"agy_available": False, "ollama_reachable": True, "gemini_key_present": True},
            "agy",
        ),
        (
            "ollama",
            {"agy_available": True, "ollama_reachable": False, "gemini_key_present": True},
            "ollama",
        ),
        (
            "gemini",
            {"agy_available": True, "ollama_reachable": True, "gemini_key_present": False},
            "GEMINI_API_KEY",
        ),
        (
            "openai",
            {"agy_available": True, "ollama_reachable": True, "gemini_key_present": True},
            "Unsupported",
        ),
    ):
        with pytest.raises(LlmError, match=needle):
            resolve_triage_backend(req, **kw)
