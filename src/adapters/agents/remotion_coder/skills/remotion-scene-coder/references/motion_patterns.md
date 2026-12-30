# Remotion Motion Patterns, Multi-Aspect Rules & Repair Recipes

## 1. Beat Archetype Mapping

| Narrative Role | Preferred Component | Motion Cue Strategy |
| :--- | :--- | :--- |
| Opening hook (Beat 1) | `HeroCallout` (omit `StageFrame header`) | Spring entrance on mount; pass distinct `badge`, `title`, `subtitle` keys. |
| Pipeline / sequence | `FlowDiagram` (pass `direction={props.direction}`) | `cueFrames` via `wordFrameInBeat` for each node index; `edges` link adjacent IDs. |
| Before vs after / trade-off | `ComparisonSplit` | Consumes `BeatDurationContext` to shift focus left->right at ~48%; omit `leftTone`/`rightTone` (staying `"neutral"`) for peer option comparisons (A vs B), and set `"warning"`/`"negative"`/`"positive"` ONLY for genuine problem-vs-fix contrasts. |
| Feature or concept grid | `FeatureGrid` | Per-card `cueFrames` spotlighting one card at a time across the beat window. |
| Code walkthrough | `CodeWindow` (pass `codeFontFamily={props.codeFontFamily}`) | `highlightRanges={[[1, 2], [3, 4]]}` (omit `cueFrames` to auto-advance via `BeatDurationContext`). |
| Browser / CLI / code diff (even if archetype is `cards`/`code`) | `MockupFrame` (`variant="browser" \| "terminal" \| "diff"`) | Crisp vector chrome (`title={t(...)}`, `lines={[t(...), ...]}`) with `BeatDurationContext` progressive reveal (`+`/`-` diff prefixes). |
| Quantitative comparison | `MetricBars` | Per-bar `cueFrames` triggering spring width growth; final bar highlights emerald. |

## 2. Beat-Local Cue Timing Inside `<Sequence>`

Inside `<Sequence from={b.from} durationInFrames={b.durationInFrames}>`, `useCurrentFrame()` resets to `0`. Always pass **beat-local** frames into `cueFrames` and pass `beatDurationInFrames={b.durationInFrames}` to `<StageFrame>` (`clock.beatWindow("<beat_id>")` automatically adds FPS-scaled crossfade overlap on Beats `1..N-1` and `0` on final Beat `N`):

```tsx
const b2 = clock.beatWindow("b2_flow");
// Omit cueFrames on FlowDiagram/FeatureGrid to auto-distribute via BeatDurationContext,
// or compute beat-local cues from spoken words:
const cue0 = 0;
const cue1 = Math.max(12, clock.wordFrameInBeat("b2_flow", "next"));
const cue2 = Math.max(cue1 + 12, Math.round(b2.durationInFrames * 0.6));
```

Avoid global `clock.wordFrame(...)` inside `<Sequence>` `cueFrames` because late beats would wait past the end of the sequence or appear already finished. Keep `ComparisonSplit` second-column cues tightly staggered (`<= Math.round(props.fps * 0.6)`), never write `Math.sin` / `Math.cos` ambient wobble, and use `clock.progressAtFrame(frame)` computed **outside** `<Sequence>` for the monotonic `<StageFrame progress={progress}>` bar.

## 2.5 Motion Grammar v2 Presets & Calibrated Energy Tiers (Optional Props & Smart Defaults)

- **`StageFrame` `energyTier`:** `"calm_editorial"` (`60/14/1`), `"cinematic_dramatic"` (`170/26/1`, default `16:9`), `"punchy_explainer"` (`300/30/1`, default `9:16`).
- **`StageFrame` `cameraMove` (VARY per beat — `>= 2` distinct presets required on `>= 3`-beat scenes):** `"depth_zoom_push"` (default Beat 1, capped `0.92..1.08`), `"spatial_pan_left"` (default Beats `2..N`), `"spatial_pan_right"`, `"isometric_hud_tilt"` / `"isometric_tilt_3d"` (capped `rotateX 6->2`, `rotateY -8->-2`), `"parallax_drift"`, `"whip_slide_transition"` (`250ms` viewport-relative slide), `"directional_curtain_wipe"` (`600ms` inset wipe).
- **`StageFrame` `atmosphere` (VARY per beat — `>= 2` distinct presets required on `>= 3`-beat scenes, pairing playbook `atmosphere` + `alt_atmosphere`):** `"editorial_paper_grain"` (default `EDITORIAL_LIGHT`), `"radial_spotlight_sweep"` (`3.6s` continuous looping radial sweep), `"architectural_parallax_grid"` / `"circuit_grid_parallax"`, `"drifting_bokeh_particles"` / `"glass_bokeh_particles"` (default `STUDIO_DARK`).
- **Component `spotlightStyle` & `choreography` (`>= 1` named `choreography` required on every `>= 3`-beat `9:16` or `16:9` scene):** `"bracket_lock_on"` / `"luminous_bracket_lock_on"` (default `STUDIO_DARK`), `"glow"` (default `EDITORIAL_LIGHT`), `"staggered_spring_cascade"` / `"spring_cascade"` (`150/22/1`, `75ms`), `"focus_dimming_spotlight"` (`0.72` inactive opacity + `saturate(0.7)`, zero blur), `"clip_path_mask_reveal"` / `"clip_mask_wipe"`, `"packet_pulse_flow"`, and `MetricBars` `animateNumbers={true}` (`numeric_counter_rollup` / `metric_roll_up`). Runtime kit exports remain strictly locked at 16.

