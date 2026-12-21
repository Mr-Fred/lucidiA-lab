# Living Beat Animation Patterns

Topic-agnostic choreography patterns for `lucidia_manim_kit` (`CameraStage` + `MovingCameraScene`).
Every beat must sustain continuous, cue-paced visual storytelling across its full `beat_spans` window instead of animating once in the first 1.0s and holding a dead static frame.

## Global Pacing, Density & Label Discipline

- **Full-Beat Cue Pacing:** Derive cues from `word_timings` (`clock.at("<word>")`) or `resolve_cue_times(len(items), word_timings=..., beat_span=(clock.beat_start(bid), clock.beat_end(bid)))` so motion spans the beat. Never animate only the entry and leave the rest of the beat motionless; end each beat with `stage.hold_until(clock.beat_end(bid))` (or `clock.total_duration` on the final beat).
- **Balanced Safe-Zone Density (~60–75%):** Compose rich, structured multi-part visuals (`Group`, framed cards, DAGs, split panels, bar charts, callout pills) sized cleanly within `CanvasLayout` safe bounds. Avoid tiny unlabelled floating icons sitting on large empty whitespace.
- **Zero Duplicate or Recycled `string_keys`:** Every beat header (`header=strings.get("<title_key>")`) MUST differ from every label in the beat body, and every beat MUST use its own dedicated `string_keys` (never recycle Beat 1 keys or labels into later beats).
- **Kit-Only Motion:** Keep raw `ThreeDScene`, `MultiCamera`, and freehand `always_redraw` lambdas out of scene scripts. Delegate camera and motion choreography to `CameraStage` helpers.

---

## 1. Engaging Hook / Title Intro (`b1_intro_hook`)

Open Beat 1 with an immediate, visually anchored composition—never bare text alone on an empty canvas. Pair a headline card or `markup_highlight`, a `lucide_icon` badge, and a `callout_pointer` or `focus_zoom` opener paced to early `word_timings`.

```python
icon = lucide_icon("layers", color=pal.accent_primary, size=0.44)
headline = markup_highlight(
    strings.get("b1_hook_title"), layout=layout, font_profile=font, palette=pal
)
sub = safe_text(
    strings.get("b1_hook_subtitle"), layout=layout, font_profile=font, font_size=22.0, palette=pal
)
hero = Group(icon, headline, sub).arrange(DOWN, buff=0.28)
stage.present(
    hero, cue_times=[clock.beat_start("b1_intro_hook"), clock.at("topic"), clock.at("why")]
)
note = callout_pointer(
    sub,
    strings.get("b1_hook_callout"),
    layout=layout,
    font_profile=font,
    direction="down",
    palette=pal,
)
self.play(FadeIn(note))
stage.focus_zoom(headline, scale_factor=0.78, duration=0.65, hold_duration=0.4)
stage.hold_until(clock.beat_end("b1_intro_hook"))
```

---

## 2. Pipeline / Feedback Loop (`dag`)

Build node-and-edge pipelines with `architecture_dag`, present the structure progressively, then send glowing packets along edges with `stage.animate_flow` across spoken cues and optionally zoom onto a bottleneck node with `stage.focus_zoom`.

```python
dag = architecture_dag(
    [
        ("node_a", strings.get("b2_node_a")),
        ("node_b", strings.get("b2_node_b")),
        ("node_c", strings.get("b2_node_c")),
    ],
    [("node_a", "node_b"), ("node_b", "node_c")],
    layout=layout,
    font_profile=font,
    palette=pal,
)
stage.present(dag, header=strings.get("b2_title"))
cues = [clock.at("first"), clock.at("next")]
stage.animate_flow(
    dag, cue_times=cues, beat_span=(clock.beat_start("b2_pipeline"), clock.beat_end("b2_pipeline"))
)
stage.focus_zoom(dag[0], scale_factor=0.7, duration=0.65)
stage.hold_until(clock.beat_end("b2_pipeline"))
```

---

## 3. Code Walkthrough (`code`)

Render syntax-highlighted panels with `code_card`, glide a translucent highlight bar down 1-based line ranges via `stage.highlight_code_lines` synced to `cue_times` or `beat_span`, and attach a `callout_pointer` for the key takeaway.

```python
card = code_card(snippet, layout=layout, language="python", font_profile=font, palette=pal)
stage.present(card, header=strings.get("b3_code_title"))
cues = [clock.at("input"), clock.at("process"), clock.at("output")]
stage.highlight_code_lines(
    card, [(1, 2), (3, 5), (6, 7)], cue_times=cues, highlight_color=pal.accent_primary
)
badge = callout_pointer(
    card,
    strings.get("b3_code_note"),
    layout=layout,
    font_profile=font,
    direction="down",
    palette=pal,
)
self.play(FadeIn(badge))
stage.hold_until(clock.beat_end("b3_code"))
```

