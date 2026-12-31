---
tier: full
status: active
id: 0021-pr56-daily-ops-loop-and-colab-batch
---

# PR #56 — Daily Ops Loop (Desktop Context A Nightly Runner & 1-Click Colab `studio-batch` Notebook)

## Context & Goals

Through PR #55 (`e69d9e0`), Lucidia Lab runs end-to-end at `$0.00` marginal cost (`agy` + Kokoro-82M + FLUX.2-klein-4B + Remotion/Manim + FFmpeg + `studio-batch`), leaving two operational gaps to close the daily 5-minute workflow:
1. **Unattended Desktop Context A orchestration:** Running `discover -> triage -> digest` overnight needs overlap locking on local `data/lucidia.db`, fail-closed status reporting to Google Drive `inbox/`, automatic archival of `APPROVED` briefs out of `approved_briefs/`, and optional evergreen backlog auto-drip for quiet days.
2. **1-Click Colab L4 `studio-batch` execution:** `notebooks/colab_gpu_studio_runbook.ipynb` stays untouched as the interactive HITL debugging runbook; operators need a dedicated 6-code-cell unattended notebook (`notebooks/colab_studio_batch_runner.ipynb`) that runs via `Runtime -> Run all` for French-first (`fr-FR`) queues and mirrors outputs back to Drive.

This Tier 3 design closes both gaps while guaranteeing **zero diff** on all 8 protected paths (`src/studio/static_guard.py`, `src/studio/graph.py`, `src/studio/model_routing.py`, `src/studio/remotion_linter.py`, `src/curation/`, `lucidia_remotion_kit/`, `lucidia_manim_kit/`, `notebooks/colab_gpu_studio_runbook.ipynb`) and strict local-disk isolation for SQLite WAL and `fcntl.flock` locks.

## Architecture & Interfaces

```mermaid
flowchart LR
  Cron["Desktop Cron / systemd"] --> Nightly["scripts/context_a_nightly.py"]
  Nightly --> LocalDB["Local data/lucidia.db (WAL)"]
  Nightly --> Inbox["Drive inbox/ (digest + status)"]
  Nightly --> Approved["Drive approved_briefs/"]
  Backlog["Drive backlog_briefs/"] --> Nightly
  Human["Morning 2-Min Approve (fr-FR)"] --> Approved
  Human --> Backlog
  Approved --> Colab["notebooks/colab_studio_batch_runner.ipynb"]
  Colab --> Flux["Loopback FLUX Worker (127.0.0.1:8090)"]
  Colab --> Batch["lucidia_tool.py studio-batch"]
  Batch --> Ckpt["Drive batch_checkpoints/"]
  Colab --> Outputs["Drive outputs/YYYY-MM-DD/"]
```

### 1. Shared Google Drive Contract (`DRIVE_PROJECT_ROOT`) & Locality Guard

- `inbox/` — Latest `gate1_digest.md`, UTC dated `archive/gate1_digest_YYYY-MM-DD.md`, and `nightly_status.json`.
- `backlog_briefs/` — Staging queue of evergreen `SynthesisBrief` JSONs sorted by filename (`01_...json`, `02_...json`) for auto-promotion when pending approvals fall below `--target-queue-size`.
- `approved_briefs/` — Active daily render queue of immutable SHA-256-verified `SynthesisBrief` JSONs (French-first `--locales fr-FR` for launch).
- `approved_briefs/completed/` — Brief JSONs archived automatically once all manifest jobs for that `brief_id` are `APPROVED` with matching `brief_sha256` and `dry_run=False`.
- `batch_checkpoints/` — Persistent crash-resume checkpoints (`batch_manifest.json`, chapter checkpoints, shared Media RAG catalog). Note: Desktop `--archive-completed` should run between Colab sessions so a second batch does not overwrite unarchived Run #1 statuses in `batch_manifest.json`.
- `outputs/YYYY-MM-DD/` — Final broadcast-ready `<safe_slug>/<kind>/*.mp4`, `*.srt`, optional `episode_manifest.json`, `batch_manifest.json`, and `concurrency_audit.json` (UTC date).
- **Hard Locality Rule:** SQLite (`--db`) and lock files (`--lock-path`, `LUCIDIA_GPU_LOCK_PATH`) MUST reject `/content/drive` (both lexical `abspath` and `.resolve()` via `is_relative_to`) and Desktop Google Drive mounts (`CloudStorage/GoogleDrive-*`, `/Volumes/GoogleDrive`).

