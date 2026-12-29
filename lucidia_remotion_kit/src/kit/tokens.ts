/**
 * @fileoverview Shared design tokens, palettes, aspect safe zones, alignment types,
 * and audio-first beat clock helpers for Lucidia Lab Remotion scenes.
 */

/** Supported video aspect profiles matching Python `AspectProfile`. */
export type AspectProfile = "LANDSCAPE_16X9" | "PORTRAIT_9X16";

/** Supported text directions matching `LocaleFontProfile.direction`. */
export type ScriptDirection = "LTR" | "RTL";

/**
 * Immutable 14-field color palette mirroring `lucidia_manim_kit.palettes.LucidiaPalette`.
 */
export interface LucidiaPalette {
  readonly name: string;
  readonly background: string;
  readonly surface: string;
  readonly surface_alt: string;
  readonly border: string;
  readonly text_primary: string;
  readonly text_secondary: string;
  readonly accent_primary: string;
  readonly accent_secondary: string;
  readonly accent_positive: string;
  readonly accent_warning: string;
  readonly code_formatter_style: string;
  readonly footer_bg: string;
  readonly footer_text: string;
}

/** Warm paper editorial light palette (cobalt, amber, emerald accents). */
export const EDITORIAL_LIGHT: LucidiaPalette = {
  name: "editorial_light",
  background: "#FAF7F2",
  surface: "#FFFFFF",
  surface_alt: "#F3EFE6",
  border: "#D6CFC2",
  text_primary: "#1E293B",
  text_secondary: "#475569",
  accent_primary: "#2563EB",
  accent_secondary: "#D97706",
  accent_positive: "#059669",
  accent_warning: "#D97706",
  code_formatter_style: "monokai",
  footer_bg: "#F3EFE6",
  footer_text: "#1E293B",
};

/** Default dark slate studio palette matching `lucidia_manim_kit.palettes.STUDIO_DARK`. */
export const STUDIO_DARK: LucidiaPalette = {
  name: "studio_dark",
  background: "#0B1120",
  surface: "#0F172A",
  surface_alt: "#1E293B",
  border: "#334155",
  text_primary: "#F8FAFC",
  text_secondary: "#E2E8F0",
  accent_primary: "#38BDF8",
  accent_secondary: "#818CF8",
  accent_positive: "#34D399",
  accent_warning: "#FBBF24",
  code_formatter_style: "monokai",
  footer_bg: "#0F172A",
  footer_text: "#E2E8F0",
};

/**
 * Resolve a `LucidiaPalette` from a preset alias, palette instance, or nullish value.
 */
export function resolvePalette(
  palette?: LucidiaPalette | string | null,
): LucidiaPalette {
  // Default to EDITORIAL_LIGHT (light-first studio identity) unless dark is explicitly requested.
  if (!palette) {
    return EDITORIAL_LIGHT;
  }
  if (typeof palette !== "string") {
    return palette;
  }
  const key = palette.trim().toLowerCase().replace(/-/g, "_");
  if (key === "studio" || key === "studio_dark" || key === "dark") {
    return STUDIO_DARK;
  }
  if (key === "auto" || key === "editorial" || key === "editorial_light" || key === "light") {
    return EDITORIAL_LIGHT;
  }
  return EDITORIAL_LIGHT;
}

/** Pixel safe-zone insets keeping content clear of player chrome and Shorts UI. */
export interface SafeZone {
  readonly paddingX: number;
  readonly paddingTop: number;
  readonly paddingBottom: number;
  readonly headerHeight: number;
  readonly footerHeight: number;
}

/** Canonical full-resolution frame dimensions per `AspectProfile`. */
export const ASPECT_DIMENSIONS: Record<
  AspectProfile,
  { readonly width: number; readonly height: number }
> = {
  LANDSCAPE_16X9: { width: 1920, height: 1080 },
  PORTRAIT_9X16: { width: 1080, height: 1920 },
};

/** Safe-zone layout margins tuned separately for 16:9 YouTube and 9:16 Shorts. */
export const SAFE_ZONES: Record<AspectProfile, SafeZone> = {
  LANDSCAPE_16X9: {
    paddingX: 96,
    paddingTop: 56,
    paddingBottom: 72,
    headerHeight: 88,
    footerHeight: 54,
  },
  PORTRAIT_9X16: {
    paddingX: 72,
    paddingTop: 120,
    paddingBottom: 220,
    headerHeight: 112,
    footerHeight: 58,
  },
};

/** Single word timing interval mirroring Python `WordTiming`. */
export interface WordTiming {
  readonly word: string;
  readonly start: number;
  readonly end: number;
}

/** Beat time range mirroring Python `BeatSpan`. */
export interface BeatSpan {
  readonly beat_id: string;
  readonly start_seconds: number;
  readonly end_seconds: number;
}

/** Audio-first alignment track mirroring Python `AlignmentTrack`. */
export interface AlignmentTrack {
  readonly locale: string;
  readonly words: readonly WordTiming[];
  readonly total_duration_seconds: number;
  readonly beat_spans?: readonly BeatSpan[];
}

/** Visual media asset (keyframe image or muted b-roll video) bound to a beat. */
export interface BeatMediaAsset {
  readonly kind: "keyframe" | "broll";
  readonly src: string;
  readonly mode: "pip_card" | "cutaway" | "backdrop";
  readonly kenBurns?: boolean;
  readonly opacity?: number;
}

