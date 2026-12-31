# Execution Plan: PR #54 — Safe Pipeline Concurrency, GPU VRAM Mutex & `studio-batch` CLI

- **Design Document:** `0020-pr54-safe-pipeline-concurrency-and-batch-run.md`
- **Tier:** `full`
- **Total Slices:** 6
- **Total Est. LOC:** 1450
- **Max Slice LOC:** 340

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Cross-Process GPU VRAM Mutex | `src/studio/exceptions.py`, `src/adapters/gpu_resource_lock.py`, `src/adapters/test_gpu_resource_lock.py` | `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py` | 330 |
| S2 | Slice 2 | Adapter GPU Lock Wiring | `src/adapters/colab_media_worker_server.py`, `src/adapters/kokoro_tts_adapter.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/ollama_transport.py`, `src/adapters/agent_runtime/transport.py`, `src/adapters/remotion_renderer_adapter.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/test_media_worker_adapters.py`, `src/adapters/test_remotion_renderer.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/agent_runtime/test_agent_runtime.py` | `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py src/adapters/test_media_worker_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_studio_adapters.py src/adapters/agent_runtime/test_agent_runtime.py` | 280 |
| S3 | Slice 3 | Safe Pipeline Overlap & Shared Locks | `src/studio/graph_steps.py`, `src/adapters/media_rag_store.py`, `src/adapters/episode_orchestrator.py`, `src/studio/test_studio_graph.py`, `src/adapters/test_media_rag_store.py`, `src/adapters/test_episode_orchestrator.py`, `src/adapters/test_adapters.py` | `.venv/bin/pytest -q src/studio/test_studio_graph.py src/adapters/test_media_rag_store.py src/adapters/test_episode_orchestrator.py src/adapters/test_adapters.py` | 300 |
| S4 | Slice 4a | Crash-Safe `studio-batch` Core | `src/adapters/batch_runner.py`, `src/adapters/test_batch_runner.py` | `.venv/bin/pytest -q src/adapters/test_batch_runner.py` | 340 |
| S5 | Slice 4b | `studio-batch` CLI Wiring & Parity | `lucidia_tool.py`, `src/application/test_pipelines.py`, `src/adapters/test_antipatterns.py` | `.venv/bin/pytest -q src/adapters/test_batch_runner.py src/adapters/test_antipatterns.py src/application/test_pipelines.py` | 110 |
| S6 | Slice 5 | Docs, Wiki & Full Gate Sweep | `docs/designs/0020-pr54-safe-pipeline-concurrency-and-batch-run.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/bin/pytest -q` | 90 |

## Execution Checklist

### S1: Slice 1 (Cross-Process GPU VRAM Mutex, ~330 LOC)
- [x] Implement scoped files: `src/studio/exceptions.py`, `src/adapters/gpu_resource_lock.py`, `src/adapters/test_gpu_resource_lock.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py`

### S2: Slice 2 (Adapter GPU Lock Wiring, ~280 LOC)
- [x] Implement scoped files: `src/adapters/colab_media_worker_server.py`, `src/adapters/kokoro_tts_adapter.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/ollama_transport.py`, `src/adapters/agent_runtime/transport.py`, `src/adapters/remotion_renderer_adapter.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/test_media_worker_adapters.py`, `src/adapters/test_remotion_renderer.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/agent_runtime/test_agent_runtime.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py src/adapters/test_media_worker_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_studio_adapters.py src/adapters/agent_runtime/test_agent_runtime.py`

### S3: Slice 3 (Safe Pipeline Overlap & Shared Locks, ~300 LOC)
- [x] Implement scoped files: `src/studio/graph_steps.py`, `src/adapters/media_rag_store.py`, `src/adapters/episode_orchestrator.py`, `src/studio/test_studio_graph.py`, `src/adapters/test_media_rag_store.py`, `src/adapters/test_episode_orchestrator.py`, `src/adapters/test_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/studio/test_studio_graph.py src/adapters/test_media_rag_store.py src/adapters/test_episode_orchestrator.py src/adapters/test_adapters.py`

### S4: Slice 4a (Crash-Safe `studio-batch` Core, ~340 LOC)
- [x] Implement scoped files: `src/adapters/batch_runner.py`, `src/adapters/test_batch_runner.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_batch_runner.py`

### S5: Slice 4b (`studio-batch` CLI Wiring & Parity, ~110 LOC)
- [x] Implement scoped files: `lucidia_tool.py`, `src/application/test_pipelines.py`, `src/adapters/test_antipatterns.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_batch_runner.py src/adapters/test_antipatterns.py src/application/test_pipelines.py`

### S6: Slice 5 (Docs, Wiki & Full Gate Sweep, ~90 LOC)
- [x] Implement scoped files: `docs/designs/0020-pr54-safe-pipeline-concurrency-and-batch-run.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q`

## Acceptance Rubric

