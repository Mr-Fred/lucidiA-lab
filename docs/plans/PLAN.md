# Execution Plan: PR #49 — Light-First Aesthetic, Kinetic Motion v3, Motion Telemetry & Cumulative Polish

- **Design Document:** `0016-pr49-kinetic-light-and-polish.md`
- **Tier:** `full`
- **Total Slices:** 4
- **Total Est. LOC:** 890
- **Max Slice LOC:** 320

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Light Default & B-Roll | `lucidia_remotion_kit/src/kit/tokens.ts`, `lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/_motion_grammar_catalog.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/episode_planner/prompt.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_grammar_v2.json`, `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_catalog.md`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/agents/test_studio_agents.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py` | 210 |
| S2 | Slice 2 | Kinetic Motion v3 Kit | `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `lucidia_remotion_kit/src/kit/MediaLayer.tsx`, `lucidia_remotion_kit/src/kit/FlowDiagram.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/src/kit/CodeAndMetrics.tsx`, `lucidia_remotion_kit/src/kit/MockupFrame.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/studio/test_remotion_linter.py`, `src/adapters/agents/test_remotion_coder.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/test_remotion_renderer.py` | 320 |
| S3 | Slice 3 | Motion Audit & Lint | `src/adapters/agents/remotion_coder/motion_audit.py`, `src/adapters/agents/remotion_coder/motion_lint.py`, `src/adapters/remotion_renderer_adapter.py`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/kit_components.md`, `src/adapters/agents/test_remotion_coder.py`, `src/adapters/test_remotion_renderer.py` | `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/adapters/test_remotion_renderer.py` | 210 |
| S4 | Slice 4 | Polish (Manim & TTS) | `lucidia_manim_kit/components.py`, `lucidia_manim_kit/test_manim_kit.py`, `src/adapters/wav_stitcher.py`, `src/adapters/agents/locale_translator/prompt.md`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py` | 150 |

## Execution Checklist

### S1: Slice 1 (Light Default & B-Roll, ~210 LOC)
- [x] Implement scoped files: `lucidia_remotion_kit/src/kit/tokens.ts`, `lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/_motion_grammar_catalog.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/episode_planner/prompt.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_grammar_v2.json`, `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_catalog.md`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/agents/test_studio_agents.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py`

### S2: Slice 2 (Kinetic Motion v3 Kit, ~320 LOC)
- [x] Implement scoped files: `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `lucidia_remotion_kit/src/kit/MediaLayer.tsx`, `lucidia_remotion_kit/src/kit/FlowDiagram.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/src/kit/CodeAndMetrics.tsx`, `lucidia_remotion_kit/src/kit/MockupFrame.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/studio/test_remotion_linter.py`, `src/adapters/agents/test_remotion_coder.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/test_remotion_renderer.py`

### S3: Slice 3 (Motion Audit & Lint, ~210 LOC)
- [x] Implement scoped files: `src/adapters/agents/remotion_coder/motion_audit.py`, `src/adapters/agents/remotion_coder/motion_lint.py`, `src/adapters/remotion_renderer_adapter.py`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/kit_components.md`, `src/adapters/agents/test_remotion_coder.py`, `src/adapters/test_remotion_renderer.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/adapters/test_remotion_renderer.py`

### S4: Slice 4 (Polish (Manim & TTS), ~150 LOC)
- [x] Implement scoped files: `lucidia_manim_kit/components.py`, `lucidia_manim_kit/test_manim_kit.py`, `src/adapters/wav_stitcher.py`, `src/adapters/agents/locale_translator/prompt.md`, `src/adapters/test_studio_adapters.py`
- [x] Add paired hermetic tests and keep diff within slice LOC budget
- [x] Verify command passes: `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py`

## Acceptance Rubric

- [x] **R1:** R1 — `resolvePalette()` defaults to `EDITORIAL_LIGHT` (`#FAF7F2`/`#1E293B`), CLI `--palette` accepts `auto`/`editorial_light`/`studio_dark` defaulting to `editorial_light`, Playbooks 1–5 carry `default_palette: editorial_light` + `alt_atmosphere`, and `resolve_palette_broll_preset` maps dark-only presets on light while preserving `studio_dark` — `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py`
- [x] **R2:** R2 — Kinetic Motion v3 kit keeps `REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`, zero `Math.sin`/`Math.cos`/`blur(`/`feTurbulence` across all kit files, and passes Node SSR probes for Gate A margins, Ken Burns pan floor, `[6%, 94%]` bead clipping, `FlowDiagram` `rotate(90deg)` lock, `formatMetricValue`, and `ComparisonSplit` `negative` tone — `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`
- [x] **R3:** R3 — `motion_audit.py` resolves `{...shell}` spreads with override precedence & alias canonicalization, `RemotionRendererAdapter` writes `work_dir/motion_audit.json` atomically, anti-monotony rejects `>= 3`-beat uniform scenes and passes `1–2`-beat fixtures — `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/adapters/test_remotion_renderer.py`
- [x] **R4:** R4 — Manim two-column footer aligns `Lucidia Lab` + `Source: ...` preserving `footer:CC-BY-4.0`, `dim_and_reveal_tex` scrubs nested `\text{...\_...}`, and English-gated TTS normalization speaks `GLM-5.3` / `2xPP8` while leaving `0xFF`, URLs, `v2.5.1`, `fr-FR`, and on-screen strings untouched — `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py`
- [x] **R5:** R5 — Full static, type, unit, architecture, and wiki gates pass with zero new suppressions and zero diff on protected files (`static_guard.py`, `graph.py`, `model_routing.py`, `src/curation/`, `remotion_linter.py`, `kit/index.ts`) — `.venv/bin/pytest -q`
- [x] **R6:** R6 — Strict architecture, linter, typecheck, and wiki checks exit 0 on `feat/pr49-kinetic-light-and-polish` — `hb arch-check --strict .`
