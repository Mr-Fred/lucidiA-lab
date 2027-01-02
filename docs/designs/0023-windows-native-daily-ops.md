---
tier: brief
status: active
id: 0023-windows-native-daily-ops
---

# Windows-Native Context A Runtime & Split Daily Ops Loop

## Context & Goals

Running Lucidia Lab natively on Windows Python 3.12 currently crashes on import or execution in Context A CLI (`lucidia_tool.py`), lock/manifest adapters, and `scripts/context_a_nightly.py` because POSIX-only APIs (`fcntl`, `O_NOFOLLOW`, `O_NONBLOCK`, `os.pread`, `start_new_session`, `os.killpg`) are invoked directly on `win32`.

This brief introduces a centralized OS compatibility layer and Windows Task Scheduler automation to support a clean split daily loop:
1. **Unattended Local Nightly Run:** Windows Task Scheduler (`02:00` local, `-StartWhenAvailable`, `--llm-backend auto`) executes `scripts/context_a_nightly.py` locally without requiring a Google Drive desktop mount.
2. **Morning Antigravity Sync:** Morning Antigravity Automation reads local `digests/` and syncs `MyDrive/LucidiaLab/` via the `gdrive` plugin.
3. **Invariants Preserved:** 100% of Linux/Colab POSIX security invariants remain intact, hexagonal purity (`src/curation/` `deps = []`) is untouched, and suppression count stays locked at `0` new lint/type ignores (`6/6` cap).

## Architecture & Interfaces

```mermaid
flowchart LR
  Sched["Task Scheduler 02:00"] --> PS1["run_windows_nightly.ps1"]
  PS1 --> Nightly["scripts/context_a_nightly.py"]
  Nightly --> Compat["src/adapters/_os_compat.py"]
  Nightly --> DB["Local data/lucidia.db"]
  Nightly --> Digests["Local digests/ (digest + status)"]
  Digests --> Morning["Antigravity Morning + gdrive"]
  Morning --> Drive["MyDrive/LucidiaLab/"]
```

- **`src/adapters/_os_compat.py` (`<= 180` LOC, zero `# type: ignore`):** Single cohesive internal adapter module exposing:
  - `open_regular_fd(path: Path, flags: int, mode: int = 0o600, *, nonblock: bool = False) -> int` — POSIX uses `O_NOFOLLOW` plus optional `O_NONBLOCK`; Windows fails closed with `ELOOP` on `is_symlink()` and adds `O_BINARY`.
  - `try_lock_file_nb(fd: int) -> bool` & `unlock_file(fd: int) -> None` — POSIX uses `fcntl.flock(LOCK_EX | LOCK_NB)` / `LOCK_UN`; Windows locks 1 byte via `msvcrt.locking` at sentinel offset `1_048_576` past EOF so cross-process mutual exclusion never blocks concurrent owner-JSON reads at offset `0`.
  - `pread_bounded(fd: int, size: int, offset: int = 0) -> bytes` — POSIX `os.pread`; Windows `os.lseek` + `os.read`.
  - `popen_isolation_kwargs() -> dict[str, Any]` & `terminate_process_group(proc: subprocess.Popen[Any]) -> None` — POSIX `start_new_session=True` + `os.killpg(SIGKILL)`; Windows `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T /PID` (`shell=False`) with `proc.kill()` fallback.
  - `is_drive_fuse_path(raw_path: str | Path) -> bool` — drive-letter-safe `/content/drive` and symlink rejection while preserving sibling `/content/drive_other`.
