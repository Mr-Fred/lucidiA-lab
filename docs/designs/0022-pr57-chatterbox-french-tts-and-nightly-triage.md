---
tier: full
status: active
id: 0022-pr57-chatterbox-french-tts-and-nightly-triage
---

# PR #57 — Subprocess-Isolated Chatterbox TTS, Clause Pauses, T4 VRAM Release & Nightly Triage Fix

## Context & Goals

Live smoke testing of PR #56 (`5521494`) on Tesla T4 (`14.6 GiB` VRAM) and Desktop Context A nightly runs exposed four concrete bottlenecks:
1. **French narration quality & accent:** Kokoro-82M (`ff_siwis`) sounded choppy and misread French tech acronyms (`ADK`, `MCP`, `ML`). Switching to `Thomcles/Chatterbox-TTS-French` (`t3_cfg.safetensors`) with smoke-tested defaults (`cfg_weight=0.40`, `exaggeration=0.40`, FFmpeg `atempo=0.92`, optional 8–12s Metropolitan `fr-FR` `VOICE_REF`, and French acronym normalization) yields natural prosody at `$0.00` marginal cost.
2. **Rushed multi-clause lists:** Sending long multi-clause beats into one `model.generate()` call caused autoregressive acceleration across commas. Deterministic clause-level splitting with real zero-sample silence (`320 ms` sentence, `220 ms` colon/semicolon, `140 ms` comma) restores steady cadence.
3. **T4 CUDA OOMs (`1.47 GiB` retained cache):** In-process PyTorch TTS leaked `1.47 GiB` of CUDA cache across `GpuResourceLock`, causing Z-Image-Turbo (`12.85–13.08 GiB`) to OOM unless `--keyframes off`. Running Chatterbox inside a short-lived `shell=False` worker subprocess guarantees the OS reclaims 100% of VRAM on process exit.
4. **Nightly triage argv cap overflow:** `scripts/context_a_nightly.py` omitted `--batch-size`, inheriting `triage`'s default of `8` and tripping `agy_triage_transport.py`'s `100,000`-byte argv limit.

**Agreed Scope Decisions:**
- **Full Kokoro Removal:** Pivot completely away from Kokoro repo-wide. Chatterbox becomes the sole local neural final TTS across GPU/hybrid profiles (`fr-*` French checkpoint, `en-*` Turbo/base, other locales Multilingual), removing `kokoro_tts_adapter.py`, `[kokoro]` extra, and Kokoro references from routing and both Colab notebooks.
- **CPU / Unavailable Fallback Semantics:** `--tts-provider auto` (and `LUCIDIA_TTS_PROVIDER=auto`) uses Chatterbox when `chatterbox` + CUDA are available and downgrades `"chatterbox"` routes cleanly to Piper on CPU-only dev runs (preserving `"gemini"`/`"piper"` profiles); explicit `--tts-provider chatterbox` fails closed with `AudioQaError` on live runs when unavailable (while `--dry-run-studio` stays decoupled for CPU CI). Runtime worker failures always fail closed with `AudioQaError` (never silently degrading to Piper).

## Architecture & Interfaces

```mermaid
flowchart LR
  CLI["lucidia_tool.py (--tts-provider)"] --> Routing["model_routing.py"]
  CLI --> StudioTTS["StudioTtsAdapter"]
  StudioTTS -->|"chatterbox"| CBAdapter["ChatterboxTtsAdapter"]
  StudioTTS -->|"piper"| Piper["PiperTtsAdapter"]
  CBAdapter -->|"GpuResourceLock"| Worker["_chatterbox_tts_worker.py"]
  Worker -->|"receipt.json + 0 MiB VRAM"| BeatWAVs["Temp Beat WAVs"]
  BeatWAVs -->|"FFmpeg atempo=0.92"| Stitch["wav_stitcher.py"]
  Stitch --> Output["Atomic Final WAV + AlignmentTrack"]
  Nightly["context_a_nightly.py (--batch-size 2)"] --> Triage["lucidia_tool.py triage"]
```

### 1. Isolated Subprocess Worker (`src/adapters/_chatterbox_tts_worker.py`)

