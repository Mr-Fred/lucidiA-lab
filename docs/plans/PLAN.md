# Execution Plan: Phase 1 PR #3: Context A Application Pipelines & CLI

- **Design Document:** `0003-phase1-pipelines-cli.md`
- **Tier:** `full`
- **Total Slices:** 7
- **Total Est. LOC:** 1820
- **Max Slice LOC:** 350

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1: Design & Application Purity Gate | Docs & Tests | `docs/designs/0003-phase1-pipelines-cli.md`, `src/application/__init__.py`, `src/application/test_pipelines.py` | `pytest -q src/application/test_pipelines.py -k "purity"` | 210 |
| S2 | Slice 2: SQLite Static Schema Extraction | Storage | `src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`, `docs/designs/0002-phase1-adapters-fakes.md` | `pytest -q src/adapters/test_adapters.py -k "sqlite"` | 190 |
| S3 | Slice 3: Normalizer Flag & Batched Port Reads | Ports & Storage | `src/curation/content_normalizer.py`, `src/ports/storage_port.py`, `src/adapters/sqlite_repository.py`, `src/adapters/fakes/fake_ports.py` | `pytest -q -k "batched or markdown"` | 260 |
| S4 | Slice 4: Adaptive 3-Tier Discovery Pipeline | Application | `src/application/_protocols.py`, `src/application/discovery_pipeline.py`, `src/application/test_pipelines.py` | `pytest -q src/application/test_pipelines.py -k "ec07 or ec08 or ec09 or discovery"` | 340 |
| S5 | Slice 5: Guarded Curation & HITL Brief Export | Application | `src/application/curation_pipeline.py`, `src/application/test_pipelines.py` | `pytest -q src/application/test_pipelines.py -k "ec10 or ec13 or ec14 or curation"` | 350 |
| S6 | Slice 6: Thin CLI & Extended CI Gate | CLI & CI | `lucidia_tool.py`, `.github/workflows/ci.yml`, `src/application/test_pipelines.py` | `pytest -q && ruff check . && mypy src lucidia_tool.py` | 310 |
| S7 | Slice 7: Scorecard & Evidence Sync | Docs | `docs/plans/PLAN.md`, `docs/plans/scorecard.json` | `hb check && hb drift --mode blocking docs/designs/0003-phase1-pipelines-cli.md .` | 160 |

## Execution Checklist

### S1: Slice 1: Design & Application Purity Gate (Docs & Tests, ~210 LOC)
- [x] Implement scoped files: `docs/designs/0003-phase1-pipelines-cli.md`, `src/application/__init__.py`, `src/application/test_pipelines.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/application/test_pipelines.py -k "purity"`

### S2: Slice 2: SQLite Static Schema Extraction (Storage, ~190 LOC)
- [x] Implement scoped files: `src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`, `docs/designs/0002-phase1-adapters-fakes.md`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/adapters/test_adapters.py -k "sqlite"`

### S3: Slice 3: Normalizer Flag & Batched Port Reads (Ports & Storage, ~260 LOC)
- [x] Implement scoped files: `src/curation/content_normalizer.py`, `src/ports/storage_port.py`, `src/adapters/sqlite_repository.py`, `src/adapters/fakes/fake_ports.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q -k "batched or markdown"`

### S4: Slice 4: Adaptive 3-Tier Discovery Pipeline (Application, ~340 LOC)
- [x] Implement scoped files: `src/application/_protocols.py`, `src/application/discovery_pipeline.py`, `src/application/test_pipelines.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/application/test_pipelines.py -k "ec07 or ec08 or ec09 or discovery"`

### S5: Slice 5: Guarded Curation & HITL Brief Export (Application, ~350 LOC)
- [x] Implement scoped files: `src/application/curation_pipeline.py`, `src/application/test_pipelines.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/application/test_pipelines.py -k "ec10 or ec13 or ec14 or curation"`

### S6: Slice 6: Thin CLI & Extended CI Gate (CLI & CI, ~310 LOC)
- [x] Implement scoped files: `lucidia_tool.py`, `.github/workflows/ci.yml`, `src/application/test_pipelines.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q && ruff check . && mypy src lucidia_tool.py`

### S7: Slice 7: Scorecard & Evidence Sync (Docs, ~160 LOC)
- [x] Implement scoped files: `docs/plans/PLAN.md`, `docs/plans/scorecard.json`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `hb check && hb drift --mode blocking docs/designs/0003-phase1-pipelines-cli.md .`

## Acceptance Rubric

- [x] **R1:** All `EC-01`–`EC-16` edge-case requirements have automated green tests under `pytest -q` in `< 2s`.
- [x] **R2:** `ruff check .`, `ruff format --check .`, `mypy src lucidia_tool.py`, `hb check`, and `hb drift --mode blocking` exit `0`.
- [x] **R3:** Live 6-source dry-run produces conditional `304`/unchanged skips on pass 2 and exports a schema-valid `SynthesisBrief` (`["fr-FR", "en-US"]`) with verified SHA-256 checksums.
