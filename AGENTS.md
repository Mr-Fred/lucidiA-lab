# lucidiA-lab — Agent Guide

<!-- HB_MANAGED_START -->
Thin project config governed by `harness-builder`.

## Stack & Verification
- **Stack:** `python, ts`
- **Test:** `pytest -q`
- **Lint:** `ruff check . && npm --prefix lucidia_remotion_kit run typecheck`
- **Loop:** `tpm-griller-ztv` (TPM -> Socratic Griller -> Zero-Trust Spec/Git Gate -> Adaptive 1-Agent or Parallel Swarm -> Execution-Grounded Zero-Trust Audit)
- **Architecture:** `hexagonal`
- **Project TPM:** `@lucidia-lab-tpm`
- **Custom Agents:** `@implementer` (component)

## On-Demand Reference
- `.agents/PROJECT_STRUCTURE.md` — architecture map
- `.agents/DEPENDENCIES.md` — dependency policy
- `.agents/RULES.md` — rules index
- `.agents/GETTING_STARTED.md` — quickstart
- `docs/README.md` — designs, plans, ADRs

## Working Rules
- Tier 1 (`<= 100` LOC direct), Tier 2 (`100-400` LOC brief design), Tier 3 (`> 400` LOC full design).
- Keep commits atomic (`<= 400` lines) with paired tests.
<!-- HB_MANAGED_END -->

## Project Context
- **Architecture & Specs:** `docs/ARCHITECTURE.md` (v1 Context A/B boundaries, SQLite WAL schema, `EC-01`–`EC-16`) and Tier 3 specs under `docs/designs/` (`0001`–`0012`).
- **Active Tracks:** Phase 1 curation, Phase 2 ADK/Manim Studio, Phase 3 Track A (`lucidia_remotion_kit/`) and Track B (multi-modal media workers & native composition).

