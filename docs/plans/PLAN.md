# Execution Plan: Phase 1 PR #1 — Repo Scaffold, CI & Pure Hexagonal Domain

- **Design Document:** `0001-phase1-domain-ports.md`
- **Tier:** `full`
- **Total Slices:** 7
- **Total Est. LOC:** 1800
- **Max Slice LOC:** 320

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1a: Scaffold, CI & Purity Gate | Infra | `pyproject.toml`, `.gitignore`, `.github/workflows/ci.yml`, `src/__init__.py`, `src/domain/__init__.py`, `src/domain/test_domain.py` | `pytest -q src/domain/test_domain.py -k "purity"` | 160 |
| S2 | Slice 1b: Exceptions & Core Types | Domain | `src/domain/exceptions.py`, `src/domain/types.py`, `src/domain/test_domain.py` | `pytest -q src/domain/test_domain.py -k "types or purity"` | 280 |
| S3 | Slice 2: FSM & URL Policy | Domain | `src/domain/state_machine.py`, `src/domain/url_policy.py`, `src/domain/test_domain.py` | `pytest -q src/domain/test_domain.py -k "ec01 or ec12"` | 290 |
| S4 | Slice 3a: Multi-Lingual Locale Policy | Domain | `src/domain/locale_policy.py`, `src/domain/test_domain.py` | `pytest -q src/domain/test_domain.py -k "ec15"` | 220 |
| S5 | Slice 3b: Content Normalizer & IPI Fence | Domain | `src/domain/content_normalizer.py`, `src/domain/test_domain.py` | `pytest -q src/domain/test_domain.py -k "ec03 or ec16"` | 320 |
| S6 | Slice 4: Triage Scoring & Brief Renderer | Domain | `src/domain/triage_scoring.py`, `src/domain/brief_renderer.py`, `src/domain/test_domain.py` | `pytest -q src/domain/test_domain.py -k "ec11 or brief or stage0"` | 320 |
| S7 | Slice 5: Hexagonal Ports & Full CI Gate | Ports | `src/ports/__init__.py`, `src/ports/storage_port.py`, `src/ports/fetcher_port.py`, `src/ports/llm_port.py`, `src/domain/test_domain.py` | `pytest -q && ruff check . && ruff format --check . && mypy src` | 210 |

## Execution Checklist

### S1: Slice 1a: Scaffold, CI & Purity Gate (Infra, ~160 LOC)
- [ ] Implement scoped files: `pyproject.toml`, `.gitignore`, `.github/workflows/ci.yml`, `src/__init__.py`, `src/domain/__init__.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q src/domain/test_domain.py -k "purity"`

### S2: Slice 1b: Exceptions & Core Types (Domain, ~280 LOC)
- [ ] Implement scoped files: `src/domain/exceptions.py`, `src/domain/types.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q src/domain/test_domain.py -k "types or purity"`

### S3: Slice 2: FSM & URL Policy (Domain, ~290 LOC)
- [ ] Implement scoped files: `src/domain/state_machine.py`, `src/domain/url_policy.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q src/domain/test_domain.py -k "ec01 or ec12"`

### S4: Slice 3a: Multi-Lingual Locale Policy (Domain, ~220 LOC)
- [ ] Implement scoped files: `src/domain/locale_policy.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q src/domain/test_domain.py -k "ec15"`

### S5: Slice 3b: Content Normalizer & IPI Fence (Domain, ~320 LOC)
- [ ] Implement scoped files: `src/domain/content_normalizer.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q src/domain/test_domain.py -k "ec03 or ec16"`

### S6: Slice 4: Triage Scoring & Brief Renderer (Domain, ~320 LOC)
- [ ] Implement scoped files: `src/domain/triage_scoring.py`, `src/domain/brief_renderer.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q src/domain/test_domain.py -k "ec11 or brief or stage0"`

### S7: Slice 5: Hexagonal Ports & Full CI Gate (Ports, ~210 LOC)
- [ ] Implement scoped files: `src/ports/__init__.py`, `src/ports/storage_port.py`, `src/ports/fetcher_port.py`, `src/ports/llm_port.py`, `src/domain/test_domain.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `pytest -q && ruff check . && ruff format --check . && mypy src`

## Acceptance Rubric

- [ ] **R1:** AC-1 (Slice 1a/1b): AST purity and <=350-LOC gates pass; Pydantic models reject extra keys and bool/NaN coercion — verify via `pytest -q src/domain/test_domain.py -k "types or purity"`
- [ ] **R2:** AC-2 (Slice 2): EC-01 blocks non-HTTPS, userinfo, non-443, CGNAT/NAT64/private IPs, traversal, >3 hops; EC-12 blocks illegal transitions across 16 states — verify via `pytest -q src/domain/test_domain.py -k "ec01 or ec12"`
- [ ] **R3:** AC-3 (Slice 3a/3b): EC-03 strips scripts/comments/hidden DOM and neutralizes fence escapes; EC-15 validates BCP-47/RTL/path safety; EC-16 preserves Arabic ZWNJ/ZWJ/LRM/RLM and NFC==NFD SHA-256 — verify via `pytest -q src/domain/test_domain.py -k "ec03 or ec15 or ec16"`
- [ ] **R4:** AC-4 (Slice 4): EC-11 maps all score bands including >=65 fallback; Stage-0 drops <250w prose; SynthesisBrief emits deterministic canonical SHA-256 — verify via `pytest -q src/domain/test_domain.py -k "ec11 or brief or stage0"`
- [ ] **R5:** AC-5 (Slice 5): Full hermetic suite passes <2s with sockets blocked; ruff check/format, mypy --strict, and hb drift blocking pass with 0 errors — verify via `pytest -q && ruff check . && ruff format --check . && mypy src && hb drift --mode blocking docs/designs/0001-phase1-domain-ports.md src`
