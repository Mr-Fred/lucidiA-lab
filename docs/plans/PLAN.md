# Execution Plan: PR #46 — Manim Native ImageMobject Framing & Mixed-Engine Multi-Chapter Episodes

- **Design Document:** `0013-pr46-manim-native-media-and-mixed-episodes.md`
- **Tier:** `brief`
- **Total Slices:** 3
- **Total Est. LOC:** 840
- **Max Slice LOC:** 340

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Kit | `lucidia_manim_kit/media.py`, `lucidia_manim_kit/layout.py`, `lucidia_manim_kit/stage.py`, `lucidia_manim_kit/camera_stage.py`, `lucidia_manim_kit/components.py`, `lucidia_manim_kit/__init__.py`, `lucidia_manim_kit/test_manim_kit.py` | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py` | 340 |
| S2 | Slice 2 | Adapter | `src/adapters/manim_renderer_adapter.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/studio/scene_linter.py`, `src/studio/scene_stage_lint.py`, `src/studio/scene_contract_lint.py`, `src/studio/scene_richness_lint.py`, `src/adapters/agents/manim_coder/skills/manim-scene-coder/references/live_kit_signatures.md`, `src/adapters/agents/manim_coder/skills/manim-scene-coder/references/spatial_composition.md`, `src/adapters/test_studio_media_enricher.py`, `src/studio/test_studio_core.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py src/studio/test_studio_core.py` | 320 |
| S3 | Slice 3 | Episode | `src/adapters/ffmpeg_episode_assembler.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/agents/episode_planner/prompt.md`, `src/adapters/test_episode_assembler.py`, `src/adapters/test_episode_orchestrator.py` | `.venv/bin/pytest -q src/adapters/test_episode_assembler.py src/adapters/test_episode_orchestrator.py` | 180 |

## Execution Checklist

### S1: Slice 1 (Kit, ~340 LOC)
- [x] Implement scoped files: `lucidia_manim_kit/media.py`, `lucidia_manim_kit/layout.py`, `lucidia_manim_kit/stage.py`, `lucidia_manim_kit/camera_stage.py`, `lucidia_manim_kit/components.py`, `lucidia_manim_kit/__init__.py`, `lucidia_manim_kit/test_manim_kit.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py`

### S2: Slice 2 (Adapter, ~320 LOC)
- [x] Implement scoped files: `src/adapters/manim_renderer_adapter.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/studio/scene_linter.py`, `src/studio/scene_stage_lint.py`, `src/studio/scene_contract_lint.py`, `src/studio/scene_richness_lint.py`, `src/adapters/agents/manim_coder/skills/manim-scene-coder/references/live_kit_signatures.md`, `src/adapters/agents/manim_coder/skills/manim-scene-coder/references/spatial_composition.md`, `src/adapters/test_studio_media_enricher.py`, `src/studio/test_studio_core.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py src/studio/test_studio_core.py`

### S3: Slice 3 (Episode, ~180 LOC)
- [x] Implement scoped files: `src/adapters/ffmpeg_episode_assembler.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/agents/episode_planner/prompt.md`, `src/adapters/test_episode_assembler.py`, `src/adapters/test_episode_orchestrator.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_episode_assembler.py src/adapters/test_episode_orchestrator.py`
