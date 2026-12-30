---
tier: full
status: active
id: 0020-pr54-safe-pipeline-concurrency-and-batch-run
---

# PR #54 — Safe Pipeline Concurrency, GPU VRAM Mutex & `studio-batch` CLI

## Context & Goals

Through PR #53, Lucidia Lab runs end-to-end at `$0.00` marginal cost (`agy` + Kokoro-82M + FLUX.2-klein-4B + Remotion/Manim + FFmpeg), but three gaps block safe overnight Colab L4 runs:
1. **No cross-process GPU serialization:** `colab_media_worker_server.py` uses only an in-process `threading.Lock`, leaving CUDA VRAM exposed when Kokoro TTS, Ollama Vision Critic/fallback, or GPU Remotion (`--remotion-gl egl|angle`) run in the main process alongside FLUX.2-klein-4B on Colab L4 (22.5 GiB).
2. **Serial CPU/network stages during GPU work:** `graph_steps.stage_a()` localizes locales sequentially and `EpisodeOrchestrator.run()` executes chapters serially, idling `agy` LLM calls while rendering/muxing runs.
3. **No crash-safe multi-brief runner:** Running 3–5 approved `SynthesisBrief` JSONs overnight lacks unified manifests, failure isolation, and Drive checkpoint resume.

This Tier 3 design resolves all three on `feat/pr54-safe-pipeline-concurrency-and-batch-run` while preserving all invariants:
- **Zero diff & zero untracked files** on `src/studio/static_guard.py`, `src/studio/graph.py`, `src/studio/model_routing.py`, `src/studio/remotion_linter.py`, `src/curation/`, `lucidia_remotion_kit/`, and `lucidia_manim_kit/`.
- **Zero edits** to `src/adapters/studio_media_enricher.py` (`698/700` AST LOC), `lucidia_tool.py <= 350` non-empty lines (`331` today), `episode_orchestrator.py <= 700` AST LOC, `>= 5.0%` `#` comment density, and `0` new lint/type suppressions (`6/6` cap).

## Architecture & Interfaces

```mermaid
flowchart LR
  Batch["studio-batch (batch_runner.py)"] --> EpOrch["EpisodeOrchestrator (sem <= 2 + Quota)"]
  Batch --> Short["Short runner (auto-approve opt-in)"]
  EpOrch --> StageA["graph_steps.stage_a (parallel locales)"]
  EpOrch --> Rag["MediaRagStore (shared store Lock + 6-tuple)"]
  EpOrch --> Audit["concurrency_audit.json"]
  Worker["colab_media_worker_server (dispatch)"] --> Lock["GpuResourceLock (non-blocking Lock + flock)"]
  Adapters["Kokoro / Whisper / Ollama / Remotion GPU"] --> Lock
  Http["media_worker_http_adapter (LOCK-FREE)"] -.-> Worker
  Lock --> Events["<lock>.events.jsonl (CLOCK_MONOTONIC)"]
```

### 1. Cross-Process GPU VRAM Mutex (`src/adapters/gpu_resource_lock.py`, `src/studio/exceptions.py`)