## 3. Dual-Aspect (`16:9` / `9:16`) & RTL Rules

- **Safe Margins:** Always wrap every beat inside `<StageFrame>` — it automatically insets the progress bar and CC-BY-4.0 footer above Shorts bottom UI chrome in `PORTRAIT_9X16` and inside Gate A's 4% border margin in `LANDSCAPE_16X9`.
- **Portrait Stacking:** Keep labels concise in `PORTRAIT_9X16` (`9:16` renders `FeatureGrid` as 1 column, `ComparisonSplit` stacked, and `FlowDiagram` vertical with downward arrows).
- **RTL Support (`ar-*`):** Always pass `direction={props.direction}` to both `<StageFrame>` and `<FlowDiagram>` so text alignment, header accent bar margin, and landscape arrows flip cleanly. Never override `dir` on `CodeWindow` — it stays isolated LTR.
- **No Media Elements:** Keep `Audio`, `Video`, `OffthreadVideo`, `Img`, and `IFrame` out of TSX. FFmpeg muxes narration WAV, ambient BGM, and `.srt` captions after rendering.

## 4. Diagnostic -> Fix Repair Table

| Linter / Guard Diagnostic | Direct Fix |
| :--- | :--- |
| `Disallowed import` / `re-export` | Import only from `'react'`, `'remotion'`, or `'./kit'`. |
| `Namespace import from 'remotion'` | Replace `import * as R from 'remotion'` with explicit named imports. |
| `Forbidden Remotion media import` | Remove `Audio`/`IFrame`/`Img`/`OffthreadVideo`/`Video`. |
| `Unknown kit export` | Check section 1 of `references/kit_components.md` (16 valid names). |
| `Scene must export GeneratedScene` | Export `export const GeneratedScene: React.FC<SceneInputProps> = ...`. |
| `Bad key '...'` | Replace with an exact key from prompt `string_keys` (never a `beat_id`). |
| `Hardcoded UI string` / `Hardcoded JSX text` | Replace prose literal with `t('<key>')` (including inside `cards`/`nodes`/`bars`). |
| `Duplicate header-vs-body text` | Use an unused header key from that beat, or omit the optional `header` prop on `<StageFrame>` when every beat key appears in the body. |
| `Icon prop '...' expects a plain LucideIconName string` | Pass plain strings (`icon="cpu"`, `leftIcon="alert"`, `icon: "layers"`) — NEVER `<LucideGlyph ... />`. |
| `Unknown Lucide icon` | Use one of `alert`, `arrow_right`, `check`, `clock`, `code`, `cpu`, `database`, `layers`. |
| `Static Remotion scene detected` | Wrap beats in `<Sequence>` + `<StageFrame>` and a kit component or `spring`/`interpolate`. |
| `Trigonometric wobble Math.sin/Math.cos` | Replace `Math.sin`/`Math.cos` with `spring()` or `interpolate()`. |
| `Clustered literal cueFrames` | Compute `cueFrames` via `clock.wordFrameInBeat(...)` or omit `cueFrames` on `FlowDiagram`/`FeatureGrid` to auto-distribute. |
| `<StageFrame> inside <Sequence> is missing beatDurationInFrames` | Pass `beatDurationInFrames={b.durationInFrames}` matching `<Sequence durationInFrames={...}>`. |
| `Remotion API '...' must be imported from 'remotion'` | Move `useCurrentFrame`/`Sequence`/`spring`/`interpolate` into `import { ... } from 'remotion';` (never `'react'`). |