Invoked strictly via `[sys.executable, "-m", "src.adapters._chatterbox_tts_worker", "--manifest", <path>]` (`shell=False`, `cwd=repo_root`, `PYTHONPATH=repo_root`), performing a single model load per episode and exiting immediately so the OS reclaims 100% of CUDA VRAM:
- **Strict Manifest & Receipt Schemas (`ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)`):** `WorkerManifest` accepts `allowed_output_dir`, `receipt_path`, `locale`, `beats: list[WorkerBeatSpec]` (`1..200` beats, slug-checked `beat_id`, text `<= 16_384` chars), `device: Literal["auto", "cuda", "cpu"] = "auto"`, `cfg_weight: float = 0.40` (`0.0..1.0`), `exaggeration: float = 0.40` (`0.0..1.5`), `voice_ref_path: str | None = None`, validated `french_checkpoint_repo = "Thomcles/Chatterbox-TTS-French"` and `french_checkpoint_file = "t3_cfg.safetensors"` (no `/` or `..`), and `pause_{sentence,colon,comma}_ms` (`StrictInt`, `0..5000`, defaults `320`/`220`/`140`). Manifest is read via `read_regular_json_text()` (`O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`, `<= 2 MiB`).
- **Path Containment & Lazy ML Imports:** Rejects symlink/escaping `allowed_output_dir`, `beat.output_wav`, and `receipt_path`; re-validates `voice_ref_path` via `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` + `<= 25 MiB`. Imports `torch`, `chatterbox`, `safetensors`, and `huggingface_hub` lazily via `importlib.import_module(...) -> Any` (zero `# type: ignore` suppressions; `mypy --strict` clean on CPU CI and Colab). Routes `fr*` to `ChatterboxTTS` + `hf_hub_download` + `model.t3.load_state_dict(..., strict=True)`, `en*` to `ChatterboxTurboTTS` (fallback `ChatterboxTTS`), and other locales to `ChatterboxMultilingualTTS(language_id=...)`.
- **Pure Clause Splitter (`split_text_for_pauses`) & Tail Trim:** Protects URLs, numeric decimals/commas/timestamps (`(?<=\d)[.,:](?=\d)`), and spaced-period acronyms (`M. L.`, `M. C. Pé`, `A. Pé. I.`, `Dr.`, `etc.`, `e.g.`) before splitting on sentence enders (`[.!?]+|\u2026` -> `320 ms`), colons/semicolons (`[:;]` -> `220 ms`), and commas (`,` -> `140 ms`, gated strictly to beats with `> 10` real words). Keeps French space/NBSP and closing quotes attached to the left clause, merges `< 3`-word fragments preserving right-side pause, and sets final-clause pause to `0`. Trims trailing near-silence with a `40 ms` consonant-safe pad, concatenates exact zero-sample silence tensors, writes mono PCM16 WAVs atomically via `wav_stitcher.pcm16_to_wav_bytes()` + `atomic_write_bytes()` (leaf-symlink hardened), writes atomic `receipt.json` (`WorkerReceipt`), prints one summary JSON line to stdout, and never logs HF tokens.

### 2. Chatterbox Adapter & Parameterized Runner (`src/adapters/chatterbox_tts_adapter.py`, `src/adapters/manim_renderer_adapter.py`)

- **Parameterized `DefaultSubprocessRunner`:** Adds optional keyword-only `allowed_env_keys: frozenset[str] = SAFE_SUBPROCESS_ENV_KEYS` and `max_timeout_seconds: float | None = None` to `DefaultSubprocessRunner.__init__` and ensures cancelled/timed-out process groups are fully reaped before returning (preventing premature GPU lock release). Keeps `SAFE_SUBPROCESS_ENV_KEYS` and `build_scrubbed_env()` untouched (`P2-EC-12`).
- **French Acronym Normalizer (`normalize_chatterbox_french_acronyms(text, *, locale="fr-FR")`):** Gated strictly to `fr*` locales, URL-protected, integrated with `phonetic_glossary` pre/post precedence (matching `wav_stitcher._apply_tts_pronunciation`) so explicit brief glossary overrides (even verbatim `MCP -> "MCP"`) always win. Maps `\bML\b -> M. L.`, `\bMCP\b -> M. C. Pé`, `\bHTTPS\b -> H. T. T. Pé S`, `\bHTTP\b -> H. T. T. Pé`, `\bTCP\b -> T. C. Pé`, `\bUDP\b -> U. D. Pé`, `\bNLP\b -> N. L. Pé`, `\bAPI\b -> A. Pé. I.`; leaves `ADK`/`LLM`/`SQL`/`RAG`/`SDK`/`CLI`/`GPU`/`CPU` and non-French locales untouched. Passes acronym-normalized text to the worker and pre-acronym `beat_spoken` to `stitch_beat_wavs()` so `AlignmentTrack.words` stays clean.
- **Validation, Isolation, Locking & Tempo:** Rejects `bool`/non-numeric/`NaN`/`Inf` across `cfg_weight` (`0.40`, clamped `0.0..1.0`), `exaggeration` (`0.40`, clamped `0.0..1.5`), `atempo` (`0.92`, fail-closed `0.75..1.25`), and `timeout_seconds` (`<= 600.0`). Validates `voice_ref_path` (`LUCIDIA_CHATTERBOX_VOICE_REF`; `""` unset, whitespace/missing/symlink/non-regular/`> 25 MiB` fail-closed with `AudioQaError`) before locking or spawning. Worker subprocess uses `cwd=repo_root`, private `0700` `TemporaryDirectory`, allowlisted env (`SAFE_SUBPROCESS_ENV_KEYS | {"HF_TOKEN", "HUGGINGFACE_HUB_TOKEN", "HF_HOME", "TORCH_HOME", "CUDA_VISIBLE_DEVICES", "HF_HUB_DISABLE_PROGRESS_BARS", "TQDM_DISABLE"}`, stripping blank tokens), and `gpu_lock.acquire_async("chatterbox_tts")`. Verifies `receipt.json` + regular non-symlink PCM16 beat WAVs before releasing lock. Runs FFmpeg (`-nostdin`, `-af atempo=<trimmed>`, `-ac 1`, `-c:a pcm_s16le`, scrubbed env without HF tokens via `DefaultSubprocessRunner`) when `abs(atempo - 1.0) > 1e-3`, then calls `stitch_beat_wavs()` and `atomic_write_bytes()`. Scrubs `HF_TOKEN`, `HUGGINGFACE_HUB_TOKEN`, `hf_...`, `Bearer ...`, and URL credentials from both `stderr` and `stdout` (`<= 2048` chars) on failure. Exposes `resolve_tts_provider()` and `torch`-free `is_chatterbox_runtime_available()` (`find_spec("chatterbox")` + `nvidia-smi -L` probe).

