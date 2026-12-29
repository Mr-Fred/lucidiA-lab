---
tier: brief
status: active
id: 0015-pr48-agy-hybrid-subagent
---

# PR #48 — Hybrid `agy` Headless Subagent Backend (`hybrid_agy_v1`)

## Context & Goals

Lucidia Lab's local Colab L4 profile (`local_l4_v2`) runs end-to-end at `$0.00` using local Ollama models (`gemma4:26b`, `qwen3-coder:30b`, `qwen3-vl:8b-instruct`), but incurs multi-attempt TSX/Manim repair loops and ~10-minute per-short latency. Google One / Antigravity CLI (`agy` v1.5.31+) exposes two independent 5-hour/weekly quota pools (`Gemini 4` and `Claude 5.5`) with verified non-interactive structured output (`agy -p --output-format json --json-schema`) and ephemeral workspace file reading.

This brief introduces opt-in routing profiles (`hybrid_agy_v1` and `hybrid_agy_full_v1`) that invoke the unmodified `agy` binary via `shell=False` subprocesses scoped to an ephemeral `tempfile.TemporaryDirectory`, with automatic fallback to `local_l4_v2` Ollama whenever `agy` is absent, unauthenticated, or quota-exhausted.

**Protected Invariants:**
- `0` diff on `src/studio/static_guard.py`, `src/studio/graph.py`, and `src/curation/`.
- `REMOTION_KIT_EXPORTS` stays locked at `16` runtime exports; `src/studio/__all__` stays locked at `43`.
- Never read, copy, parse, log, or forward Antigravity OAuth credentials or `~/.gemini` files; never expose an HTTP proxy.
- Existing routing profiles remain unchanged in behavior.

## Architecture & Interfaces

```mermaid
flowchart LR
  CLI["studio_cli_runner / episode_orchestrator"] --> Preflight["check_agy_cli_preflight"]
  CLI --> Route["ModelRoutingProfile (hybrid_agy_v1)"]
  Route --> Transport["DefaultStudioChatTransport.chat"]
  Transport -->|provider=agy_cli| Agy["call_agy_cli_chat (ephemeral cwd)"]
  Agy -->|AgyCliUnavailableError| Fallback["endpoint.fallback (local Ollama)"]
  Transport -->|provider=ollama| Ollama["Local Ollama /api/chat"]
```

- **`src/studio/model_routing.py`:** Extend `ModelEndpointSpec.provider` with `"agy_cli"`, add single-hop optional `fallback: ModelEndpointSpec | None = None` (rejecting nested fallbacks), register `hybrid_agy_v1` (Gemini `carbon-medium`/`hydrogen-low` + Claude `sonnet-5-5-medium`/`opus-5-5-low` + local `qwen3-vl:8b-instruct` Gate B) and `hybrid_agy_full_v1` (adds `agy_cli` `gemini-4-carbon-medium` Gate B with local `qwen3-vl:8b-instruct` fallback), and update `list_profile_ollama_models()` / `context_length_for_profile()` to inspect `fallback`.
- **`src/adapters/agent_runtime/_agy_cli_chat.py` (`<= 350` LOC):** Implement `AgyCliUnavailableError`, `build_agy_cli_argv(...)`, `call_agy_cli_chat(...)`, and `check_agy_cli_preflight(...)`. Enforce `shell=False` `asyncio.create_subprocess_exec`, strict flag order (`--model`, `--disable-slash-commands`, `--output-format json`, `--print-timeout <N>s`, optional `--json-schema`, optional `--mode plan`, `-p <prompt>`), ephemeral `lucidia_agy_` cwd with `finally` cleanup, staged PNG images (`input_image_<i>.png`), strict `structured_output` extraction, tool-call JSON envelope (`tool_calls`/`final`), and timeout kill/reap.
- **`src/adapters/agent_runtime/transport.py`:** Dispatch `endpoint.provider == "agy_cli"` to `call_agy_cli_chat(...)` with transparent fallback to `endpoint.fallback` on `AgyCliUnavailableError`.
- **`src/adapters/studio_cli_runner.py` & `episode_orchestrator.py`:** Log a clean `agy` version/binding preflight banner once at startup for `agy_cli` profiles (zero secrets/emails; keeps `lucidia_tool.py <= 350` lines).
- **`lucidia_remotion_kit/src/kit/` (Micro-Polish):** Fix `FlowDiagram` arrowhead partial-draw symmetry (opacity fade on complete chevron) and extract `CodeWindow` + `MetricBars` into internal `CodeAndMetrics.tsx` (re-exported via `components.tsx`, keeping `REMOTION_KIT_EXPORTS == 16` and dropping `components.tsx` below `750` logical LOC).

## Alternatives Considered

1. **Direct Google AI Studio API / Proxy Wrapper:** Rejected — violates zero-cost Colab goal and/or ToS proxy prohibition; invoking unmodified `agy` per call keeps authentication inside `agy login`.
2. **Global Fallback Profile Lookup in `graph.py`:** Rejected — touches protected `src/studio/graph.py`; per-endpoint `fallback: ModelEndpointSpec | None` keeps transport fallback self-contained, typed, and zero-diff on `graph.py`.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | Studio Core | `src/studio/model_routing.py`, `src/studio/test_studio_core.py` | `.venv/bin/pytest -q src/studio/test_studio_core.py` | 150 |
| Slice 2 | Agent Runtime | `src/adapters/agent_runtime/_agy_cli_chat.py`, `src/adapters/agent_runtime/transport.py`, `src/adapters/agent_runtime/__init__.py`, `src/adapters/agent_runtime/test_agent_runtime.py` | `.venv/bin/pytest -q src/adapters/agent_runtime/test_agent_runtime.py` | 360 |
| Slice 3 | Adapters | `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q src/adapters/test_studio_adapters.py src/adapters/test_episode_assembler.py` | 80 |
| Slice 4 | Remotion Kit | `lucidia_remotion_kit/src/kit/CodeAndMetrics.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `src/studio/test_remotion_linter.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py` | 140 |

## Verification Plan

- **Hermetic Unit & Security Tests:** Verify exact `argv` flag order (`-p` last, `<N>s` duration unit, `--disable-slash-commands`, `shell=False`), `structured_output` priority over prepended prose, ephemeral PNG staging and guaranteed `finally` directory cleanup (including on subprocess error), `AgyCliUnavailableError` -> local Ollama fallback, multi-turn ADK tool-call roundtrip (`TOOL_USE` -> `END_TURN`), and zero credential file reads.
- **Static & Harness Gates:** `pytest -q`, `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `hb check --strict .`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, and fresh-context `zero-trust-verifier`.
- **Live Colab L4 E2E Benchmark (`$0.00`):** Run `B1_systems_moe_16x9` under `--profile hybrid_agy_v1` (measuring stage wall-clock, retry count, `agy usage` before/after delta, and independent FFmpeg telemetry) plus a live `hybrid_agy_full_v1` ephemeral PNG `vision_critic` smoke test.
