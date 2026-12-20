---
id: "0010"
title: "Phase 2B Publishing-Quality Roadmap (Integrity, Broadcast Audio & Motion Kit)"
tier: full
status: accepted
branch: feat/phase2b-publishing-quality
---

# 0010 — Phase 2B Publishing-Quality Roadmap

## 1. Context & Problem Statement (`demo-7.mp4` Audit)

An end-to-end audit of `demo-7.mp4` (`00:00`–`01:02`, 7 beats) at baseline `HEAD 9216072` (post-PR `#25`) showed that `lucidiA-lab` behaved like a static slide deck rather than a publishing-grade technical explainer:

1. **Static Slides & Unstable Chrome:** `BeatStage` faded one centered group in and out per beat, while the bottom progress bar appeared late (`00:29`), jumped backwards twice, and vanished on the final beat.
2. **Gate A & Gate B Blind Spots:** `_framed_card_label()` checked only text center points and skipped intra-`Group` overlaps, letting empty containers (`00:10`), divider lines slicing text (`00:19`), co-located labels (`00:37`), and circle edge overflows (`00:55`) pass. Gate B rendered only 4 frames (`tile=2x2`), hiding 3 of 7 beats from `vision_critic`.
3. **Typography, Footer & Ordering Bugs:** Dark `code_card()` blocks lacked a dark Pygments theme (`formatter_style="monokai"`), raw source URLs stretched across 90% of the footer, and `locale_pack.py` sorted `narration_beats` alphabetically by beat ID instead of preserving `blueprint.beats` order.
4. **Flat, Clipped Audio & `-ql` Draft Output:** `studio_audio_adapter.py` glued all beats into one unpadded read that cut off mid-word (`01:02`), `audio_qa.py` used order-blind multiset `Counter` scoring, FFmpeg lacked broadcast loudness normalization, and live runs defaulted to `480p15` (`-ql`).
5. **Blindfolded Agent Loop:** `scene_coder` never received localized string values/lengths or `alignment.words` timestamps, `locale_translator` lacked per-slot character and dedup budgets, and `local_*_v2` profiles routed Attempt-3 escalation back to the same model.

Phase 2B closes these structural gaps across three atomic PRs (`#26` → `#27` → `#28`) without breaking hexagonal purity, ADK isolation, or local GPU VRAM constraints.

---

## 2. PR Architecture & Boundaries

### PR #26 — P0 Publishing Integrity & QA Closure
*Boundary tweak:* `src/adapters/studio_audio_adapter.py` is **not** modified in PR `#26`; all `0.40s` tail silence and `0.45s` inter-beat cadence changes are consolidated into PR `#27` so `studio_audio_adapter.py` is touched once.

- **Pure Studio Core (`src/studio/`):**
  - `locale_pack.py`: Separate `@field_validator("strings")` (sorted keys) from `@field_validator("narration_beats")` (insertion order preserved) and render Gate 2 markdown in insertion order.
  - `audio_qa.py`: Replace `Counter` intersection in `score_transcript_alignment()` with ordered `difflib.SequenceMatcher(..., autojunk=False)`.
  - `models.py`: Add backward-compatible optional `visual_archetype` and `camera_action` fields (`default=None`) on `SceneBeatSpec(extra="forbid")`.
  - `model_routing.py`: Wire distinct Attempt-3 `SCENE_CODER_ESCALATION` routes within existing local model tuples (`local_a100_v2`: `qwen3-coder:30b` → `gemma4:31b`; `local_l4_v2`: `qwen3-coder:30b` → `gemma4:26b`; `local_t4_v2`: `gemma4:12b` `180s` → `HEAVY_REASONING_VISION` `240s`).
  - `pixel_qa.py`: Extend `evaluate_gate_a()` with empty-container detection and strict interior `divider:*` intersection against `text:`/`tex:`/`code_card` boxes.
- **Kit Styling, Telemetry & `Nx2` Contact Sheets:**
  - `lucidia_manim_kit/components.py`: Pass `"formatter_style": "monokai"` in `code_card()`, and compact `attribution_footer()` via `_compact_attribution_text()` to `<Source> • CC-BY-4.0 • <domain>`.
  - `lucidia_manim_kit/telemetry.py`: Enforce full-edge containment and pairwise intra-`Group` IoU (`> 0.15`) / containment (`> 0.35`) in `_framed_card_label()`, emit `divider:{Line,DashedLine}` boxes, and refuse collapsing frames whose dividers intersect text.
  - `src/adapters/ffmpeg_frame_telemetry.py` & `manim_renderer_adapter.py`: Compute `ContactSheetPlan` (`2x2` legacy fallback when `beat_spans` is empty; labeled `2xN` covering 100% of `beat_spans` midpoints, `<= 5 MB` PNG, with matching luma telemetry frames).