- Add `GpuLockTimeoutError(StudioError)` to `src/studio/exceptions.py` (sorted alphabetically in `__all__`).
- Create `src/adapters/gpu_resource_lock.py` (`<= 280` logical LOC) also housing shared concurrency helpers (`resolve_concurrency`, `ConcurrencyAudit`, `write_concurrency_audit`) so `episode_orchestrator.py` stays well under `700` LOC:
  - **Deadlock-free two-tier acquisition:** Unified non-blocking `_try_acquire_once(holder)` shared by `acquire_sync` and `acquire_async`. Acquires a process-local `threading.Lock` (keyed by resolved lock path) via `acquire(blocking=False)` (**never** blocking `.acquire()` inside `acquire_async`!), opens the lock file via `os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)` (never `O_TRUNC` before `flock`, rejects symlinks), verifies `stat.S_ISREG(os.fstat(fd).st_mode)`, and calls `fcntl.flock(fd, LOCK_EX | LOCK_NB)`. On busy/contention, closes `fd` and releases `thread_lock` *immediately* before sleeping (`time.sleep` in sync, `await asyncio.sleep` in async), ensuring `timeout_s` governs combined thread + `flock` wait and the event loop never blocks.
  - **Owner metadata, cleanup & cross-process telemetry:** Only *after* `flock` succeeds, truncates (`os.ftruncate(fd, 0)`), seeks to `0`, and writes owner JSON (`{"holder", "pid", "acquired_at"}`). On timeout, reads bounded `<= 4096` bytes via `os.pread(fd, 4096, 0)` with defensive JSON fallback and raises `GpuLockTimeoutError` naming `holder`, `timeout_s`, and active owner metadata. On release inside `finally:`, appends 1 compact JSONL `GpuLockEvent` (`holder`, `pid`, `wait_ms`, `hold_ms`, `acquired_mono_ns`, `released_mono_ns`, `acquired_at_utc`, `released_at_utc`) to `<lock_path>.events.jsonl` (`O_APPEND | O_CREAT | O_NOFOLLOW`, `0o600`) **while still holding `flock`** (atomic cross-process telemetry including `flux_worker`), then calls `flock(LOCK_UN)`, closes `fd` once (never `unlink()`), and releases `thread_lock`.
  - **Path & parameter validation:** Resolves explicit `lock_path` -> `LUCIDIA_GPU_LOCK_PATH` -> `Path(tempfile.gettempdir()) / "lucidia_gpu_vram.lock"`. Rejects `/content/drive` Drive FUSE paths using `Path.is_relative_to(Path("/content/drive"))` on both normalized absolute raw path and `.resolve()` path (blocks `/content/drive`, `/content/drive/...`, and symlinks into Drive; allows `/content/drive_other/...`), plus rejects `\x00`, blank env vars, and invalid (`bool`/`NaN`/`Inf`/`<= 0`) timeouts/poll intervals.
  - **Overlap & audit helpers:** `compute_gpu_overlap_violations(events)` checks strict half-open monotonic intervals (`prev.released_mono_ns > curr.acquired_mono_ns`, so back-to-back yields `0`); `read_gpu_lock_events(lock_path, *, since_mono_ns=0)` reads cross-process events safely; `resolve_concurrency(requested, *, dry_run=False, cpu_count=None)` resolves `"auto"` -> `2` when `not dry_run and cpu_count >= 2` else `1`, honoring explicit `"1"`/`"2"`.

### 2. Deadlock-Free Adapter GPU Lock Wiring (Single-Owner, Cancel-Safe)

- Every GPU-capable adapter accepts optional `gpu_lock: GpuResourceLock | None = None` (default `None` preserves existing tests; wired automatically in live CLI/orchestrator/batch runs):
  - **`colab_media_worker_server.py` (`holder="flux_worker"`):** Acquires `gpu_lock.acquire_sync("flux_worker")` in **one** site only—around `gen_fn(valid_payload)` inside `dispatch_worker_request` (keeping `GET /health` and validation lock-free, covering injected test generators and future routes, bypassing redundant inner `threading.Lock` when `gpu_lock` is supplied). Adds `--gpu-lock-path` flag defaulting to `GpuResourceLock.from_env()`.
  - **`media_worker_http_adapter.py` (FORBIDDEN):** Zero edits, zero lock acquisition across HTTP calls (verified by AST + live loopback test).
  - **`kokoro_tts_adapter.py` (`holder="kokoro_tts"`):** Guards `self._pipelines` with a `threading.Lock` and acquires `gpu_lock.acquire_sync("kokoro_tts")` **inside** `_run_kokoro()` worker thread (cancel-safe: `CancelledError` cannot release lock while CUDA runs in thread) when CUDA is active or `force_gpu_lock=True`. Threaded via `StudioTtsAdapter`.
  - **`studio_audio_adapter.py` (`LocalFasterWhisperAdapter`, `holder="whisper_asr"`):** Forwards `gpu_lock` in `StudioTtsAdapter`; adds optional `device="cpu"`, `compute_type="int8"`, `gpu_lock=None`, `force_gpu_lock=False` to `LocalFasterWhisperAdapter`, acquiring `gpu_lock.acquire_sync("whisper_asr")` **inside** `_run_whisper()` worker thread only when `device != "cpu"` or `force_gpu_lock=True` (no-op on default CPU).
  - **`ollama_transport.py` & `agent_runtime/transport.py` (`holder="ollama_llm"`):** Wraps `OllamaJsonTransport.generate_json` under `gpu_lock.acquire_async("ollama_llm")`. In `DefaultStudioChatTransport`, extracts `_unload_ollama_model_unlocked()` and acquires `gpu_lock.acquire_async("ollama_llm")` **only** at the 3 outer entrypoints (`_call_ollama`, `unload_ollama_model`, `flush_active_ollama_model`) with `_last_ollama_target` guarded inside the lock (zero self-deadlock on model switches).
  - **`remotion_renderer_adapter.py` (`holder="remotion_gl"`):** Acquires `gpu_lock.acquire_async("remotion_gl")` **only** around `self._runner.run(...)` (not CPU FFmpeg `finalize_rendered_media`) when resolved GL is GPU (`{"angle", "angle-egl", "egl", "vulkan"}`), terminating/reaping the child process group on `CancelledError` before releasing `gpu_lock`. CPU `swangle`/`swiftshader` runs lock-free.
  - **`_agy_cli_chat.py`:** Per-loop `_AGY_LOOP_LOCKS` serialization prevents simultaneous `agy` print-timeout collisions (`rc=3` retries once) while overlapping freely with CPU/GPU stages.
  - **`ManimRendererAdapter`, FFmpeg CPU mux:** Lock-free CPU overlap (`DEFAULT_GPU_LOCK_TIMEOUT_S=660s`, local worker HTTP timeout `600s`).

