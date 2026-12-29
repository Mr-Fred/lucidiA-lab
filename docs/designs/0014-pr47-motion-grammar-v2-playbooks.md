---
id: "0014"
title: "PR #47 — Motion Grammar v2: Calibrated Physics Tiers, Bucket B Camera Templates & Director Mood Playbooks"
tier: brief
status: approved
branch: feat/pr47-motion-grammar-v2-playbooks
owner: opatesttest100976-lang
---

# 0014 — Motion Grammar v2: Calibrated Physics Tiers, Bucket B Templates & Mood Playbooks (PR #47)

## Context & Goals

PR #45 introduced the foundational 15-preset Motion Grammar (`motionPresets.ts`, `AmbientBackdrop.tsx`, `_micro_sfx.py`). However, spring physics remain uncalibrated across editorial vs. short-form tempos, transition/spotlight presets lack QA-sanitized whip-slide, curtain-wipe, focus-dimming, radial-sweep, and sub-bass riser options, and `blueprint_architect` selects presets ad hoc without curated Track B optical camera templates or cohesive script-level mood playbooks.

- **Goal:** Calibrate `motionPresets.ts` to 3 physics-backed `EnergyTier` profiles (`calm_editorial`, `cinematic_dramatic`, `punchy_explainer`), add 5 QA-sanitized Bucket A presets (`whip_slide_transition`, `directional_curtain_wipe`, `focus_dimming_spotlight`, `radial_spotlight_sweep`, `chapter_riser_subbass`) with strict Gate A/B safety bounds, commit all 13 Bucket B optical templates plus 5 Director Mood Playbooks in `motion_grammar_v2.json` wired into `_media_enrichment_planner.py`, and verify via schema contract tests and 2 live Colab L4 E2E renders.
- **Non-Goal:** Zero diff on `src/studio/static_guard.py`, `src/studio/model_routing.py`, and `src/studio/graph.py`; keep `REMOTION_KIT_EXPORTS` locked at `16`; keep every file strictly `< 1,000` logical LOC.

## Architecture & Interfaces

```mermaid
flowchart LR
    MG["motion_grammar_v2.json"] --> BA["blueprint_architect"]
    MG --> CAT["_motion_grammar_catalog.py"]
    CAT --> MP["_media_enrichment_planner.py"]
    BA --> RC["remotion_coder"]
    RC --> SF["StageFrame + motionPresets.ts"]
    SF --> AB["AmbientBackdrop.tsx"]
    SF --> CMP["components.tsx"]
    SFX["_micro_sfx.py"] --> FP["ffmpeg_postprod.py"]
```

```python
def load_motion_grammar_v2() -> dict[str, Any]:
    """Load and cache motion_grammar_v2.json catalog."""

def render_broll_preset_prompt(broll_preset_id: str, subject_metaphor: str) -> str | None:
    """Safely interpolate a Bucket B optical template without str.format injection."""

def synthesize_micro_sfx_wav(
    sfx_kind: MicroSfxKind,
    output_path: Path | str,
    *,
    sample_rate: int = 24000,
    work_dir: Path | None = None,
) -> Path:
    """Synthesize PR #45 + PR #47 micro-SFX WAVs including chapter_riser_subbass (-15 dBFS)."""
```

- `lucidia_remotion_kit/src/kit/motionPresets.ts`: Adds `EnergyTier`, `ENERGY_SPRING_CONFIGS`, `CASCADE_SPRING_CONFIG` (`150/22/1`, `75ms` stagger), `whip_slide_transition` (viewport-relative `+28%/-24% vw`), `directional_curtain_wipe` (`clipPath` inset), `focus_dimming_spotlight` (`0.72` opacity + `saturate(0.7)`, zero `blur()`), `radial_spotlight_sweep`, and PR #45/v2 preset alias parity while enforcing `isometric_hud_tilt` and `depth_zoom_push` safety caps.
- `lucidia_remotion_kit/src/kit/StageFrame.tsx` & `MediaLayer.tsx`: Add optional `energyTier?: EnergyTier` (auto-defaults to `punchy_explainer` on `9:16` and `cinematic_dramatic` on `16:9`) propagated via internal context.
- `src/studio/models.py`: Add optional `broll_preset_id: str | None = None` on `BeatMediaCue` (keeping `extra="forbid"` and `len(studio.__all__) == 43`).

## Alternatives Considered

- **Adding new runtime kit exports for v2 motion wrappers:** Rejected to keep `REMOTION_KIT_EXPORTS` locked at `16` and prevent LLM import drift; wiring optional props on `StageFrame` and existing components preserves 100% backward compatibility.
- **Inlining `motion_grammar_v2.json` loading inside `_media_enrichment_planner.py`:** Rejected to keep `_media_enrichment_planner.py` lean (`~380` logical LOC); isolating catalog loading in `_motion_grammar_catalog.py` keeps modules small and directly testable.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| :--- | :--- | :--- | :--- | ---: |
| Slice 1 | Remotion Kit | `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/MediaLayer.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/src/kit/MockupFrame.tsx`, `lucidia_remotion_kit/src/kit/index.ts`, `src/studio/test_remotion_linter.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/agents/test_remotion_coder.py` | 290 |
| Slice 2 | Audio SFX | `src/adapters/_micro_sfx.py`, `src/adapters/ffmpeg_postprod.py`, `src/adapters/ffmpeg_episode_assembler.py`, `src/adapters/test_ffmpeg_postprod.py` | `.venv/bin/pytest -q src/adapters/test_ffmpeg_postprod.py src/adapters/test_episode_assembler.py` | 150 |
| Slice 3 | Bucket B & Planner | `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_grammar_v2.json`, `src/studio/models.py`, `src/adapters/_motion_grammar_catalog.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/blueprint_architect/tools.py`, `src/adapters/test_studio_media_enricher.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/studio/test_studio_core.py` | 320 |
| Slice 4 | Playbooks & Schema Gate | `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_catalog.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/kit_components.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/test_studio_agents.py` | `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py` | 210 |

## Verification Plan

- Run `hb check --strict .`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, and `pytest -q`.
- Validate cross-language contract integrity (`motion_grammar_v2.json` <-> `motionPresets.ts` <-> `_micro_sfx.py` / `ffmpeg_postprod.py`) plus negative security tests (unknown presets, format-string injection, path escapes).
- Execute 2 live Colab L4 E2E benchmarks (Playbook 2 `9:16 studio_dark` Failure->Fix Code Short + Playbook 1 `16:9` Systems Deep Dive) passing independent FFmpeg telemetry (`0 blackdetect`, `0 silencedetect`, `-14.0 ± 0.5 LUFS`, peak `<= -1.5 dBFS`, 2xN `vision_critic` APPROVE).