- **Agent Contracts & Rubrics:**
  - `blueprint_architect`: Enforce semantic slot suffixes (`*_title`, `*_label`, `*_body`, `*_caption`, `*_node_*`) and optional `visual_archetype` / `camera_action`.
  - `locale_translator`: Enforce `<= 80` (`*_title`/`*_label`) and `<= 120` character budgets, cross-key deduplication, and multi-word anti-card-leak checks against `narration_beats`.
  - `scene_coder` & `base_llm.py`: Inject localized `strings` (text + length) and `alignment.words` timings into `build_scene_coder_prompt()`, replace the rigid `<= 120` line cap with modular helper guidance, and replace `"shorter code"` on `StopReason.MAX_TOKENS` with `"keep code complete and concise; omit comments, explanations, and prose."`.
  - `vision_critic`: Lock `think = false`, pass `beat_count` and `tile_order` (`Nx2`), and expand `prompt.md` with mandatory `REVISE` triggers for blank tiles, empty containers, text-cutting lines, low-contrast code comments, raw URL footers, and `>= 3` repeated static templates.

---

### PR #27 — Broadcast Audio & Two-Pass `1080p60` Promotion

```mermaid
flowchart LR
    PACK["LocalizedScriptPack\n(insertion-ordered beats)"] --> TTS["KokoroTtsAdapter (af_heart / ff_siwis)\nfallback -> PiperTtsAdapter"]
    TTS --> STITCH["wav_stitcher.py\n0.45s pauses + 0.40s tail silence"]
    STITCH --> POST["ffmpeg_postprod.py\nloudnorm=-16:-1.5:11 + BGM ducking + SFX"]
    STITCH --> SRT["captions.py\npunctuation-aware .srt"]
    POST --> R1["Pass 1: render_scene(preview_quality=True) -ql"]
    R1 --> QA["Gate A Pixel + Gate B Nx2 Critic"]
    QA -->|APPROVE| R2["Pass 2: render_scene(preview_quality=False) -qh 1080p60"]
```

- **Shared Cadence & Kokoro-82M TTS:**
  - `src/adapters/wav_stitcher.py`: Pure WAV helper module shared cleanly between `kokoro_tts_adapter.py` and `studio_audio_adapter.py` (`DEFAULT_INTER_BEAT_PAUSE_SECONDS = 0.45`, `DEFAULT_TAIL_SILENCE_SECONDS = 0.40`, `stitch_beat_wavs()` producing monotonic `AlignmentTrack` / `BeatSpan` timing).
  - `src/adapters/kokoro_tts_adapter.py`: Apache 2.0 `KokoroTtsAdapter` (`af_heart` for `en-*`, `ff_siwis` for `fr-*`) synthesizing per-beat via lazy `kokoro.KPipeline`, transparently falling back to `PiperTtsAdapter` on unsupported locales or load errors.
  - `src/adapters/studio_audio_adapter.py` & `model_routing.py`: Uniform `0.45s` inter-beat pause + `0.40s` tail silence across `kokoro`, `piper`, and `gemini`; v2 profiles assign `TTS_NARRATOR_FINAL` to `kokoro-82m` (`$0.00`).
- **FFmpeg Post-Production & Punctuation-Aware Captions:**
  - `src/adapters/ffmpeg_postprod.py`: Immutable `AudioPostProdConfig` and `shell=False`, `work_dir`-contained `postprocess_audio()` (`<= 60s`) applying EBU R128 `loudnorm=I=-16:TP=-1.5:LRA=11`, optional `sidechaincompress` BGM ducking, and `adelay`/`amix` SFX overlays. Single-input renders apply `loudnorm` inline in `manim_renderer_adapter.py`.
  - `lucidia_manim_kit/captions.py`: Extracted from `layout.py` to keep `layout.py < 630` lines; `srt_from_alignment()` flushes cues on word/char limits or clause/terminal punctuation (`(".", "!", "?", ";", ":", "،", "؟", "।")` and `","` at `>= 3` words).
- **Two-Pass `-ql` → `-qh` Promotion:**
  - `RendererPort.render_scene(..., preview_quality: bool | None = None)` and `StudioGraphOrchestrator(..., promote_final: bool = False)` (enabled by `studio_cli_runner.py` on live runs): Gate A/B iterate on fast `-ql` previews; only Gate B `APPROVE` promotes to `-qh` `1080p60` using exact quality-subdir `.mp4` lookup and bounded `RenderError` recovery.

---

### PR #28 — Cinematic Motion Kit, Guardrails & GPU-Tier Scaling

