# lucidiA-lab — Agent Guide

<!-- HB_MANAGED_START -->
Thin project config governed by `harness-builder`.

## Stack & Verification
- **Stack:** `python`
- **Test:** `pytest -q`
- **Lint:** `ruff check .`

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
- **Architecture & Phase 1 Spec:** `docs/ARCHITECTURE.md` (single source of truth for v1 constraints, Context A/B boundaries, SQLite WAL schema, and `EC-01`–`EC-16` test matrix).
- **Phase 1 Plan:** 3 atomic PRs (`<= 400` logical lines each): PR #1 Domain & Ports -> PR #2 Adapters & Fakes -> PR #3 Pipelines, CLI & Live Dry-Run.