### 3. Routing, Audio Facade, CLI, Nightly Runner & Notebooks

- **`src/studio/model_routing.py`:** Replace `"kokoro"` with `"chatterbox"` in `ModelEndpointSpec.provider`/`_ep()` and replace `_KOKORO_FINAL` with `_CHATTERBOX_FINAL = _ep("chatterbox", "chatterbox-french-v1", ModelTier.TTS_NARRATION, zero_cost_local=True)` across GPU/hybrid profiles. Add pure `apply_tts_provider_override(profile, provider, *, chatterbox_available: bool) -> ModelRoutingProfile` (exported in `model_routing.__all__` only, preserving `len(src.studio.__all__) == 43`): `"auto"` downgrades only `"chatterbox"` routes when unavailable, `"piper"` forces `_PIPER_DRAFT`, `"chatterbox"` forces `_CHATTERBOX_FINAL`, invalid values raise `ModelRoutingError`.
- **`src/adapters/studio_audio_adapter.py`, `studio_cli_runner.py`, `lucidia_tool.py`:** Replace `KokoroTtsAdapter` with `ChatterboxTtsAdapter` in `StudioTtsAdapter` (`chatterbox_adapter: TtsPort | None = None`), delete `kokoro_tts_adapter.py`, add `--tts-provider {auto,chatterbox,piper}` to `_STUDIO_COMMON_FLAGS`, and in `_build_studio_orchestrator` (strictly after `if args.dry_run_studio:`) read `getattr(args, "tts_provider", None)` via `resolve_tts_provider()`, fail fast with `AudioQaError` if explicit `"chatterbox"` is unavailable or `VOICE_REF` is invalid, and pass `gpu_lock=gpu_lock` into `StudioTtsAdapter`.
- **`scripts/context_a_nightly.py`:** Add `--batch-size` (`type=int, default=2`, validated `not bool and 1 <= v <= 10` in both `run_nightly` and `build_stage_commands` via `getattr`), forward `["--batch-size", str(batch_size)]` to `triage`, and extend `_SECRET_PATTERNS` for `hf_[0-9A-Za-z_-]{8,}` and `HUGGINGFACE_HUB_TOKEN`.
- **`pyproject.toml` & Colab Notebooks:** Replace `[kokoro]` with `chatterbox = ["chatterbox-tts>=0.1.4", "safetensors>=0.4.3", "huggingface_hub>=0.25.0"]`. Update `colab_studio_batch_runner.ipynb` (Cell 1 config + safe Colab `userdata.get("HF_TOKEN")`, Cell 2 conditional `.[studio,media,chatterbox]` keeping `espeak-ng`, Cell 5 Chatterbox env vars + `--tts-provider` + `--keyframes auto`) and `colab_gpu_studio_runbook.ipynb` (Cell 2 `.[dev,studio,media,chatterbox]`, Cell 5 preflight module checks).