- **Lucidia Identity (`lucidia_manim_kit/palettes.py`):**
  - Frozen `LucidiaPalette` presets: `EDITORIAL_LIGHT` (warm paper `#FAF7F2`, crisp ink `#1E293B`, cobalt `#2563EB`, amber `#D97706`, emerald `#059669` — clean-room editorial clarity inspired by ByteByteGo, not a clone) and `STUDIO_DARK` (`#0B1120` backdrop, default for backward compatibility), both paired with `code_formatter_style="monokai"`, `resolve_palette()`, and MIT-style `lucide_icon()` vector glyphs.
- **Kit-Owned Camera & Choreography (`lucidia_manim_kit/camera_stage.py`, `diagrams.py`, `components.py`, `stage.py`, `telemetry.py`):**
  - `CameraStage(BeatStage)` wraps `MovingCameraScene` while keeping **all** camera and sync math inside `lucidia_manim_kit`: camera-pinned HUD + strictly monotonic progress bar (`_max_progress_frac`), `focus_zoom()`, `step_reveal(items, cue_times)` synced to `alignment.words`, `dock_and_zoom()`, and `reveal_vdict_part(vdict, key)`.
  - `diagrams.py` provides `markup_highlight()` (`MarkupText` with palette-mapped inline `<span>` highlights) and CAD-style auto-scaling `callout_pointer()` clamped within `CanvasLayout`.
  - `components.py` adds 2D `cols` grids to `feature_cards()`; `stage.py` enforces monotonic progress in `BeatStage.hold()`; `telemetry.py` normalizes world mobjects against the active `MovingCameraScene` `camera.frame` viewport and maps `_lucidia_camera_hud` directly.
- **Linter Guardrails, Local Reasoning & Colab Scaling:**
  - `scene_linter.py` & `scene_stage_lint.py`: Unlock `MovingCameraScene`, `CameraStage`, `VDict["part"]`, and new kit helpers while explicitly **forbidding** raw `ThreeDScene`, `MultiCamera`, and freehand `always_redraw`.
  - `model_routing.py`, `transport.py`, `spec.py`, `_gemini_chat.py`, `notebooks/colab_gpu_studio_runbook.ipynb`: Enforce `think = false` on local Ollama (`thinking_token_budget` `0..8192` reserved for cloud Gemini / future vLLM) and scale `OLLAMA_CONTEXT_LENGTH` / `num_ctx` strictly by GPU tier: **`16384` (T4)**, **`24576` (L4)**, **`32768` (A100)**.
  - `scene_coder` prompts, `SKILL.md` (`< 900` words), and `live_kit_signatures.md` updated with exact `inspect.signature` parity.

---

## 3. Locked Operational Guardrails & Invariants

| Guardrail | Enforced Rule |
| :--- | :--- |
| **Kit-Owned Motion** | Raw `ThreeDScene`, `MultiCamera`, and freehand `always_redraw` lambdas are blocked from 12B–30B local models in `scene_linter.py` and `scene_coder/prompt.md`. All camera/sync logic lives in `CameraStage` (`MovingCameraScene`). |
| **Local Reasoning & VRAM** | Local Ollama strictly uses `think = false` (`thinking_token_budget` allowed only on cloud Gemini / future vLLM). `OLLAMA_CONTEXT_LENGTH` & `num_ctx` scale strictly: `16384` (T4), `24576` (L4), `32768` (A100). |
| **3-Band Modularity** | Non-test `.py` files follow `<= 350` logical lines ideal, `350–700` cohesive buffer, `> 700` hard split ceiling (enforced via `wav_stitcher.py` and `captions.py` extractions). |
| **Purity & Drift Locks** | `src/studio/` stays pure (12 files + `ports/studio_port.py`), Layer 2 agents stay cross-import-free, `vision_critic` stays `single_pass_json` (`include_contents="none"`), and `live_kit_signatures.md` matches `lucidia_manim_kit.__all__` via `inspect.signature`. |

---

## 4. Verification Scorecard

Every PR in Phase 2B is gated on zero real-socket leakage (`< 2s` hermetic unit suites), local `ffmpeg`/`manim` verification where installed, and full repository checks:

| Gate / Deliverable | Acceptance Evidence |
| :--- | :--- |
| **Repo Static & Test Gates** | `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy src lucidia_manim_kit lucidia_tool.py`, and static hygiene scan (`0` `pickle.load`/`shell=True`/`eval(`/`exec(`). |
| **PR #26 Integrity & QA** | Insertion-ordered `narration_beats`, ordered `SequenceMatcher` audio QA, Monokai `code_card`, compacted footer, intra-`Group`/empty/divider Gate A checks, `Nx2` beat contact sheets, Attempt-3 model escalation, `strings`/`word_timings` wiring. |
| **PR #27 Broadcast Audio & `-qh`** | `KokoroTtsAdapter` (`en-US`/`fr-FR` + Piper fallback), `0.45s` pauses + `0.40s` tail silence, `loudnorm=I=-16:TP=-1.5:LRA=11` + BGM/SFX filtergraphs, punctuation-aware `.srt`, two-pass `-ql` → `-qh` `1080p60` promotion. |
| **PR #28 Motion Kit & Guardrails** | `EDITORIAL_LIGHT` / `STUDIO_DARK` palettes, `CameraStage` (`focus_zoom`, `step_reveal`, `dock_and_zoom`, `reveal_vdict_part`, monotonic HUD), `callout_pointer`, `markup_highlight`, 2D `feature_cards`, zoomed telemetry, GPU-tier `num_ctx`, `0010` spec & updated `ANIMATION_QUALITY_GUIDE.md`. |

