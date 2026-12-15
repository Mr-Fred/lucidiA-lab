---
id: "0006"
title: "Phase 2 PR #7a: Clean-Room Manim Kit & Concrete Studio Adapters"
tier: full
status: draft
branch: feat/phase2-manim-adapters
owner: mr-fred
---

# 0006 — Phase 2 PR #7a: Clean-Room Manim Kit & Concrete Studio Adapters

## Context & Goals

Phase 2 PR #6b (`feat/phase2-adk-graph`) delivered the quarantined ADK 2.0 macro-orchestrator (`src/studio/graph.py`) backed by six hexagonal protocols in `src/ports/studio_port.py` and in-memory fakes. PR #7a (`feat/phase2-manim-adapters`) delivers the concrete Plane 3 implementations for `VisualStyle.MANIM_TECHNICAL`, the clean-room `lucidia_manim_kit` package, and `studio-draft` / `studio-render` CLI commands while keeping CI fast without native Cairo/Pango/FFmpeg wheels.

Goals for PR #7a:
- Add optional `media` extra in `pyproject.toml` (`manim`, `faster-whisper`, `piper-tts`) without polluting `dependencies` or `dev`, extend package discovery/testpaths to `lucidia_manim_kit`, and extend `.github/workflows/ci.yml` security grep and `mypy` scans to `lucidia_manim_kit/`.
- Apply the Attempt-3 escalation polish in `src/studio/graph.py` (`min(3, max(a.compile_tries, a.visual_tries) + 1)`) so Gate B visual revisions also escalate on attempt 3.
- Build 100% clean-room `lucidia_manim_kit/` (`CanvasLayout`, `BeatClock`, `LocaleStringTable`, `wrap_localized_text`, `srt_from_alignment`, and lazy `manim` builders in `components.py`).
- Implement concrete Studio adapters behind `src/ports/studio_port.py`: `StudioLlmAdapter` / `DefaultStudioJsonTransport`, `PiperTtsAdapter` / `StudioTtsAdapter` / `LocalFasterWhisperAdapter`, and `ManimRendererAdapter` enforcing `P2-EC-12` (`shell=False`, `timeout <= 60s`, strictly allowlisted scrubbed child `env`, FFmpeg `tpad=stop_mode=clone`, `.srt` muxing, and `2x2` contact sheets).
- Expose `studio-draft` and `studio-render` in `lucidia_tool.py` with lazy `StudioGraphOrchestrator` import so Context A stays free of `google-adk`.