## Alternatives Considered

1. **Keep Kokoro alongside Chatterbox for English:** Rejected per owner decision — Chatterbox covers `fr-*`, `en-*`, and multilingual locales natively while avoiding dual-TTS dependency bloat.
2. **In-process Chatterbox with `torch.cuda.empty_cache()`:** Rejected — PyTorch retains `~1.47 GiB` CUDA cache fragments inside the parent process on 14.6 GiB T4s, triggering Z-Image-Turbo OOMs; OS subprocess exit guarantees `0 MiB` retained VRAM.
3. **Standalone `_ChatterboxSubprocessRunner` & stdout-only JSON parsing:** Rejected after Design Gauntlet — parameterizing `DefaultSubprocessRunner` eliminates ~75 lines of duplicate process-group reaping, and writing an atomic `receipt.json` is immune to C-level CUDA/PyTorch stdout warnings.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | Worker & Clause Splitter | `src/adapters/_chatterbox_tts_worker.py`, `src/adapters/wav_stitcher.py`, `src/adapters/test_chatterbox_tts_adapter.py` | `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py` | 310 |
| Slice 2 | Chatterbox Adapter & Parameterized Runner | `src/adapters/manim_renderer_adapter.py`, `src/adapters/chatterbox_tts_adapter.py`, `src/adapters/test_chatterbox_tts_adapter.py` | `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py` | 360 |
| Slice 3a | Routing, Audio Facade & CLI Wiring | `src/studio/model_routing.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/studio_cli_runner.py`, `lucidia_tool.py`, `pyproject.toml`, `src/studio/test_studio_core.py`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py` | 320 |
| Slice 3b | Full Kokoro Removal, Tests & Prompts | `src/studio/model_routing.py`, `pyproject.toml`, delete `src/adapters/kokoro_tts_adapter.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/test_gpu_resource_lock.py`, `src/adapters/test_episode_orchestrator.py`, `src/adapters/agents/locale_translator/prompt.md`, `src/adapters/agents/locale_translator/skills/locale-translator/references/spoken_narration_craft.md`, comments | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py src/adapters/test_gpu_resource_lock.py src/adapters/test_episode_orchestrator.py` | 220 |
| Slice 4a | Nightly Triage Batch-Size Fix | `scripts/context_a_nightly.py`, `src/adapters/test_daily_ops.py` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` | 60 |
| Slice 4b | Colab Notebooks & CI Drift-Guards | `notebooks/colab_studio_batch_runner.ipynb`, `notebooks/colab_gpu_studio_runbook.ipynb`, `src/adapters/test_colab_notebook.py`, `src/adapters/test_colab_batch_notebook.py` | `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py` | 240 |
| Slice 5 | Docs, Plan, Scorecard & Wiki | `docs/designs/0022-pr57-chatterbox-french-tts-and-nightly-triage.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`, `.agents/DEPENDENCIES.md` | `.venv/bin/pytest -q` | 160 |

## Verification Plan

- **Offline Automated Gates:** `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, `hb check .`, and zero-`kokoro` repo audit.
- **Live Tesla T4 Smoke Gate (Operator Colab Run):** Run 1 approved `fr-FR` Short brief with `--keyframes auto` and a staged local Metropolitan `fr-FR` `VOICE_REF`, confirming zero CUDA OOMs across Stage B Chatterbox TTS + Stage D Z-Image-Turbo keyframes, Faster-Whisper QA pass, `silencedetect = 0`, `blackdetect = 0`, loudness `~-14 LUFS`, crisp clause pauses, and clean `ML`/`ADK`/`M. C. Pé` articulation.

## Risks, Security & Rollback