- [x] **R1:** R1 — `GpuResourceLock` enforces `0` overlapping monotonic intervals across multi-thread, multi-coroutine (same event loop, no deadlock), and real multi-process contention; honors `timeout_s` over combined wait; raises `GpuLockTimeoutError` with active holder/PID without truncating owner JSON (corrupt JSON degrades cleanly); releases on exception; rejects `/content/drive` & symlinks (`O_NOFOLLOW` / FIFO) while allowing `/content/drive_other`; writes cross-process `.events.jsonl` and checks half-open intervals — `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py`
- [x] **R2:** R2 — `colab_media_worker_server.py` acquires `flux_worker` around dispatch while `GET /health` stays responsive and `media_worker_http_adapter.py` never imports/acquires `GpuResourceLock` (verified via loopback + AST); `DefaultStudioChatTransport` model switch + `flush_active_ollama_model()` have zero self-deadlock; `RemotionRendererAdapter` locks GPU GL (`angle`/`egl`/`vulkan`) with cancel-safe killpg and skips `swangle`/`swiftshader`; Kokoro, Whisper (CUDA), and `OllamaJsonTransport` acquire/release cleanly (cancel-safe in threads) — `.venv/bin/pytest -q src/adapters/test_gpu_resource_lock.py src/adapters/test_media_worker_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_studio_adapters.py src/adapters/agent_runtime/test_agent_runtime.py`
- [x] **R3:** R3 — `graph_steps.stage_a` overlaps 2+ locales in French-first order, rejects invalid `max_llm_concurrency`, and propagates bare `BudgetExceededError` over `ClarificationRequestedError` (no `ExceptionGroup`); two distinct `MediaRagStore(shared_store)` instances preserve exact `reuse_count` (`5+2+1==8`) and 6-tuple entries with 0 edits to `studio_media_enricher.py`; `EpisodeOrchestrator.run(chapter_concurrency=2)` overlaps chapters, handles resume quota (`ch_01`+`ch_03` -> `ch_02` gets `0`), preserves sibling checkpoints, assembles `1..N`, writes atomic `concurrency_audit.json` (`gpu_overlap_violations == 0`, cross-process `flux_worker` merged), and `SqliteRepository` enforces `busy_timeout=5000` — `.venv/bin/pytest -q src/studio/test_studio_graph.py src/adapters/test_media_rag_store.py src/adapters/test_episode_orchestrator.py src/adapters/test_adapters.py`
- [x] **R4:** R4 — `studio-batch` routes `--format auto` (`SHORT_ONLY`/`DUAL_FUNNEL`/`--also-short`), honors `--auto-approve-gate2` default `False` (exit `0`, records `session_id`/`interrupt_id`), sanitizes traversal `brief_id`, rejects symlinks/`>2 MiB`/mismatched-SHA dupes/poisoned Drive manifests/Drive FUSE lock paths (exit `1`), halts on `BudgetExceededError`, isolates failures (exit `2`) vs `--stop-on-error` (exit `1`), enforces `--max-briefs` and global `peak_active_workers <= 2`, crash-resumes episode vs short independently, writes atomic `batch_manifest.json` + `concurrency_audit.json`, and keeps `lucidia_tool.py <= 350` non-empty lines — `.venv/bin/pytest -q src/adapters/test_batch_runner.py src/adapters/test_antipatterns.py src/application/test_pipelines.py`
- [x] **R5:** R5 — Full offline hermetic test suite passes with zero regressions (`studio_media_enricher.py <= 700` LOC, `>= 5.0%` comment density, `suppressions <= 6`) — `.venv/bin/pytest -q`
- [x] **R6:** R6a — Ruff lint passes cleanly across the entire repository — `.venv/bin/ruff check .`
- [x] **R7:** R6b — Ruff formatting check passes cleanly across the entire repository — `.venv/bin/ruff format --check .`
- [x] **R8:** R7 — Strict mypy type-checking passes across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` — `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`
- [x] **R9:** R8 — Remotion kit TypeScript typecheck passes cleanly (zero diff) — `npm --prefix lucidia_remotion_kit run typecheck`
- [x] **R10:** R9a — Harness architecture checks pass cleanly in strict mode — `hb arch-check --strict .`
- [x] **R11:** R9b — Code wiki verification passes cleanly — `hb wiki --check .`
- [x] **R12:** R10a — Zero diff against `origin/main` on all 7 protected paths (`static_guard.py`, `graph.py`, `model_routing.py`, `remotion_linter.py`, `src/curation`, `lucidia_remotion_kit`, `lucidia_manim_kit`) — `git diff --exit-code origin/main -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/studio/remotion_linter.py src/curation lucidia_remotion_kit lucidia_manim_kit`
- [x] **R13:** R10b — Zero untracked or modified entries under all 7 protected paths — `python3 -c "import subprocess, sys; out = subprocess.check_output(['git', 'status', '--porcelain', '--', 'src/studio/static_guard.py', 'src/studio/graph.py', 'src/studio/model_routing.py', 'src/studio/remotion_linter.py', 'src/curation', 'lucidia_remotion_kit', 'lucidia_manim_kit'], text=True); sys.exit(1 if out.strip() else 0)"`
