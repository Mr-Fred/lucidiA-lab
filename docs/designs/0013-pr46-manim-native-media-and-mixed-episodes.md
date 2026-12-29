---
id: "0013"
title: "PR #46 — Manim Native ImageMobject Framing & Mixed-Engine Multi-Chapter Episodes"
tier: brief
status: approved
branch: feat/pr46-manim-native-media-and-mixed-episodes
owner: opatesttest100976-lang
---

# 0013 — Manim Native ImageMobject Framing & Mixed-Engine Episodes (PR #46)

## Context & Goals

Manim scenes (`VisualStyle.MANIM_TECHNICAL`) currently rely on a post-render FFmpeg top-right PiP rectangle stamped over generated animations, which can collide with equations and breaks editorial framing. Meanwhile, multi-chapter episodes (`EpisodeOrchestrator`) need verified mixed-engine assembly combining `REMOTION_MOTION` chapters (`60fps`) and `MANIM_TECHNICAL` math/architecture chapters (`30fps`) with continuous progress bars and bit-consistent `bt709` crossfades.

- **Goal:** Render Track B FLUX visuals natively inside `lucidia_manim_kit` via lazy-imported `ImageMobject`, inject workspace `media_assets` & `episode_progress_range` into `scene_workspace.json` (bypassing legacy FFmpeg PiP for native scenes), normalize mixed `30fps`/`60fps` chapters to `60fps bt709` before `xfade`, and verify a live 3–4 minute mixed-engine episode (3+ Remotion + 1 Manim; verified live with 4 Remotion + 1 Manim) on Colab L4.
- **Non-Goal:** Zero edits to `src/studio/static_guard.py`, `src/studio/model_routing.py`, or `src/studio/graph.py`; keep `REMOTION_KIT_EXPORTS` locked at `16`.

## Architecture & Interfaces

```mermaid
flowchart LR
    EP["EpisodePlanner"] --> EO["EpisodeOrchestrator"]
    EO --> REM["RemotionRendererAdapter"]
    EO --> ENR["EnrichingRendererAdapter"]
    ENR --> MAN["ManimRendererAdapter"]
    MAN --> KIT["lucidia_manim_kit/media.py"]
    KIT --> CS["CameraStage.present_with_media"]
    REM --> ASM["FfmpegEpisodeAssembler"]
    CS --> ASM
```

```python
def framed_media_card(
    image_path: str | Path,
    layout: CanvasLayout,
    palette: LucidiaPalette | str | None = None,
    *,
    width_ratio: float = 0.40,
    corner_radius: float = 0.14,
) -> Any:
    """Build aspect-preserving framed ImageMobject card inside safe margins."""

def media_backdrop_layer(
    image_path: str | Path,
    layout: CanvasLayout,
    palette: LucidiaPalette | str | None = None,
    *,
    opacity: float = 0.28,
) -> Any:
    """Build full-frame aspect-fill ImageMobject with palette-matched scrim."""

def load_workspace_media_assets(work_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Read optional Track B beat media metadata from scene_workspace.json."""
```

- `lucidia_manim_kit/layout.py`: `load_scene_workspace(...)` returns `SceneWorkspace(tuple)` preserving 4-tuple unpacking `(layout, clock, strings, font)` while exposing `.media_assets` (default `{}`) and `.episode_progress_range`.
- `lucidia_manim_kit/stage.py` & `camera_stage.py`: `BeatStage` maps local progress `[0..1]` into `episode_progress_range`; `CameraStage.present_with_media(primary_mobject, image_path, *, mode="split_right", ...)` renders split-stage or backdrop framing with graceful fallback when `image_path` is `None`.
- `src/adapters/manim_renderer_adapter.py` & `_enriching_renderer_adapter.py`: Stage Track B images into `work_dir/media/` pre-render, write `scene_workspace.json`, and bypass legacy FFmpeg PiP when the Manim scene references native media helpers.
- `src/adapters/ffmpeg_episode_assembler.py`: Normalize per-input streams with `fps=60` and `setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv` before `xfade`.

## Alternatives Considered

- **Growing `components.py` (655 LOC) and `camera_stage.py` (808 LOC) directly:** Rejected because both sit near the `700`/`1,000` LOC thresholds; extracting `lucidia_manim_kit/media.py` keeps every module cohesive and safely under limits.
- **Changing `load_scene_workspace()` to a 5-tuple:** Rejected because existing scenes unpack 4 values; `SceneWorkspace(tuple)` keeps 100% backward compatibility.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| :--- | :--- | :--- | :--- | ---: |
| Slice 1 | Kit | `lucidia_manim_kit/media.py`, `lucidia_manim_kit/layout.py`, `lucidia_manim_kit/stage.py`, `lucidia_manim_kit/camera_stage.py`, `lucidia_manim_kit/components.py`, `lucidia_manim_kit/__init__.py`, `lucidia_manim_kit/test_manim_kit.py` | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py` | 340 |
| Slice 2 | Adapter | `src/adapters/manim_renderer_adapter.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/studio/scene_linter.py`, `src/studio/scene_stage_lint.py`, `src/studio/scene_contract_lint.py`, `src/studio/scene_richness_lint.py`, `src/adapters/agents/manim_coder/skills/manim-scene-coder/references/live_kit_signatures.md`, `src/adapters/agents/manim_coder/skills/manim-scene-coder/references/spatial_composition.md`, `src/adapters/test_studio_media_enricher.py`, `src/studio/test_studio_core.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py src/studio/test_studio_core.py` | 320 |
| Slice 3 | Episode | `src/adapters/ffmpeg_episode_assembler.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/agents/episode_planner/prompt.md`, `src/adapters/test_episode_assembler.py`, `src/adapters/test_episode_orchestrator.py` | `.venv/bin/pytest -q src/adapters/test_episode_assembler.py src/adapters/test_episode_orchestrator.py` | 180 |

## Verification Plan

- Run `hb check --strict .`, `hb arch-check --strict .`, `hb wiki --check .`, `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, and `pytest -q`.
- Run `hb verify docs/plans/scorecard.json` and `hb drift --mode strict docs/designs/0013-pr46-manim-native-media-and-mixed-episodes.md lucidia_manim_kit` before shipping.
- Execute live Colab L4 E2E verification of 1 mixed-engine 3–4 minute episode (3+ Remotion + 1 Manim chapter; verified live with 4 Remotion + 1 Manim) with independent FFmpeg audit (`1920x1080 @ 60/1 fps`, `bt709`, `0 blackdetect`, `0 silencedetect`, `-14.0 ± 0.5 LUFS`, peak `<= -1.5 dBFS`, monotonic `mov_text`, Gate A + 2-frame `vision_critic` APPROVE).
