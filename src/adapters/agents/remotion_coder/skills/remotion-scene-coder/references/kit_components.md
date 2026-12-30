# `lucidia_remotion_kit` Component & Token Reference

Exact contract synced with `lucidia_remotion_kit/src/kit/{index.ts,tokens.ts,icons.tsx,StageFrame.tsx,components.tsx}`.

## 1. All 16 Runtime Exports from `./kit`

| Export | Kind | Purpose |
| :--- | :--- | :--- |
| `ASPECT_DIMENSIONS` | constant | Canonical pixels: `LANDSCAPE_16X9` (`1920x1080`), `PORTRAIT_9X16` (`1080x1920`). |
| `SAFE_ZONES` | constant | Inset margins keeping visuals clear of player chrome and Shorts UI. |
| `EDITORIAL_LIGHT` | constant | Warm paper light palette (`#FAF7F2` ground, cobalt/amber/emerald accents). |
| `STUDIO_DARK` | constant | Default dark slate palette (`#0B1120` ground, sky/indigo/emerald accents). |
| `resolvePalette` | helper | `(palette?: LucidiaPalette \| string \| null) => LucidiaPalette` |
| `createBeatClock` | helper | `(alignment: AlignmentTrack, fps: number) => BeatClock` |
| `createStringLookup` | helper | `(strings: Readonly<Record<string, string>>) => (key: string) => string` |
| `StageFrame` | component | Safe-zone editorial shell with header, monotonic progress bar, and CC-BY-4.0 footer. |
| `HeroCallout` | component | Centered icon badge, optional pill badge, title, and subtitle with spring zoom. |
| `FlowDiagram` | component | Multi-node flow diagram with connector arrows (`16:9` row, `9:16` column, RTL-mirrored). |
| `ComparisonSplit` | component | Two-column (`16:9`) or stacked (`9:16`) warning vs positive contrast cards. |
| `FeatureGrid` | component | Responsive 2-column (`16:9`) or 1-column (`9:16`) card grid with cue spotlighting. |
| `CodeWindow` | component | Dark monospace code card strictly isolated as `dir="ltr"` with line-range highlight bands. |
| `MetricBars` | component | Animated horizontal bar chart scaled relative to the largest value. |
| `MockupFrame` | component | Crisp vector `browser` / `terminal` / `diff` window chrome with `BeatDurationContext` progressive line reveal. |
| `LucideGlyph` | component | Inline `<svg>` vector glyph (zero remote URLs). |

## 2. `SceneInputProps`, `BeatMediaAsset` & `BeatClock`

```ts
export interface BeatMediaAsset {
  readonly kind: "keyframe" | "broll";
  readonly src: string;
  readonly mode: "pip_card" | "cutaway" | "backdrop";
  readonly kenBurns?: boolean;
  readonly opacity?: number;
}

export interface SceneInputProps {
  readonly sceneId: string;
  readonly locale: string;
  readonly direction: "LTR" | "RTL";
  readonly fontFamily: string;
  readonly codeFontFamily: string;
  readonly aspectProfile: "LANDSCAPE_16X9" | "PORTRAIT_9X16";
  readonly palette: string | LucidiaPalette;
  readonly attributionFooter: string;
  readonly strings: Readonly<Record<string, string>>;
  readonly alignment: AlignmentTrack;
  readonly fps: number;
  readonly mediaAssets?: Readonly<Record<string, BeatMediaAsset>>;
}
```

Import types with `import type { BeatMediaAsset, LucidiaPalette, SceneInputProps } from "./kit";`. Generated TSX MUST NEVER import `Img`, `OffthreadVideo`, `Video`, `Audio`, or `IFrame` from `"remotion"` — `StageFrame` handles all media safely internally.

`BeatClock` methods returned by `createBeatClock(props.alignment, props.fps)`:
- `fps: number` and `totalFrames: number`
- `secToFrame(seconds: number): number`
- `beatWindow(beatId: string, overlapFrames?: number): { readonly from: number; readonly durationInFrames: number }` (defaults to FPS-scaled crossfade overlap on Beats `1..N-1`, `0` on final Beat `N`)
- `wordFrame(word: string, occurrence?: number): number` (NFC-normalized, strips outer punctuation)
- `toLocalFrame(beatId: string, globalFrame: number): number` (clamped relative to `<Sequence>`)
- `wordFrameInBeat(beatId: string, word: string, occurrence?: number): number` (best for `cueFrames`)
- `progressAtFrame(frame: number): number` (monotonic `[0, 1]`)

## 3. Component Prop Signatures