---

## 4. Multi-Item Comparison / Cards (`cards`)

Arrange 2–4 points in a balanced grid with `feature_cards(..., cols=2)` (use `cols=1` for `9:16` portrait). Reveal progressively with `cue_times=...` or keep every card visible while highlighting each active card via `stage.spotlight_sequence`.

```python
cards = feature_cards(
    [
        (strings.get("b4_card1_label"), strings.get("b4_card1_body")),
        (strings.get("b4_card2_label"), strings.get("b4_card2_body")),
        (strings.get("b4_card3_label"), strings.get("b4_card3_body")),
        (strings.get("b4_card4_label"), strings.get("b4_card4_body")),
    ],
    layout=layout,
    font_profile=font,
    cols=2,
    palette=pal,
)
stage.present(cards, header=strings.get("b4_cards_title"))
stage.spotlight_sequence(
    cards, cue_times=[clock.at("one"), clock.at("two"), clock.at("three"), clock.at("four")]
)
stage.hold_until(clock.beat_end("b4_cards"))
```

---

## 5. Boundary / Isolation Split (`comparison`)

Use `barrier_split` to draw an animated vertical dashed divider separating two labeled zones (`Before` vs `After`, `Left` vs `Right`, `Scope A` vs `Scope B`), then step attention across the two zones using `stage.spotlight_sequence` or `stage.focus_zoom`.

```python
split = barrier_split(
    strings.get("b5_left_title"),
    [strings.get("b5_left_item1"), strings.get("b5_left_item2")],
    strings.get("b5_right_title"),
    [strings.get("b5_right_item1"), strings.get("b5_right_item2")],
    layout=layout,
    font_profile=font,
    left_icon="alert",
    right_icon="check",
    palette=pal,
)
stage.present(split, header=strings.get("b5_split_title"))
stage.spotlight_sequence(split, cue_times=[clock.at("before"), clock.at("after")], dim_opacity=0.3)
stage.hold_until(clock.beat_end("b5_split"))
```

---

## 6. Timeline / Metrics / Equations (`timeline`, `equation`)

Present quantitative comparisons with `mini_bar_chart` (bars grow upward via `GrowFromEdge` while labels fade in cleanly) or step through derivations with `dim_and_reveal_tex` across `word_timings`, adding a `callout_pointer` to highlight the critical step or peak bar.

```python
chart = mini_bar_chart(
    [
        (strings.get("b6_step1_label"), 24.0),
        (strings.get("b6_step2_label"), 58.0),
        (strings.get("b6_step3_label"), 92.0),
    ],
    layout=layout,
    font_profile=font,
    palette=pal,
)
cues = resolve_cue_times(
    3, beat_span=(clock.beat_start("b6_metrics"), clock.beat_end("b6_metrics"))
)
stage.present(chart, header=strings.get("b6_metrics_title"), cue_times=cues)
peak_note = callout_pointer(
    chart,
    strings.get("b6_peak_callout"),
    layout=layout,
    font_profile=font,
    direction="down",
    palette=pal,
)
self.play(FadeIn(peak_note))
stage.hold_until(clock.beat_end("b6_metrics"))
```

---

## 7. Beat Transitions & Split-Zone Context (`morph_beat`, `dock_and_zoom`)

Maintain continuity between related beats instead of hard-resetting the canvas:
- Use `stage.morph_beat(prev_mob, next_mob, header=strings.get("b7_title"))` to transform single VMobjects smoothly or cross-fade composite groups into the next beat while keeping headers and footer clean.
- Use `stage.dock_and_zoom(primary, detail, dock_side="left")` mid-beat to shrink a primary overview to one side and bring in a focused detail panel without overlap.

```python
next_dag = architecture_dag(
    [("stage_x", strings.get("b7_node_x")), ("stage_y", strings.get("b7_node_y"))],
    [("stage_x", "stage_y")],
    layout=layout,
    font_profile=font,
    palette=pal,
)
active = stage.morph_beat(prev_mob, next_dag, header=strings.get("b7_transition_title"))
detail = safe_text(
    strings.get("b7_detail_note"), layout=layout, font_profile=font, font_size=22.0, palette=pal
)
stage.dock_and_zoom(active, detail, dock_side="left")
stage.animate_flow(active, beat_span=(clock.beat_start("b7_outro"), clock.total_duration))
stage.hold_until(clock.total_duration)
```