### 2. Desktop Context A Nightly Runner (`scripts/context_a_nightly.py`)

Strictly typed (`mypy --strict`) Python 3.12 runner (`<= 350` ideal / `<= 420` hard LOC, `>= 5%` comments, lazy `%`-formatted `logging`, `shell=False` only, zero lint/type suppressions) reusing `BatchManifest`, `read_regular_json_text`, `utc_now_iso` (`src/adapters/_batch_manifest.py`), `SynthesisBrief`, `verify_brief_integrity` (`src/curation/synthesis_brief.py`), and `validate_gpu_lock_path` (`src/adapters/gpu_resource_lock.py`):
- `build_parser() -> argparse.ArgumentParser`: Flags `--db` (`data/lucidia.db`), `--drive-root`, `--sources`, `--llm-backend` (`auto|agy|ollama|gemini`), `--digest-limit` (`50`), `--dry-run-llm`, `--archive-completed`, `--backlog-dir`, `--target-queue-size` (`0`, rejects `< 0`), `--lock-path` (defaults to `<tmpdir>/lucidia_context_a_nightly.lock`), and `--timeout-seconds` (per-stage timeout, default `900.0`). Local digest writes to `<db.parent>/digests/gate1_digest.md`; subprocesses use `sys.executable`.
- `scrub_secrets(text: str) -> str`: Redacts `AIza...`, `ghp_...`, `github_pat_...`, `hf_...`, `ya29....`, `sk-...` (including `sk-proj-...`/`sk-ant-...`), `xox[bpars]-...`, `Bearer ...`, URL `://user:pass@`, and `api_key`/`token`/`GOOGLE_API_KEY`/`GEMINI_API_KEY`/`HF_TOKEN` values; caps persisted error summaries to `<= 4096` chars.
- `nightly_lock(lock_path: Path) -> Iterator[bool]`: Context manager opening `O_RDWR | O_CREAT | O_NOFOLLOW | O_NONBLOCK` (`0o600`), verifying `stat.S_ISREG`, and calling `fcntl.flock(LOCK_EX | LOCK_NB)`. Yields `False` when held (runner logs `"already running"` and exits `0` without touching `nightly_status.json`); closes fd in `finally:` and **never** unlinks the lock file.
- `atomic_write_safe(dest: Path, content: str) -> Path`: Rejects symlink `dest` (`dest.is_symlink()`), writes sibling `.tmp-*`, calls `os.fsync()`, `os.replace()`, and cleans up `.tmp-*` on `OSError`.
- `archive_completed_briefs(drive_root: Path) -> int`: Reads `<drive-root>/batch_checkpoints/batch_manifest.json` via `read_regular_json_text` + `BatchManifest.model_validate_json`. Missing/corrupt/symlink/oversized manifest or `manifest.dry_run is True` fails closed without moving files (`return 0`). Groups jobs by `brief_id` requiring `len(jobs) >= 1`, every job `status == "APPROVED"`, valid 64-hex `brief_sha256`, and non-empty `output_paths`. Scans non-recursive `approved_briefs/*.json` via shared `_iter_verified_briefs()` (`O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`, `<= 2 MiB`, `SynthesisBrief` + `verify_brief_integrity`) and moves verified matches to `approved_briefs/completed/` (rejecting symlink `completed/` and avoiding filename clobber via short SHA suffix).
- `promote_backlog_briefs(drive_root: Path, backlog_dir: Path, target_queue_size: int) -> tuple[int, int]`: Scans non-recursive `approved_briefs/` and `approved_briefs/completed/` (warning on corrupt files in `approved_briefs/`). While `pending < target_queue_size`, iterates sorted `backlog_dir/*.json`, validates `SynthesisBrief` + `verify_brief_integrity`, skips corrupt files and duplicate `brief_id`s (updating `seen_ids` immediately per promotion), and moves safely with cross-device `EXDEV` fallback (`.tmp` + `fsync` + `os.replace` + unlink) and collision-safe naming.
- `run_nightly(argv: Sequence[str] | None = None, *, runner: StageRunner | None = None) -> int`: Validates local-disk `--db`/`--lock-path`, non-negative `--target-queue-size`, and pre-existing non-symlink `--drive-root` before running `discover -> triage -> digest` via explicit `argv` lists (`shell=False`, `start_new_session=True`, process-group kill on timeout). Halts on first non-zero stage, writes `nightly_status.json` (`run_date_utc`, `status`, `discover_exit`, `triage_exit`, `digest_exit`, `archived_completed_briefs`, `promoted_from_backlog`, `pending_approved_briefs`, `digest_path`, `wall_seconds`, plus `failed_stage`/`error_summary` on failure), mirrors `gate1_digest.md` + `archive/gate1_digest_YYYY-MM-DD.md` atomically on success, and returns `0` or `1`.

