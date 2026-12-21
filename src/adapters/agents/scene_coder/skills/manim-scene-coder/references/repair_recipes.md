# Scene Repair Recipes

Quick diagnostic-to-fix lookup table for static lint, Manim CE `v0.20+`, Gate A, and Gate B findings.

| Diagnostic / Failure Pattern | 1-Line Fix |
| :--- | :--- |
| `Beat N omits header=strings.get(...)` | Pass `header=strings.get("<beat_title_key>")` on every `stage.present(...)` / `stage.morph_beat(...)` for Beats `2..N`. |
| `Beat N renders bare unstyled text` | Wrap content inside `barrier_split`, `feature_cards`, `architecture_dag`, `code_card`, `mini_bar_chart`, `dim_and_reveal_tex`, or a `RoundedRectangle` card. |
| `Beat 1 callout_pointer duplicates ...` | Give `callout_pointer` a distinct short annotation key or remove the redundant callout. |
| `Beat 1 callout_pointer defaults to direction='up'` | Pass `direction="down"` or `direction="right"` (or point to the outer hero `Group`) so the pill never overlaps the icon above `headline`. |
| `Dead static hold on Beat(s) ...` | Add per-beat motion (`animate_flow`, `spotlight_sequence`, `highlight_code_lines`, `step_reveal`, `focus_zoom`, `dock_and_zoom`, or `cue_times=...`) before `stage.hold_until(...)`. |
| `Unknown Lucide icon ...` | Replace with one of the supported names listed in the error (`alert`, `arrow_right`, `check`, `clock`, `code`, `cpu`, `database`, `layers`). |
| `Create(Group(...))` / `Write(Group(...))` TypeError | Use `FadeIn(...)`, `stage.present(...)`, or `stage.step_reveal(...)` on composite groups; reserve `Create`/`Write` for single VMobjects or `vdict["part"]`. |
| `step_reveal items (X) != cue_times (Y)` | Pass exactly one monotonic cue timestamp per item (or use `resolve_cue_times(len(items), beat_span=...)`). |
| `Do NOT call .get_node()` / `.get_edge_center()` | Use `stage.animate_flow(dag, cue_times=...)`, `stage.focus_zoom(dag)`, or `callout_pointer(dag, ...)` directly. |
| `Recycled text` / `Duplicate header-vs-body` | Assign a unique `string_keys` entry to each beat's header and body slot; never reuse Beat 1 keys in later beats. |
| `barrier_split left_title/right_title` repeats item | Assign distinct `string_keys` to each side's title and bullet items so no card repeats its own header as body copy. |
| `attribution_text` `'function' object` crash | Pass the exact prompt JSON `"attribution_footer"` string literal, never the imported `attribution_footer` function object. |
| Border clipping or overlap in Gate A/B | Reduce `font_size` / `wrap_chars`, switch `feature_cards` to `cols=1` in `9:16`, or use `buff >= 0.24` inside `Group(...).arrange(...)`. |
