---
name: manim-scene-coder
description: Clean-room Manim CE v0.20+ kit conventions, CameraStage motion choreography, BeatClock timing, palettes, and keyword-only signatures.
---

# Manim Scene Coder Skill

## Core Authoring Checklist
- Consult `references/live_kit_signatures.md` before calling any `lucidia_manim_kit` helper so keyword-only parameters match verbatim.
- Subclass `Scene` or `MovingCameraScene` ONLY. Raw `ThreeDScene`, `MultiCamera`, and freehand `always_redraw` lambdas are strictly forbidden; all camera and sync math lives inside `CameraStage`.
- Unpack `layout, clock, strings, font = load_scene_workspace(aspect=...)` once inside `construct(self)`.
- Prefer `stage = CameraStage(self, layout=layout, font_profile=font, attribution_text=..., total_duration=clock.total_duration, palette=EDITORIAL_LIGHT)` (or `STUDIO_DARK` / `BeatStage`) so CC-BY-4.0 attribution and monotonic progress chrome stay pinned (never also call `attribution_footer(...)`). Clear prior beats strictly via `stage.present(...)` — NEVER call `stage.clear_beat()` at the end of `construct()`.
- Use `CameraStage` helpers for cinematic pacing: `stage.focus_zoom(target)` for smooth `MovingCameraScene` focus zooms, `stage.step_reveal(items, cue_times)` synced to `word_timings` / `clock.at(...)`, `stage.dock_and_zoom(primary, detail)` for split-zone layouts, and `stage.reveal_vdict_part(vdict, "key")` (or `Create(vdict["part"])`) for `VDict` sub-parts.
- Synchronize beat pacing deterministically with `stage.hold_until(clock.beat_end("<beat_id>"))` for Beats `1..N-1` and `stage.hold_until(clock.total_duration)` for the final beat so `present`/`clear_beat` fades are deducted automatically. Use `"word_timings"` (`[{"word", "start", "end"}]`) and `"beat_spans"` from the prompt to align mid-beat cues cleanly instead of guessing word timings.
- Inspect the prompt's `"strings"` map (`{key: {"text", "length"}}`) to size cards, typography, and wrapping cleanly while always fetching runtime text via `strings.get("<key>")`.
- Use `feature_cards([(title_str, body_str), ...], layout=layout, font_profile=font, cols=2, palette=...)` for 2D card grids (with distinct title/body keys), `architecture_dag(...)` with plain `str` 2-tuples, `callout_pointer(target, strings.get("<key>"), layout=layout, font_profile=font, palette=...)` for auto-scaled edge callouts, `markup_highlight(...)` for inline `<span foreground="...">` highlights, and `lucide_icon(...)` for clean-room vector icons (never emojis).
- Resolve palettes with `resolve_palette(EDITORIAL_LIGHT)` or `resolve_palette(STUDIO_DARK)`; use `ORIGIN` instead of `layout.center`, pass an exact key from `string_keys` (`beat.string_keys`) to every `strings.get("<key>")` and `stage.present(..., header=strings.get("<key>"))` — NEVER pass a `beat_id` to `strings.get(...)` and NEVER invent extra keys from `visual_intent` prose, never hardcode prose strings, and never pass a string to `clock.spend(...)`.

## Animation, Size & Verification
- Use `Group(...)` cleanly for layout grouping and animate containers exclusively with `FadeIn(...)`, `FadeOut(...)`, `stage.present(...)`, or `stage.step_reveal(...)` — NEVER pass containers or kit outputs (`Group`, `code_card`, `architecture_dag`, `feature_cards`, `callout_pointer`, `dim_and_reveal_tex`, `attribution_footer`) to `Create(...)` or `Write(...)` (indexed `vdict["part"]` is allowed).
- Never pass unguarded empty splats `self.play(*anims)` or `self.play(run_time=...)` with zero animations, and keep `construct(self)` focused and modular via concise helper methods.
- Reply with exactly one fenced ```python block containing the complete script; the harness verifies static guards and linter rules automatically and reports any issues on retry.