### 3. 1-Click Colab L4 `studio-batch` Notebook (`notebooks/colab_studio_batch_runner.ipynb`)

Dedicated unattended **6-code-cell** nbformat 4.5 notebook (`metadata.accelerator = "GPU"`, zero `!`/`%` magics, zero `shell=True`, zero secret literals, zero `google.adk`/`src.curation` AST imports):
- **Cell 1 (Config, Drive Mount & GPU Check):** Single top-level config block (`DRIVE_PROJECT_ROOT`, `GIT_REPO_URL`, `GIT_REF = "main"`, `BATCH_FORMAT = "auto"`, `CONCURRENCY = "auto"`, `MAX_BRIEFS = None`, `ALSO_SHORT = False`, `DEFAULT_LOCALE = "fr-FR"`, `PALETTE = "editorial_light"`, `STYLE = "REMOTION_MOTION"`), mounts `/content/drive`, verifies `torch.cuda.is_available()`, sets `LUCIDIA_GPU_LOCK_PATH = "/tmp/lucidia_gpu_vram.lock"`, asserts both lock path and `/content/lucidia_work/lucidia_batch.db` stay outside `/content/drive`, and creates `/content/lucidia_work/`.
- **Cell 2 (Clean `main` Clone & Dependency Bootstrap):** Installs `ffmpeg`, fonts, LaTeX, Chromium libs, Node 20 + `npm ci` + `npx remotion browser ensure`; fetches `GIT_REF` via `git fetch --depth 1` + `git checkout --force --detach FETCH_HEAD` (works for branches, tags, and commit SHAs); installs `.[studio,media,kokoro]` plus `diffusers` and `accelerate` into `.venv`; checks `agy` CLI availability; starts loopback Ollama (`127.0.0.1:11434`, `OLLAMA_CONTEXT_LENGTH=24576`) and pulls `qwen3-vl:8b-instruct` (plus `gemma4:26b` and `gemma4:31b` if `agy` is absent so `--profile auto` matches `local_ollama_gpu_v1`). Strictly `shell=False`.
- **Cell 3 (Start Loopback FLUX Worker):** Defines `_stop_flux_worker()` (`terminate()` -> `wait(10)` -> `kill()` + `wait()`, registered with `atexit`), stops any prior worker, launches `[str(VENV_PY), "-m", "src.adapters.colab_media_worker_server", "--profile", "local_l4_v2", "--host", "127.0.0.1", "--port", "8090", "--gpu-lock-path", LUCIDIA_GPU_LOCK_PATH]` with `start_new_session=True` and log file `/content/lucidia_work/flux_worker.log` (never unread `PIPE`), and polls `http://127.0.0.1:8090/health` checking `proc.poll() is None`, `profile_id == "local_l4_v2"`, and `"image" in loaded_modalities`.
- **Cell 4 (Fail-Closed Preflight & Brief Sync):** Scans `<DRIVE_PROJECT_ROOT>/approved_briefs/*.json`. If `0` briefs exist, prints `"No pending briefs in approved_briefs/ — stopping cleanly"`, invokes `_stop_flux_worker()`, and skips rendering. Otherwise copies briefs to `/content/lucidia_work/approved_briefs/` and prints a summary table (`brief_id`, `target_locales`, `target_format`, `content_archetype`), visibly flagging non-`fr-FR` briefs.
- **Cell 5 (Unattended `studio-batch` Execution):** Streams `lucidia_tool.py studio-batch` via `subprocess.Popen(..., shell=False)` (teeing to `/content/lucidia_work/studio_batch.log`) with verified flags (`--db /content/lucidia_work/lucidia_batch.db`, `--briefs-dir /content/lucidia_work/approved_briefs`, `--format`, `--concurrency`, `--auto-approve-gate2`, `--gpu-lock-path /tmp/lucidia_gpu_vram.lock`, `--output-dir /content/lucidia_work/batch_out`, `--checkpoint-dir /content/lucidia_work/batch_ckpt`, `--drive-checkpoint-dir <DRIVE>/batch_checkpoints`, `--profile auto`, `--style`, `--palette`, `--keyframes auto`, `--media-rag auto`, `--remotion-gl auto`, `--media-worker-url http://127.0.0.1:8090`, plus optional `--max-briefs`, `--also-short`). Accepts exit `0` and `2`; stops worker cleanly before raising on exit `1` or unexpected exceptions.
- **Cell 6 (Mirror Outputs, Audit Summary & Worker Cleanup):** Wraps mirroring and reporting in `try: ... finally: _stop_flux_worker()`. Copies verified `APPROVED` MP4s, sibling `*.srt`, and optional `episode_manifest.json` from `/content/lucidia_work/batch_out` to `<DRIVE_PROJECT_ROOT>/outputs/<YYYY-MM-DD>/<safe_slug>/<kind>/` (collision-safe for `ALSO_SHORT=True`, traversal-proof slug, atomic `.tmp` + `os.replace`) plus `batch_manifest.json` and `concurrency_audit.json`, prints summary table (`APPROVED`, `SKIPPED_RESUMED`, `FAILED`, `overlap_speedup_ratio`, `gpu_overlap_violations`), and scans `batch_manifest.json` errors + `flux_worker.log` + `studio_batch.log` to verify `0` CUDA OOMs.

