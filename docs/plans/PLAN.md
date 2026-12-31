# Execution Plan: PR #57 — Subprocess-Isolated Chatterbox TTS, Clause Pauses, T4 VRAM Release & Nightly Triage Fix

- **Design Document:** `0022-pr57-chatterbox-french-tts-and-nightly-triage.md`
- **Tier:** `full`
- **Total Slices:** 7
- **Total Est. LOC:** 1670
- **Max Slice LOC:** 360

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Worker & Clause Splitter | `src/adapters/_chatterbox_tts_worker.py`, `src/adapters/wav_stitcher.py`, `src/adapters/test_chatterbox_tts_adapter.py` | `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py` | 310 |
| S2 | Slice 2 | Chatterbox Adapter & Parameterized Runner | `src/adapters/manim_renderer_adapter.py`, `src/adapters/chatterbox_tts_adapter.py`, `src/adapters/test_chatterbox_tts_adapter.py` | `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py` | 360 |
| S3 | Slice 3a | Routing, Audio Facade & CLI Wiring | `src/studio/model_routing.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/studio_cli_runner.py`, `lucidia_tool.py`, `pyproject.toml`, `src/studio/test_studio_core.py`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py` | 320 |
| S4 | Slice 3b | Full Kokoro Removal, Tests & Prompts | `src/studio/model_routing.py`, `pyproject.toml`, delete `src/adapters/kokoro_tts_adapter.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/test_gpu_resource_lock.py`, `src/adapters/test_episode_orchestrator.py`, `src/adapters/agents/locale_translator/prompt.md`, `src/adapters/agents/locale_translator/skills/locale-translator/references/spoken_narration_craft.md`, comments | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py src/adapters/test_gpu_resource_lock.py src/adapters/test_episode_orchestrator.py` | 220 |
| S5 | Slice 4a | Nightly Triage Batch-Size Fix | `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` | 60 |
| S6 | Slice 4b | Colab Notebooks & CI Drift-Guards | `notebooks/colab_studio_batch_runner.ipynb`, `notebooks/colab_gpu_studio_runbook.ipynb`, `src/adapters/test_colab_notebook.py`, `src/adapters/test_colab_batch_notebook.py` | `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py` | 240 |
| S7 | Slice 5 | Docs, Plan, Scorecard & Wiki | `docs/designs/0022-pr57-chatterbox-french-tts-and-nightly-triage.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`, `.agents/DEPENDENCIES.md` | `.venv/bin/pytest -q` | 160 |

## Execution Checklist

### S1: Slice 1 (Worker & Clause Splitter, ~310 LOC)
- [x] Implement scoped files: `src/adapters/_chatterbox_tts_worker.py`, `src/adapters/wav_stitcher.py`, `src/adapters/test_chatterbox_tts_adapter.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py`

### S2: Slice 2 (Chatterbox Adapter & Parameterized Runner, ~360 LOC)
- [x] Implement scoped files: `src/adapters/manim_renderer_adapter.py`, `src/adapters/chatterbox_tts_adapter.py`, `src/adapters/test_chatterbox_tts_adapter.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py`

### S3: Slice 3a (Routing, Audio Facade & CLI Wiring, ~320 LOC)
- [x] Implement scoped files: `src/studio/model_routing.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/studio_cli_runner.py`, `lucidia_tool.py`, `pyproject.toml`, `src/studio/test_studio_core.py`, `src/adapters/test_studio_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py`

### S4: Slice 3b (Full Kokoro Removal, Tests & Prompts, ~220 LOC)
- [x] Implement scoped files: `src/studio/model_routing.py`, `pyproject.toml`, delete `src/adapters/kokoro_tts_adapter.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/test_gpu_resource_lock.py`, `src/adapters/test_episode_orchestrator.py`, `src/adapters/agents/locale_translator/prompt.md`, `src/adapters/agents/locale_translator/skills/locale-translator/references/spoken_narration_craft.md`, comments
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py src/adapters/test_gpu_resource_lock.py src/adapters/test_episode_orchestrator.py`

### S5: Slice 4a (Nightly Triage Batch-Size Fix, ~60 LOC)
- [x] Implement scoped files: `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_daily_ops.py`

### S6: Slice 4b (Colab Notebooks & CI Drift-Guards, ~240 LOC)
- [x] Implement scoped files: `notebooks/colab_studio_batch_runner.ipynb`, `notebooks/colab_gpu_studio_runbook.ipynb`, `src/adapters/test_colab_notebook.py`, `src/adapters/test_colab_batch_notebook.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py`

### S7: Slice 5 (Docs, Plan, Scorecard & Wiki, ~160 LOC)
- [x] Implement scoped files: `docs/designs/0022-pr57-chatterbox-french-tts-and-nightly-triage.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`, `.agents/DEPENDENCIES.md`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q`