Non-Goals:
- Zero modifications to `src/curation/`, `src/adapters/gemini_triage_adapter.py`, or `src/adapters/ollama_transport.py`.
- No concrete `CANVAS_THEATER` or `REMOTION_MOTION` renderers yet (deferred to PR #7b+).
- No `google.adk` imports outside `src/studio/graph.py`, and no eager `manim` or `faster_whisper` imports at module load.

## Architecture & Interfaces

```mermaid
flowchart LR
    CLI["lucidia_tool (lazy graph import)"] --> ORCH["StudioGraphOrchestrator (ADK 2.0)"]
    ORCH --> LLM["StudioLlmAdapter (Gemini / Ollama)"]
    ORCH --> TTS["StudioTtsAdapter (Piper / Gemini)"]
    ORCH --> ASR["LocalFasterWhisperAdapter"]
    ORCH --> REN["ManimRendererAdapter (shell=False)"]
    REN --> KIT["lucidia_manim_kit (layout + lazy components)"]
```

### Clean-Room `lucidia_manim_kit/`

- `lucidia_manim_kit/layout.py` (100% pure Python, zero `manim` import): `CanvasLayout` (`16:9` `1920x1080` / `14.222 x 8.0`, `9:16` `1080x1920` / `4.5 x 8.0`, `4%` safe margin, `clamp_box`), monotonic `BeatClock` (`at`, `spend`, `remaining`), fail-closed `LocaleStringTable`, NFC/RTL-safe `wrap_localized_text`, and `srt_from_alignment`.
- `lucidia_manim_kit/components.py`: lazy `importlib.import_module("manim")` builders (`safe_text`, `code_card`, `architecture_dag`, `dim_and_reveal_tex`, `attribution_footer`) fitting all mobjects inside `CanvasLayout` safe margins.

### Concrete Studio Adapters & CLI (`P2-EC-12`)

- `src/adapters/studio_json_transport.py` & `src/adapters/studio_llm_adapter.py`: implements `ScriptSynthesisPort`, `SceneCoderPort`, and 4-arg Zero-History `VisionCriticPort`. Routes dynamically by `endpoint.provider` (`"gemini"` with `AutomaticFunctionCallingConfig(disable=True)` and secret redaction, or `"ollama"` via `OllamaJsonTransport` loopback rules with `follow_redirects=False` and base64 PNG `images`). Enforces `<untrusted_source_content>` IPI fencing, fail-closed `X1000X` restoration, `<= 5 MB` PNG validation, and `StoragePort` `BudgetUsageEntry` logging (`0.0` USD for local endpoints).
- `src/adapters/studio_audio_adapter.py`: `apply_phonetic_glossary`, `PiperTtsAdapter` (`shell=False`, scrubbed `env`, `<= 60s`, multi-locale `.onnx` resolution), `StudioTtsAdapter`, and `LocalFasterWhisperAdapter` with injectable seams.
- `src/adapters/ffmpeg_frame_telemetry.py` & `src/adapters/manim_renderer_adapter.py`: runs `static_guard.validate_manim_source()` before disk writes, creates traversal-safe per-scene workspaces, applies aspect-aware `PORTRAIT_9X16` (`-r 480,854`/`1080,1920`, `360:640`) vs `16:9` flags, executes scrubbed `manim`, `ffprobe`, `ffmpeg` mux (`tpad=stop_mode=clone` + `.srt`), and `ffmpeg` `tile=2x2` + raw grayscale luma Gate A telemetry.
- `lucidia_tool.py` & `src/adapters/studio_cli_runner.py`: adds `studio-draft <brief_json>` and `studio-render <checkpoint_json>` verifying `verify_brief_integrity(brief)` fail-closed with `--dry-run-studio` smoke support, clean `StudioError` when `.[studio]` is absent, and `lucidia_tool.py <= 350` lines.

## Alternatives Considered

- **Adding `manim` / `faster-whisper` to `dev` dependencies:** Rejected because native Cairo/Pango/CTranslate2 wheels break or slow CI; lazy imports + injectable runner/transcriber seams keep `pip install -e ".[dev]"` fast and hermetic.
- **Passing full `os.environ` to `manim`/`ffmpeg`/`piper`:** Rejected to prevent generated scenes or plugins from exfiltrating `GEMINI_API_KEY`, `GOOGLE_API_KEY`, or `GITHUB_TOKEN`; `build_scrubbed_env()` allowlists only safe OS variables.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Step 1: Packaging, Graph Fix & Kit | Kit & Config | `pyproject.toml`, `ci.yml`, `graph.py`, `lucidia_manim_kit/` | `pytest -q lucidia_manim_kit` | 380 |
| Step 2: Concrete Studio Adapters | Shell Adapters | `studio_json_transport.py`, `studio_llm_adapter.py`, `studio_audio_adapter.py`, `manim_renderer_adapter.py` | `pytest -q -k "p2_ec12 or studio_llm or studio_audio"` | 395 |
| Step 3: CLI, E2E Tests & Docs | CLI & Docs | `lucidia_tool.py`, `test_studio_adapters.py`, docs | `pytest -q && ruff check . && mypy src lucidia_manim_kit lucidia_tool.py` | 360 |

## Verification Plan

- **Hermetic Suite (`< 2s`, `0` real sockets, `asyncio.run` only):** `.\.venv\Scripts\pytest.exe -q`.
- **Lint, Format & Strict Typing:** `.\.venv\Scripts\ruff.exe check .`, `.\.venv\Scripts\ruff.exe format --check .`, and `.\.venv\Scripts\mypy.exe src lucidia_manim_kit lucidia_tool.py`.
- **Design Lint & Compliance:** `hb design-lint --tier full docs/designs/0006-phase2-manim-adapters.md`, AST purity/quarantine checks, `<= 350` logical lines per non-test module, `>= 5%` `#` comment density, Google docstrings, and empty diff on Zero-Touch files.

## Risks, Security & Rollback

- **Credential Leakage via Child Subprocesses (`P2-EC-12`):** Mitigated by `build_scrubbed_env()` and pre-spawn `SAFE_SUBPROCESS_ENV_KEYS` validation in `_validate_subprocess_args`.
- **Audio Truncation on Localized Dubbing/Renders:** Mitigated by `ffprobe` duration check + automatic FFmpeg `tpad=stop_mode=clone` padding when audio duration exceeds video duration.
- **Rollback:** Isolated on `feat/phase2-manim-adapters`; reverting PR #9 cleanly restores PR #8 `main`.

## Acceptance Rubric

| ID | Scope | Description | Verification Command |
| --- | --- | --- | --- |
| `P2-EC-12` | Subprocess Sandbox | Scrubbed env, `shell=False`, `timeout <= 60s`, `tpad`, `.srt`, `tile=2x2`, AST pre-check | `pytest -q -k p2_ec12` |
| `KIT` | Manim Kit | Pure `layout.py`, `CanvasLayout`, `BeatClock`, NFC/RTL wrap, SRT, lazy `components.py` | `pytest -q lucidia_manim_kit` |
| `LLM` | Studio LLM/Vision | Gemini AFC/redaction, Ollama loopback/multimodal PNG, `X1000X`, `<= 5 MB`, ledger | `pytest -q -k studio_llm` |
| `AUDIO` | Studio TTS/ASR | Phonetic glossary, Piper/Gemini TTS ledger, injectable Whisper ASR | `pytest -q -k studio_audio` |
| `CLI` | Studio CLI E2E | Lazy graph import, SHA-256 tamper reject, `studio-draft` & `studio-render` dry-run | `pytest -q -k test_cli_studio` |
| `CI` | Repo Gates | `pytest -q`, `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py` | `mypy src lucidia_manim_kit lucidia_tool.py` |