### 3. Safe Overlapped Execution & Shared-State Locks (Zero `graph.py` / `studio_media_enricher.py` Edits)

- **Intra-Scene Locale Overlap (`src/studio/graph_steps.py`):** Keep `stage_a(self, run)` exact signature; add `max_llm_concurrency: int = 2` (validated non-bool int `1..4`) to `StudioStageSteps.__init__`. Fast-path `len(ordered) <= 1`. For `>= 2` locales, run tasks under `asyncio.Semaphore(self._max_llm_concurrency)`; on failure cancel pending siblings, `await asyncio.gather(*tasks, return_exceptions=True)`, and resolve in strict precedence: (1) bare `BudgetExceededError`, (2) `HumanEscalationError`/`ClarificationRequestedError` (no partial `run` mutation), (3) any other exception bare. Rebuild `packs` in strict `ordered` (French-first) order.
- **Shared-Store `MediaRagStore` Locking (`src/adapters/media_rag_store.py`, 0 edits to `studio_media_enricher.py`):**
  - Extract 6-tuple `_entry_key(entry)` = `(asset_id, palette_mood, modality, slot_mode, width, height)`.
  - Acquire a shared loop-aware `asyncio.Lock` keyed by canonical store identity (resolved `root_dir` for `FileArtifactService`, else `WeakKeyDictionary` per store object + running loop) so distinct `MediaRagStore(shared_store)` instances across concurrent chapters truly serialize.
  - Track `self._pending_reuse_deltas[key6] += 1` inside `lookup_and_materialize` and fold locked load-merge-save directly into `save_catalog(entries, *, replace: bool = False)` (reloads disk catalog under shared lock, applies pending deltas directly onto disk counts so `5 + 2 + 1 == 8`, merges new entries by 6-tuple, caps to `[-_MAX_CATALOG_ENTRIES:]`, saves once, clears deltas only on success).
- **Cross-Chapter Overlap (`src/adapters/episode_orchestrator.py`):**
  - Add `chapter_concurrency: int = 1` (validated non-bool int `1..2`), `gpu_lock: GpuResourceLock | None = None`, and `concurrency_mode: str = "1"` to `EpisodeOrchestrator.__init__`.
  - Replace sequential `broll_hero` scan with a lock-free reserve/reconcile quota initialized from `sum(a.broll_hero_count for a in already_approved)` (fixing resume when `ch_01` + `ch_03` approved before retrying `ch_02`), reserving `min(1, remaining)` per chapter and releasing unused slots in `finally:`.
  - Move `chat_transport.flush_active_ollama_model()` from per-chapter `finally:` to `run_studio_episode`'s outer `finally:` so Chapter 1 never evicts Ollama from active Chapter 2.
  - Wrap Drive FUSE `shutil.copy2` checkpoint helpers in `asyncio.to_thread(...)`, collect concurrent chapters with `asyncio.gather(..., return_exceptions=True)` so succeeding siblings still checkpoint before raising (`BudgetExceededError` preferred), sort `approved` by `chapter.chapter_index`, guard `overlap_speedup_ratio` when `0` chapters render, and write atomic `concurrency_audit.json` merging cross-process `<lock>.events.jsonl` events since `run_start_mono_ns`.

