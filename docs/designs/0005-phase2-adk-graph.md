---
id: "0005"
title: "Phase 2 PR #6b: ADK 2.0 Graph Macro-Orchestrator"
tier: full
status: draft
branch: feat/phase2-adk-graph
owner: mr-fred
---

# 0005 — Phase 2 PR #6b: ADK 2.0 Graph Macro-Orchestrator

## Context & Goals

Phase 2 PR #6a delivered pure Studio contracts (`src/studio/`), six `@runtime_checkable` Protocols (`src/ports/studio_port.py`), and stateful in-memory fakes (`src/adapters/fakes/fake_studio_ports.py`). PR #6b (`feat/phase2-adk-graph`) wires those hexagonal ports into a deterministic **Plane 2** ADK 2.0 `Workflow` macro-orchestrator (`src/studio/graph.py`) backed by pure ADK-free graph state (`src/studio/graph_state.py`) and a structural spend-guard port (`StudioBudgetGuardPort`).

Goals for PR #6b:
- Align the 3-Plane architecture across `docs/ARCHITECTURE.md` and `.agents/PROJECT_STRUCTURE.md`: **Plane 1** (Context A plain Python + pure core/ports/adapters), **Plane 2** (ADK 2.0 Graph in `src/studio/graph.py`), and **Plane 3** (Optional AGY SDK plug-in & future concrete media adapters).
- Widen `google-genai>=1.0,<4.0` in `pyproject.toml`, keep `pydantic>=2.12,<3.0`, and add `studio = ["google-adk>=2.0,<3.0"]` (`dev` includes `google-adk>=2.0,<3.0`) installed offline from `.venv\wheelhouse`.
- Add `StudioBudgetGuardPort` to `src/ports/studio_port.py` and pure immutable state/checkpoint models plus `order_locales_french_first` and `write_gate2_review_sheet` in `src/studio/graph_state.py`.
- Implement `StudioGraphOrchestrator` and `build_studio_workflow()` in `src/studio/graph.py` using the non-deprecated `google.adk.workflow` (`Workflow`, `Node`, `Edge`, `START`) and `Runner` / `InMemorySessionService` APIs.
- Enforce `P2-EC-07`–`P2-EC-11`, `P2-EC-13`, and strict ADK 2.0 quarantine (`P2-G1`) with hermetic tests in `src/studio/test_studio_graph.py` and Windows-compatible self-pipe socket guards.

