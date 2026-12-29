/**
 * @fileoverview Fail-closed beat media layer rendering local keyframe images (`<Img>`)
 * and muted b-roll clips (`<OffthreadVideo>`) in `backdrop`, `pip_card`, or `cutaway`
 * presentation modes with beat-local Ken Burns motion, radial scrims, and memoized clock.
 */

import React from "react";
import {
  AbsoluteFill,
  Img,
  OffthreadVideo,
  interpolate,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import { EnergyTier } from "./motionPresets";
import {
  AlignmentTrack,
  AspectProfile,
  BeatClock,
  BeatMediaAsset,
  LucidiaPalette,
  ScriptDirection,
  createBeatClock,
} from "./tokens";

/** Internal context payload supplying per-beat media assets, timeline metadata, and clock. */
export interface MediaAssetsContextValue {
  readonly mediaAssets?: Readonly<Record<string, BeatMediaAsset>>;
  readonly alignment?: AlignmentTrack;
  readonly fps: number;
  readonly attributionFooter?: string;
  readonly fontFamily?: string;
  readonly codeFontFamily?: string;
  readonly episodeProgressRange?: readonly [number, number];
  readonly clock?: BeatClock;
}

/** Internal React context consumed by `StageFrame` (never re-exported from `kit/index.ts`). */
export const MediaAssetsContext = React.createContext<MediaAssetsContextValue>({
  fps: 60,
});

/** Internal React context marking content placed inside a narrow `pip_card` split pane. */
export const SplitPaneContext = React.createContext<boolean>(false);

/** Internal React context supplying resolved beat-local duration (never exported from `kit/index.ts`). */
export const BeatDurationContext = React.createContext<number | undefined>(undefined);

/** Provider passing the active beat's resolved duration in frames to child kit components. */
export const BeatDurationProvider: React.FC<{
  readonly durationInFrames: number;
  readonly children: React.ReactNode;
}> = ({ durationInFrames, children }) => (
  <BeatDurationContext.Provider value={durationInFrames}>
    {children}
  </BeatDurationContext.Provider>
);

/** Internal React context supplying calibrated `EnergyTier` physics (never exported from index.ts). */
export const EnergyTierContext = React.createContext<EnergyTier>("cinematic_dramatic");

/** Provider passing the active beat's calibrated `EnergyTier` to child kit components. */
export const EnergyTierProvider: React.FC<{
  readonly energyTier: EnergyTier;
  readonly children: React.ReactNode;
}> = ({ energyTier, children }) => (
  <EnergyTierContext.Provider value={energyTier}>
    {children}
  </EnergyTierContext.Provider>
);

/** Provider injecting `props.mediaAssets`, `alignment`, `fps`, and a memoized `BeatClock`. */
export const MediaAssetsProvider: React.FC<
  Omit<MediaAssetsContextValue, "clock"> & { readonly children: React.ReactNode }
> = ({
  mediaAssets,
  alignment,
  fps,
  attributionFooter,
  fontFamily,
  codeFontFamily,
  episodeProgressRange,
  children,
}) => {
  // Memoize BeatClock once per timeline/fps so per-frame lookups never reallocate.
  const clock = React.useMemo<BeatClock | undefined>(
    () => (alignment ? createBeatClock(alignment, fps) : undefined),
    [alignment, fps],
  );
  // Memoize context payload so unchanged props keep consumer references stable.
  const value = React.useMemo<MediaAssetsContextValue>(
    () => ({
      mediaAssets,
      alignment,
      fps,
      attributionFooter,
      fontFamily,
      codeFontFamily,
      episodeProgressRange,
      clock,
    }),
    [mediaAssets, alignment, fps, attributionFooter, fontFamily, codeFontFamily, episodeProgressRange, clock],
  );
  return (
    <MediaAssetsContext.Provider value={value}>
      {children}
    </MediaAssetsContext.Provider>
  );
};

/**
 * Validate a relative asset path before calling Remotion's `staticFile`.
 * Rejects empty strings, leading slashes, URL schemes, traversal, and unsafe characters.
 */
export function resolveSafeMediaSrc(src: string): string | null {
  if (typeof src !== "string" || src.length === 0) {
    return null;
  }
  // Enforce strict relative POSIX path allowlist before passing to `staticFile`.
  if (
    !/^[A-Za-z0-9._/-]+$/.test(src) ||
    src.startsWith("/") ||
    src.includes("..") ||
    src.includes("://")
  ) {
    return null;
  }
  // Reject empty, dot, or dot-dot path segments.
  if (src.split("/").some((segment) => segment === "" || segment === "." || segment === "..")) {
    return null;
  }
  return staticFile(src);
}

/** Resolved media asset paired with its beat-local duration in frames. */
export interface ResolvedBeatMedia {
  readonly asset: BeatMediaAsset | undefined;
  readonly durationInFrames: number | undefined;
}

/**
 * Resolve both active `BeatMediaAsset` and beat-local duration from explicit props
 * or the memoized `MediaAssetsContext` clock without boundary off-by-one snaps.
 */
export function resolveBeatMediaAndDuration(
  explicit: BeatMediaAsset | undefined,
  explicitDuration: number | undefined,
  progress: number,
  ctx: MediaAssetsContextValue,
): ResolvedBeatMedia {
  const clock = ctx.clock ?? (ctx.alignment ? createBeatClock(ctx.alignment, ctx.fps) : undefined);
  const spans = ctx.alignment?.beat_spans ?? [];
  let matchedAsset: BeatMediaAsset | undefined;
  let matchedDuration: number | undefined;

  if (clock && spans.length > 0) {
    // Use floor(+epsilon) to invert `frame / totalFrames` cleanly at beat edges.
    const clamped = Math.min(1, Math.max(0, progress));
    const globalFrame = Math.min(
      clock.totalFrames - 1,
      Math.max(0, Math.floor(clamped * clock.totalFrames + 1e-6)),
    );
    for (const span of spans) {
      // Match exact non-overlapping beat spans during progress-based lookup.
      const win = clock.beatWindow(span.beat_id, 0);
      if (globalFrame >= win.from && globalFrame < win.from + win.durationInFrames) {
        matchedDuration = win.durationInFrames;
        if (ctx.mediaAssets) {
          matchedAsset = ctx.mediaAssets[span.beat_id];
        }
        break;
      }
    }
  }

  return {
    asset: explicit !== undefined ? explicit : matchedAsset,
    durationInFrames: explicitDuration !== undefined ? explicitDuration : matchedDuration,
  };
}

/**
 * Resolve the active `BeatMediaAsset` from an explicit prop or timeline `MediaAssetsContext`.
 */
export function resolveBeatMedia(
  explicit: BeatMediaAsset | undefined,
  progress: number,
  ctx: MediaAssetsContextValue,
): BeatMediaAsset | undefined {
  return resolveBeatMediaAndDuration(explicit, undefined, progress, ctx).asset;
}

// Render the safe Remotion media primitive (`Img` or muted `OffthreadVideo`), or `null` if invalid.
function renderMediaPrimitive(asset: BeatMediaAsset): React.ReactNode | null {
  const safeSrc = resolveSafeMediaSrc(asset.src);
  // Fail closed when `src` is rejected rather than throwing inside render.
  if (safeSrc === null) {
    return null;
  }
  const mediaStyle: React.CSSProperties = {
    width: "100%",
    height: "100%",
    objectFit: "cover",
    display: "block",
  };
  if (asset.kind === "keyframe") {
    return <Img src={safeSrc} style={mediaStyle} />;
  }
  if (asset.kind === "broll") {
    return <OffthreadVideo src={safeSrc} muted style={mediaStyle} />;
  }
  return null;
}

/** Props for `BackdropMediaLayer`. */
export interface BackdropMediaLayerProps {
  readonly asset: BeatMediaAsset;
  readonly palette: LucidiaPalette;
  readonly beatDurationInFrames?: number;
}

/** Full-bleed background media layer topped by a center-focused radial legibility scrim. */
export const BackdropMediaLayer: React.FC<BackdropMediaLayerProps> = ({
  asset,
  palette,
  beatDurationInFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames: compDuration } = useVideoConfig();
  const durationInFrames = Math.max(1, beatDurationInFrames ?? compDuration);
  const mediaNode = renderMediaPrimitive(asset);
  if (mediaNode === null) {
    return null;
  }

  // Smoothly fade backdrop media in over ~0.35s clamped to [6, 18] frames.
  const fadeFrames = Math.min(18, Math.max(6, Math.round(fps * 0.35)));
  const fadeIn = interpolate(frame, [0, fadeFrames], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  // Keep margin artwork vivid under the radial scrim (0.92 default opacity).
  const targetOpacity = Math.min(1.0, Math.max(0.15, asset.opacity ?? 0.92));

  // Continuous Ken Burns zoom (1.05 -> 1.11) + ±16px pan so scale floor prevents blank edges.
  const kbEnabled = asset.kenBurns !== false;
  const kenBurnsScale = kbEnabled
    ? interpolate(frame, [0, durationInFrames], [1.05, 1.11], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 1.0;
  const kenBurnsPanX = kbEnabled
    ? interpolate(frame, [0, durationInFrames], [-16, 16], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 0;
  const kenBurnsPanY = kbEnabled
    ? interpolate(frame, [0, durationInFrames], [-8, 8], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 0;

  // Center-focused radial scrim preserves crisp foreground typography and vivid outer margins.
  const isEditorialLight =
    palette.name === "editorial_light" ||
    palette.background.toUpperCase() === "#FAF7F2";
  const scrim = isEditorialLight
    ? "radial-gradient(ellipse 68% 62% at 50% 48%, rgba(250,247,242,0.72) 0%, rgba(250,247,242,0.28) 65%, rgba(250,247,242,0.12) 100%)"
    : "radial-gradient(ellipse 68% 62% at 50% 48%, rgba(11,17,32,0.76) 0%, rgba(11,17,32,0.38) 65%, rgba(11,17,32,0.18) 100%)";

  return (
    <>
      <AbsoluteFill
        style={{
          zIndex: 0,
          overflow: "hidden",
          opacity: fadeIn * targetOpacity,
        }}
      >
        <div
          style={{
            width: "100%",
            height: "100%",
            transform: `translate(${kenBurnsPanX.toFixed(2)}px, ${kenBurnsPanY.toFixed(2)}px) scale(${kenBurnsScale.toFixed(4)})`,
            transformOrigin: "center center",
          }}
        >
          {mediaNode}
        </div>
      </AbsoluteFill>
      <AbsoluteFill
        style={{
          zIndex: 1,
          pointerEvents: "none",
          background: scrim,
        }}
      />
    </>
  );
};

/** Props for `SplitMediaPanel`. */
export interface SplitMediaPanelProps {
  readonly asset: BeatMediaAsset;
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly direction: ScriptDirection;
  readonly beatDurationInFrames?: number;
}

/** Framed split-pane media card (`pip_card`) with directional spring entrance. */
export const SplitMediaPanel: React.FC<SplitMediaPanelProps> = ({
  asset,
  palette,
  aspectProfile,
  direction,
  beatDurationInFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames: compDuration } = useVideoConfig();
  const durationInFrames = Math.max(1, beatDurationInFrames ?? compDuration);
  const mediaNode = renderMediaPrimitive(asset);
  if (mediaNode === null) {
    return null;
  }

  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  const enter = spring({
    frame,
    fps,
    config: { damping: 18, stiffness: 120 },
  });

  // Slide upward in 9:16 portrait or laterally from inline-end in 16:9 landscape.
  const entranceTransform = isPortrait
    ? `translateY(${interpolate(enter, [0, 1], [28, 0])}px)`
    : `translateX(${interpolate(enter, [0, 1], [direction === "RTL" ? -32 : 32, 0])}px)`;

  // Continuous Ken Burns zoom (1.05 -> 1.11) + ±16px directional pan clipped inside overflow:hidden.
  const kbEnabled = asset.kenBurns !== false;
  const panSign = direction === "RTL" ? -1 : 1;
  const kenBurnsScale = kbEnabled
    ? interpolate(frame, [0, durationInFrames], [1.05, 1.11], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 1.0;
  const kenBurnsPanX = kbEnabled
    ? interpolate(frame, [0, durationInFrames], [-16 * panSign, 16 * panSign], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 0;
  const kenBurnsPanY = kbEnabled
    ? interpolate(frame, [0, durationInFrames], [-6, 6], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 0;

  return (
    <div
      style={{
        borderRadius: 22,
        border: `2px solid ${palette.border}`,
        boxShadow: "0 20px 50px rgba(15, 23, 42, 0.12)",
        overflow: "hidden",
        backgroundColor: palette.surface,
        width: "100%",
        height: "100%",
        opacity: enter,
        transform: entranceTransform,
      }}
    >
      <div
        style={{
          width: "100%",
          height: "100%",
          transform: `translate(${kenBurnsPanX.toFixed(2)}px, ${kenBurnsPanY.toFixed(2)}px) scale(${kenBurnsScale.toFixed(4)})`,
          transformOrigin: "center center",
        }}
      >
        {mediaNode}
      </div>
    </div>
  );
};

/** Props for `CutawayMediaPanel`. */
export interface CutawayMediaPanelProps {
  readonly asset: BeatMediaAsset;
  readonly palette: LucidiaPalette;
  readonly beatDurationInFrames?: number;
}

/** Full-body cutaway media card (`cutaway`) with 0.35s fade-in/out and Ken Burns motion. */
export const CutawayMediaPanel: React.FC<CutawayMediaPanelProps> = ({
  asset,
  palette,
  beatDurationInFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames: compDuration } = useVideoConfig();
  const durationInFrames = Math.max(1, beatDurationInFrames ?? compDuration);
  const mediaNode = renderMediaPrimitive(asset);
  if (mediaNode === null) {
    return null;
  }

  // Clamp fade duration safely against the beat-local duration (never whole video length).
  const rawFadeFrames = Math.max(1, Math.round(fps * 0.35));
  const safeDuration = Math.max(3, durationInFrames);
  const maxFadeFrames = Math.max(1, Math.floor((safeDuration - 1) / 2));
  const fadeFrames = Math.min(rawFadeFrames, maxFadeFrames);

  const fadeIn = interpolate(frame, [0, fadeFrames], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const fadeOut = interpolate(
    frame,
    [safeDuration - fadeFrames, safeDuration],
    [1, 0],
    {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    },
  );
  const opacity = durationInFrames <= 1 ? 1 : Math.min(fadeIn, fadeOut);

  // Center-anchored 1.0 -> 1.08 Ken Burns zoom across the beat-local window.
  const kenBurnsScale =
    asset.kenBurns !== false
      ? interpolate(frame, [0, durationInFrames], [1.0, 1.08], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        })
      : 1.0;

  return (
    <div
      style={{
        borderRadius: 22,
        border: `2px solid ${palette.border}`,
        boxShadow: "0 18px 44px rgba(15, 23, 42, 0.10)",
        overflow: "hidden",
        width: "100%",
        height: "100%",
        opacity,
      }}
    >
      <div
        style={{
          width: "100%",
          height: "100%",
          transform: `scale(${kenBurnsScale})`,
          transformOrigin: "center center",
        }}
      >
        {mediaNode}
      </div>
    </div>
  );
};