### 4. Crash-Safe `studio-batch` CLI (`src/adapters/batch_runner.py` + `lucidia_tool.py`)

- Add `--concurrency` (`choices=("auto", "1", "2")`, default `"auto"`) and `--gpu-lock-path` (`default=None`) to `_STUDIO_COMMON_FLAGS`. Register `"studio-batch"` in `lucidia_tool.py` importing pure-stdlib `BATCH_CLI_FLAGS` from `src/adapters/batch_runner.py` (`lucidia_tool.py <= 345 / 350` non-empty lines; `_dispatch` returns optional `int` exit code).
- **Flat Global Concurrency (`<= 2` guaranteed):** Run `episode` jobs sequentially (giving each episode full `chapter_concurrency <= 2`) and parallelize `short` jobs under `asyncio.Semaphore(resolved_concurrency)`. Zero nested-semaphore fan-out.
- **Flat Job Manifest & Security Hardening (`batch_runner.py <= 360` logical LOC):**
  - Discovers sorted non-recursive `*.json` in `--briefs-dir` + repeatable `--brief`, rejecting symlinks, non-regular files, and files `> 2 MiB`; validates `SynthesisBrief` + `verify_brief_integrity`; fails closed (exit `1`) on duplicate `brief_id` with mismatched `brief_sha256`.
  - Sanitizes `brief_id` into collision-safe slug + SHA-256 suffix with `is_relative_to` containment for per-brief isolated `adk_sessions.db`, outputs, and checkpoints.
  - Keys manifest entries by `job_id = f"{brief.brief_id}:{kind}"` (`episode` | `short`) so `--format auto|short|episode` + `--also-short` track & resume episode and companion short independently.
  - Preserves HITL Gate 2 by default (`--auto-approve-gate2=False` pauses cleanly with `status="AWAITING_GATE2"`, recording `session_id` + `interrupt_id`, exit `0`; episodes pause after saving `episode_plan.json`). `--auto-approve-gate2` runs unattended end-to-end.
  - Strict Pydantic v2 `BatchManifest` (`extra="forbid"`, `<= 2 MiB`, reject symlinks on Drive hydration, verify recorded outputs resolve inside `out_root`/`drive_root` AND `brief_sha256` matches before skipping `"APPROVED"`). Halts immediately on `BudgetExceededError` even if `--stop-on-error=False`. Supports `--max-briefs` (`>= 1`), `--stop-on-error`, and `--dry-run` (unified with `--dry-run-studio`).
  - Emits atomic `batch_manifest.json` + `concurrency_audit.json` to `<checkpoint_dir>`, `<output_dir>`, and optional `<drive_checkpoint_dir>`. Exit codes: `0` (all OK/resumed/Gate 2 pause), `2` (partial failure with `--stop-on-error=False`), `1` (fatal startup/preflight/`--stop-on-error` abort/`BudgetExceededError`).

## Alternatives Considered