## Acceptance Rubric

- [x] **R1:** R1 — `src/adapters/_chatterbox_tts_worker.py` and `src/adapters/chatterbox_tts_adapter.py` pass hermetic unit tests covering single-load 4-beat batching, `split_text_for_pauses` (320/220/140ms pauses, URL/decimal/French-comma/acronym safety, no 1–2 word fragments), `WorkerManifest` `extra="forbid"` + traversal/symlink/checkpoint rejection, `receipt.json` verification immune to stdout warning noise, `GpuResourceLock` acquire/release on success and failure, pre-stitch FFmpeg `atempo=0.92` (`shell=False`, scrubbed env without `HF_TOKEN`, bypassed at `1.0`), `GEMINI_API_KEY` absent from worker env, `timeout_seconds`/`atempo`/`cfg_weight`/`exaggeration` bounds, French-only acronym normalization with verbatim glossary override precedence and clean `AlignmentTrack.words`, `hf_...`/`HUGGINGFACE_HUB_TOKEN`/`Bearer` scrubbing across stdout/stderr, and fail-closed rejection of missing/symlink/non-regular `VOICE_REF` before subprocess launch — `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py`
- [x] **R2:** R2 — `src/studio/model_routing.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/studio_cli_runner.py`, and `lucidia_tool.py` route GPU/hybrid final TTS to `"chatterbox"`, expose `--tts-provider {auto,chatterbox,piper}` (with `LUCIDIA_TTS_PROVIDER` fallback), preserve `"gemini"`/`"piper"` profiles under `"auto"`, downgrade `"chatterbox"` to Piper on CPU-only dev under `"auto"`, fail closed with `AudioQaError` on explicit live `"chatterbox"` when unavailable while keeping `--dry-run-studio` functional, preserve `--preview-quality` CLI tests, and keep `len(src.studio.__all__) == 43` — `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py src/adapters/test_gpu_resource_lock.py src/adapters/test_episode_orchestrator.py`
- [x] **R3:** R3 — `scripts/context_a_nightly.py` exposes `--batch-size` (default `2`, validated `1 <= v <= 10` and non-bool in both `run_nightly` and `build_stage_commands`), forwards `--batch-size <N>` to `triage`, respects `--batch-size 4`, rejects `0`/`-1`/`11`, and scrubs `hf_...` (incl. `_`/`-`) and `HUGGINGFACE_HUB_TOKEN` — `.venv/bin/pytest -q src/adapters/test_daily_ops.py`
- [x] **R4:** R4 — Both Colab notebooks (`colab_studio_batch_runner.ipynb` and `colab_gpu_studio_runbook.ipynb`) replace `kokoro` with `chatterbox`, preserve `espeak-ng`, wire Chatterbox config/env/`HF_TOKEN` via Colab `userdata.get`/`os.environ.get` with zero secret literals or `shell=True`, keep `--keyframes auto`, and pass all nbformat/AST/CLI drift-guard tests — `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py`
- [x] **R5:** R5 — Full repository test suite passes with zero regressions — `.venv/bin/pytest -q`
- [x] **R6:** R6 — Ruff lint passes cleanly with zero errors across the repository — `.venv/bin/ruff check .`
- [x] **R7:** R7 — Ruff formatting check passes cleanly across the repository — `.venv/bin/ruff format --check .`
- [x] **R8:** R8 — Strict mypy passes with zero errors and zero new suppressions across `src`, `lucidia_manim_kit`, `lucidia_tool.py`, and `scripts/context_a_nightly.py` — `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py`
- [x] **R9:** R9 — Remotion TypeScript kit typecheck passes cleanly — `npm --prefix lucidia_remotion_kit run typecheck`
- [x] **R10:** R10 — Harness architecture checks pass strictly (`<= 6` suppressions, `<= 700` LOC checks, layer purity) — `hb arch-check --strict .`
- [x] **R11:** R11 — Living Code Wiki stays synced and harness context budget check passes — `hb wiki --check .`
- [x] **R12:** R12 — Harness frontmatter/token budget check passes cleanly — `hb check .`
- [x] **R13:** R13 — Full Kokoro removal verified: `src/adapters/kokoro_tts_adapter.py` deleted, `[kokoro]` absent from `pyproject.toml`, and zero `kokoro` references remain in `src/`, `scripts/`, `notebooks/`, `pyproject.toml`, or `lucidia_tool.py` — `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py -k zero_legacy_tts`