- **`StageFrame`**: `palette`, `aspectProfile`, `direction`, `fontFamily`, `header?`, `progress`, `attributionFooter`, `beatMedia?: BeatMediaAsset` (pass `beatMedia={props.mediaAssets?.["<beat_id>"]}` explicitly on every beat; also auto-resolves from `MediaAssetsContext`), `beatDurationInFrames?: number` (REQUIRED inside `<Sequence>` — pass matching `win.durationInFrames`; also feeds internal `BeatDurationContext`), `isOpeningBeat?: boolean`, `isClosingBeat?: boolean`, `transitionFrames?: number` (default `14`), `hasBottomCaption?: boolean` (default `true`), `cameraMove?: CameraMovePreset` (`"depth_zoom_push"`, `"spatial_pan_left"`, `"spatial_pan_right"`, `"isometric_hud_tilt"`, `"parallax_drift"`, `"whip_slide_transition"`, `"directional_curtain_wipe"`), `atmosphere?: AtmospherePreset` (`"glass_bokeh_particles"`/`"drifting_bokeh_particles"`, `"circuit_grid_parallax"`/`"architectural_parallax_grid"`, `"editorial_paper_grain"`, `"radial_spotlight_sweep"`), `energyTier?: "calm_editorial" | "cinematic_dramatic" | "punchy_explainer"` (defaults to `"punchy_explainer"` on `9:16`, `"cinematic_dramatic"` on `16:9`), `children`.
- **`HeroCallout`**: `palette`, `aspectProfile`, `title`, `subtitle?`, `icon?: LucideIconName` (string, e.g. `"cpu"` — NEVER `<LucideGlyph />`), `badge?`.
- **`FlowDiagram`**: `palette`, `aspectProfile`, `nodes: readonly { id: string; label: string; icon?: LucideIconName }[]`, `edges: readonly (readonly [string, string])[]`, `cueFrames?`, `direction?`, `spotlightStyle?: "glow" | "bracket_lock_on" | "luminous_bracket_lock_on"` (defaults to `"bracket_lock_on"` on `STUDIO_DARK`, `"glow"` on `EDITORIAL_LIGHT`), `choreography?: ChoreographyPreset` (renders animated SVG data-packet pulses along connectors; mirrors cleanly on `RTL`).
- **`ComparisonSplit`**: `palette`, `aspectProfile`, `leftTitle`, `leftItems: readonly string[]`, `rightTitle`, `rightItems: readonly string[]`, `leftIcon?: LucideIconName`, `rightIcon?: LucideIconName`, `leftTone?: "neutral" | "positive" | "warning" | "negative"`, `rightTone?: "neutral" | "positive" | "warning" | "negative"` (both default `"neutral"`; set explicitly only for real bad-vs-good contrasts), `cueFrames?` (auto-transitions left->right spotlight at ~48% via `BeatDurationContext`), `spotlightStyle?: "glow" | "bracket_lock_on" | "luminous_bracket_lock_on"`, `choreography?: ChoreographyPreset`.
- **`FeatureGrid`**: `palette`, `aspectProfile`, `cards: readonly { title: string; body?: string; icon?: LucideIconName }[]`, `cueFrames?`, `spotlightStyle?: "glow" | "bracket_lock_on" | "luminous_bracket_lock_on"`, `choreography?: ChoreographyPreset` (supports `"staggered_spring_cascade"`, `"focus_dimming_spotlight"`, `"clip_path_mask_reveal"`; default `"spring_cascade"`).
- **`CodeWindow`**: `palette`, `aspectProfile`, `codeFontFamily`, `code`, `language?`, `highlightRanges?: readonly (readonly [number, number])[]`, `cueFrames?`, `choreography?: ChoreographyPreset` (supports `"clip_mask_wipe"`; auto-advances `highlightRanges` via `BeatDurationContext` when `cueFrames` is omitted).
- **`MockupFrame`**: `variant: "browser" | "terminal" | "diff"`, `title` (via `t("...")`), `lines: readonly string[]` (`diff` supports leading `+` / `-` prefixes), `highlightLineIndices?: readonly number[]`, `cueFrames?` (auto-distributed across 75% of beat duration via `BeatDurationContext`), `palette`, `aspectProfile`, `codeFontFamily?`, `choreography?: ChoreographyPreset` (supports `"clip_mask_wipe"`). Reserve `MockupFrame` strictly for genuine URLs/browser previews, terminal commands/logs, or before/after code diffs — never key-value metric pairs (e.g. `"Host A: Host A"`), which belong in `MetricBars` or `ComparisonSplit`.
- **`MetricBars`**: `palette`, `aspectProfile`, `bars: readonly { label: string; value: number; unit? }[]`, `cueFrames?`, `animateNumbers?: boolean` (default `true` -> `metric_roll_up`).
- **`LucideGlyph`**: `name: LucideIconName`, `color?`, `size?`, `strokeWidth?`.

> **Important:** `HeroCallout`, `FlowDiagram`, `ComparisonSplit`, and `FeatureGrid` render `LucideGlyph` internally from the plain `LucideIconName` string prop (`"cpu"`, `"layers"`, `"alert"`, `"check"`, etc.). Only render `<LucideGlyph name="..." />` directly when authoring custom JSX outside those component props.

## 4. Supported `LucideIconName` Values (8 Exact Names)

`alert`, `arrow_right`, `check`, `clock`, `code`, `cpu`, `database`, `layers`