1. **In-process `asyncio.Lock` only:** Rejected — cannot protect VRAM across the separate `colab_media_worker_server.py` HTTP process.
2. **Holding `GpuResourceLock` inside `media_worker_http_adapter.py`:** Rejected — immediate client/server deadlock.
3. **Nested `2 briefs x 2 chapters x 2 locales` concurrency:** Rejected — spawns up to 8 workers, blowing L4 RAM; flat scheduling guarantees global workers `<= 2`.
4. **Adding `studio-batch` into `studio_cli_runner.py` or editing `studio_media_enricher.py`:** Rejected — breaches `700` AST LOC ceiling (`studio_media_enricher.py` stays untouched at `698/700`).

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | Cross-Process GPU VRAM Mutex | `src/studio/exceptions.py`, `src/adapters/gpu_resource_lock.py`, `src/adapters/test_gpu_resource_lock.py` | `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py` | 330 |
| Slice 2 | Adapter GPU Lock Wiring | `src/adapters/colab_media_worker_server.py`, `src/adapters/kokoro_tts_adapter.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/ollama_transport.py`, `src/adapters/agent_runtime/transport.py`, `src/adapters/remotion_renderer_adapter.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/test_media_worker_adapters.py`, `src/adapters/test_remotion_renderer.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/agent_runtime/test_agent_runtime.py` | `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py src/adapters/test_media_worker_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_studio_adapters.py src/adapters/agent_runtime/test_agent_runtime.py` | 280 |
| Slice 3 | Safe Pipeline Overlap & Shared Locks | `src/studio/graph_steps.py`, `src/adapters/media_rag_store.py`, `src/adapters/episode_orchestrator.py`, `src/studio/test_studio_graph.py`, `src/adapters/test_media_rag_store.py`, `src/adapters/test_episode_orchestrator.py`, `src/adapters/test_adapters.py` | `.venv/bin/pytest -q src/studio/test_studio_graph.py src/adapters/test_media_rag_store.py src/adapters/test_episode_orchestrator.py src/adapters/test_adapters.py` | 300 |
| Slice 4a | Crash-Safe `studio-batch` Core | `src/adapters/batch_runner.py`, `src/adapters/test_batch_runner.py` | `.venv/bin/pytest -q src/adapters/test_batch_runner.py` | 340 |
| Slice 4b | `studio-batch` CLI Wiring & Parity | `lucidia_tool.py`, `src/application/test_pipelines.py`, `src/adapters/test_antipatterns.py` | `.venv/bin/pytest -q src/adapters/test_batch_runner.py src/adapters/test_antipatterns.py src/application/test_pipelines.py` | 110 |
| Slice 5 | Docs, Wiki & Full Gate Sweep | `docs/designs/0020-pr54-safe-pipeline-concurrency-and-batch-run.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/bin/pytest -q` | 90 |

## Verification Plan