- **Adapter Delegation:** `gpu_resource_lock.py`, `_batch_manifest.py`, `manim_renderer_adapter.py` (plus `.exe` probe in `_resolve_venv_bin`), `_chatterbox_tts_worker.py`, and `chatterbox_tts_adapter.py` delegate all OS-specific locking, FD opens, bounded reads, and process-group teardown to `_os_compat`.
- **`scripts/context_a_nightly.py`:** Delegates overlap locking and subprocess timeout reaping to `_os_compat`, and always persists `<db.parent>/digests/nightly_status.json` locally (in addition to `<drive-root>/inbox/nightly_status.json` when `--drive-root` is set) while skipping status writes on overlap lock.
- **Windows Scheduler Wrappers:** `scripts/run_windows_nightly.ps1` prepends `$env:LOCALAPPDATA\agy\bin` to `PATH`, runs `.venv\Scripts\python.exe scripts\context_a_nightly.py`, and logs to `logs\context_a_nightly.log`. `scripts/register_windows_nightly_task.ps1` provides idempotent `Register-ScheduledTask` at `02:00` with `-StartWhenAvailable`, `-MultipleInstances IgnoreNew`, `-DryRun`, and `-Unregister`.
- **`docs/ops/DAILY_OPS_RUNBOOK.md`:** Adds Option C (Windows Task Scheduler) and Option D (Morning Antigravity Automation + `gdrive` plugin sync, placeholder IDs only) while preserving all 12 `test_daily_ops.py` drift-guard tokens.

## Alternatives Considered

1. **Require WSL2 for Windows Nightly Ops:** Rejected — forces VM startup overhead and separates Windows-installed `agy` authentication from the scheduler environment.
2. **Third-Party Locking (`filelock`/`portalocker`) or Inline `sys.platform` Branches:** Rejected — avoids new runtime dependencies and prevents scattered POSIX/Windows divergence across six adapters by isolating logic in `_os_compat.py`.
3. **Require Google Drive for Desktop Mount:** Rejected — FUSE/virtual mounts risk SQLite WAL corruption and lock instability; local `digests/` plus Morning Antigravity `gdrive` sync keeps storage cleanly decoupled.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | OS Compat & Adapters | `src/adapters/_os_compat.py`, `src/adapters/gpu_resource_lock.py`, `src/adapters/_batch_manifest.py`, `src/adapters/manim_renderer_adapter.py`, `src/adapters/_chatterbox_tts_worker.py`, `src/adapters/chatterbox_tts_adapter.py`, `src/adapters/test_os_compat.py`, `src/adapters/test_gpu_resource_lock.py`, `src/adapters/test_batch_runner.py` | `.venv/Scripts/python.exe -m pytest -q src/adapters/test_os_compat.py src/adapters/test_gpu_resource_lock.py src/adapters/test_batch_runner.py src/adapters/test_chatterbox_tts_adapter.py src/adapters/test_remotion_renderer.py` | 320 |
| Slice 2 | Windows Nightly Runner & Task Scheduler | `scripts/context_a_nightly.py`, `scripts/run_windows_nightly.ps1`, `scripts/register_windows_nightly_task.ps1`, `src/adapters/test_daily_ops.py` | `.venv/Scripts/python.exe -m pytest -q src/adapters/test_daily_ops.py` | 260 |
| Slice 3 | Runbook, Plan, Scorecard & Wiki | `docs/ops/DAILY_OPS_RUNBOOK.md`, `docs/designs/0023-windows-native-daily-ops.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/Scripts/python.exe -m pytest -q` | 180 |

## Verification Plan

- **Offline Gates:** `.venv/Scripts/python.exe -m pytest -q`, `.venv/Scripts/ruff.exe check .`, `.venv/Scripts/ruff.exe format --check .`, `.venv/Scripts/mypy.exe --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `hb arch-check --strict .`, `hb wiki --check .`, `hb check --strict .`, and `hb verify docs/plans/scorecard.json`.
- **Live Windows Validation:** Run `powershell -File scripts/register_windows_nightly_task.ps1 -DryRun` to verify Task Scheduler arguments without mutating host tasks, then execute a smoke run via `scripts/run_windows_nightly.ps1` / `context_a_nightly.py --dry-run-llm` verifying local `digests/gate1_digest.md`, `digests/nightly_status.json`, and overlap-lock no-op behavior.
