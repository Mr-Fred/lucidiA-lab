/**
 * @fileoverview Public barrel exporting the exact 16 runtime symbols locked against
 * `src/studio/remotion_linter.py` (`REMOTION_KIT_EXPORTS`).
 */

// Motion graphics UI components.
export {
  CodeWindow,
  ComparisonSplit,
  FeatureGrid,
  FlowDiagram,
  HeroCallout,
  MetricBars,
} from "./components";
export { MockupFrame } from "./MockupFrame";
/** Component prop and item types for motion graphics UI primitives. */
export type {
  CodeWindowProps,
  ComparisonSplitProps,
  ComparisonTone,
  FeatureCardItem,
  FeatureGridProps,
  FlowDiagramProps,
  FlowNode,
  HeroCalloutProps,
  MetricBarItem,
  MetricBarsProps,
} from "./components";
export type { MockupFrameProps, MockupVariant } from "./MockupFrame";

// Inline SVG Lucide glyph component.
export { LucideGlyph } from "./icons";
/** Icon prop and name union types synchronized with Python `SUPPORTED_LUCIDE_ICONS`. */
export type { LucideGlyphProps, LucideIconName } from "./icons";

// Safe-zone stage chrome and progress footer.
export { StageFrame } from "./StageFrame";
/** Prop type accepted by `StageFrame`. */
export type { StageFrameProps } from "./StageFrame";

// Palettes, safe zones, beat clock, and localization helpers.
export {
  ASPECT_DIMENSIONS,
  EDITORIAL_LIGHT,
  SAFE_ZONES,
  STUDIO_DARK,
  createBeatClock,
  createStringLookup,
  resolvePalette,
} from "./tokens";
/** Token, palette, safe-zone, alignment, and beat-clock TypeScript types. */
export type {
  AlignmentTrack,
  AspectProfile,
  BeatClock,
  BeatMediaAsset,
  BeatSpan,
  LucidiaPalette,
  SceneInputProps,
  ScriptDirection,
  WordTiming,
} from "./tokens";

/** Motion Grammar v2 preset & physics union types (type-only; runtime exports locked at 16). */
export type {
  AtmospherePreset,
  CameraMovePreset,
  ChoreographyPreset,
  EnergyTier,
  MicroSfxPreset,
  SpotlightStyle,
  SpringPhysicsConfig,
} from "./motionPresets";
