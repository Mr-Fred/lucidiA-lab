# Execution Plan: PR #56 — Daily Ops Loop (Desktop Context A Nightly Runner & 1-Click Colab `studio-batch` Notebook)

- **Design Document:** `0021-pr56-daily-ops-loop-and-colab-batch.md`
- **Tier:** `full`
- **Total Slices:** 4
- **Total Est. LOC:** 1100
- **Max Slice LOC:** 340

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1a | Nightly Runner Core, Lock & Mirror | `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` | 320 |
| S2 | Slice 1b | Archive Completed & Backlog Drip | `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` | 260 |
| S3 | Slice 2 | Colab Batch Notebook & CI Guards | `notebooks/colab_studio_batch_runner.ipynb`, `src/adapters/test_colab_notebook.py`, `src/adapters/test_colab_batch_notebook.py` | `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py` | 340 |
| S4 | Slice 3 | Runbook, Design, Plans & Wiki | `docs/ops/DAILY_OPS_RUNBOOK.md`, `docs/designs/0021-pr56-daily-ops-loop-and-colab-batch.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q` | 180 |

## Execution Checklist

### S1: Slice 1a (Nightly Runner Core, Lock & Mirror, ~320 LOC)
- [ ] Implement scoped files: `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_daily_ops.py`

### S2: Slice 1b (Archive Completed & Backlog Drip, ~260 LOC)
- [ ] Implement scoped files: `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_daily_ops.py`

### S3: Slice 2 (Colab Batch Notebook & CI Guards, ~340 LOC)
- [ ] Implement scoped files: `notebooks/colab_studio_batch_runner.ipynb`, `src/adapters/test_colab_notebook.py`, `src/adapters/test_colab_batch_notebook.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py`

### S4: Slice 3 (Runbook, Design, Plans & Wiki, ~180 LOC)
- [ ] Implement scoped files: `docs/ops/DAILY_OPS_RUNBOOK.md`, `docs/designs/0021-pr56-daily-ops-loop-and-colab-batch.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`, `src/adapters/test_daily_ops.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q`

## Acceptance Rubric

- [ ] **R1:** R1 — `scripts/context_a_nightly.py` enforces non-blocking `fcntl.flock` (`O_NOFOLLOW`, never unlinked, second runner exits `0` without calling `discover`), rejects `/content/drive` + symlinks + Desktop Drive paths for `--db`/`--lock-path`, rejects unmounted `--drive-root` and negative `--target-queue-size`, runs `discover -> triage -> digest` via `shell=False` with flags validated against `lucidia_tool.build_parser()`, kills timed-out stage process groups, scrubs expanded secret patterns (`<= 4096` chars), halts before `digest` on `triage` failure writing `"status": "FAILED"` (exit `1`), refuses `dry_run=True`/partial/mismatched-SHA/tampered-brief archives, moves verified `APPROVED` briefs into `approved_briefs/completed/`, and deterministically drips valid non-duplicate sorted briefs from `backlog_briefs/` (`EXDEV`-safe, collision-safe, corrupt-skipping) — `.venv/bin/pytest -q src/adapters/test_daily_ops.py`
- [ ] **R2:** R2 — Both `notebooks/colab_gpu_studio_runbook.ipynb` and `notebooks/colab_studio_batch_runner.ipynb` pass nbformat 4.5, Python 3.12 AST, zero `shell=True`, expanded secret-literal scan, zero `google.adk`/`src.curation` imports, Drive-free `--db`/`--gpu-lock-path`/`--output-dir`/`--checkpoint-dir`, and exact `lucidia_tool.build_parser()` CLI validation; batch notebook has 6 code cells, installs `diffusers`/`accelerate`, aligns Ollama model pulls with `--profile auto`, runs `studio-batch` with `--auto-approve-gate2` and `--drive-checkpoint-dir`, mirrors outputs via traversal-safe slug + `<kind>` separation, and AST-verifies `try...finally` worker cleanup without unread `PIPE` — `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py`
- [ ] **R3:** R3 — `docs/ops/DAILY_OPS_RUNBOOK.md` contains valid `systemd` (`Persistent=true`, `OnCalendar=`, explicit `PATH`), `crontab`, and `fr-FR` `lucidia_tool.py approve` commands validated against `build_parser()`, and end-to-end Desktop dry-run smoke promotes 2 `fr-FR` briefs and archives on `APPROVED` manifest — `.venv/bin/pytest -q src/adapters/test_daily_ops.py -k "runbook or dry_run_smoke"`
- [ ] **R4:** R4 — Full test suite passes with zero regressions — `.venv/bin/pytest -q`
- [ ] **R5:** R5 — Ruff lint and formatting pass cleanly — `.venv/bin/ruff check .`
- [ ] **R6:** R6 — Strict mypy typecheck passes across `src`, `lucidia_manim_kit`, `lucidia_tool.py`, and `scripts/context_a_nightly.py` with zero new suppressions — `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py`
- [ ] **R7:** R7 — Remotion TypeScript kit typecheck passes — `npm --prefix lucidia_remotion_kit run typecheck`
- [ ] **R8:** R8 — Harness architecture, wiki, and context checks pass cleanly — `hb arch-check --strict .`
- [ ] **R9:** R9 — Living Code Wiki stays synced after all edits — `hb wiki --check .`
- [ ] **R10:** R10 — Zero diff across all 8 protected paths vs base commit `e69d9e0` — `git diff --exit-code e69d9e0 -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/studio/remotion_linter.py src/curation lucidia_remotion_kit lucidia_manim_kit notebooks/colab_gpu_studio_runbook.ipynb`
