---
name: manim-scene-coder
description: Clean-room Manim CE v0.20+ kit conventions, BeatClock timing, VMobject vs Group animation rules, and keyword-only signatures.
---

# Manim Scene Coder Skill

## Core Authoring Checklist
- Consult `references/live_kit_signatures.md` before calling any `lucidia_manim_kit` helper so keyword-only parameters match verbatim.
- Unpack `layout, clock, strings, font = load_scene_workspace(aspect=...)` once inside `construct(self)`.
- Add `attribution_footer(...)` immediately so CC-BY-4.0 attribution stays visible across all sampled Gate A/B frames.

## Animation, Size & Verification
- Use `Group(...)` cleanly for layout grouping and animate containers exclusively with `FadeIn(...)` or `FadeOut(...)` — NEVER pass containers or kit outputs (`Group`, `code_card`, `architecture_dag`, `dim_and_reveal_tex`) to `Create(...)` or `Write(...)`.
- Never pass unguarded empty splats `self.play(*anims)` or `self.play(run_time=...)` with zero animations, and keep `construct(self)` compact (`<= 120` lines).
- Reply with exactly one fenced ```python block containing the complete script; the harness verifies static guards and linter rules automatically and reports any issues on retry.
