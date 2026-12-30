# Execution Plan: PR #52 — Track C Palette-Aware Media RAG Reuse, Blueprint `media_mode` & Mixed-Engine `editorial_light` Episode E2E

- **Design Document:** `0018-pr52-media-rag-and-mixed-episode.md`
- **Tier:** `full`
- **Total Slices:** 5
- **Total Est. LOC:** 1070
- **Max Slice LOC:** 320

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1a | Pure Track C Media RAG Store | `src/adapters/media_rag_store.py`, `src/adapters/test_media_rag_store.py` | `.venv/bin/pytest -q src/adapters/test_media_rag_store.py` | 320 |
| S2 | Slice 1b | Enricher, CLI & Shared Episode Wiring | `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/ffmpeg_episode_assembler.py`, `src/studio/episode_models.py`, `lucidia_tool.py`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/test_episode_orchestrator.py` | `.venv/bin/pytest -q src/adapters/test_media_rag_store.py src/adapters/test_studio_media_enricher.py src/adapters/test_episode_orchestrator.py` | 220 |
| S3 | Slice 2 | Bounded `media_mode` & Guardrails | `src/studio/models.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/blueprint_architect/tools.py`, `src/studio/test_studio_core.py`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/agents/test_studio_agents.py` | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py` | 190 |
| S4 | Slice 3 | Manim `editorial_light` & Ghost Contrast | `lucidia_manim_kit/palettes.py`, `lucidia_manim_kit/media.py`, `lucidia_manim_kit/layout.py`, `lucidia_manim_kit/stage.py`, `lucidia_manim_kit/components.py`, `lucidia_manim_kit/test_manim_kit.py`, `src/adapters/manim_renderer_adapter.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/agents/manim_coder/prompt.md`, `src/adapters/agents/episode_planner/prompt.md`, `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py src/adapters/test_episode_orchestrator.py` | 250 |
| S5 | Slice 4 | Docs, Wiki & Final Gate Sweep | `docs/designs/0018-pr52-media-rag-and-mixed-episode.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/bin/pytest -q` | 90 |

## Execution Checklist

### S1: Slice 1a (Pure Track C Media RAG Store, ~320 LOC)
- [ ] Implement scoped files: `src/adapters/media_rag_store.py`, `src/adapters/test_media_rag_store.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_media_rag_store.py`

### S2: Slice 1b (Enricher, CLI & Shared Episode Wiring, ~220 LOC)
- [ ] Implement scoped files: `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/ffmpeg_episode_assembler.py`, `src/studio/episode_models.py`, `lucidia_tool.py`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/test_episode_orchestrator.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_media_rag_store.py src/adapters/test_studio_media_enricher.py src/adapters/test_episode_orchestrator.py`

