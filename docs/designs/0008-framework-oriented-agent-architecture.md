---
id: "0008"
title: "Framework-Oriented Agent Runtime Foundation (3-Layer Microservice Architecture)"
tier: full
status: draft
branch: feat/agent-runtime-foundation
owner: opatesttest100976-lang
---

# 0008 — Framework-Oriented Agent Runtime Foundation

## Context & Goals

Phase 2 Studio adapters currently build single-shot JSON prompts inside `src/adapters/studio_llm_adapter.py` using `StudioJsonTransport`. Before migrating Studio's four specialist agents (`blueprint_architect`, `locale_translator`, `scene_coder`, `vision_critic`) onto multi-turn tool loops, progressive skills, and reflection plugins, we establish a **3-layer framework-oriented runtime** so agents stay cleanly decoupled from any single LLM framework:

- **PR #17 (this PR — Layer 1 Runtime Foundation):** Builds `src/adapters/agent_runtime/`, containing declarative bundle loading (`config.toml` via stdlib `tomllib` + `prompt.md` + `skills/`), shared tool registry with Graceful Tool Failure JSON, multi-turn `StudioChatTransport` with `StopReason` normalization, pluggable `AgentFrameworkBackend` registry, and the quarantined `backends/google_adk/` implementation.
- **PR #18 (Layer 2 + Layer 3 Cutover):** Adds vertical-slice agent packages under `src/adapters/agents/<role>/` and refactors `StudioLlmAdapter` into a thin port facade delegating to each agent package, plus CLI `--agent-framework` switching and anti-pattern checks.

## 3-Layer Microservice Blueprint

```mermaid
flowchart TB
    subgraph L3["Layer 3 — Hexagonal Port Facade (PR #18)"]
        PORT["src/ports/studio_port.py"]
        FACADE["StudioLlmAdapter (thin facade)"]
        PORT -.-> FACADE
    end

    subgraph L2["Layer 2 — Vertical-Slice Agent Packages (PR #18)"]
        BA["agents/blueprint_architect/\nconfig.toml | prompt.md | schemas.py | tools.py | skills/"]
        LT["agents/locale_translator/\nconfig.toml | prompt.md | schemas.py | tools.py | skills/"]
        SC["agents/scene_coder/\nconfig.toml | prompt.md | schemas.py | tools.py | skills/"]
        VC["agents/vision_critic/\nconfig.toml | prompt.md | schemas.py | tools.py | skills/"]
        MS["Future standalone lift:\nadd server.py (FastAPI / A2A / Cloud Run)"]
        SC -.-> MS
    end

    subgraph L1["Layer 1 — Agent Runtime Foundation (PR #17: src/adapters/agent_runtime/)"]
        SPEC["spec.py\nAgentConfig | AgentBundle | AgentRequest | AgentExecutionResult"]
        REG["tool_registry.py + shared_tools.py\nToolSpec | ToolRegistry | request_clarification | escalate_to_human"]
        TR["transport.py\nStudioChatTransport | DefaultStudioChatTransport | StopReason"]
        BK["backend.py\nAgentFrameworkBackend | FrameworkBackendRegistry | run_agent_bundle()"]
        subgraph ADK["Quarantined Backend: backends/google_adk/"]
            BL["base_llm.py: StudioAdkBaseLlm(BaseLlm)"]
            PL["plugins.py: StudioBudgetLedgerPlugin + Retry + TerminalTool"]
            GB["backend.py: GoogleAdkBackend (LlmAgent + SkillToolset + Runner)"]
        end
    end

    FACADE --> BA & LT & SC & VC
    BA & LT & SC & VC --> BK
    BK --> SPEC & REG
    BK -->|framework_override / flag| ADK
    GB --> BL & PL
    BL --> TR
```

Every Layer 2 agent folder is self-contained with zero cross-agent imports and declares its shared tools in `config.toml` (`shared_tools = [...]`). Lifting any specialist into a standalone Cloud Run / FastAPI / A2A microservice only requires adding a `server.py` entrypoint inside its folder and swapping the Layer 3 facade call.

## Layer 1 Runtime Modules

1. **`spec.py` (Framework-Agnostic Contracts & Loader):**
   - Strictly validates `config.toml` via Python 3.12 `tomllib` and frozen Pydantic `AgentConfig(extra="forbid")` (`name`, `role`, `execution_pattern`, `max_llm_calls` in `1..12`, `include_contents`, `shared_tools`, `local_tools`, `skills_subdir`, `framework_override`).
   - `load_agent_bundle(agent_dir)` reads `config.toml`, requires non-blank `prompt.md`, and verifies any `skills_subdir` stays safely inside `agent_dir`.
