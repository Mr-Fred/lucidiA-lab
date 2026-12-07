# Execution Plan: Phase 1 PR #1 — Repo Scaffold, CI & Pure Curation Core

- **Design Document:** `0001-phase1-domain-ports.md`
- **Tier:** `full`
- **Total Slices:** 8
- **Total Est. LOC:** 1930
- **Max Slice LOC:** 330

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1a: Scaffold, CI & Purity Gate | Infra | `pyproject.toml`, `.gitignore`, `.github/workflows/ci.yml`, `src/__init__.py`, `src/curation/__init__.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "purity"` | 160 |
| S2 | Slice 1b: Exceptions & Content Models | Curation | `src/curation/exceptions.py`, `src/curation/content_models.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "models or purity"` | 210 |
| S3 | Slice 2: Lifecycle FSM & URL Policy | Curation | `src/curation/lifecycle_fsm.py`, `src/curation/url_policy.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec01 or ec12"` | 290 |
| S4 | Slice 3a: Multi-Lingual Locale Policy | Curation | `src/curation/locale_policy.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec15"` | 240 |
| S5 | Slice 3b: Content Normalizer & IPI Fence | Curation | `src/curation/content_normalizer.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec03 or ec16"` | 330 |
| S6 | Slice 4a: Triage Scoring & Stage-0 | Curation | `src/curation/triage_scoring.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec11 or stage0"` | 290 |
| S7 | Slice 4b: Synthesis Brief & Gate 1 Digest | Curation | `src/curation/synthesis_brief.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "brief"` | 220 |
| S8 | Slice 5: Hexagonal Ports & Full CI Gate | Ports | `src/ports/__init__.py`, `src/ports/storage_port.py`, `src/ports/fetcher_port.py`, `src/ports/llm_port.py`, `src/curation/test_curation.py` | `pytest -q && ruff check . && ruff format --check . && mypy src` | 210 |

## Execution Checklist

### S1: Slice 1a: Scaffold, CI & Purity Gate (Infra, ~160 LOC)
- [x] Implement scoped files: `pyproject.toml`, `.gitignore`, `.github/workflows/ci.yml`, `src/__init__.py`, `src/curation/__init__.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "purity"`

### S2: Slice 1b: Exceptions & Content Models (Curation, ~210 LOC)
- [x] Implement scoped files: `src/curation/exceptions.py`, `src/curation/content_models.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "models or purity"`

### S3: Slice 2: Lifecycle FSM & URL Policy (Curation, ~290 LOC)
- [x] Implement scoped files: `src/curation/lifecycle_fsm.py`, `src/curation/url_policy.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "ec01 or ec12"`

### S4: Slice 3a: Multi-Lingual Locale Policy (Curation, ~240 LOC)
- [x] Implement scoped files: `src/curation/locale_policy.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "ec15"`

### S5: Slice 3b: Content Normalizer & IPI Fence (Curation, ~330 LOC)
- [x] Implement scoped files: `src/curation/content_normalizer.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "ec03 or ec16"`

### S6: Slice 4a: Triage Scoring & Stage-0 (Curation, ~290 LOC)
- [x] Implement scoped files: `src/curation/triage_scoring.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "ec11 or stage0"`

### S7: Slice 4b: Synthesis Brief & Gate 1 Digest (Curation, ~220 LOC)
- [x] Implement scoped files: `src/curation/synthesis_brief.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q src/curation/test_curation.py -k "brief"`

### S8: Slice 5: Hexagonal Ports & Full CI Gate (Ports, ~210 LOC)
- [x] Implement scoped files: `src/ports/__init__.py`, `src/ports/storage_port.py`, `src/ports/fetcher_port.py`, `src/ports/llm_port.py`, `src/curation/test_curation.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `pytest -q && ruff check . && ruff format --check . && mypy src`

## Acceptance Rubric

- [x] **R1:** AC-1 (Slice 1a/1b): AST purity and <=350-LOC gates pass; exceptions and content models enforce strict invariants — verify via `pytest -q src/curation/test_curation.py -k "models or purity"`
- [x] **R2:** AC-2 (Slice 2): EC-01 blocks non-HTTPS, userinfo, non-443, CGNAT/NAT64/private IPs, traversal, >3 hops; EC-12 blocks illegal transitions across 16 states — verify via `pytest -q src/curation/test_curation.py -k "ec01 or ec12"`
- [x] **R3:** AC-3 (Slice 3a/3b): EC-03 strips scripts/comments/hidden DOM and neutralizes fence escapes; EC-15 validates BCP-47/RTL/path safety; EC-16 preserves Arabic ZWNJ/ZWJ/LRM/RLM and NFC==NFD SHA-256 — verify via `pytest -q src/curation/test_curation.py -k "ec03 or ec15 or ec16"`
- [x] **R4:** AC-4 (Slice 4a/4b): EC-11 maps all score bands including >=65 fallback; Stage-0 drops <250w prose; Pydantic rejects extra keys/bools; SynthesisBrief emits deterministic SHA-256 — verify via `pytest -q src/curation/test_curation.py -k "ec11 or stage0 or brief"`
- [x] **R5:** AC-5 (Slice 5): Full hermetic suite passes <2s with sockets blocked; ruff check/format, mypy --strict, and hb drift blocking pass with 0 errors — verify via `pytest -q && ruff check . && ruff format --check . && mypy src && hb drift --mode blocking docs/designs/0001-phase1-domain-ports.md src`
