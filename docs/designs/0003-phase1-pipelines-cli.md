---
id: "0003"
title: "Phase 1 PR #3: Context A Application Pipelines & CLI"
tier: full
status: draft
branch: feat/phase1-pipelines-cli
owner: mr-fred
---

# 0003 — Phase 1 Context A Application Pipelines & CLI

## Context & Goals

Phase 1 PR #1 locked the pure hexagonal core (`src/curation/`) and Protocol ports (`src/ports/`), and PR #2 implemented the real SQLite WAL, HTTPX batch, robots, Playwright, Gemini, and deterministic fake adapters (`src/adapters/`). PR #3 completes Context A by wiring those pure functions and ports into two plain `asyncio` application pipelines under `src/application/` plus the thin composition CLI `lucidia_tool.py`.

Goals for PR #3:
- Close the remaining Phase 1 edge cases (`EC-07`, `EC-08`, `EC-09`, `EC-10`, `EC-13`, `EC-14`) under hermetic `< 2s` tests with `0` real network sockets.
- Preserve `deps = []` purity in `src/curation/` and keep `src/application/` free of direct I/O imports (`httpx`, `sqlite3`, `playwright`, `google`, `google_adk`, `src.adapters`).
- Keep every non-test `.py` file `<= 350` physical/logical code lines, `>= 5.0%` `#` comment density across all Python files, and atomic commits `<= 400` diff lines.

## Architecture & Interfaces

```mermaid
flowchart LR
    CLI["lucidia_tool.py"] --> DP["DiscoveryPipeline"]
    CLI --> CP["CurationPipeline"]
    DP --> SRC["SourceRegistry & Tier1/2/3 Ports"]
    DP --> STO["StoragePort & SqliteRepository"]
    CP --> STO
    CP --> LLM["LlmPort & MonthlyBudgetGuard"]
    CP --> OUT["Gate 1 Digest & SynthesisBrief JSON"]
```

### Discovery Orchestration (`src/application/discovery_pipeline.py`)

`DiscoveryPipeline` orchestrates the 6 official seed sources across `TIER1_FEED`, `TIER2_HTML`, and `TIER3_BROWSER` using private structural `typing.Protocol` interfaces and `StoragePort`:

```python
@dataclass(frozen=True, slots=True)
class DiscoveryRunReport:
    sources_polled: int
    tier1_hits: int
    tier2_fetches: int
    tier3_fetches: int
    not_modified_skips: int
    unchanged_skips: int
    clustered_duplicates: int
    new_or_updated_items: int
    errors: tuple[str, ...]

class DiscoveryPipeline:
    async def run(
        self,
        *,
        source_ids: Sequence[str] | None = None,
        now_iso: str | None = None,
    ) -> DiscoveryRunReport: ...
```

Key invariants:
- Seeds all sources via `storage.upsert_sources(...)` before polling and tracks HTTP `(etag, last_modified)` conditionally (`EC-04`).
- Falls back across candidate feed URLs on `FetchError`, expands `<= 2` `<sitemapindex>` child sitemaps, isolates cross-domain redirect failures on feed batches, and handles bounded BFS (`EC-07`) and Tier 3 catalog extraction.
- Clusters cross-source SimHash/Jaccard `>= 0.75` items (`EC-08`) and persists discovered items plus revisions in one `storage.save_discovery_batch(...)` commit (`EC-09`).

### Curation, Budget & HITL Export (`src/application/curation_pipeline.py`)

`CurationPipeline` drives Stage-0 pre-filtering, guarded Stage-1 LLM triage, HITL Gate 1 Markdown digest export, and multi-source `SynthesisBrief` v1 export:

