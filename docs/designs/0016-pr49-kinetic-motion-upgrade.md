---
tier: brief
status: active
id: 0016-pr49-kinetic-motion-upgrade
---

# PR #49 — Living Kinetic Motion & Editorial Light Polish

## Context & Goals

Live Colab renders on `hybrid_agy_v1` achieved clean Attempt-1 layout and broadcast FFmpeg telemetry, but felt visually stiff during mid-beat holds (`0.6s..9.0s`): `HeroCallout` entered as one flat scale pop and froze, `StageFrame` camera presets stopped moving after entry, `editorial_paper_grain` in `editorial_light` was completely static, spotlighted cards lacked active progress/icon feedback, and `remotion_coder` spread a single flat `cameraMove="parallax_drift"` across every beat.

This brief upgrades continuous, zero-`Math.sin` kinetic motion across the Remotion kit and coder guidance—making `editorial_light` and `studio_dark` videos visibly alive from frame `0` to the closing frame while keeping `REMOTION_KIT_EXPORTS` strictly locked at `16`, `components.tsx < 750` code LOC, and zero diff on protected Python core modules.

## Architecture & Interfaces

```mermaid
flowchart LR
  Coder["remotion_coder prompt + motion_patterns"] -->|varied cameraMove per beat| Stage["StageFrame (header wipe + living camera)"]
  Stage --> Motion["motionPresets.ts (continuous life + hero/icon/rail helpers)"]
  Stage --> Atmo["AmbientBackdrop.tsx (animated light editorial dots, orbs & rule bead)"]
  Stage --> Comps["HeroCallout / FlowDiagram / ComparisonSplit / FeatureGrid"]
  Comps --> Motion
```

- **`lucidia_remotion_kit/src/kit/motionPresets.ts`:**
  - Add continuous beat-long living camera motion (`scale` push + subtle drift strictly within Gate A's `4%` border cap) to `whip_slide_transition`, `spatial_pan_left`, `spatial_pan_right`, `depth_zoom_push`, `directional_curtain_wipe`, and `parallax_drift`.
  - Add pure deterministic helpers `resolveHeroChoreography(...)` (4-stage staggered badge/icon/headline clip-wipe/accent-rule/subtitle entrance + mid-beat sheen sweep + subtle push), `resolveSpotlightProgress(...)` (0%→100% active progress bar fill), and `resolveIconPopScale(...)` (snappy spring icon scale pop on cue handoff). Zero `Math.sin`/`Math.cos`, zero CSS blur.
- **`lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx` & `StageFrame.tsx`:**
  - Animate `editorial_paper_grain` in `editorial_light` with diagonal drifting architectural dot grid, two warm sunlit drifting radial orbs (`wrapSafePercent`, zero blur), and a gliding accent bead on the editorial top rule.
  - Upgrade `radial_spotlight_sweep` to sweep continuously across beat duration (using `BeatDurationContext` or linear wrap cycle) and increase `glass_bokeh_particles` drift speed `1.8x`.
  - Animate `StageFrame`'s vertical header bar (`scaleY`) and bottom rule (`width` wipe) on beat entry.
- **`lucidia_remotion_kit/src/kit/components.tsx` (`< 750` LOC) & `HeroCallout.tsx`:**
  - Extract `HeroCallout` into internal `lucidia_remotion_kit/src/kit/HeroCallout.tsx` (re-exported via `components.tsx`, keeping `REMOTION_KIT_EXPORTS == 16`) with multi-stage kinetic entrance, expanding accent rule, continuous subtle push, and light-sheen sweep.
  - Wire `resolveSpotlightProgress(...)` active fill bar + `resolveIconPopScale(...)` icon pop + light-mode tinted active card surface into `FlowDiagram`, `ComparisonSplit`, and `FeatureGrid`.
- **`src/adapters/agents/remotion_coder/` (`prompt.md`, `references/motion_patterns.md`):**
  - Instruct `remotion_coder` to vary `cameraMove` dynamically across beats (`depth_zoom_push` → `whip_slide_transition` / `spatial_pan_left` / `directional_curtain_wipe` / `isometric_hud_tilt`) instead of repeating flat `parallax_drift` on every beat.

## Alternatives Considered

1. **Sine-Wave Idle Bobbing:** Rejected — violates `motion_lint.py` and PR #45/47 no-trig-wobble invariants; monotonic `interpolate()` / `spring()` motion and linear wrap-around orbits produce cleaner editorial motion.
2. **Exporting New Public Kit Components:** Rejected — breaks the locked `16`-export `REMOTION_KIT_EXPORTS` contract; keeping `HeroCallout.tsx` internal and re-exported from `components.tsx` preserves 100% compatibility.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | Motion Core | `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `src/studio/test_remotion_linter.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py` | 220 |
| Slice 2 | Kit Components & Prompt | `lucidia_remotion_kit/src/kit/HeroCallout.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/test_remotion_coder.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py` | 260 |

## Verification Plan

- **Static, Unit & Arch Gates:** `npm --prefix lucidia_remotion_kit run typecheck`, `pytest -q`, `ruff check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `hb arch-check --strict .` (`components.tsx < 750`), `REMOTION_KIT_EXPORTS == 16`, zero `Math.sin`/`Math.cos`/`blur(`/`feTurbulence`.
- **Live Colab L4 E2E Render (`editorial_light` on `hybrid_agy_v1`):** Render `view-transitions-mock` in `9:16 editorial_light` (and inspect 2×N early+late contact sheet + independent FFmpeg telemetry: `0` blackdetect, `0` silencedetect, `-14.0 ± 0.5 LUFS`, peak `<= -1.5 dBFS`, `vision_critic APPROVE`, visibly varied per-beat `cameraMove` & living light-mode editorial animations).
