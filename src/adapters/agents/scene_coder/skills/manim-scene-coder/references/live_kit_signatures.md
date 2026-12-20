# `lucidia_manim_kit` Live Public Signatures

Authoritative keyword and positional signatures matching `lucidia_manim_kit.__all__`.

## Palette Presets

- `EDITORIAL_LIGHT`: Warm light-mode `LucidiaPalette` (`#FAF7F2` paper backdrop, `#1E293B` ink, `#FFFFFF`/`#F3EFE6` card surfaces, `#2563EB` cobalt primary accent, `code_formatter_style="monokai"`).
- `STUDIO_DARK`: Dark-slate `LucidiaPalette` (`#0B1120` backdrop, `#0F172A`/`#1E293B` surfaces, `#F8FAFC` text, `#38BDF8` cyan primary accent, `code_formatter_style="monokai"`).

### `BeatClock`

Tracks beat cursor timing and enforces total audio duration budgets.

```python
BeatClock(alignment: 'AlignmentTrack') -> 'None'
```

Methods: `beat_start(beat_id: str) -> float`, `beat_end(beat_id: str) -> float`, `spend_beat(beat_id: str) -> float`, `spend_remaining() -> float`, `spend(target_time: float) -> float`, `remaining() -> float`, `at(word: str, occurrence: int = 1) -> float`.

### `BeatStage`

Manages persistent footer/progress chrome, automatic beat clearing, and continuous beat motion.

```python
BeatStage(scene: 'Any', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', attribution_text: 'str' = '', total_duration: 'float | None' = None, accent_color: 'str' = '#38BDF8', palette: 'LucidiaPalette | str | None' = None) -> 'None'
```

Methods: `present(content, *, header=None, enter_time=0.4)`, `hold(duration, *, total_duration=None)`, `hold_until(target_time)`, `spotlight(target, *, duration=0.8, scale_factor=1.04)`, `clear_beat(*, fade_time=0.22)`, `capture_snapshot()`.

### `CameraStage`

Extends `BeatStage` with `MovingCameraScene` focus zooms, camera-pinned HUD, word-synced reveals, split-zone docking, and `VDict` sub-part animations.

```python
CameraStage(scene: 'Any', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', attribution_text: 'str' = '', total_duration: 'float | None' = None, accent_color: 'str' = '#38BDF8', palette: 'LucidiaPalette | str | None' = None) -> 'None'
```

Methods: `present(content, *, header=None, enter_time=0.4, cue_times=None, progressive=True)`, `focus_zoom(target, *, scale_factor=0.65, duration=0.8, hold_duration=0.0, restore=True)`, `step_reveal(items, cue_times, *, reveal_style='fade', run_time=0.35)`, `dock_and_zoom(primary, detail, *, dock_side='left', dock_scale=0.55, enter_time=0.45)`, `reveal_vdict_part(vdict, key, *, anim='create', run_time=0.4)`, plus all `BeatStage` methods.

### `CanvasLayout`

Defines safe margins and normalized pixel/frame dimensions for `16:9` or `9:16`.

```python
CanvasLayout(aspect_profile: 'AspectProfile', pixel_width: 'int', pixel_height: 'int', frame_width: 'float', frame_height: 'float', safe_margin: 'float' = 0.04) -> None
```

### `LocaleStringTable`

Provides safe dictionary lookup (`strings.get(key)`) for localized UI strings.

```python
LocaleStringTable(locale: 'str', strings: 'Mapping[str, str]') -> 'None'
```

### `LucidiaPalette`

Immutable visual theme token bundle for Lucidia editorial light and dark studio presets.

```python
LucidiaPalette(name: 'str', background: 'str', surface: 'str', surface_alt: 'str', border: 'str', text_primary: 'str', text_secondary: 'str', accent_primary: 'str', accent_secondary: 'str', accent_positive: 'str', accent_warning: 'str', code_formatter_style: 'str', footer_bg: 'str', footer_text: 'str') -> None
```

### `architecture_dag`