2. **`tool_registry.py` & `shared_tools.py` (Declarative Shared Tools & Graceful Failures):**
   - `ToolSpec` wraps pure Python functions (`dict[str, Any]` returns) with optional `is_terminal` and `allowed_agents` allowlists.
   - `graceful_tool_error()` and `wrap_graceful_tool()` convert domain validation failures (`ValueError`, `StudioError`) into structured Graceful Tool Failure JSON (`{"ok": False, "error_type": ..., "issues": [...], "fix_hints": [...]}`) so models self-correct instead of crashing the loop.
   - `build_default_shared_tool_registry()` provides `request_clarification` and `escalate_to_human` (`is_terminal=True`), shared declaratively via `config.toml`.
3. **`transport.py` (Multi-Turn Provider Transport & `StopReason` Normalization):**
   - `DefaultStudioChatTransport` supports loopback-validated Ollama `/api/chat` (`think: False` with HTTP 400 fallback, `num_predict=4096`, `>= 180s` timeout, and `"format": "json"` **only** when `tools` is empty and `json_mode=True`) and Gemini `google-genai` (`AutomaticFunctionCallingConfig(disable=True)`, secret redaction).
   - Normalizes provider finish metadata into `StopReason` (`END_TURN`, `TOOL_USE`, `MAX_TOKENS`, `SAFETY`, `RECITATION`, `MALFORMED_TOOL_CALL`, `UNKNOWN`).
4. **`backend.py` (Pluggable Backend Registry):**
   - `FrameworkBackendRegistry` selects `"google_adk"` by default (lazily imported so Context A stays ADK-free) or any registered alternative backend via `framework_name` override or `AgentConfig.framework_override`.
5. **`backends/google_adk/` (Quarantined ADK `2.16.1` Backend):**
   - `StudioAdkBaseLlm(BaseLlm)` avoids any Gemma-3 function-calling mixin (Gemma 4+ uses native tool calling) and bridges ADK `LlmRequest` / `LlmResponse` to `StudioChatTransport`.
   - `GoogleAdkBackend` binds `FunctionTool`s, optional `SkillToolset` (`load_skills_from_dir`), `RunConfig(max_llm_calls=...)`, `StudioBudgetLedgerPlugin`, `TerminalToolPlugin`, and native ADK retry plugins (`ReflectAndRetryModelPlugin`, `ReflectAndRetryToolPlugin`). `ToolCallIntegrityPlugin` is available in ADK `2.16.1` and reserved for signed external tool hops in future microservice deployments.

## Fail-Closed Invariants & `StopReason` Contract

- **Zero-History Gate B Guard:** Both `AgentConfig` validation and `run_agent_bundle()` fail closed if `execution_pattern == "single_pass_json"` or `include_contents == "none"` declares any `shared_tools`, `local_tools`, or `skills_subdir`.
- **Per-Turn Budget & Ledger Accounting:** `StudioBudgetLedgerPlugin` enforces `StudioBudgetGuardPort.check_can_spend(...)` before every paid LLM turn (`zero_cost_local` endpoints bypass spend caps) and writes one `API_BUDGET_LEDGER` row per LLM turn (`USD 0.0` for local Ollama; computed USD for Gemini).

| `StopReason` | ADK Mapping in `StudioAdkBaseLlm` | Runtime Outcome |
| :--- | :--- | :--- |
| `END_TURN` | `LlmResponse(finish_reason=STOP)` | Completes final response |
| `TOOL_USE` | Single `LlmResponse` with all `function_call` parts | ADK runs tools & sends all responses in one user turn |
| `MALFORMED_TOOL_CALL` | `error_code="MALFORMED_FUNCTION_CALL"` + `finish_reason=MALFORMED_FUNCTION_CALL` | Triggers bounded `ReflectAndRetryModelPlugin` repair |
| `MAX_TOKENS` / `SAFETY` / `RECITATION` / `UNKNOWN` | Raises `StudioError` directly | Fails closed; never accepted as valid output |

## Quarantine & Zero-Touch Boundaries

- **Strict Layer 1 Quarantine:** Only modules under `src/adapters/agent_runtime/backends/google_adk/` may import `google.adk`. Outer `src/adapters/agent_runtime/*.py` modules have zero `google.adk` imports.
- **PR #17 Zero-Touch:** `src/curation/`, `src/ports/`, `src/adapters/studio_llm_adapter.py`, `lucidia_tool.py`, `notebooks/`, and `pyproject.toml` remain untouched (`src/studio/test_studio_graph.py` carries only the explicit `P2-G1` allowlist update for `adapters/agent_runtime/backends/google_adk/`).

## Verification

- Hermetic `src/adapters/agent_runtime/test_agent_runtime.py` (`< 3s`, real sockets blocked, `0` skips) validating config/bundle fail-closed rules, shared tools, backend switchability, parallel multi-tool single-turn threading, `stop_reason` handling, `SkillToolset` disclosure, per-turn ledger/budget enforcement, Ollama `format="json"` gating, and AST quarantine.
- Repo gates: `pytest -q`, `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `<= 350` logical & physical LOC, and `>= 5%` `#` comment density.
