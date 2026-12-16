---
id: "0007"
title: "Native ADK 2.16.1 RequestInput HITL Graph, Routers & SqliteSessionService"
tier: full
status: draft
branch: feat/adk-graph-hitl-and-routers
owner: opatesttest100976-lang
---

# 0007 — Native ADK 2.16.1 RequestInput HITL Graph, Routers & SqliteSessionService

## Context & Goals

Earlier Phase 2 Studio orchestration used a boolean `gate2_approved` branch and an external `StudioGraphCheckpoint` JSON file (`studio-render <checkpoint_json>`). Because the project has not launched yet, this design performs a clean-slate replacement with native **`google-adk==2.16.1`** Workflow primitives:

- **Native HITL pauses (`RequestInput` + `rerun_on_resume=True`):** Explicit HITL nodes (`hitl_clarify`, `hitl_gate2`, `hitl_rescue`) yield `google.adk.events.RequestInput` with typed Pydantic v2 `response_schema` contracts (`ClarificationResponse`, `Gate2Decision`, `RescueDecision`). On resume via `types.Content` (`adk_request_input` `FunctionResponse`), ADK skips completed upstream nodes automatically with `0` duplicate Stage A/B calls.
- **Explicit Router Nodes & Cyclic Repair/Revision:** Lightweight router nodes (`stage_a_router`, `clarify_router`, `gate2_router`, `stage_b_router`, `stage_c_router`, `rescue_router`) set `ctx.route` and connect via `Edge(..., route=...)`. Gate 2 supports `"approve"`, `"revise"` (looping back to `stage_a` with incremented revision and new `interrupt_id`), and `"reject"` (`REJECTED_AT_GATE2`). Stage B/C retry exhaustion routes to `hitl_rescue` (`"retry_with_guidance"` or `"abort"`).
- **JSON-Safe `ctx.state` & Cross-Process `SqliteSessionService`:** All persistent working state lives in `StudioRunState` (`ctx.state` plain JSON dicts/lists/primitives), while ports remain injected on `StudioGraphOrchestrator` / `StudioStageSteps`. Tests default to `InMemorySessionService()`, and the CLI (`studio-draft` / `studio-resume`) persists sessions in local-disk `SqliteSessionService` (never `/content/drive`).

Non-Goals:
- Zero changes to `src/curation/`, `src/studio/static_guard.py`, `src/adapters/studio_llm_adapter.py`, or `pyproject.toml`.
- Native multi-turn `BaseLlm` + `SkillToolset` + plugins remain deferred to the follow-up PR; human notes are persisted and rendered on regenerated Gate 2 sheets here.

## Graph Topology

```mermaid
flowchart TD
    START((START)) --> stage_a --> stage_a_router
    stage_a_router -->|clarify| hitl_clarify --> clarify_router
    stage_a_router -->|gate2| hitl_gate2
    clarify_router -->|redraft| stage_a
    clarify_router -->|gate2| hitl_gate2
    hitl_gate2 --> gate2_router
    gate2_router -->|revise| stage_a
    gate2_router -->|reject| finalize
    gate2_router -->|approve| stage_b --> stage_b_router
    stage_b_router -->|rescue| hitl_rescue
    stage_b_router -->|stage_c| dispatch
    dispatch -->|scene_coder| scene_coder
    dispatch -->|static_guard| static_guard
    dispatch -->|finalize| finalize((END))
    scene_coder -->|static_guard| static_guard
    scene_coder -->|failed| stage_c_router
    static_guard -->|render| render
    static_guard -->|failed| stage_c_router
    render -->|gate_a| gate_a
    render -->|failed| stage_c_router
    gate_a -->|gate_b| gate_b
    gate_a -->|failed| stage_c_router
    gate_b --> stage_c_router
    stage_c_router -->|retry| scene_coder
    stage_c_router -->|next_locale| dispatch
    stage_c_router -->|rescue| hitl_rescue
    hitl_rescue --> rescue_router
    rescue_router -->|retry| scene_coder
    rescue_router -->|abort| dispatch
    rescue_router -->|stage_b| stage_b
```

## Module Layout & Quarantine

1. **`src/studio/graph_state.py` (pure, zero `google.*`):** Strict frozen HITL contracts (`Gate2Decision`, `ClarificationResponse`, `RescueDecision`, `PendingHitlInterrupt`, `StudioGraphStatus`, `StudioGraphResult`), `hitl_kind_for_interrupt()`, JSON-safe `LocaleBuffer` and `StudioRunState`, plus `write_gate2_review_sheet()` and `order_locales_french_first()`.
2. **`src/studio/graph_steps.py` (pure, zero `google.*`):** `StudioStageSteps` encapsulating Stage A/B/C port calls, `MonthlyBudgetGuard` preflight checks, deterministic `interrupt_spec()`, `apply_hitl_response()`, and `route_rescue()` so `src/studio/graph.py` stays `<= 350` logical lines.
3. **`src/studio/graph.py` (quarantined ADK):** Sole `src/studio/` module importing `google.adk`. Builds the 18-node `Workflow` and exposes `StudioGraphOrchestrator.start()` / `.resume()` and `load_session_state()`. Builds `FunctionResponse` resume `Content` via `Event.model_validate` so `google.genai` stays out of `src/studio/`.
4. **CLI & Colab (`lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `notebooks/colab_gpu_studio_runbook.ipynb`):** Replaces `studio-render` / `--checkpoint-out` with `studio-draft` (`--session-db`, JSON summary output) and `studio-resume` (`--session-id`, `--interrupt-id`, `--decision`, `--notes`, `--skip-unclear`), using local `adk_sessions.db` with WAL-safe `.backup()` snapshots to Drive.

## Verification

- Hermetic `pytest -q` covering `P2-G1`, `P2-EC-07`–`P2-EC-13`, cross-instance `SqliteSessionService` resume, Gate 2 `revise`/`reject`, clarification `skip`/redraft, Stage B/C rescue, CLI `studio-draft` -> `studio-resume`, and Colab notebook drift checks.
- `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `<= 350` logical LOC, `>= 5%` `#` comment density, and zero security regressions.