Non-Goals:
- Zero modifications to `src/curation/`, `src/adapters/gemini_triage_adapter.py`, or `src/adapters/ollama_transport.py` (Zero-Touch Firewall).
- No concrete `manim`, `ffmpeg`, `faster-whisper`, TTS, or AGY SDK adapters (`P2-EC-12` remains deferred to PR #6c+).
- No `google.adk` imports outside `src/studio/graph.py`, no `src.adapters.*` imports in `src/studio/` or `src/ports/studio_port.py`, and no hardcoded model literals in `src/studio/graph.py`.

## Architecture & Interfaces

```mermaid
flowchart LR
    START((START)) --> SA["StageANode: Blueprint + Localize + Gate 2 Sheet"]
    SA -- "awaiting_gate2" --> FIN["FinalizeNode: StudioRunResult"]
    SA -- "approved" --> SB["StageBNode: TTS + ASR Audio QA (<= 3)"]
    SB -- "finalize (all failed)" --> FIN
    SB -- "stage_c" --> DISP["LocaleDispatchNode (fr-FR First)"]
    DISP -- "finalize" --> FIN
    DISP -- "static_guard (reuse master)" --> SG["StaticGuardNode"]
    DISP -- "scene_coder" --> SC["SceneCoderNode (Attempt-3 Escalation)"]
    SC -- "retry_coder (< 3)" --> SC
    SC -- "static_guard" --> SG
    SG -- "render" --> REN["SandboxedRenderNode"]
    REN -- "gate_a" --> GA["PixelEdgeQaNode (Gate A)"]
    GA -- "gate_b" --> GB["ZeroHistoryVisionCriticNode (Gate B)"]
    SG & REN & GA & GB -- "retry_coder (< 3)" --> SC
    SC & SG & REN & GA & GB -- "next_locale" --> DISP
```

### Budget Guard Port & Pure Graph State (`src/ports/studio_port.py`, `src/studio/graph_state.py`)

`StudioBudgetGuardPort` defines a `@runtime_checkable` `Protocol` matching `MonthlyBudgetGuard.check_can_spend(billing_month: str, *, estimated_next_usd: float = 0.0, allow_soft_override: bool = False) -> float` without importing `src.adapters`.

Pure `src/studio/graph_state.py` (`ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)`) defines:
- `StudioRunStatus(StrEnum)`: `AWAITING_HITL_GATE2`, `COMPLETED`, `HITL_GATE2_RESCUE`.
- `LocaleSceneResult` (`locale`, `status`, `artifact`, `audio_path`, `alignment`, `compile_tries`, `visual_tries`, `audio_tries`, `reused_master_code`, `needs_human_visual_spot_check`, `rescue_reasons`), `StudioGraphCheckpoint` (`brief_id`, `visual_style`, `aspect_profile`, `profile_id`, `blueprint`, `locale_packs`, `review_paths`, `gate2_approved`), and `StudioRunResult` (`status`, `checkpoint`, `locale_results`, `review_paths`): frozen models enforcing canonical BCP-47 locales, French-first `locale_packs` insertion order, defensive mapping copies, and status-specific approval invariants.
- `order_locales_french_first(target_locales) -> tuple[str, ...]`: validates and deduplicates BCP-47 tags via `validate_bcp47_locale`, promoting `"fr-FR"` (or the first `"fr"`/`"fr-*"` tag) to index `0`.
- `write_gate2_review_sheet(reviews_dir, brief_id, locale, markdown) -> Path`: enforces `^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$`, rejects `..`/separators/`\x00`, checks `out_path.resolve().is_relative_to(reviews_dir.resolve())`, and persists UTF-8 atomically via `NamedTemporaryFile(..., delete=False)` closed before `os.replace`.

### ADK 2.0 Macro-Orchestrator (`src/studio/graph.py`, `src/studio/__init__.py`)

`StudioGraphOrchestrator` accepts `ModelRoutingProfile`, the six Studio `Protocol` ports, optional `StudioBudgetGuardPort`, `billing_month_fn`, and `allow_soft_override`. `build_studio_workflow(orchestrator, runtime_state=None) -> Workflow` wires 9 ADK `Node`s (`BaseNode` subclasses implementing `run_node_impl` with conditional `ctx.route` edges) executed via `async with Runner(node=workflow, session_service=InMemorySessionService(), auto_create_session=True) as runner:`.

Key behavioral invariants:
- **Per-Role Paid Budget Guard (`P2-EC-10`):** `_ep(role, s)` skips `budget_guard` when `endpoint.zero_cost_local` is `True` and calls `budget_guard.check_can_spend(...)` before every paid cloud/hybrid RPC (`BLUEPRINT_ARCHITECT`, `LOCALE_TRANSLATOR`, `TTS_NARRATOR_*`, `SCENE_CODER_*`, `VISION_CRITIC_GATE_B`). `BudgetExceededError` is never caught inside graph nodes and propagates cleanly out of `Runner.run_async`.
- **Stage A & HITL Gate 2 (`P2-EC-11`):** Synthesizes one `SceneBlueprint`, localizes each ordered locale via `NodeRole.LOCALE_TRANSLATOR`, and writes atomic Gate 2 Markdown sheets. When `gate2_approved=False`, pauses immediately with `AWAITING_HITL_GATE2` (`0` TTS, coding, render, or Vision RPCs). On resume with `StudioGraphCheckpoint(gate2_approved=True)`, skips `ScriptSynthesisPort` completely (`0` new blueprint or translation calls).
- **Stage B Audio-First QA:** Runs `TtsPort` -> `AudioTranscriptionPort` -> `score_transcript_alignment` up to 3 attempts per locale (`audio_tries <= 3`); persistent failures mark the locale `HITL_GATE2_RESCUE` with `0` Stage C calls.
- **Stage C 6-Node Repair Loop (`P2-EC-07`, `P2-EC-08`, `P2-EC-09`, `P2-EC-13`):** Processes the primary French-first locale first through `SceneCoderNode` (`routing.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=min(3, compile_tries + 1))`), `StaticGuardNode`, `SandboxedRenderNode`, `PixelEdgeQaNode` (Gate A), and `ZeroHistoryVisionCriticNode` (Gate B). Static, render, and Gate A failures increment `compile_tries` (cap `<= 3`) and route back to `SceneCoderNode` without invoking Vision (`0` Vision calls). Gate B enforces strict 4-argument `VisionCriticPort.critique_contact_sheet(contact_sheet_path, blueprint, font_profile, endpoint)` with `visual_tries <= 3` (`visual_tries` incremented on `REVISE`/error), skipping Vision RPC (`needs_human_visual_spot_check=True`) when `not font_profile.visual_qa_supported`. Secondary locales reuse `master_source_code` with `0` `SceneCoderPort` calls (`reused_master_code=True`), triggering a fresh bounded `SceneCoderPort` override (`reused_master_code=False`) only if Gate A or Gate B rejects the master render.
- **`src/studio/__init__.py`:** Re-exports all 42 Studio symbols (`RUF022` sorted `__all__`), lazily resolving `StudioGraphOrchestrator` and `build_studio_workflow` via `__getattr__` so Context A imports of `src.studio` stay free of `google.adk`.

## Alternatives Considered

- **Deprecated `SequentialAgent` / `LoopAgent` vs. `google.adk.workflow.Workflow`:** Installed `google-adk==2.16.1` deprecates `SequentialAgent` and `LoopAgent` in favor of `Workflow` + `Node` + conditional `Edge`s; `Workflow` gives explicit typed routing and cycle support.
- **Putting run state inside `src/studio/graph.py`:** Rejected to keep `graph.py` `<= 350` logical lines and preserve ADK-free unit testing of state models, French-first ordering, and traversal-safe Gate 2 sheets in `graph_state.py`.
- **Importing `MonthlyBudgetGuard` directly in `graph.py`:** Rejected to preserve hexagonal isolation; `StudioBudgetGuardPort` keeps `src/studio/` free of `src.adapters.*` imports.
- **Blocking all `socket.socket` calls indiscriminately on Windows:** Rejected because `asyncio.run()` uses `socket.socketpair()` loopback self-pipes on `win32`; permitting `in_self_pipe` `socketpair` connects to `127.0.0.1`/`::1` restores hermetic testing on Windows while blocking all external/non-self-pipe sockets.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Step 1: Deps, Port & Pure State | Packaging, Port, Plane 1 | `pyproject.toml`, `src/ports/studio_port.py`, `src/studio/graph_state.py` | `mypy src/ports/studio_port.py src/studio/graph_state.py` | ~520 |
| Step 2: ADK 2.0 Graph & Exports | Plane 2 Orchestrator | `src/studio/graph.py`, `src/studio/__init__.py` | `mypy src/studio/graph.py src/studio/__init__.py` | ~380 |
| Step 3: Tests, Guards & Docs | Tests & Documentation | `src/studio/test_studio_graph.py`, socket guards, `test_studio_core.py`, docs | `pytest -q && ruff check . && mypy src lucidia_tool.py` | ~750 |

## Verification Plan

- **Hermetic Test Suite (`< 2s`, `0` real sockets, `asyncio.run` only):** `.\.venv\Scripts\pytest.exe -q` covering `P2-EC-07`–`P2-EC-11`, `P2-EC-13`, `P2-G1` quarantine, and all Phase 1 + PR #6a tests.
- **Static & Type Gates:** `.\.venv\Scripts\ruff.exe check .`, `.\.venv\Scripts\ruff.exe format --check .`, and `.\.venv\Scripts\mypy.exe src lucidia_tool.py`.
- **Compliance & Firewall Audit:** AST verification that `google.adk` is imported exclusively in `src/studio/graph.py`, zero `src.adapters.*` imports or hardcoded model literals exist in `src/studio/`, every non-test `.py` file is `<= 350` logical lines with `>= 5%` `#` comments and Google docstrings, zero banned patterns (`pickle.load`, `shell=True`, `eval(`, `exec(`), `docs/designs/0005-phase2-adk-graph.md <= 1800` words, and empty diff on `src/curation/`, `src/adapters/gemini_triage_adapter.py`, and `src/adapters/ollama_transport.py`.

## Risks, Security & Rollback

- **Path Traversal on Gate 2 Sheets (`P2-EC-11`):** Mitigated by strict slug regex validation before path construction plus post-resolve `is_relative_to(base_dir)` and atomic `NamedTemporaryFile` + `os.replace`.
- **ADK Node Cloning & Terminal Output Errors:** `Workflow` validates single-terminal emission; routing all termination paths into a single `FinalizeNode` emitting `StudioRunResult` prevents `WorkflowConfigurationError`, while shared run state handles `DynamicNodeScheduler` `model_copy` cloning cleanly.
- **Budget Bypass Risk (`P2-EC-10`):** Mitigated by explicit `_guard_paid_call` checks before every non-local RPC and never catching `BudgetExceededError` inside `Node` handlers.
- **Rollback:** Isolated on `feat/phase2-adk-graph`; reverting PR #6b restores Phase 1 + PR #6a cleanly without touching Context A or concrete adapters.

## Acceptance Rubric

| ID | Scope | Description | Verification Command |
| --- | --- | --- | --- |
| `P2-EC-07` | Repair Cap | Static/render/Gate A errors cap at `compile_tries <= 3` with `0` Vision calls | `pytest -q -k p2_ec07` |
| `P2-EC-08` | Gate B Isolation | 4-arg Zero-History critic, `REVISE -> APPROVE`, `visual_tries <= 3` rescue | `pytest -q -k p2_ec08` |
| `P2-EC-09` | French-First Fan-Out | `fr-FR` master reuse (`0` coder calls), `ar-MA` Gate A override + spot check | `pytest -q -k p2_ec09` |
| `P2-EC-10` | Budget Guard | Paid edges blocked by `MonthlyBudgetGuard`; `zero_cost_local` bypasses `$30` cap | `pytest -q -k p2_ec10` |
| `P2-EC-11` | HITL Gate 2 | `../escape` rejected; atomic sheet + pause (`0` downstream) + resume (`0` script) | `pytest -q -k p2_ec11` |
| `P2-EC-13` | Hybrid Escalation | `hybrid_ultra_v1` Attempt 1–2 `gemma4:26b`, Attempt 3 & Gate B `gemini-3.8-flash` | `pytest -q -k p2_ec13` |
| `P2-G1` | ADK Quarantine | `google.adk` exclusively in `graph.py`; `0` `src.adapters` or model literals | `pytest -q -k quarantine` |
| `CI` | Repo Gates | Full `pytest`, `ruff check`, `ruff format --check`, `mypy --strict`, AST audit | `pytest -q && ruff check . && mypy src lucidia_tool.py` |