### S3: Slice 2 (Bounded `media_mode` & Guardrails, ~190 LOC)
- [ ] Implement scoped files: `src/studio/models.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/blueprint_architect/tools.py`, `src/studio/test_studio_core.py`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/agents/test_studio_agents.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py`

### S4: Slice 3 (Manim `editorial_light` & Ghost Contrast, ~250 LOC)
- [ ] Implement scoped files: `lucidia_manim_kit/palettes.py`, `lucidia_manim_kit/media.py`, `lucidia_manim_kit/layout.py`, `lucidia_manim_kit/stage.py`, `lucidia_manim_kit/components.py`, `lucidia_manim_kit/test_manim_kit.py`, `src/adapters/manim_renderer_adapter.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/agents/manim_coder/prompt.md`, `src/adapters/agents/episode_planner/prompt.md`, `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/adapters/test_studio_adapters.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py src/adapters/test_episode_orchestrator.py`

### S5: Slice 4 (Docs, Wiki & Final Gate Sweep, ~90 LOC)
- [ ] Implement scoped files: `docs/designs/0018-pr52-media-rag-and-mixed-episode.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q`

## Acceptance Rubric

- [ ] **R1:** R1 — `MediaRagStore` enforces hard `palette_mood`/`modality`/`slot_mode`/`(w,h)` partitioning, `sha256` + strict 8-byte PNG/JPEG/WebP/MP4 magic bytes (corrupt/truncated/missing blob, `StudioError`, corrupt JSON, and size caps degrade cleanly to miss), symlink/traversal/collision (`b/1` vs `b_1`, `work_dir=None`) safety, `jaccard((), ())==0.0`, style-token exclusion, `min_similarity=0.55` & tie-break determinism, atomic `media_rag_audit.json` across native Remotion + native Manim + FFmpeg (`compose_video=False`), `--media-rag auto|on|off`, single batched catalog flush per `prepare_assets`, and shared episode cross-chapter reuse & `EpisodeManifest` totals — `.venv/bin/pytest -q src/adapters/test_media_rag_store.py src/adapters/test_studio_media_enricher.py src/adapters/test_episode_orchestrator.py`
- [ ] **R2:** R2 — `BeatMediaCue.media_mode` (`"none"|"keyframe"|"broll_hero"|None`, minimal `{"media_mode":"none"}`, blank prompt rejected when `media_mode!="none"`, `kind="sfx"` rejects visual `media_mode`, `tools.py` strips null); `plan_media_enrichment` suppresses `media_mode="none"` (SFX intact), enforces `(kind, media_mode)` precedence, downgrades non-allowlisted `broll_hero` to `"keyframe"` with warning, enforces `<= 1` single & `<= 2` cross-chapter episode `broll_hero` cap (preserved across resume, `max_broll_hero=0` valid), and downgrades `broll_hero` to `"keyframe"` (`ken_burns=True`) when `enable_broll=False` — `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py`
- [ ] **R3:** R3 — `resolve_palette(None)` defaults to `EDITORIAL_LIGHT` preserving explicit `STUDIO_DARK`; `ManimRendererAdapter` validates `palette` fail-closed and writes `"palette"` to `scene_workspace.json` without changing `SAFE_SUBPROCESS_ENV_KEYS`; `load_workspace_palette` fails closed (`RenderError`) on invalid values; `load_scene_workspace`, `BeatStage`, `CameraStage`, `safe_text`, `architecture_dag` (`node_fill` & `edge_color`), `feature_cards`, `dim_and_reveal_tex`, `lucide_icon`, and `media.py` inherit active/default `EDITORIAL_LIGHT`; `manim_coder` & `episode_planner` prompts align — `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py`
- [ ] **R4:** R4 — Remotion kit passes strict TypeScript typecheck with zero errors — `npm --prefix lucidia_remotion_kit run typecheck`
- [ ] **R5:** R5 — Node SSR probe confirms `REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`, zero banned tokens, `editorial_light` ghost slots (`opacity: 0.30`, `#94A3B8` dashed border, skeleton bars `0.82`/`0.58`), and `studio_dark` (`opacity: 0.24`) — `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`
- [ ] **R6:** R6 — Full offline hermetic test suite passes with zero regressions (`lucidia_tool.py <= 350`, `>= 5.0%` comments, new/modified `.py <= 700` LOC) — `.venv/bin/pytest -q`
- [ ] **R7:** R7a — Ruff lint passes cleanly across the entire repository — `.venv/bin/ruff check .`
- [ ] **R8:** R7b — Ruff formatting check passes cleanly across the entire repository — `.venv/bin/ruff format --check .`
- [ ] **R9:** R8 — Strict `mypy --strict` passes with zero errors across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` — `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`
- [ ] **R10:** R9 — Architecture check passes strictly (`suppressions <= 6`, zero errors) — `hb arch-check --strict .`
- [ ] **R11:** R10 — Living code wiki matches generated output (`hb wiki --check .`) — `hb wiki --check .`
- [ ] **R12:** R11 — Protected invariant paths have strictly zero diff against `origin/main` — `git diff --exit-code origin/main -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/curation src/studio/remotion_linter.py lucidia_remotion_kit/src/kit/index.ts`
