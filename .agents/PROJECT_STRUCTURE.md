# lucidiA-lab — Project Structure

On-demand architecture and directory map (not loaded into `always_on` context). Authoritative spec: [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

## Current Repository State

Greenfield specification stage — only `docs/ARCHITECTURE.md` and the `.agents/` harness exist today. Production modules, `pyproject.toml`, and CI land across the 3 atomic Phase 1 PRs below.

## Bounded Contexts & Data Flow

1. **Context A — Adaptive Scraping & Multi-Lingual Curation (Phase 1, Python):**
   - 6 seed sources (HTTPS allowlist + `robots.txt`) -> `SourceRegistry` & 3-tier escalation:
     - **Tier 1:** Feed / Sitemap (`httpx` + `ETag`/`If-Modified-Since`).
     - **Tier 2:** Static HTML / JSON-LD / bounded BFS (`max_depth <= 2`, prefix-locked).
     - **Tier 3:** Playwright XHR JSON interception first, ARIA/landmark DOM fallback (media blocked, `<= 15s` timeout, `try/finally` close).
   - Pure normalizer (`HTML -> NFC Markdown`, IPI strip, SHA-256, `delta_ratio`, 64-bit SimHash) -> SQLite WAL repository (`O(1)` `executemany` commits + `MonthlyBudgetGuard`).
   - Stage-0 deterministic pre-filter (`< 2ms`, `0` tokens) -> Stage-1 batched Gemini Flash triage (`5–10` items/RPC, 5-axis `AudienceProfile` rubric) -> **HITL Gate 1** (approve format + `target_locales`).
2. **Handoff Contract — `SynthesisBrief` v1:** Immutable, language-neutral JSON (`brief_id`, `schema_version`, `source_locale`, `target_locales`, `audience_profile_id`, `primary_url`, `clustered_source_urls`, `cc_by_attribution_lines`, `merged_source_markdown`, `target_format`, `learner_angles_by_locale`, `preserved_tech_terms`, `brief_sha256`).
3. **Context B — Multi-Lingual Synthesis & Manim Studio (Phase 2, Python):**
   - Master `SceneBlueprint` (zero hardcoded natural language) + externalized `locales/<bcp47>.json` + `LocaleFontProfile` (LTR/RTL) + `PhoneticGlossary` -> **HITL Gate 2**.
   - Audio-first `TtsPort` + local `faster-whisper` `AudioQaPort` -> `alignment.json` -> `lucidia_manim_kit` (`Manim CE v0.20+`, `16:9` & `9:16`) -> QA Gate A (pixel edge scan) -> FFmpeg stitcher (`tpad` freeze-frame safety, `.srt`, `shell=False`) -> QA Gate B (independent Vision critic, `<= 2` loops).

## Target Directory Layout

```text
lucidiA-lab/
├── AGENTS.md                              # Always-on thin harness guide
├── .agents/                               # Harness config, PROJECT_RULES.md, on-demand docs
├── .github/workflows/ci.yml               # [PR #1] pytest + ruff + mypy + domain purity check
├── docs/
│   ├── ARCHITECTURE.md                    # Locked v1 architecture & Phase 1 engineering spec
│   ├── designs/                           # Tier 2/3 design specs (hb design-lint)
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
    ├── ports/                             # [PR #1] Pure typing.Protocol Hexagonal boundaries
    │   ├── storage_port.py
    │   ├── fetcher_port.py
    │   └── llm_port.py
    ├── adapters/                          # [PR #2] Imperative shell (Network, Browser, SQLite WAL, LLM)
    │   ├── source_registry.py
    │   ├── http_batch_client.py           # Pooled httpx.AsyncClient + Semaphore(4) + HostRateLimiter + SSRF hook
    │   ├── tier1_feed_adapter.py
    │   ├── tier2_doc_adapter.py
    │   ├── tier3_browser_adapter.py       # Playwright XHR interception + media blocking + try/finally cleanup
    │   ├── sqlite_repository.py           # 7-table WAL schema + executemany commits + MonthlyBudgetGuard
    │   ├── gemini_triage_adapter.py       # Batched Gemini Flash (5-10 items/RPC) + IPI fence
    │   └── fakes/fake_ports.py            # Stateful in-memory fakes recording batch/db/llm call metrics
    ├── application/                       # [PR #3] Use-case orchestrators injecting Ports
    │   ├── discovery_pipeline.py
    │   ├── curation_pipeline.py
    │   └── test_pipelines.py              # Full hermetic suite (< 2s, 0 real sockets)
    └── studio/                            # [Phase 2] Clean-room lucidia_manim_kit + QA gates
```

## SQLite WAL Schema (`src/adapters/sqlite_repository.py`)

7 normalized tables: `SOURCES`, `CONTENT_ITEMS`, `CONTENT_REVISIONS`, `TRIAGE_EVALUATIONS`, `HITL_DECISIONS`, `SYNTHESIS_BRIEFS`, and `API_BUDGET_LEDGER`.

## Phase 1 Atomic PR Roadmap (`<= 400` Logical Lines Diff / PR)

- **PR #1 — Scaffold, CI & Pure Hexagonal Curation Core (`src/curation/`, `src/ports/`):** Covers `EC-01`, `EC-03`, `EC-11`, `EC-12`, `EC-15`, `EC-16`.
- **PR #2 — Imperative Shell Adapters & Stateful Fakes (`src/adapters/`):** Covers `EC-02`, `EC-04`, `EC-05`, `EC-06`, `EC-09`.
- **PR #3 — Application Pipelines, CLI & Live 6-Source Dry-Run (`src/application/`, `lucidia_tool.py`):** Covers `EC-07`, `EC-08`, `EC-10`, `EC-13`, `EC-14`.
