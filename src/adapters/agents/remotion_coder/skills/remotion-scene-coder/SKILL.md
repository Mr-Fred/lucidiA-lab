---
name: remotion-scene-coder
description: Clean-room Remotion 4 / React 18 TypeScript kit conventions, beat-local audio cue pacing, LTR/RTL safe zones, and static-guard hygiene.
---

# Remotion Scene Coder Skill

## Core Authoring Checklist
- Consult `references/kit_components.md` (all 15 `./kit` runtime exports, exact prop signatures, `BeatClock`, and 8 inline SVG icons) and `references/motion_patterns.md` (layout archetypes, `cueFrames` pacing, `16:9` vs `9:16`, RTL, and repair recipes).
- **Allowed Imports Only:** `import React from "react";`, explicit non-media named imports from `"remotion"` (`Sequence`, `interpolate`, `spring`, `useCurrentFrame`, `useVideoConfig`, `AbsoluteFill` — NEVER import `useCurrentFrame` from `"react"`), and `./kit` (plus `import type { SceneInputProps } from "./kit"`, never redefine `SceneInputProps` locally). Never use `import * as` from `remotion` or import `Audio`/`IFrame`/`Img`/`OffthreadVideo`/`Video`.
- **Entrypoint Export:** Always export `export const GeneratedScene: React.FC<SceneInputProps> = (props) => { ... };`.
- **Shared Runtime Setup:** Compute `frame = useCurrentFrame()`, `palette = resolvePalette(props.palette)`, `clock = createBeatClock(props.alignment, props.fps)`, `t = createStringLookup(props.strings)`, and `progress = clock.progressAtFrame(frame)`.
- **Beat Frame Windows:** Wrap every beat inside `<Sequence from={win.from} durationInFrames={win.durationInFrames}>` using `clock.beatWindow("<beat_id>")` (automatic FPS-scaled crossfade overlap on Beats `1..N-1`), passing `beatDurationInFrames={win.durationInFrames}`, `isOpeningBeat={true}` (Beat 1) / `isClosingBeat={true}` (Beat `N`), and `beatMedia={props.mediaAssets?.["<beat_id>"]}` to `<StageFrame>`.
- **Headers & Distinct Keys:** Omit `header` on Beat 1's opening `HeroCallout` hook; on Beats `2..N`, pass `header={t("<key>")}` only when the beat has a dedicated header key unused in its body—otherwise omit optional `header`. Never repeat a `<StageFrame header>` key inside its body or recycle Beat 1 keys in later beats.
- **Audio-Synced Motion:** Inside `<Sequence>`, compute beat-local cue frames via `clock.wordFrameInBeat("<beat_id>", "<word>")` (or omit `cueFrames` on `FlowDiagram` / `FeatureGrid` so `BeatDurationContext` auto-distributes spotlights evenly across the beat). Never cluster literal numeric `cueFrames` under frame `45` on `>= 3` items and never use `Math.sin` / `Math.cos` wobble.
- **Aspect & Script Direction:** Pass `aspectProfile={props.aspectProfile}` to every kit component, `direction={props.direction}` to `StageFrame` and `FlowDiagram` (mirrors arrows horizontally in RTL landscape), and `codeFontFamily={props.codeFontFamily}` to `CodeWindow` (always LTR-isolated).
- **Zero Hardcoded Copy & Icon Allowlist:** Fetch all visible UI text via `t("<key>")` using exact `string_keys`. Never hardcode prose in JSX text, JSX attributes, or object literals (`title`, `body`, `label`, `subtitle`, `caption`, `badge`). Pass plain string names from `alert`, `arrow_right`, `check`, `clock`, `code`, `cpu`, `database`, `layers` to `icon`, `leftIcon`, and `rightIcon` (NEVER `<LucideGlyph ... />` JSX elements) — zero emojis.

## Output & Verification
- Reply with exactly one fenced ```` ```tsx ```` block containing the complete `GeneratedScene` module and zero prose before or after.
- Never call `escalate_to_human` when `numbered_prior_source`, `prior_source`, or `repair_feedback` is present; repair every listed issue directly.
