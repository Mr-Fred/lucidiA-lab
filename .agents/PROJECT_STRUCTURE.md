# lucidiA-lab — Project Structure

On-demand architecture and directory map (not loaded into `always_on` context). Authoritative spec: [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

## Current Repository State

Phase 1 (PRs #1–#3 + loopback `OllamaJsonTransport`), Phase 2 (PRs #6a, #6b, #7a, #17–#18), and Phase 3 Track A/B (PRs #33–#40) establish Context A curation, pure Studio contracts (`src/studio/`), Plane 2 ADK 2.0 graph orchestration (`src/studio/graph.py`), clean-room `lucidia_manim_kit/` and `lucidia_remotion_kit/`, concrete Studio LLM/Vision/TTS/ASR/Renderer and multi-modal media worker adapters (`src/adapters/`), and thin CLI handlers (`lucidia_tool.py`).

## Bounded Contexts & Data Flow

1. **Context A — Adaptive Scraping & Multi-Lingual Curation (Phase 1, Python):**
   - 6 seed sources (HTTPS allowlist + `robots.txt`) -> `SourceRegistry` & 3-tier escalation:
     - **Tier 1:** Feed / Sitemap (`httpx` + `ETag`/`If-Modified-Since`).
     - **Tier 2:** Static HTML / JSON-LD / bounded BFS (`max_depth <= 2`, prefix-locked).
     - **Tier 3:** Playwright XHR JSON interception first, ARIA/landmark DOM fallback (media blocked, `<= 15s` timeout, `try/finally` close).
   - Pure normalizer (`HTML -> NFC Markdown`, IPI strip, SHA-256, `delta_ratio`, 64-bit SimHash) -> SQLite WAL repository (`O(1)` `executemany` commits + `MonthlyBudgetGuard`).
   - Stage-0 deterministic pre-filter (`< 2ms`, `0` tokens) -> Stage-1 batched Gemini Flash triage (`5–10` items/RPC, 5-axis `AudienceProfile` rubric) -> **HITL Gate 1** (approve format + `target_locales`).
2. **Handoff Contract — `SynthesisBrief` v1:** Immutable, language-neutral JSON (`brief_id`, `schema_version`, `source_locale`, `target_locales`, `audience_profile_id`, `primary_url`, `clustered_source_urls`, `cc_by_attribution_lines`, `merged_source_markdown`, `target_format`, `learner_angles_by_locale`, `preserved_tech_terms`, `brief_sha256`).
3. **Context B — Multi-Lingual Clean-Room Studio (Phase 2, Python — 3-Plane Architecture):**
   - **Plane 1 — Context A Plain Python & Pure Core / Ports / Adapters (`src/curation/`, pure `src/studio/` incl. `graph_state.py` & `graph_steps.py`, `src/ports/`, `src/adapters/`, `src/application/`):** Pure domain contracts (`VisualStyle`, `AspectProfile`, `AlignmentTrack.at_word()`, `ModelRoutingProfile` + Attempt-3 escalation, `LocalizedScriptPack` with `X1000X` masking + **HITL Gate 2**, AST/JS static guards, Unicode `NFC` Audio QA, `evaluate_gate_a`, plus `StudioGraphStatus`, `LocaleSceneResult`, `Gate2Decision`, `ClarificationResponse`, `RescueDecision`, `PendingHitlInterrupt`, `StudioGraphResult`, `order_locales_french_first`, `write_gate2_review_sheet`), 7 `@runtime_checkable` Protocols in `src/ports/studio_port.py` (including `StudioBudgetGuardPort` and 4-param Zero-History `VisionCriticPort`), stateful fakes (`fake_studio_ports.py`), and `MonthlyBudgetGuard`. Zero `google.adk` imports in Plane 1.
   - **Plane 2 — ADK 2.16.1 Graph (`src/studio/graph.py`, PR #6b + native HITL refactor):** Sole `src/studio/` module importing `google.adk` (`P2-G1` quarantine), implementing `StudioGraphOrchestrator.start()` / `.resume()` and `build_studio_workflow()` with `RequestInput` HITL nodes (`hitl_clarify`, `hitl_gate2`, `hitl_rescue`), explicit router nodes, JSON-safe `ctx.state`, Stage A/B/C bounded loops, Attempt-3 escalation, French-first master reuse, Gate A, Zero-History Gate B, and per-role `StudioBudgetGuardPort` checks.
   - **Plane 3 — Concrete Studio Adapters & Clean-Room `lucidia_manim_kit/` (PR #7a + PR #17/#18):** Framework-oriented 3-layer agent stack (`src/adapters/agent_runtime/` Layer 1 runtime + pluggable `google_adk` backend, `src/adapters/agents/` Layer 2 isolated vertical slices `blueprint_architect` / `locale_translator` / `scene_coder` / `vision_critic`, and `StudioLlmAdapter` Layer 3 thin facade; see [`docs/designs/0008-framework-oriented-agent-architecture.md`](../docs/designs/0008-framework-oriented-agent-architecture.md)), plus Piper `shell=False`/Gemini TTS + local `faster-whisper` ASR (`studio_audio_adapter.py`), scrubbed `shell=False`/`<= 60s` Manim + FFmpeg (`tpad`, `.srt`, `tile=2x2`) renderer (`manim_renderer_adapter.py`), pure/lazy Manim CE v0.20+ kit (`lucidia_manim_kit/`), and lazy `studio-draft` / `studio-resume` (`--agent-framework`) / `studio-smoke` CLI handlers (`lucidia_tool.py` + `studio_cli_runner.py`) backed by local `SqliteSessionService`.

## Target Directory Layout

```text
lucidiA-lab/
├── AGENTS.md                              # Always-on thin harness guide
├── .agents/                               # Harness config, PROJECT_RULES.md, on-demand docs
├── .github/workflows/ci.yml               # [PR #1+#7a] pytest + ruff + mypy + security grep (incl. lucidia_manim_kit)
├── docs/
│   ├── ARCHITECTURE.md                    # Locked v1 architecture & Phase 1/2 engineering spec
│   ├── designs/                           # Tier 2/3 design specs (`0001`–`0006`, hb design-lint)
│   ├── plans/                             # Compiled execution plans & scorecards (hb plan)
│   └── adr/                               # Architecture Decision Records
├── pyproject.toml                         # [PR #1+#7a] Packaging, optional `studio` & `media` extras, ruff/mypy/pytest config
├── lucidia_tool.py                        # [PR #3+#7a] Thin CLI (discover, triage, digest, approve, budget, studio-draft, studio-resume, studio-smoke)
├── data/                                  # Git-ignored runtime artifacts (lucidia.db, digests/, briefs/, reviews/, studio/)
├── lucidia_manim_kit/                     # [PR #7a] Clean-room Manim CE v0.20+ layout, BeatClock, LocaleStringTable, SRT & lazy builders
│   ├── __init__.py                        # Sorted explicit exports (__all__)
│   ├── layout.py                          # Pure Python CanvasLayout (16:9/9:16), BeatClock, LocaleStringTable, wrap_localized_text, srt_from_alignment
│   ├── components.py                      # Lazy Manim CE builders: safe_text, code_card, architecture_dag, dim_and_reveal_tex, attribution_footer
│   └── test_manim_kit.py                  # Hermetic tests for layout, clock, NFC/RTL wrapping, SRT, and lazy manim builders
├── notebooks/
│   └── colab_gpu_studio_runbook.ipynb     # [PR #10] Zero-cost (`USD 0.00`) Colab GPU Studio runbook & fail-closed preflight gate
└── src/
    ├── curation/                          # [PR #1] 100% pure functional core (deps = []; ZERO I/O)
    ├── ports/                             # Pure typing.Protocol Hexagonal boundaries (incl. studio_port.py)
    ├── adapters/                          # [PR #2+#7a] Imperative shell (Network, Browser, SQLite WAL, LLM, Studio Media, Fakes)
    │   ├── source_registry.py
    │   ├── budget_guard.py                # MonthlyBudgetGuard ($25 soft / $30 hard cap)
    │   ├── http_batch_client.py           # Pooled httpx.AsyncClient + Semaphore(4) + HostRateLimiter + SSRF hook
    │   ├── robots_adapter.py              # CachedRobotsGuard
    │   ├── tier1_feed_adapter.py
    │   ├── tier2_doc_adapter.py
    │   ├── tier3_browser_adapter.py       # Playwright XHR interception + media blocking + try/finally cleanup
    │   ├── sqlite_schema.py               # Static 7-table WAL DDL
    │   ├── sqlite_repository.py           # SQLite WAL + O(1) executemany commits
    │   ├── gemini_triage_adapter.py       # Batched Gemini Flash (5-10 items/RPC) + IPI fence
    │   ├── ollama_transport.py            # Loopback-only Ollama /api/chat JSON transport
    │   ├── studio_json_transport.py       # [PR #7a] Dynamic Gemini (AFC disabled) & loopback Ollama JSON/multimodal transport
    │   ├── agent_runtime/                 # [PR #17] Layer 1 framework-agnostic runtime, shared ToolRegistry, StopReason transport & quarantined ADK backend
    │   ├── agents/                        # [PR #18] Layer 2 isolated vertical slices (blueprint_architect, locale_translator, scene_coder, vision_critic)
    │   ├── studio_llm_adapter.py          # [PR #18] Layer 3 thin hexagonal facade delegating ports to Layer 2 agent slices
    │   ├── test_antipatterns.py           # [PR #18] Static AST & runtime anti-pattern boundaries for Layers 2 & 3
    │   ├── studio_audio_adapter.py        # [PR #7a] PiperTtsAdapter, StudioTtsAdapter, LocalFasterWhisperAdapter, phonetic glossary
    │   ├── studio_cli_runner.py           # [PR #7a] Lazy Studio CLI draft/resume/smoke handlers over SqliteSessionService
    │   ├── ffmpeg_frame_telemetry.py      # [PR #7a] Aspect-aware 9:16/16:9 flags and raw FFmpeg luma/hash Gate A parser
    │   ├── manim_renderer_adapter.py      # [PR #7a] Sandboxed Manim + FFmpeg (tpad, .srt, 2x2 contact sheet) with scrubbed env
    │   ├── test_adapters.py               # Co-located hermetic Context A adapter tests
    │   ├── test_studio_adapters.py        # [PR #7a] Hermetic Studio adapter, P2-EC-12, and CLI E2E tests
    │   ├── test_colab_notebook.py         # [PR #10] CI drift-guard for Colab notebook nbformat, AST, CLI flags, SQL schema & Cell 5 gate
    │   └── fakes/
    │       ├── fake_ports.py              # Stateful Context A fakes recording batch/db/llm call metrics
    │       └── fake_studio_ports.py       # [PR #6a] Stateful fakes for all 6 studio_port protocols
    ├── application/                       # [PR #3] Use-case orchestrators injecting Ports
    └── studio/                            # [PR #6a/b] Pure Studio Core + ADK-free graph_state + quarantined Plane 2 graph.py
```

## SQLite WAL Schema (`src/adapters/sqlite_repository.py`)

7 normalized tables: `SOURCES`, `CONTENT_ITEMS`, `CONTENT_REVISIONS`, `TRIAGE_EVALUATIONS`, `HITL_DECISIONS`, `SYNTHESIS_BRIEFS`, and `API_BUDGET_LEDGER`.

## Phase 1 & Phase 2 Roadmap

- **PR #1–#3 (Phase 1):** Pure curation core, Context A adapters/fakes, application pipelines, and CLI.
- **PR #6a (`feat/phase2-studio-core`):** Pure Studio Core, routing, `src/ports/studio_port.py`, and stateful fakes (`P2-EC-01`–`P2-EC-06`, `P2-EC-13`).
- **PR #6b (`feat/phase2-adk-graph`):** ADK 2.0 Graph Macro-Orchestrator, pure graph state, and `StudioBudgetGuardPort` (`P2-EC-07`–`P2-EC-11`, `P2-G1`).
- **PR #7a (`feat/phase2-manim-adapters`):** Clean-room `lucidia_manim_kit/`, concrete Studio LLM/Vision/TTS/ASR/Renderer adapters, `studio-draft`/`studio-render` CLI commands, and `P2-EC-12`.
- **Native ADK HITL (`feat/adk-graph-hitl-and-routers`):** Native `RequestInput` HITL nodes (`clarify`, `gate2`, `rescue`), explicit router nodes, JSON-safe `StudioRunState`, cross-process `SqliteSessionService`, and `studio-draft`/`studio-resume` CLI commands.
- **PR #17–#18 (`0008` Framework-Oriented Agent Runtime & Vertical Slices):** Layer 1 `src/adapters/agent_runtime/` (`AgentBundle`, shared `ToolRegistry`, multi-turn `StudioChatTransport`, quarantined `backends/google_adk/`), Layer 2 isolated agent packages under `src/adapters/agents/`, Layer 3 thin `StudioLlmAdapter` facade, `--agent-framework` CLI selection, and `test_antipatterns.py` AST boundary suite.
- **Phase 3 Track A (`0011`, PRs #33–#36):** Remotion motion graphics kit (`lucidia_remotion_kit/`), pure `src/studio/remotion_linter.py`, `src/adapters/remotion_renderer_adapter.py`, shared `src/adapters/ffmpeg_media_finalizer.py`, and isolated `src/adapters/agents/remotion_coder/` slice (plus `scene_coder` -> `manim_coder` rename).
- **Phase 3 Track B (`0012`, PRs #37–#40):** Media worker ports (`src/ports/media_worker_port.py`), `src/adapters/_media_enrichment_planner.py`, `src/adapters/studio_media_enricher.py`, `src/adapters/colab_media_worker_server.py`, and Media-First Native Composition (`MediaLayer.tsx`, `KineticCaptions.tsx`, two-pass `loudnorm`, `blackdetect=d=0.05`).
