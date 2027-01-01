# lucidiA-lab — Getting Started

On-demand quickstart for humans and coding agents. Authoritative spec: [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

## Prerequisites

- Python `3.12+` (minimum `3.11+`), `git`, `uv`
- `harness-builder` CLI (`hb`):

```bash
uv tool install --force "harness-builder>=2.1.0"
hb install-plugin
export PATH="$HOME/.local/bin:$PATH"
```

## Harness Verification Commands

```bash
hb doctor --strict .
hb check --strict .
hb visualize .
hb arch-check --strict .
hb wiki --check .
hb ship-report --base main .
```

For Tier 2/3 feature work:

```bash
hb design-lint docs/designs/<slug>.md
hb plan --scorecard --out-dir docs/plans docs/designs/<slug>.md
hb drift docs/designs/<slug>.md src
```

## Code Quality & Test Commands

Configured in `.agents/harness.json`:

- **Setup:** `pip install -e ".[dev]"` and `npm --prefix lucidia_remotion_kit ci`
- **Stack:** `python`, `ts`
- **Test:** `pytest -q`
- **Lint:** `ruff check .`
- **Format:** `ruff format {file}` (or `ruff format --check .` in CI)
- **Type Check:** `mypy --strict src lucidia_manim_kit lucidia_tool.py` and `npm --prefix lucidia_remotion_kit run typecheck`

## Local Runtime Workflow

Runtime artifacts live under git-ignored `data/` (`lucidia.db`, `digests/`, `briefs/`, `reviews/`, `locales/`). Thin CLI entrypoint `lucidia_tool.py` exposes:

- `discover` — run 3-tier adaptive discovery across the 6 allowlisted seed sources
- `triage` — run Stage-0 pre-filter + Stage-1 batched Gemini Flash scoring under `MonthlyBudgetGuard`
- `digest` — render HITL Gate 1 Markdown digest
- `approve` — record human format + `target_locales` sign-off
- `export-brief` — emit immutable `SynthesisBrief` v1 JSON with `brief_sha256`
- `budget` — inspect current `YYYY-MM` spend vs. `USD 25` soft stop / `USD 30` hard cap
- `studio-draft` / `studio-resume` / `studio-smoke` / `studio-bench` — Context B Studio orchestration, HITL resume, smoke renders, and local model benchmarking
