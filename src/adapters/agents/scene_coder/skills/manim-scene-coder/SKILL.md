---
name: manim-scene-coder
description: Clean-room Manim CE v0.20+ kit conventions, BeatClock timing, VMobject vs Group animation rules, and keyword-only signatures.
---

# Manim Scene Coder Skill

## Core Authoring Checklist
- Consult `references/live_kit_signatures.md` before calling any `lucidia_manim_kit` helper so keyword-only parameters match verbatim.
- Unpack `layout, clock, strings, font = load_scene_workspace(aspect=...)` once inside `construct(self)`.
- Prefer `stage = BeatStage(self, layout=layout, font_profile=font, attribution_text=..., total_duration=clock.total_duration)` so CC-BY-4.0 attribution stays pinned (never also call `attribution_footer(...)`). Clear prior beats strictly via `stage.present(...)` — NEVER call `stage.clear_beat()` at the end of `construct()`.
- Synchronize beat pacing deterministically with `stage.hold_until(clock.beat_end("<beat_id>"))` for Beats `1..N-1` and `stage.hold_until(clock.total_duration)` (with optional `stage.spotlight(...)`) for the final beat so `present`/`clear_beat` fades are deducted automatically. Use `"word_timings"` (`[{"word", "start", "end"}]`) and `"beat_spans"` from the prompt to align mid-beat cues cleanly instead of guessing word timings.
- Inspect the prompt's `"strings"` map (`{key: {"text", "length"}}`) to size cards, typography, and wrapping cleanly while always fetching runtime text via `strings.get("<key>")`.
- Use `feature_cards([(title_str, body_str), ...], ...)` with distinct title/body keys and `architecture_dag([(id_str, label_str), ...], [(src_id, dst_id), ...], ...)` with plain `str` 2-tuples (never mobjects, ints, or hand-drawn vertical arrows slicing through center nodes); use `ORIGIN` instead of `layout.center`, pass an exact key from `string_keys` (`beat.string_keys`) to every `strings.get("<key>")` and `stage.present(..., header=strings.get("<key>"))` — NEVER pass a `beat_id` to `strings.get(...)` (`beat_id` is ONLY for `clock.beat_end("<beat_id>")`) and NEVER invent extra sub-label keys from `visual_intent` prose, never hardcode prose strings, and never pass a string to `clock.spend(...)`.

## Animation, Size & Verification
- Use `Group(...)` cleanly for layout grouping and animate containers exclusively with `FadeIn(...)`, `FadeOut(...)`, or `stage.present(...)` — NEVER pass containers or kit outputs (`Group`, `code_card`, `architecture_dag`, `feature_cards`, `dim_and_reveal_tex`, `attribution_footer`) to `Create(...)` or `Write(...)`.
- Never pass unguarded empty splats `self.play(*anims)` or `self.play(run_time=...)` with zero animations, and keep `construct(self)` focused and modular via concise helper methods.
- Reply with exactly one fenced ```python block containing the complete script; the harness verifies static guards and linter rules automatically and reports any issues on retry.
