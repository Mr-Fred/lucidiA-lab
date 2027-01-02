# Execution Plan: Windows-Native Context A Runtime & Split Daily Ops Loop

- **Design Document:** `0023-windows-native-daily-ops.md`
- **Tier:** `brief`
- **Total Slices:** 3
- **Total Est. LOC:** 760
- **Max Slice LOC:** 320

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | OS Compat & Adapters | `src/adapters/_os_compat.py`, `src/adapters/gpu_resource_lock.py`, `src/adapters/_batch_manifest.py`, `src/adapters/manim_renderer_adapter.py`, `src/adapters/_chatterbox_tts_worker.py`, `src/adapters/chatterbox_tts_adapter.py`, `src/adapters/test_os_compat.py`, `src/adapters/test_gpu_resource_lock.py`, `src/adapters/test_batch_runner.py` | `.venv/Scripts/python.exe -m pytest -q src/adapters/test_os_compat.py src/adapters/test_gpu_resource_lock.py src/adapters/test_batch_runner.py src/adapters/test_chatterbox_tts_adapter.py src/adapters/test_remotion_renderer.py` | 320 |
| S2 | Slice 2 | Windows Nightly Runner & Task Scheduler | `scripts/context_a_nightly.py`, `scripts/run_windows_nightly.ps1`, `scripts/register_windows_nightly_task.ps1`, `src/adapters/test_daily_ops.py` | `.venv/Scripts/python.exe -m pytest -q src/adapters/test_daily_ops.py` | 260 |
| S3 | Slice 3 | Runbook, Plan, Scorecard & Wiki | `docs/ops/DAILY_OPS_RUNBOOK.md`, `docs/designs/0023-windows-native-daily-ops.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/Scripts/python.exe -m pytest -q` | 180 |

## Execution Checklist

### S1: Slice 1 (OS Compat & Adapters, ~320 LOC)
- [x] Implement scoped files: `src/adapters/_os_compat.py`, `src/adapters/gpu_resource_lock.py`, `src/adapters/_batch_manifest.py`, `src/adapters/manim_renderer_adapter.py`, `src/adapters/_chatterbox_tts_worker.py`, `src/adapters/chatterbox_tts_adapter.py`, `src/adapters/test_os_compat.py`, `src/adapters/test_gpu_resource_lock.py`, `src/adapters/test_batch_runner.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/Scripts/python.exe -m pytest -q src/adapters/test_os_compat.py src/adapters/test_gpu_resource_lock.py src/adapters/test_batch_runner.py src/adapters/test_chatterbox_tts_adapter.py src/adapters/test_remotion_renderer.py`

### S2: Slice 2 (Windows Nightly Runner & Task Scheduler, ~260 LOC)
- [x] Implement scoped files: `scripts/context_a_nightly.py`, `scripts/run_windows_nightly.ps1`, `scripts/register_windows_nightly_task.ps1`, `src/adapters/test_daily_ops.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/Scripts/python.exe -m pytest -q src/adapters/test_daily_ops.py`

### S3: Slice 3 (Runbook, Plan, Scorecard & Wiki, ~180 LOC)
- [x] Implement scoped files: `docs/ops/DAILY_OPS_RUNBOOK.md`, `docs/designs/0023-windows-native-daily-ops.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/Scripts/python.exe -m pytest -q`
