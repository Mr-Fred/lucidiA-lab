# Execution Plan: PR #47 — Motion Grammar v2: Calibrated Physics Tiers, Bucket B Camera Templates & Director Mood Playbooks

- **Design Document:** `0014-pr47-motion-grammar-v2-playbooks.md`
- **Tier:** `brief`
- **Total Slices:** 4
- **Total Est. LOC:** 970
- **Max Slice LOC:** 320

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Remotion Kit | `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/MediaLayer.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/src/kit/MockupFrame.tsx`, `lucidia_remotion_kit/src/kit/index.ts`, `src/studio/test_remotion_linter.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py` | 290 |
| S2 | Slice 2 | Audio SFX | `src/adapters/_micro_sfx.py`, `src/adapters/ffmpeg_postprod.py`, `src/adapters/ffmpeg_episode_assembler.py`, `src/adapters/test_ffmpeg_postprod.py` | `.venv/bin/pytest -q src/adapters/test_ffmpeg_postprod.py src/adapters/test_episode_assembler.py` | 150 |
| S3 | Slice 3 | Bucket B & Planner | `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_grammar_v2.json`, `src/studio/models.py`, `src/adapters/_motion_grammar_catalog.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/blueprint_architect/tools.py`, `src/adapters/test_studio_media_enricher.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/studio/test_studio_core.py` | 320 |
| S4 | Slice 4 | Playbooks & Schema Gate | `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_catalog.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/kit_components.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/test_studio_agents.py` | `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py` | 210 |

## Execution Checklist

### S1: Slice 1 (Remotion Kit, ~290 LOC)
- [ ] Implement scoped files: `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/MediaLayer.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/src/kit/MockupFrame.tsx`, `lucidia_remotion_kit/src/kit/index.ts`, `src/studio/test_remotion_linter.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py`

### S2: Slice 2 (Audio SFX, ~150 LOC)
- [ ] Implement scoped files: `src/adapters/_micro_sfx.py`, `src/adapters/ffmpeg_postprod.py`, `src/adapters/ffmpeg_episode_assembler.py`, `src/adapters/test_ffmpeg_postprod.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_ffmpeg_postprod.py src/adapters/test_episode_assembler.py`

### S3: Slice 3 (Bucket B & Planner, ~320 LOC)
- [ ] Implement scoped files: `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_grammar_v2.json`, `src/studio/models.py`, `src/adapters/_motion_grammar_catalog.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/blueprint_architect/tools.py`, `src/adapters/test_studio_media_enricher.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/studio/test_studio_core.py`

### S4: Slice 4 (Playbooks & Schema Gate, ~210 LOC)
- [ ] Implement scoped files: `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_catalog.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/kit_components.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/test_studio_agents.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py`