### 4. CI Drift-Guards & Ops Runbook

- Parametrize shared nbformat, AST, security (expanded secret regex), Drive-FUSE locality, and `lucidia_tool.build_parser()` CLI drift checks across both notebooks in `src/adapters/test_colab_notebook.py`, placing batch-specific AST assertions (`--auto-approve-gate2`, `--drive-checkpoint-dir`, `try...finally` worker cleanup, `diffusers`/`accelerate`, traversal-safe slug mirroring) in `src/adapters/test_colab_batch_notebook.py`.
- Add `src/adapters/test_daily_ops.py` covering every R1 positive and negative control plus `lucidia_tool.build_parser()` validation of `context_a_nightly.py` stage invocations.
- Add `docs/ops/DAILY_OPS_RUNBOOK.md` with Linux `systemd` user timer (`Persistent=true`, explicit `Environment=PATH=...`), Linux/macOS `crontab`, and the 2-minute French-first (`fr-FR`) approval cheat sheet.

## Alternatives Considered

1. **Shell script (`cron.sh`) for Desktop nightly ops:** Rejected — fragile quoting across OS schedulers, weak secret scrubbing, and no Pydantic `BatchManifest`/`SynthesisBrief` validation.
2. **Reusing `colab_gpu_studio_runbook.ipynb` with a batch flag:** Rejected — violates protected-path zero-diff invariant and conflates interactive HITL debugging with unattended `Runtime -> Run all`.
3. **Filename-only `<brief_id>*.json` archival matching:** Rejected — misses priority-prefixed evergreen briefs (`01_brief-xxx.json`); verifying internal `brief_id` + `brief_sha256` handles both cleanly.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1a | Nightly Runner Core, Lock & Mirror | `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` | 320 |
| Slice 1b | Archive Completed & Backlog Drip | `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` | 260 |
| Slice 2 | Colab Batch Notebook & CI Guards | `notebooks/colab_studio_batch_runner.ipynb`, `src/adapters/test_colab_notebook.py`, `src/adapters/test_colab_batch_notebook.py` | `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py` | 340 |
| Slice 3 | Runbook, Design, Plans & Wiki | `docs/ops/DAILY_OPS_RUNBOOK.md`, `docs/designs/0021-pr56-daily-ops-loop-and-colab-batch.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q` | 180 |

## Verification Plan