/** Runtime JSON props injected by `RemotionRendererAdapter` via `input_props.json`. */
export interface SceneInputProps {
  readonly sceneId: string;
  readonly locale: string;
  readonly direction: ScriptDirection;
  readonly fontFamily: string;
  readonly codeFontFamily: string;
  readonly aspectProfile: AspectProfile;
  readonly palette: string | LucidiaPalette;
  readonly attributionFooter: string;
  readonly strings: Readonly<Record<string, string>>;
  readonly alignment: AlignmentTrack;
  readonly fps: number;
  readonly mediaAssets?: Readonly<Record<string, BeatMediaAsset>>;
  readonly episodeProgressRange?: readonly [number, number];
}

/** Frame-converted timing helpers for synchronizing Remotion choreography to audio. */
export interface BeatClock {
  readonly fps: number;
  readonly totalFrames: number;
  readonly secToFrame: (seconds: number) => number;
  readonly beatWindow: (
    beatId: string,
    overlapFrames?: number,
  ) => {
    readonly from: number;
    readonly durationInFrames: number;
  };
  readonly wordFrame: (word: string, occurrence?: number) => number;
  readonly toLocalFrame: (beatId: string, globalFrame: number) => number;
  readonly wordFrameInBeat: (beatId: string, word: string, occurrence?: number) => number;
  readonly progressAtFrame: (frame: number) => number;
}

// Normalize a spoken word token to NFC lowercase with outer punctuation stripped.
function normalizeWordToken(raw: string): string {
  return raw
    .normalize("NFC")
    .trim()
    .toLowerCase()
    .replace(/^[\p{P}\p{S}]+|[\p{P}\p{S}]+$/gu, "");
}

/**
 * Create a frame-based beat clock synchronized with an `AlignmentTrack`.
 */
export function createBeatClock(
  alignment: AlignmentTrack,
  fps: number,
): BeatClock {
  const safeFps = Math.max(1, fps);
  const totalSec = Math.max(0.5, alignment.total_duration_seconds);
  const totalFrames = Math.max(1, Math.ceil(totalSec * safeFps));

  // Convert floating seconds into non-negative frame indices.
  const secToFrame = (seconds: number): number => {
    return Math.max(0, Math.round(seconds * safeFps));
  };

  // Scale default crossfade overlap with fps (10 frames at 60fps, 3 at 15fps preview).
  const defaultOverlapFrames = Math.max(2, Math.round((10 / 60) * safeFps));

  // Resolve contiguous `[from, durationInFrames)` window with FPS-scaled non-final overlap.
  const beatWindow = (
    beatId: string,
    overlapFrames = defaultOverlapFrames,
  ): { readonly from: number; readonly durationInFrames: number } => {
    const spans = alignment.beat_spans ?? [];
    const matchIdx = spans.findIndex((span) => span.beat_id === beatId);
    if (matchIdx < 0) {
      return { from: 0, durationInFrames: totalFrames };
    }
    const match = spans[matchIdx];
    const from = matchIdx === 0 ? 0 : Math.min(totalFrames - 1, secToFrame(match.start_seconds));
    const safeOverlap = Math.max(0, Math.round(overlapFrames));
    // Bridge inter-beat silence (plus optional crossfade overlap on non-final beats).
    const rawEnd =
      matchIdx < spans.length - 1
        ? Math.max(secToFrame(match.end_seconds), secToFrame(spans[matchIdx + 1].start_seconds)) +
          safeOverlap
        : totalFrames;
    const end = Math.max(from + 1, Math.min(totalFrames, rawEnd));
    return { from, durationInFrames: Math.max(1, end - from) };
  };

  // Match words using NFC normalization and stripped outer punctuation (mirrors Python `at_word`).
  const wordFrame = (word: string, occurrence = 1): number => {
    const needle = normalizeWordToken(word);
    if (!needle) {
      return 0;
    }
    let seen = 0;
    for (const entry of alignment.words) {
      if (normalizeWordToken(entry.word) === needle) {
        seen += 1;
        if (seen === occurrence) {
          return secToFrame(entry.start);
        }
      }
    }
    return 0;
  };

  // Convert a global frame index into a clamped frame offset inside `<Sequence>`.
  const toLocalFrame = (beatId: string, globalFrame: number): number => {
    // Clamp local cues against the exact non-overlapping beat span.
    const win = beatWindow(beatId, 0);
    const maxLocal = Math.max(0, win.durationInFrames - 1);
    return Math.min(maxLocal, Math.max(0, globalFrame - win.from));
  };

  // Resolve a spoken word cue directly as a beat-local frame for `<Sequence>` `cueFrames`.
  const wordFrameInBeat = (beatId: string, word: string, occurrence = 1): number => {
    return toLocalFrame(beatId, wordFrame(word, occurrence));
  };

  // Compute monotonic normalized timeline progress in `[0, 1]`.
  const progressAtFrame = (frame: number): number => {
    return Math.min(1, Math.max(0, frame / totalFrames));
  };

  return {
    fps: safeFps,
    totalFrames,
    secToFrame,
    beatWindow,
    wordFrame,
    toLocalFrame,
    wordFrameInBeat,
    progressAtFrame,
  };
}

/**
 * Create a safe lookup helper mapping localization keys to externalized strings.
 */
export function createStringLookup(
  strings: Readonly<Record<string, string>>,
): (key: string) => string {
  // Fall back to the key string so missing keys remain visibly auditable.
  return (key: string): string => {
    const value = strings[key];
    return typeof value === "string" ? value : key;
  };
}
