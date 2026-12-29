---
name: manim-scene-coder
description: Clean-room Manim CE v0.20+ kit conventions, CameraStage living-beat motion choreography, BeatClock timing, palettes, and keyword-only signatures.
---

# Manim Scene Coder Skill

## Core Authoring Checklist
- Consult `references/live_kit_signatures.md` (exact signatures), `references/animation_patterns.md` (7 archetypes), `references/spatial_composition.md` (6 layout templates, framed components, opacity hierarchy), and `references/repair_recipes.md` (diagnostic -> fix table).
- Subclass `Scene` or `MovingCameraScene` ONLY. Raw `ThreeDScene`, `MultiCamera`, and freehand `always_redraw` lambdas are strictly forbidden; all camera and motion synchronization lives inside `CameraStage` and `lucidia_manim_kit`.
- Unpack `layout, clock, strings, font = load_scene_workspace(aspect=...)` once inside `construct(self)`.
- Prefer `stage = CameraStage(self, layout=layout, font_profile=font, attribution_text=..., total_duration=clock.total_duration, palette=EDITORIAL_LIGHT)` (or `STUDIO_DARK` / `BeatStage`) so CC-BY-4.0 attribution and progress chrome stay pinned (never also call `attribution_footer(...)`). `CameraStage.present(...)` progressively animates `architecture_dag(...)`, `feature_cards(...)`, `barrier_split(...)`, `mini_bar_chart(...)`, and multi-part `Group(...)` containers (pass `cue_times=[...]` to sync to `word_timings`). Clear beats via `stage.present(...)` or `stage.morph_beat(...)` — NEVER call `stage.clear_beat()` at the end of `construct()`.
- **Continuous Living Beat Motion:** Multi-beat scenes (`>= 2` beats) MUST sustain paced motion across the full `beat_spans` window using `word_timings` (`clock.at(...)` or `resolve_cue_times(...)`) — never animate only in the first 1.0s and hold dead static:
  - `stage.animate_flow(dag, cue_times=...)`: glide glowing packets along `architecture_dag` edges while pulsing active nodes.
  - `stage.highlight_code_lines(card, line_ranges, cue_times=...)`: glide a translucent highlight bar across `code_card` lines.
  - `stage.spotlight_sequence(items, cue_times=...)`: keep all cards/zones visible while dimming siblings (`0.28`) and popping each active item.
  - `stage.step_reveal(items, cue_times, ...)` and `stage.focus_zoom(target)` for cue-synced steps and `MovingCameraScene` focus zooms.
  - `stage.morph_beat(outgoing, incoming, header=...)` for smooth beat transitions and `stage.dock_and_zoom(primary, detail)` for split-zone context.
  - `stage.reveal_vdict_part(vdict, "key")` (or `Create(vdict["part"])`) for `VDict` sub-parts.
- **Engaging Hooks, Headers & Visual Density (~60–75%):** Open Beat 1 (`b1_intro_hook`) with a rich anchored composition (headline/`markup_highlight` + `lucide_icon` + safe non-overlapping `callout_pointer(direction="down"|"right")` with a distinct key, or `focus_zoom`) rather than bare text on empty space. For EVERY non-hook beat (`Beat 2..N`), pass `header=strings.get("<key>")` and wrap content inside a framed kit component (`feature_cards`, `barrier_split`, `mini_bar_chart`, `architecture_dag`, `code_card`, `dim_and_reveal_tex`, or `RoundedRectangle` card) — never bare unstyled text stacks or tiny unlabelled floating icons on huge whitespace.
- **Strict Label & Timing Hygiene:** Fetch runtime text via `strings.get("<key>")` using exact `string_keys` from the blueprint (never pass a `beat_id` to `strings.get(...)`, never invent extra keys, never hardcode prose, never pass a string to `clock.spend(...)`). Use distinct `string_keys` for `header=...` vs body labels AND distinct `string_keys` per beat (zero header-vs-body duplication and zero cross-beat string recycling).
- Synchronize beats with `stage.hold_until(clock.beat_end("<beat_id>"))` for Beats `1..N-1` and `stage.hold_until(clock.total_duration)` for the final beat. Inspect the prompt's `"strings"` map (`{key: {"text", "length"}}`) and `"word_timings"` (`[{"word", "start", "end"}]`) to size typography cleanly and schedule cues accurately.
- Use `resolve_palette(EDITORIAL_LIGHT)` or `resolve_palette(STUDIO_DARK)`, `ORIGIN` instead of `layout.center`, `feature_cards(..., cols=2)` (or `cols=1` in 9:16), `callout_pointer(...)`, `markup_highlight(...)`, and `lucide_icon(...)` (never emojis).

## Animation, Size & Verification
- Use `Group(...)` for mixed containers and animate builders (`Group`, `code_card`, `architecture_dag`, `feature_cards`, `barrier_split`, `mini_bar_chart`, `callout_pointer`, `dim_and_reveal_tex`, `attribution_footer`) exclusively via `FadeIn(...)`, `FadeOut(...)`, `stage.present(...)`, `stage.morph_beat(...)`, or `stage.step_reveal(...)` — NEVER pass them to `Create(...)` or `Write(...)` (indexed `vdict["part"]` is allowed).
- Never pass unguarded empty splats `self.play(*anims)` or `self.play(run_time=...)` with zero animations, and keep `construct(self)` modular via concise per-beat helpers.
- Reply with exactly one fenced ```python block containing the complete script; never call `escalate_to_human` when `numbered_prior_source`, `prior_source`, or `repair_feedback` is present.

## Canonical Scene Skeleton (Never Redefine `load_scene_workspace`)
```python
from manim import DOWN, Group, MovingCameraScene
from lucidia_manim_kit import (
    CameraStage,
    EDITORIAL_LIGHT,
    architecture_dag,
    barrier_split,
    dim_and_reveal_tex,
    load_scene_workspace,
    markup_highlight,
)


class TopicExplainer(MovingCameraScene):
    def construct(self) -> None:
        layout, clock, strings, font = load_scene_workspace(aspect="LANDSCAPE_16X9")
        stage = CameraStage(
            self,
            layout=layout,
            font_profile=font,
            palette=EDITORIAL_LIGHT,
            attribution_text="Source: Example",
            total_duration=clock.total_duration,
        )
        hero = Group(
            markup_highlight(strings.get("k1"), layout=layout, font_profile=font),
            markup_highlight(strings.get("k2"), layout=layout, font_profile=font),
        ).arrange(DOWN, buff=0.35)
        stage.present_with_media(hero, "b1_intro_hook", mode="backdrop")
        stage.focus_zoom(hero, scale_factor=0.92, duration=1.2, restore=True)
        stage.hold_until(clock.beat_end("b1_intro_hook"))
        dag = architecture_dag(
            [strings.get("k4"), strings.get("k5")], layout=layout, font_profile=font
        )
        stage.present_with_media(dag, "b2_core", mode="split_right", header=strings.get("k3"))
        stage.animate_flow(dag, end_time=clock.beat_end("b2_core"))
        stage.hold_until(clock.total_duration)
```
