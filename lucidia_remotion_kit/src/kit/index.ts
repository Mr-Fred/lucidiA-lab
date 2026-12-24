/**
 * @fileoverview Public barrel exporting the exact 15 runtime symbols locked against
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
export type {
  CodeWindowProps,
  ComparisonSplitProps,
  FeatureCardItem,
  FeatureGridProps,
  FlowDiagramProps,
  FlowNode,
  HeroCalloutProps,
  MetricBarItem,
  MetricBarsProps,
} from "./components";

// Inline SVG Lucide glyph component.
export { LucideGlyph } from "./icons";
export type { LucideGlyphProps, LucideIconName } from "./icons";

// Safe-zone stage chrome and progress footer.
export { StageFrame } from "./StageFrame";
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
export type {
  AlignmentTrack,
  AspectProfile,
  BeatClock,
  BeatSpan,
  LucidiaPalette,
  SceneInputProps,
  ScriptDirection,
  WordTiming,
} from "./tokens";