Builds a clean-room Manim `Group` node-and-edge diagram within safe canvas bounds.

```python
architecture_dag(nodes: 'Sequence[tuple[str, str]]', edges: 'Sequence[tuple[str, str]]', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `attribution_footer`

Builds the persistent CC-BY-4.0 bottom attribution overlay for rendered frames.

```python
attribution_footer(attribution_text: 'str', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', font_size: 'float' = 18.0, palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `callout_pointer`

Builds a CAD-style auto-scaling callout pill and edge-anchored arrow clamped to `CanvasLayout`.

```python
callout_pointer(target: 'Any', label: 'str', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', direction: "Literal['up', 'down', 'left', 'right']" = 'up', buff: 'float' = 0.45, palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `code_card`

Renders a dark syntax-styled code panel bounded to `max_width_ratio` of canvas width.

```python
code_card(code: 'str', *, layout: 'CanvasLayout', language: 'str' = 'python', font_profile: 'LocaleFontProfile | None' = None, max_width_ratio: 'float' = 0.92, palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `dim_and_reveal_tex`

Highlights `active_index` in a formula sequence while dimming surrounding equations.

```python
dim_and_reveal_tex(tex_lines: 'Sequence[str]', *, active_index: 'int' = 0, layout: 'CanvasLayout', dim_opacity: 'float' = 0.3) -> 'Any'
```

### `feature_cards`

Arranges comparison or pillar cards in a 2D grid (`cols`) cleanly inside safe canvas bounds.

```python
feature_cards(cards: 'Sequence[tuple[str, str]]', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', accent_color: 'str' = '#38BDF8', cols: 'int | None' = None, palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `load_scene_workspace`

Loads `(layout, clock, strings, font_profile)` from the active render workspace directory.

```python
load_scene_workspace(locale: 'str | None' = None, aspect: 'str' = 'LANDSCAPE_16X9', *, work_dir: 'Path | str | None' = None) -> 'tuple[CanvasLayout, BeatClock, LocaleStringTable, LocaleFontProfile]'
```

### `lucide_icon`

Builds a clean-room MIT-style Lucide vector icon mobject (`cpu`, `database`, `arrow_right`, `check`, `alert`, `clock`, `layers`, `code`).

```python
lucide_icon(name: 'str', *, color: 'str' = '#38BDF8', size: 'float' = 0.36) -> 'Any'
```

### `markup_highlight`

Renders palette-aware `MarkupText` with inline `<span foreground="...">` highlights bounded inside `CanvasLayout`.

```python
markup_highlight(markup_text: 'str', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', font_size: 'float' = 30.0, max_width_ratio: 'float' = 0.92, palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `resolve_palette`

Resolves a `LucidiaPalette` preset (`EDITORIAL_LIGHT` or `STUDIO_DARK`) from a palette object or name.

```python
resolve_palette(palette: 'LucidiaPalette | str | None' = None) -> 'LucidiaPalette'
```

### `safe_text`

Constructs locale-aware, word-wrapped Manim text fitting inside safe canvas bounds.

```python
safe_text(text: 'str', *, layout: 'CanvasLayout', font_profile: 'LocaleFontProfile', font_size: 'float' = 32.0, max_width_ratio: 'float' = 1.0, wrap_chars: 'int | None' = None, color: 'str | None' = None, palette: 'LucidiaPalette | str | None' = None) -> 'Any'
```

### `srt_from_alignment`

Formats an `AlignmentTrack` into punctuation- and character-bounded `.srt` subtitle cues.

```python
srt_from_alignment(alignment: 'AlignmentTrack', *, words_per_cue: 'int' = 7, max_chars_per_cue: 'int' = 56) -> 'str'
```

### `wrap_localized_text`

Wraps LTR or RTL prose cleanly to `max_chars` without splitting Arabic/Latin words.

```python
wrap_localized_text(text: 'str', max_chars: 'int', *, direction: "Literal['LTR', 'RTL']" = 'LTR') -> 'str'
```
