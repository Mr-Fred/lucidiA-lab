# Execution Plan: Phase 1 PR #2 — Imperative Shell Adapters & Stateful Fakes

- **Design Document:** `0002-phase1-adapters-fakes.md`
- **Tier:** `full`
- **Total Slices:** 8
- **Total Est. LOC:** 2280
- **Max Slice LOC:** 340

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1a: Dependencies, Packages & Registry | Infra & Adapters | `pyproject.toml`, `src/adapters/__init__.py`, `src/adapters/fakes/__init__.py`, `src/adapters/source_registry.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "registry"` | 220 |
| S2 | Slice 1b: Stateful In-Memory Fakes | Fakes | `src/adapters/fakes/fake_ports.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "fake"` | 300 |
| S3 | Slice 2: SQLite WAL & MonthlyBudgetGuard | Storage | `src/adapters/sqlite_repository.py`, `src/adapters/budget_guard.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "sqlite or budget or ec09"` | 340 |
| S4 | Slice 3: Pooled HTTP Batch Client & Robots Guard | Network | `src/adapters/robots_adapter.py`, `src/adapters/http_batch_client.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "ec02 or ec04 or ec09"` | 330 |
| S5 | Slice 4a: Tier 1 Feed & Sitemap Adapter | Scrapers | `src/adapters/tier1_feed_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "tier1 or feed"` | 250 |
| S6 | Slice 4b: Tier 2 Semantic HTML & Bounded BFS | Scrapers | `src/adapters/tier2_doc_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "tier2 or bfs"` | 290 |
| S7 | Slice 5a: Tier 3 Playwright XHR-First Adapter | Browser | `src/adapters/tier3_browser_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "ec05 or ec06"` | 280 |
| S8 | Slice 5b: Batched Gemini Triage & Full CI Gate | LLM | `src/adapters/gemini_triage_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q && ruff check . && ruff format --check . && mypy src` | 270 |

## Execution Checklist

### S1: Slice 1a: Dependencies, Packages & Registry (Infra & Adapters, ~220 LOC)
- [x] Implement scoped files: `pyproject.toml`, `src/adapters/__init__.py`, `src/adapters/fakes/__init__.py`, `src/adapters/source_registry.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "registry"`

### S2: Slice 1b: Stateful In-Memory Fakes (Fakes, ~300 LOC)
- [x] Implement scoped files: `src/adapters/fakes/fake_ports.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "fake"`

### S3: Slice 2: SQLite WAL & MonthlyBudgetGuard (Storage, ~340 LOC)
- [x] Implement scoped files: `src/adapters/sqlite_repository.py`, `src/adapters/budget_guard.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "sqlite or budget or ec09"`

### S4: Slice 3: Pooled HTTP Batch Client & Robots Guard (Network, ~330 LOC)
- [x] Implement scoped files: `src/adapters/robots_adapter.py`, `src/adapters/http_batch_client.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "ec02 or ec04 or ec09"`

### S5: Slice 4a: Tier 1 Feed & Sitemap Adapter (Scrapers, ~250 LOC)
- [x] Implement scoped files: `src/adapters/tier1_feed_adapter.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "tier1 or feed"`

### S6: Slice 4b: Tier 2 Semantic HTML & Bounded BFS (Scrapers, ~290 LOC)
- [x] Implement scoped files: `src/adapters/tier2_doc_adapter.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "tier2 or bfs"`

### S7: Slice 5a: Tier 3 Playwright XHR-First Adapter (Browser, ~280 LOC)
- [x] Implement scoped files: `src/adapters/tier3_browser_adapter.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "ec05 or ec06"`

### S8: Slice 5b: Batched Gemini Triage & Full CI Gate (LLM, ~270 LOC)
- [x] Implement scoped files: `src/adapters/gemini_triage_adapter.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q && ruff check . && ruff format --check . && mypy src`

## Acceptance Rubric

- [x] **R1:** AC-1 (Slice 1a/1b): SourceRegistry serves 6 validated seed sources; all 5 stateful fakes satisfy src/ports protocols — verify via `pytest -q src/adapters/test_adapters.py -k "registry or fake"`
- [x] **R2:** AC-2 (Slice 2): SqliteRepository uses WAL + 7 tables + O(1) commit_count==1 (`EC-09`); MonthlyBudgetGuard enforces USD 25/30 caps — verify via `pytest -q src/adapters/test_adapters.py -k "sqlite or budget"`
- [x] **R3:** AC-3 (Slice 3): EC-02 blocks SSRF/downgrade/off-allowlist/>3 redirects before fetch; EC-04 enforces robots.txt + 5 MB cap; EC-09 verifies Semaphore(4) — verify via `pytest -q src/adapters/test_adapters.py -k "ec02 or ec04 or ec09"`
- [x] **R4:** AC-4 (Slice 4a/4b/5a): Tier 1 parses RSS/Atom/Sitemap & rejects DTD; Tier 2 runs JSON-LD/HTML5/BFS; EC-05 escalates JS shells & closes browser; EC-06 parses XHR first — verify via `pytest -q src/adapters/test_adapters.py -k "tier1 or tier2 or ec05 or ec06"`
- [x] **R5:** AC-5 (Slice 5b): GeminiBatchTriageAdapter rejects unfenced input, enforces budget, batches <=10 items/RPC; full pytest/ruff/mypy/hb checks pass with 0 errors — verify via `pytest -q && ruff check . && ruff format --check . && mypy src && hb drift --mode blocking docs/designs/0002-phase1-adapters-fakes.md src/adapters`