- **Offline Automated Gates:** `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, `hb check .`, and zero-diff + zero-untracked verification across all 8 protected paths.
- **Live Desktop Dry-Run Smoke:** Run `.venv/bin/python scripts/context_a_nightly.py --dry-run-llm --drive-root <temp_drive> --target-queue-size 2` with 2 seeded `fr-FR` briefs in `backlog_briefs/`, verifying `inbox/gate1_digest.md`, `inbox/nightly_status.json` (`promoted_from_backlog == 2`), promotion into `approved_briefs/`, and subsequent `--archive-completed` archival once a non-dry-run `APPROVED` `batch_manifest.json` is present.

## Risks, Security & Rollback

- **Security & Locality:** `shell=False` everywhere, `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` + `<= 2 MiB` reads on Drive JSONs, symlink-rejecting `fsync` atomic writes, `/content/drive` + Desktop Drive mount rejection for `--db` and lock paths, expanded secret scrubbing (`<= 4096` char cap), and traversal-safe output mirroring.
- **Concurrency & Lifecycle:** Non-blocking `fcntl.flock` (never unlinked), process-group kill on stage timeout, `dry_run=False` + all-jobs-`APPROVED` guard before archiving, cross-device `EXDEV` safe backlog promotion, and Cell 3/4/5/6 worker lifecycle cleanup (`atexit` + `try...finally`).
- **Rollback:** Purely additive deliverables plus parametrized notebook CI tests; reverting PR #56 commits cleanly restores `e69d9e0` with zero core pipeline impact.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `scripts/context_a_nightly.py` enforces non-blocking `fcntl.flock` (`O_NOFOLLOW`, never unlinked, second runner exits `0` without calling `discover`), rejects `/content/drive` + symlinks + Desktop Drive paths for `--db`/`--lock-path`, rejects unmounted `--drive-root` and negative `--target-queue-size`, runs `discover -> triage -> digest` via `shell=False` with flags validated against `lucidia_tool.build_parser()`, kills timed-out stage process groups, scrubs expanded secret patterns (`<= 4096` chars), halts before `digest` on `triage` failure writing `"status": "FAILED"` (exit `1`), refuses `dry_run=True`/partial/mismatched-SHA/tampered-brief archives, moves verified `APPROVED` briefs into `approved_briefs/completed/`, and deterministically drips valid non-duplicate sorted briefs from `backlog_briefs/` (`EXDEV`-safe, collision-safe, corrupt-skipping) | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` |
| R2 | Both `notebooks/colab_gpu_studio_runbook.ipynb` and `notebooks/colab_studio_batch_runner.ipynb` pass nbformat 4.5, Python 3.12 AST, zero `shell=True`, expanded secret-literal scan, zero `google.adk`/`src.curation` imports, Drive-free `--db`/`--gpu-lock-path`/`--output-dir`/`--checkpoint-dir`, and exact `lucidia_tool.build_parser()` CLI validation; batch notebook has 6 code cells, installs `diffusers`/`accelerate`, aligns Ollama model pulls with `--profile auto`, runs `studio-batch` with `--auto-approve-gate2` and `--drive-checkpoint-dir`, mirrors outputs via traversal-safe slug + `<kind>` separation, and AST-verifies `try...finally` worker cleanup without unread `PIPE` | `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py` |
| R3 | `docs/ops/DAILY_OPS_RUNBOOK.md` contains valid `systemd` (`Persistent=true`, `OnCalendar=`, explicit `PATH`), `crontab`, and `fr-FR` `lucidia_tool.py approve` commands validated against `build_parser()`, and end-to-end Desktop dry-run smoke promotes 2 `fr-FR` briefs and archives on `APPROVED` manifest | `.venv/bin/pytest -q src/adapters/test_daily_ops.py -k "runbook or dry_run_smoke"` |
| R4 | Full test suite passes with zero regressions | `.venv/bin/pytest -q` |
| R5 | Ruff lint and formatting pass cleanly | `.venv/bin/ruff check .` |
| R6 | Strict mypy typecheck passes across `src`, `lucidia_manim_kit`, `lucidia_tool.py`, and `scripts/context_a_nightly.py` with zero new suppressions | `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py` |
| R7 | Remotion TypeScript kit typecheck passes | `npm --prefix lucidia_remotion_kit run typecheck` |
| R8 | Harness architecture, wiki, and context checks pass cleanly | `hb arch-check --strict .` |
| R9 | Living Code Wiki stays synced after all edits | `hb wiki --check .` |
| R10 | Zero diff across all 8 protected paths vs base commit `e69d9e0` | `git diff --exit-code e69d9e0 -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/studio/remotion_linter.py src/curation lucidia_remotion_kit lucidia_manim_kit notebooks/colab_gpu_studio_runbook.ipynb` |