- **Security & Secret Hygiene:** Strict `shell=False` everywhere, `cwd=repo_root`, `HF_TOKEN`/`HUGGINGFACE_HUB_TOKEN` scoped solely to the Chatterbox worker (structurally forbidden on FFmpeg/Manim/Remotion/Piper via `DefaultSubprocessRunner`), zero stdout/stderr token printing, scrubbed error chaining (`<= 2048` chars), `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` + size caps on manifest, receipt, beat WAVs, and `VOICE_REF`, and strict path containment inside the private `0700` temp dir.
- **Process & VRAM Lifecycle:** Process-group termination (`start_new_session=True` + `os.killpg` + clean child reap) on timeout/cancel guarantees no orphaned GPU child holds VRAM; `GpuResourceLock` is released only after child exit; parent CLI stays `torch`-free.
- **Rollback:** All changes live on isolated branch `feat/pr57-chatterbox-french-tts` over `5521494`; reverting cleanly restores Kokoro-82M routing and prior nightly CLI behavior with zero DB schema or brief contract changes.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `src/adapters/_chatterbox_tts_worker.py` and `src/adapters/chatterbox_tts_adapter.py` pass hermetic unit tests covering single-load 4-beat batching, `split_text_for_pauses` (320/220/140ms pauses, URL/decimal/French-comma/acronym safety, no 1–2 word fragments), `WorkerManifest` `extra="forbid"` + traversal/symlink/checkpoint rejection, `receipt.json` verification immune to stdout warning noise, `GpuResourceLock` acquire/release on success and failure, pre-stitch FFmpeg `atempo=0.92` (`shell=False`, scrubbed env without `HF_TOKEN`, bypassed at `1.0`), `GEMINI_API_KEY` absent from worker env, `timeout_seconds`/`atempo`/`cfg_weight`/`exaggeration` bounds, French-only acronym normalization with verbatim glossary override precedence and clean `AlignmentTrack.words`, `hf_...`/`HUGGINGFACE_HUB_TOKEN`/`Bearer` scrubbing across stdout/stderr, and fail-closed rejection of missing/symlink/non-regular `VOICE_REF` before subprocess launch | `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py` |
| R2 | `src/studio/model_routing.py`, `src/adapters/studio_audio_adapter.py`, `src/adapters/studio_cli_runner.py`, and `lucidia_tool.py` route GPU/hybrid final TTS to `"chatterbox"`, expose `--tts-provider {auto,chatterbox,piper}` (with `LUCIDIA_TTS_PROVIDER` fallback), preserve `"gemini"`/`"piper"` profiles under `"auto"`, downgrade `"chatterbox"` to Piper on CPU-only dev under `"auto"`, fail closed with `AudioQaError` on explicit live `"chatterbox"` when unavailable while keeping `--dry-run-studio` functional, preserve `--preview-quality` CLI tests, and keep `len(src.studio.__all__) == 43` | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_adapters.py src/adapters/test_gpu_resource_lock.py src/adapters/test_episode_orchestrator.py` |
| R3 | `scripts/context_a_nightly.py` exposes `--batch-size` (default `2`, validated `1 <= v <= 10` and non-bool in both `run_nightly` and `build_stage_commands`), forwards `--batch-size <N>` to `triage`, respects `--batch-size 4`, rejects `0`/`-1`/`11`, and scrubs `hf_...` (incl. `_`/`-`) and `HUGGINGFACE_HUB_TOKEN` | `.venv/bin/pytest -q src/adapters/test_daily_ops.py` |
| R4 | Both Colab notebooks (`colab_studio_batch_runner.ipynb` and `colab_gpu_studio_runbook.ipynb`) replace `kokoro` with `chatterbox`, preserve `espeak-ng`, wire Chatterbox config/env/`HF_TOKEN` via Colab `userdata.get`/`os.environ.get` with zero secret literals or `shell=True`, keep `--keyframes auto`, and pass all nbformat/AST/CLI drift-guard tests | `.venv/bin/pytest -q src/adapters/test_colab_notebook.py src/adapters/test_colab_batch_notebook.py` |
| R5 | Full repository test suite passes with zero regressions | `.venv/bin/pytest -q` |
| R6 | Ruff lint passes cleanly with zero errors across the repository | `.venv/bin/ruff check .` |
| R7 | Ruff formatting check passes cleanly across the repository | `.venv/bin/ruff format --check .` |
| R8 | Strict mypy passes with zero errors and zero new suppressions across `src`, `lucidia_manim_kit`, `lucidia_tool.py`, and `scripts/context_a_nightly.py` | `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py scripts/context_a_nightly.py` |
| R9 | Remotion TypeScript kit typecheck passes cleanly | `npm --prefix lucidia_remotion_kit run typecheck` |
| R10 | Harness architecture checks pass strictly (`<= 6` suppressions, `<= 700` LOC checks, layer purity) | `hb arch-check --strict .` |
| R11 | Living Code Wiki stays synced and harness context budget check passes | `hb wiki --check .` |
| R12 | Harness frontmatter/token budget check passes cleanly | `hb check .` |
| R13 | Full Kokoro removal verified: `src/adapters/kokoro_tts_adapter.py` deleted, `[kokoro]` absent from `pyproject.toml`, and zero `kokoro` references remain in `src/`, `scripts/`, `notebooks/`, `pyproject.toml`, or `lucidia_tool.py` | `.venv/bin/pytest -q src/adapters/test_chatterbox_tts_adapter.py -k zero_legacy_tts` |