---

## 5. Follow-Up Skills, Tooling & Triggered Agent Scaling Policy

### 5.1 Follow-Up PR — Cross-Agent Craft Skills & Fast-Iteration Tooling

Clean-room lessons distilled from the 9 reference repositories, Animo (`animo.video/skills`), `Yusuke710/manim-skill`, and `browser-use/video-use` (`skills/manim-video`) map cleanly onto the existing 4 specialist agents via compact, on-demand `SkillToolset` references (preserving lean always-on prompts):

| Agent / Layer | Planned Reference File(s) | Craft & Guardrails Added |
| :--- | :--- | :--- |
| **`blueprint_architect`** | `references/visual_storytelling_playbook.md`, `references/dual_format_and_pruning.md` | Narrative arcs (`Discovery`, `Problem-Solution`, `Comparison`, `Build-Up`), **Variety Audit** (no 2 adjacent beats share archetype/layout/accent), **Macro Tempo Curve**, **Spatial Consistency**, **6-element cap**, **Core-Insight Pruning**, and `9:16` vs. `16:9` beat pacing. |
| **`locale_translator`** | `references/spoken_narration_craft.md`, `references/ui_microcopy_and_i18n.md` | `~2.5 words/sec` Kokoro cadence, **"See Then Hear"** phrasing with concrete spoken anchor words for `word_timings`, engaging beat-to-beat bridges, crisp 1–4 word UI labels (zero header=body duplicates), French `+25%` expansion & Arabic RTL budgets. |
| **`scene_coder`** | `references/spatial_composition.md`, `references/repair_recipes.md` *(alongside `animation_patterns.md`)* | **6 Layout Templates**, **3-tier Opacity Hierarchy (`1.0 / 0.35 / 0.15`)**, **When NOT to animate**, Manim CE `v0.20+` `Group`/`Transform` pitfalls, and Gate A/B diagnostic → 1-line fix lookup table. |
| **`vision_critic`** | Calibrated severity rubric in `prompt.md` *(stays `single_pass_json`, `0` tools)* | Separates blocking defects (`REVISE`: clipping, overlap, low contrast, duplicate labels, sparse unlabelled icons) from minor polish (`APPROVE` with suggestions), plus layout-variety and density checks. |
| **Engine Tooling** | Pre-render simulator, WAV cache, Gate B stills | `< 1s` dry-run timeline / dead-hold linter (`lint-subtitles.py` pattern), SHA-256 per-beat Kokoro WAV cache (`tts-generate.py` pattern), and optional `-qm` (`720p`) stills for crisper Gate B contact sheets. |

### 5.2 Triggered Agent Topology Policy (Keep 4 Agents by Default)

Keep the current 4-agent topology (`blueprint_architect`, `locale_translator`, `scene_coder`, `vision_critic`) by default — every slice protects a real invariant (single-blueprint multi-locale fan-out, pre-TTS Gate 2 script approval, specialized coding model + repair loop, and blind Zero-History Gate B auditing) while keeping VRAM reloads and orchestration overhead minimal on Colab T4/L4 GPUs. Prefer **skills over extra agents**.

Only split or extend the topology when one of these explicit triggers occurs:

1. **Master `script_writer` split from `locale_translator` (potential 5th agent):** Trigger *only* if spoken narration still feels flat or literal **after** adding `spoken_narration_craft.md`. When triggered, run `script_writer` on the **same text model** (`gemma4:26b` / `qwen3.8:27b`) as `locale_translator` so there is zero extra VRAM flush.
2. **Per-chapter `scene_coder` fan-out (`5–8 min` Deep Dives):** For `12–18`-beat Deep Dives (`PR #26C`), run the **exact same `scene_coder` role** once per `3–4` beat chapter and stitch chapters via FFmpeg — keeping context well inside `16K–24K` limits and renders inside the `60s` timeout cap.
3. **Swap-in `remotion_coder` (Phase 3):** When `RemotionRendererAdapter` lands behind `RendererPort`, add `remotion_coder` as a deterministic style-routed sibling of `scene_coder` so any single video run still stays at **4 agents**.