```python
@dataclass(frozen=True, slots=True)
class TriageRunReport:
    stage0_passed: int
    stage0_rejected: int
    llm_batches: int
    triaged_candidates: int
    rejected_low_signal: int
    estimated_cost_usd: float
    unknown_ids_skipped: int

class CurationPipeline:
    def run_stage0(
        self, *, limit: int = 200, now_iso: str | None = None
    ) -> tuple[list[ContentItem], list[ContentItem]]: ...
    async def run_triage(
        self,
        *,
        profile_id: str = "francophone_africa_v1",
        billing_month: str | None = None,
        allow_soft_override: bool = False,
        batch_size: int = 8,
        limit: int = 100,
        now_iso: str | None = None,
    ) -> TriageRunReport: ...
```

```python
class CurationPipeline:
    def export_gate1_digest(
        self, out_path: Path, *, limit: int = 50, now_iso: str | None = None
    ) -> Path: ...
    def approve_and_export_brief(
        self,
        item_id: str,
        briefs_dir: Path,
        *,
        target_locales: Sequence[str],
        target_format: VideoFormat = VideoFormat.DUAL_FUNNEL,
        preserved_tech_terms: Sequence[str] = (),
        now_iso: str | None = None,
    ) -> tuple[SynthesisBrief, Path]: ...
```

Key invariants:
- `CurationPipeline` defaults `model_name` to `"gemini-3.8-flash"`, enforces `MonthlyBudgetGuard` (`USD 25` soft stop / `USD 30` hard cap) prior to every paid LLM RPC (`EC-13`), skips hallucinated/duplicate `item_id` values with warning logs, and commits batches in `O(1)` writes (`EC-10`).
- Merges clustered children (`list_clustered_children`), validates locale profiles (`EC-14`), asserts `verify_brief_integrity(brief)`, rejects path-traversal `item_id` escapes, and writes files atomically.

### Thin Composition CLI (`lucidia_tool.py`)

`lucidia_tool.py` owns CLI argument parsing and resource lifetimes (`with SqliteRepository(...)`, `async with HttpBatchClient(...)`, and Playwright `try/finally`):

```python
def build_parser() -> argparse.ArgumentParser: ...
async def run_async_cli(argv: Sequence[str] | None = None) -> int: ...
def main(argv: Sequence[str] | None = None) -> int: ...
```

Supports `discover`, `triage [--profile ...] [--allow-soft-override] [--dry-run-llm] [--llm-backend {gemini,ollama}] [--model ...] [--ollama-url ...]`, `digest`, `approve`, and `budget`. Precedence in `_triage`: `--dry-run-llm` uses `FakeBatchTriageLlm` (`dry-run-fake-llm`, zero ledger writes); `--llm-backend ollama` defaults to `gemma4` via `OllamaJsonTransport` with `zero_cost_local=True` (no paid budget caps); `--llm-backend gemini` defaults to `gemini-3.8-flash` guarded by `MonthlyBudgetGuard`.

## Alternatives Considered

