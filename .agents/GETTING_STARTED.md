# lucidiA-lab — Getting Started

On-demand quickstart for humans and coding agents. Authoritative spec: [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

## Prerequisites

- Python `3.12+` (minimum `3.11+`), `git`, `uv`
- `harness-builder` CLI (`hb`):

```bash
uv tool install --force harness-builder
export PATH="$HOME/.local/bin:$PATH"
```

## Harness Verification Commands

```bash
hb doctor .
hb check --strict .
hb visualize .
```

For Tier 2/3 feature work (e.g., Phase 1 PR #1–#3):

```bash
hb design-lint docs/designs/<slug>.md
hb plan --scorecard --out-dir docs/plans docs/designs/<slug>.md
hb drift docs/designs/<slug>.md src
```

## Code Quality & Test Commands

Configured in `.agents/harness.json`:

- **Stack:** `python`
- **Test:** `pytest -q`
- **Lint:** `ruff check .`
- **Format:** `ruff format {file}` (or `ruff format --check .` in CI)
- **Type Check (once `src/` exists in PR #1):** `mypy src`

> **Greenfield Note (Pre-PR #1):** The repository currently contains only `docs/ARCHITECTURE.md` and the harness scaffold. `ruff check .` exits `0` ("No Python files found"), while `pytest -q` exits `5` ("no tests ran") until PR #1 introduces `pyproject.toml` and `src/curation/test_curation.py`. Once PR #1 lands, `pytest -q` must pass in `< 2s` with zero real sockets.

## Planned Local Runtime Workflow (After PR #3)

Runtime artifacts live under git-ignored `data/` (`lucidia.db`, `digests/`, `briefs/`, `reviews/`, `locales/`). Thin CLI entrypoint `lucidia_tool.py` will expose:

- `discover` — run 3-tier adaptive discovery across the 6 allowlisted seed sources
- `triage` — run Stage-0 pre-filter + Stage-1 batched Gemini Flash scoring under `MonthlyBudgetGuard`
- `digest` — render HITL Gate 1 Markdown digest
- `approve` — record human format + `target_locales` sign-off
- `export-brief` — emit immutable `SynthesisBrief` v1 JSON with `brief_sha256`
- `budget` — inspect current `YYYY-MM` spend vs. `USD 25` soft stop / `USD 30` hard cap
