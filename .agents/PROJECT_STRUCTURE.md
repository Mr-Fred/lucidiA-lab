# lucidiA-lab — Project Structure

On-demand architecture and directory map (not loaded into `always_on` context). Authoritative spec: [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

## Current Repository State

Phase 1 (PRs #1–#3 + loopback `OllamaJsonTransport`) and Phase 2 PR #6a (`feat/phase2-studio-core`) establish Context A curation and pure Studio domain contracts (`src/curation/`, `src/ports/`, `src/adapters/`, `src/application/`, `src/studio/`, `lucidia_tool.py`, `.github/workflows/ci.yml`, `pyproject.toml`). Phase 2 PR #6b (`feat/phase2-adk-graph`) adds `StudioBudgetGuardPort` (`src/ports/studio_port.py`), pure ADK-free graph state (`src/studio/graph_state.py`), Plane 2 ADK 2.0 graph orchestration (`src/studio/graph.py`), and hermetic graph tests (`src/studio/test_studio_graph.py`), while Plane 3 optional AGY SDK plug-ins and concrete Studio media adapters are deferred to PR #6c+.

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
   - **Plane 1 — Context A Plain Python + Pure Core / Ports / Adapters (`src/curation/`, pure `src/studio/` incl. `graph_state.py`, `src/ports/`, `src/adapters/`, `src/application/`):** Pure domain contracts (`VisualStyle`, `AspectProfile`, `AlignmentTrack.at_word()`, `ModelRoutingProfile` + Attempt-3 escalation, `LocalizedScriptPack` with `X1000X` masking + **HITL Gate 2**, AST/JS static guards, Unicode `NFC` Audio QA, `evaluate_gate_a`, plus `StudioRunStatus`, `LocaleSceneResult`, `StudioGraphCheckpoint`, `StudioRunResult`, `order_locales_french_first`, `write_gate2_review_sheet`), 7 `@runtime_checkable` Protocols in `src/ports/studio_port.py` (including `StudioBudgetGuardPort` and 4-param Zero-History `VisionCriticPort`), stateful fakes (`fake_studio_ports.py`), and `MonthlyBudgetGuard`. Zero `google.adk` imports in Plane 1.
   - **Plane 2 — ADK 2.0 Graph (`src/studio/graph.py`, PR #6b):** Sole module importing `google.adk` (`P2-G1` quarantine), implementing `StudioGraphOrchestrator` and `build_studio_workflow()` across Stage A (blueprint, localization, atomic Gate 2 pause/resume), Stage B (audio-first TTS + ASR QA), and Stage C (6-node bounded repair loop, French-first master reuse, Gate A, Zero-History Gate B, and per-role `StudioBudgetGuardPort` checks) with zero `src.adapters.*` imports or hardcoded model literals.
   - **Plane 3 — Optional AGY SDK Plug-In (PR #6c+):** Optional external AGY SDK plug-in endpoints and concrete Studio media adapters (`TtsPort`, `faster-whisper`, `lucidia_manim_kit`, FFmpeg `shell=False`) isolated behind Plane 1 Ports.

## Target Directory Layout

```text
lucidiA-lab/
├── AGENTS.md                              # Always-on thin harness guide
├── .agents/                               # Harness config, PROJECT_RULES.md, on-demand docs
├── .github/workflows/ci.yml               # [PR #1] pytest + ruff + mypy + domain purity check
├── docs/
│   ├── ARCHITECTURE.md                    # Locked v1 architecture & Phase 1 engineering spec
│   ├── designs/                           # Tier 2/3 design specs (`0001`–`0005`, hb design-lint)
│   ├── plans/                             # Compiled execution plans & scorecards (hb plan)
│   └── adr/                               # Architecture Decision Records
├── pyproject.toml                         # [PR #1] Packaging, dependencies, ruff/mypy/pytest config
├── lucidia_tool.py                        # [PR #3] Thin CLI (discover, triage, digest, approve, export-brief, budget)
├── data/                                  # Git-ignored runtime artifacts (lucidia.db, digests/, briefs/, reviews/, locales/)
└── src/
    ├── curation/                          # [PR #1] 100% pure functional core (deps = []; ZERO I/O)
    │   ├── exceptions.py                  # LucidiaError hierarchy
    │   ├── content_models.py              # ContentState, VideoFormat, SourceTier, SourceSpec, ContentItem, ContentRevision, BudgetUsageEntry
    │   ├── lifecycle_fsm.py               # 16-state lifecycle FSM validator
    │   ├── url_policy.py                  # HTTPS allowlist, canonical URL normalizer, SSRF & prefix guards
    │   ├── locale_policy.py               # AudienceProfile, LocaleFontProfile, BCP-47 & LTR/RTL resolver
    │   ├── content_normalizer.py          # NormalizedDocument, HTML->MD (NFC), IPI fence, SHA-256, delta_ratio, SimHash
    │   ├── triage_scoring.py              # Stage0Decision, TriageScores, LlmTriageItem, TriageEvaluation, 5-axis rubric
    │   ├── synthesis_brief.py             # SynthesisBrief v1 JSON contract & HITL Gate 1 Markdown digest
    │   └── test_curation.py               # Co-located hermetic unit tests + AST purity gate
    ├── ports/                             # Pure typing.Protocol Hexagonal boundaries
    │   ├── storage_port.py
    │   ├── fetcher_port.py
    │   ├── llm_port.py
    │   └── studio_port.py                 # [PR #6a/b] 7 Studio protocols (incl. StudioBudgetGuardPort) + Tts/Transcription/Render DTOs
    ├── adapters/                          # [PR #2+] Imperative shell (Network, Browser, SQLite WAL, LLM, Fakes)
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
    │   ├── test_adapters.py               # Co-located hermetic adapter tests
    │   └── fakes/
    │       ├── fake_ports.py              # Stateful Context A fakes recording batch/db/llm call metrics
    │       └── fake_studio_ports.py       # [PR #6a] Stateful fakes for all 6 studio_port protocols
    ├── application/                       # [PR #3] Use-case orchestrators injecting Ports
    │   ├── _protocols.py
    │   ├── discovery_pipeline.py
    │   ├── curation_pipeline.py
    │   └── test_pipelines.py              # Full hermetic suite (< 2s, 0 real sockets)
    └── studio/                            # [PR #6a/b] Pure Studio Core + ADK-free graph_state + quarantined Plane 2 graph.py
        ├── __init__.py                    # Sorted explicit exports (__all__, 42 symbols)
        ├── exceptions.py                  # StudioError(LucidiaError) hierarchy
        ├── models.py                      # VisualStyle, AspectProfile, AlignmentTrack, SceneBlueprint, VisualCritiqueVerdict, SceneArtifact
        ├── model_routing.py               # NodeRole, ModelTier, ModelRoutingProfile (Attempt-3 escalation, 3 presets)
        ├── locale_pack.py                 # PhoneticEntry, LocalizedScriptPack, X1000X masking, Gate 2 Markdown
        ├── static_guard.py                # Manim AST allowlist & JS/TS security guards
        ├── audio_qa.py                    # Unicode NFC L/M/N tokenizer & score_transcript_alignment
        ├── pixel_qa.py                    # BoundingBox, FrameTelemetry, GateAReport, evaluate_gate_a
        ├── graph_state.py                 # [PR #6b] Pure ADK-free StudioRunStatus, checkpoints, French-first order, atomic Gate 2 sheet
        ├── graph.py                       # [PR #6b] Sole ADK 2.0 quarantined module (StudioGraphOrchestrator, build_studio_workflow)
        ├── test_studio_core.py            # Co-located hermetic Studio tests (P2-EC-01..06, P2-EC-13, P2-G1 AST purity, fake compliance)
        └── test_studio_graph.py           # [PR #6b] Hermetic ADK 2.0 graph tests (P2-EC-07..11, P2-EC-13, P2-G1 quarantine)
                                           # Note: Plane 3 optional AGY SDK & concrete Studio media adapters deferred to PR #6c+
```

## SQLite WAL Schema (`src/adapters/sqlite_repository.py`)

7 normalized tables: `SOURCES`, `CONTENT_ITEMS`, `CONTENT_REVISIONS`, `TRIAGE_EVALUATIONS`, `HITL_DECISIONS`, `SYNTHESIS_BRIEFS`, and `API_BUDGET_LEDGER`.

## Phase 1 Atomic PR Roadmap (`<= 400` Logical Lines Diff / PR)

- **PR #1 — Scaffold, CI & Pure Hexagonal Curation Core (`src/curation/`, `src/ports/`):** Covers `EC-01`, `EC-03`, `EC-11`, `EC-12`, `EC-15`, `EC-16`.
- **PR #2 — Imperative Shell Adapters & Stateful Fakes (`src/adapters/`):** Covers `EC-02`, `EC-04`, `EC-05`, `EC-06`, `EC-09`.
- **PR #3 — Application Pipelines, CLI & Live 6-Source Dry-Run (`src/application/`, `lucidia_tool.py`):** Covers `EC-07`, `EC-08`, `EC-10`, `EC-13`, `EC-14`.

## Phase 2 Roadmap

- **PR #6a (`feat/phase2-studio-core`) — Pure Studio Core, Routing, Ports & Fakes (`src/studio/`, `src/ports/studio_port.py`, `src/adapters/fakes/fake_studio_ports.py`):** Covers `P2-EC-01`–`P2-EC-06` and `P2-EC-13` (`P2-EC-07`–`P2-EC-12` deferred to PR #6b+); `src/curation/`, `pyproject.toml`, and `src/studio/graph.py` remain untouched/absent.
- **PR #6b (`feat/phase2-adk-graph`) — ADK 2.0 Graph Macro-Orchestrator, Pure Graph State & Budget Guard Port (`src/studio/graph_state.py`, `src/studio/graph.py`, `src/ports/studio_port.py`, `src/studio/test_studio_graph.py`):** Covers `P2-EC-07`–`P2-EC-11`, `P2-EC-13`, and `P2-G1` ADK 2.0 quarantine (`P2-EC-12` remains reserved for PR #6c+); `src/curation/`, `src/adapters/gemini_triage_adapter.py`, and `src/adapters/ollama_transport.py` remain untouched.
- **PR #6c+ — Optional AGY SDK Plug-In & Concrete Studio Media Adapters:** Adds Plane 3 optional AGY SDK plug-in, `lucidia_manim_kit`, TTS/`faster-whisper`/FFmpeg (`shell=False`) adapters, and `P2-EC-12`.