- **Direct adapter imports inside `src/application/`:** Rejected because direct coupling prevents hermetic fake testing and violates clean hexagonal dependency inversion; structural `Protocol` injection keeps `src/application/` testable with `FakeStorage`, `FakeLlm`, and in-memory transport fakes.
- **Early ADK / AGY workflow graph inside Phase 1:** Rejected by architecture invariant; plain Python `asyncio` pipelines stay deterministic, lightweight, and free of Context B orchestration dependencies.
- **SQL per-item queries inside `CurationPipeline` loops:** Rejected to prevent N+1 database roundtrips; `StoragePort` adds batched `json_each(?)` revision, evaluation, and cluster-child queries (`sqlite_schema.py` + `sqlite_repository.py`).

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1: Design & Application Purity Gate | Docs & Tests | `docs/designs/0003-phase1-pipelines-cli.md`, `src/application/__init__.py`, `src/application/test_pipelines.py` | `pytest -q src/application/test_pipelines.py -k "purity"` | 210 |
| Slice 2: SQLite Static Schema Extraction | Storage | `src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`, `docs/designs/0002-phase1-adapters-fakes.md` | `pytest -q src/adapters/test_adapters.py -k "sqlite"` | 190 |
| Slice 3: Normalizer Flag & Batched Port Reads | Ports & Storage | `src/curation/content_normalizer.py`, `src/ports/storage_port.py`, `src/adapters/sqlite_repository.py`, `src/adapters/fakes/fake_ports.py` | `pytest -q -k "batched or markdown"` | 260 |
| Slice 4: Adaptive 3-Tier Discovery Pipeline | Application | `src/application/_protocols.py`, `src/application/discovery_pipeline.py`, `src/application/test_pipelines.py` | `pytest -q src/application/test_pipelines.py -k "ec07 or ec08 or ec09 or discovery"` | 340 |
| Slice 5: Guarded Curation & HITL Brief Export | Application | `src/application/curation_pipeline.py`, `src/application/test_pipelines.py` | `pytest -q src/application/test_pipelines.py -k "ec10 or ec13 or ec14 or curation"` | 350 |
| Slice 6: Thin CLI & Extended CI Gate | CLI & CI | `lucidia_tool.py`, `.github/workflows/ci.yml`, `src/application/test_pipelines.py` | `pytest -q && ruff check . && mypy src lucidia_tool.py` | 310 |
| Slice 7: Scorecard & Evidence Sync | Docs | `docs/plans/PLAN.md`, `docs/plans/scorecard.json` | `hb check && hb drift --mode blocking docs/designs/0003-phase1-pipelines-cli.md .` | 160 |

## Verification Plan

- **Hermetic Suite (`< 2s`, `0` sockets):** `pytest -q` covering `EC-01` through `EC-16`, `src/application/` import isolation, SQLite batch reads, and CLI subcommands via `--dry-run-llm` / fakes.
- **Static & Spec Gates:** `ruff check .`, `ruff format --check .`, `mypy src lucidia_tool.py`, `hb check`, `hb design-lint`, and `hb drift --mode blocking` on `0001` (`src`), `0002` (`src/adapters`), and `0003` (`.`).
- **Line & Security Gates:** Every non-test `.py` file `<= 350` physical/logical code lines, net new PR #3 non-test logical LOC `<= 500`, `>= 5.0%` `#` comment density across all Python files, and zero banned security constructs.
- **Live 6-Source Dry-Run (`P1-G5`):** Execute two consecutive `discover` runs, `triage --dry-run-llm`, `digest`, and `approve --format DUAL_FUNNEL --locales fr-FR,en-US`, verify `SynthesisBrief` integrity, and remove `data/` before push.

## Risks, Security & Rollback

- **Prompt Injection / Path Traversal:** Untrusted item content enters Stage-1 exclusively through `fence_untrusted_content()`; `approve_and_export_brief` validates `brief_id` slugs and resolved path containment inside `briefs_dir` (`ValueError`/`LucidiaError`).
- **Live Feed Fluctuation:** If a seed candidate feed URL returns HTTP 404 or an individual feed item redirects off-host, `DiscoveryPipeline` isolates errors per URL/feed without aborting remaining sources.
- **Budget Overrun:** `MonthlyBudgetGuard` checks estimated batch spend before every paid RPC and refuses at `USD 25` soft stop / `USD 30` hard cap (`EC-13`).
- **Rollback:** All changes live on `feat/phase1-pipelines-cli`; reverting the PR cleanly restores prior repository state without altering Phase 1 database migrations.

## Acceptance Rubric

- All `EC-01`–`EC-16` edge-case requirements have automated green tests under `pytest -q` in `< 2s`.
- `ruff check .`, `ruff format --check .`, `mypy src lucidia_tool.py`, `hb check`, and `hb drift --mode blocking` exit `0`.
- Live 6-source dry-run produces conditional `304`/unchanged skips on pass 2 and exports a schema-valid `SynthesisBrief` (`["fr-FR", "en-US"]`) with verified SHA-256 checksums.