- **Offline Automated Gates:** `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, plus zero-diff & zero-untracked check across all 7 protected paths.
- **Live Colab L4 E2E (`$0.00`, `LUCIDIA_GPU_LOCK_PATH=/tmp/lucidia_gpu_vram.lock`):**
  - **Check 1 (Overlapped Multi-Chapter Episode, `--concurrency 2`):** Restart `colab_media_worker_server.py` with PR #54 mutex; run 3+ chapter episode via `studio-draft --mode episode --concurrency 2`; verify `0` CUDA OOMs and `concurrency_audit.json` (`gpu_overlap_violations == 0`, `peak_active_workers == 2`, `overlap_speedup_ratio > 1.15`, `flux_worker` events present).
  - **Check 2 (Live `studio-batch` + Crash-Resume):** Run `studio-batch --briefs-dir ... --format auto --concurrency auto --auto-approve-gate2` over 2 approved briefs, then re-run identically verifying `skipped_resumed == 2` and near-instant `0` re-render wall time.
  - **Check 3 (Drive Checkpoint):** Upload `PR54_VERIFICATION_REPORT.md`, `latest.bundle`, `latest.sha`, `batch_manifest.json`, `concurrency_audit.json`, and rendered MP4 + contact sheet to `/content/drive/MyDrive/LucidiaLab_Checkpoints/pr54/`.

## Risks, Security & Rollback

- **Deadlock, Cancel & POSIX Safety:** Non-blocking `thread_lock` in `acquire_async`, `O_NOFOLLOW` + regular-file check + truncate-after-`flock` + never-`unlink`, `is_relative_to("/content/drive")` FUSE guard, single-owner Ollama/worker locks, thread-local GPU lock in Kokoro/Whisper, child process-group kill on Remotion cancel.
- **Shared-State & Containment:** Shared store-keyed `MediaRagStore` lock with 6-tuple delta merge (`studio_media_enricher.py` untouched at `698/700`), sanitized `brief_id` slugs, bounded Pydantic manifest hydration, global workers `<= 2`.
- **Rollback:** Six atomic slices, backwards-compatible `gpu_lock=None`/`chapter_concurrency=1` defaults, zero protected-file edits.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `GpuResourceLock` enforces `0` overlapping monotonic intervals across multi-thread, multi-coroutine (same event loop, no deadlock), and real multi-process contention; honors `timeout_s` over combined wait; raises `GpuLockTimeoutError` with active holder/PID without truncating owner JSON (corrupt JSON degrades cleanly); releases on exception; rejects `/content/drive` & symlinks (`O_NOFOLLOW` / FIFO) while allowing `/content/drive_other`; writes cross-process `.events.jsonl` and checks half-open intervals | `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py` |
| R2 | `colab_media_worker_server.py` acquires `flux_worker` around dispatch while `GET /health` stays responsive and `media_worker_http_adapter.py` never imports/acquires `GpuResourceLock` (verified via loopback + AST); `DefaultStudioChatTransport` model switch + `flush_active_ollama_model()` have zero self-deadlock; `RemotionRendererAdapter` locks GPU GL (`angle`/`egl`/`vulkan`) with cancel-safe killpg and skips `swangle`/`swiftshader`; Kokoro, Whisper (CUDA), and `OllamaJsonTransport` acquire/release cleanly (cancel-safe in threads) | `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py src/adapters/test_media_worker_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_studio_adapters.py src/adapters/agent_runtime/test_agent_runtime.py` |
| R3 | `graph_steps.stage_a` overlaps 2+ locales in French-first order, rejects invalid `max_llm_concurrency`, and propagates bare `BudgetExceededError` over `ClarificationRequestedError` (no `ExceptionGroup`); two distinct `MediaRagStore(shared_store)` instances preserve exact `reuse_count` (`5+2+1==8`) and 6-tuple entries with 0 edits to `studio_media_enricher.py`; `EpisodeOrchestrator.run(chapter_concurrency=2)` overlaps chapters, handles resume quota (`ch_01`+`ch_03` -> `ch_02` gets `0`), preserves sibling checkpoints, assembles `1..N`, writes atomic `concurrency_audit.json` (`gpu_overlap_violations == 0`, cross-process `flux_worker` merged), and `SqliteRepository` enforces `busy_timeout=5000` | `.venv/bin/pytest -q src/studio/test_studio_graph.py src/adapters/test_media_rag_store.py src/adapters/test_episode_orchestrator.py src/adapters/test_adapters.py` |
| R4 | `studio-batch` routes `--format auto` (`SHORT_ONLY`/`DUAL_FUNNEL`/`--also-short`), honors `--auto-approve-gate2` default `False` (exit `0`, records `session_id`/`interrupt_id`), sanitizes traversal `brief_id`, rejects symlinks/`>2 MiB`/mismatched-SHA dupes/poisoned Drive manifests/Drive FUSE lock paths (exit `1`), halts on `BudgetExceededError`, isolates failures (exit `2`) vs `--stop-on-error` (exit `1`), enforces `--max-briefs` and global `peak_active_workers <= 2`, crash-resumes episode vs short independently, writes atomic `batch_manifest.json` + `concurrency_audit.json`, and keeps `lucidia_tool.py <= 350` non-empty lines | `.venv/bin/pytest -q src/adapters/test_batch_runner.py src/adapters/test_antipatterns.py src/application/test_pipelines.py` |
| R5 | Full offline hermetic test suite passes with zero regressions (`studio_media_enricher.py <= 700` LOC, `>= 5.0%` comment density, `suppressions <= 6`) | `.venv/bin/pytest -q` |
| R6a | Ruff lint passes cleanly across the entire repository | `.venv/bin/ruff check .` |
| R6b | Ruff formatting check passes cleanly across the entire repository | `.venv/bin/ruff format --check .` |
| R7 | Strict mypy type-checking passes across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` | `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py` |
| R8 | Remotion kit TypeScript typecheck passes cleanly (zero diff) | `npm --prefix lucidia_remotion_kit run typecheck` |
| R9a | Harness architecture checks pass cleanly in strict mode | `hb arch-check --strict .` |
| R9b | Code wiki verification passes cleanly | `hb wiki --check .` |
| R10a | Zero diff against `origin/main` on all 7 protected paths (`static_guard.py`, `graph.py`, `model_routing.py`, `remotion_linter.py`, `src/curation`, `lucidia_remotion_kit`, `lucidia_manim_kit`) | `git diff --exit-code origin/main -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/studio/remotion_linter.py src/curation lucidia_remotion_kit lucidia_manim_kit` |
| R10b | Zero untracked or modified entries under all 7 protected paths | `python3 -c "import subprocess, sys; out = subprocess.check_output(['git', 'status', '--porcelain', '--', 'src/studio/static_guard.py', 'src/studio/graph.py', 'src/studio/model_routing.py', 'src/studio/remotion_linter.py', 'src/curation', 'lucidia_remotion_kit', 'lucidia_manim_kit'], text=True); sys.exit(1 if out.strip() else 0)"` |
