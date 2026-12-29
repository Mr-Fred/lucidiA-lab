# Spatial Composition & Layout Templates

Clean-room editorial layout templates for `lucidia_manim_kit` (`CameraStage` + `CanvasLayout`).

## 1. Six Standard Layout Templates

1. **Hero Hook (Beat 1 — `b1_intro_hook`):**
   - Stack `lucide_icon` + headline (`markup_highlight` or bold `safe_text`) + concise subtitle inside a centered `Group(...).arrange(DOWN, buff=0.28)`.
   - **Callout Safety:** Never attach a default `direction="up"` `callout_pointer` to a headline sitting below a `lucide_icon` (it collides with the icon!). Use `direction="down"` or `"right"` with a **distinct** annotation key — never duplicate the headline key.
2. **Horizontal Pipeline (`dag`):**
   - Build 3–5 labeled nodes with `architecture_dag(..., layout=layout, font_profile=font, palette=pal)` framed under `header=strings.get("<key>")`. Animate edge flow with `stage.animate_flow(...)`.
3. **Split Boundary (`comparison`):**
   - Build two framed contrasting panels separated by a vertical divider via `barrier_split(..., left_icon=..., right_icon=..., layout=layout, font_profile=font, palette=pal)`. Drive attention with `stage.spotlight_sequence(...)`.
   - In `9:16` portrait, `barrier_split(...)` automatically stacks top-to-bottom with a horizontal divider and `dock_and_zoom(...)` automatically docks top/bottom to preserve full-width mobile legibility.
4. **2×2 Card Grid (`cards`):**
   - Use `feature_cards(..., cols=2)` in `16:9` (`cols=1` in `9:16`) framed under `header=strings.get("<key>")`. Reveal progressively via `cue_times=...` or spotlight sequentially.
5. **Annotated Code (`code`):**
   - Render `code_card(...)` with syntax highlighting, step a translucent bar via `stage.highlight_code_lines(...)`, and place an exterior `callout_pointer(...)` on an open side.
6. **Metric / Step Chart (`timeline`, `equation`):**
   - Use `mini_bar_chart(...)` for growing quantitative comparisons or `dim_and_reveal_tex(...)` for step-by-step derivations framed under a beat header.

## 2. Mandatory Framed Components & Headers (Beats `2..N`)

- **Every non-hook beat (`Beat 2..N`) MUST pass `header=strings.get("<key>")`** to `stage.present(...)` or `stage.morph_beat(...)`.
- **Never render bare floating text stacks** (`Group(safe_text(...), safe_text(...)).arrange(DOWN)` without a card/diagram frame). Always wrap beat content inside `barrier_split`, `feature_cards`, `architecture_dag`, `code_card`, `mini_bar_chart`, `dim_and_reveal_tex`, or a `RoundedRectangle` card.

## 3. Three-Tier Opacity Hierarchy

- **Active Focus (`1.0`):** Current node, card, comparison side, or highlighted code band.
- **Secondary Context (`0.35`):** Inactive sibling cards or muted steps kept visible for orientation.
- **Ambient Backdrop (`0.15`):** Subtle decorative borders or deep background reference marks.

## 4. When NOT to Animate

- Do **not** wiggle, bounce, or zoom every single word — keep motion purposeful and tied to spoken anchor words.
- Leave persistent chrome (top beat header, bottom progress bar, CC-BY attribution pill) calm and steady.
- Pause briefly (`0.3–0.6s`) after major reveals so viewers finish reading before the camera or spotlight moves.

## 5. Closing Beat Vitality

- Pair the final beat (`Beat N`) with a subtle finishing accent — such as `stage.focus_zoom(...)`, `stage.spotlight_sequence(...)`, or an exterior `callout_pointer(...)` reveal on a distinct takeaway key — rather than holding motionless after entry.

## 6. Native Track B Media Framing (`ImageMobject`)

- **Beat 1 Full-Frame Backdrop:** `stage.present_with_media(hero_group, "b1_intro_hook", mode="backdrop")` mounts `media_backdrop_layer` behind your Beat 1 hook with a palette-matched scrim (falls back cleanly to `stage.present(...)` if no image is staged).
- **Beat 2+ Split-Stage Media Card:** `stage.present_with_media(primary_mobject, "<beat_id>", mode="split_right", header=strings.get("<hdr>"))` places equations, DAGs, or plots cleanly beside a framed `framed_media_card` (`width_ratio=0.40`, subtle Ken Burns drift) instead of legacy FFmpeg PiP.
