/**
 * @fileoverview Fail-closed beat media layer rendering local keyframe images (`<Img>`)
 * and muted b-roll clips (`<OffthreadVideo>`) in `backdrop`, `pip_card`, or `cutaway`
 * presentation modes with Ken Burns motion and safe-path validation.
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
import {
  AlignmentTrack,
  AspectProfile,
  BeatMediaAsset,
  LucidiaPalette,
  ScriptDirection,
  createBeatClock,
} from "./tokens";

/** Internal context payload supplying per-beat media assets and timeline metadata. */
export interface MediaAssetsContextValue {
  readonly mediaAssets?: Readonly<Record<string, BeatMediaAsset>>;
  readonly alignment?: AlignmentTrack;
  readonly fps: number;
}

/** Internal React context consumed by `StageFrame` (never re-exported from `kit/index.ts`). */
export const MediaAssetsContext = React.createContext<MediaAssetsContextValue>({
  fps: 60,
});

/** Provider injecting `props.mediaAssets`, `alignment`, and `fps` at composition root. */
export const MediaAssetsProvider: React.FC<
  MediaAssetsContextValue & { readonly children: React.ReactNode }
> = ({ mediaAssets, alignment, fps, children }) => {
  // Memoize context value so frame ticks do not re-create the provider object needlessly.
  const value = React.useMemo<MediaAssetsContextValue>(
    () => ({ mediaAssets, alignment, fps }),
    [mediaAssets, alignment, fps],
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

/**
 * Resolve the active `BeatMediaAsset` from an explicit prop or timeline `MediaAssetsContext`.
 */
export function resolveBeatMedia(
  explicit: BeatMediaAsset | undefined,
  progress: number,
  ctx: MediaAssetsContextValue,
): BeatMediaAsset | undefined {
  // Prefer an explicit `beatMedia` prop supplied directly to `StageFrame`.
  if (explicit !== undefined) {
    return explicit;
  }
  if (!ctx.mediaAssets || !ctx.alignment?.beat_spans?.length) {
    return undefined;
  }
  // Map normalized scene progress back to a global frame index inside `beat_spans`.
  const clock = createBeatClock(ctx.alignment, ctx.fps);
  const clamped = Math.min(1, Math.max(0, progress));
  const globalFrame = Math.min(
    clock.totalFrames - 1,
    Math.max(0, Math.round(clamped * clock.totalFrames)),
  );
  for (const span of ctx.alignment.beat_spans) {
    const win = clock.beatWindow(span.beat_id);
    if (globalFrame >= win.from && globalFrame < win.from + win.durationInFrames) {
      return ctx.mediaAssets[span.beat_id];
    }
  }
  return undefined;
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
}

/** Full-bleed background media layer topped by a palette-aware legibility scrim. */
export const BackdropMediaLayer: React.FC<BackdropMediaLayerProps> = ({
  asset,
  palette,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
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
  const targetOpacity = Math.min(1.0, Math.max(0.05, asset.opacity ?? 0.38));

  // Subtle Ken Burns zoom across the beat unless explicitly disabled.
  const kenBurnsScale =
    asset.kenBurns !== false
      ? interpolate(frame, [0, Math.max(1, durationInFrames)], [1.0, 1.07], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        })
      : 1.0;

  // Match scrim gradient polarity to `EDITORIAL_LIGHT` vs `STUDIO_DARK`.
  const isEditorialLight =
    palette.name === "editorial_light" ||
    palette.background.toUpperCase() === "#FAF7F2";
  const scrim = isEditorialLight
    ? "linear-gradient(180deg, rgba(250,247,242,0.84) 0%, rgba(250,247,242,0.62) 50%, rgba(250,247,242,0.84) 100%)"
    : "linear-gradient(180deg, rgba(11,17,32,0.84) 0%, rgba(11,17,32,0.58) 50%, rgba(11,17,32,0.84) 100%)";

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
            transform: `scale(${kenBurnsScale})`,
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
}

/** Framed split-pane media card (`pip_card`) with directional spring entrance. */
export const SplitMediaPanel: React.FC<SplitMediaPanelProps> = ({
  asset,
  palette,
  aspectProfile,
  direction,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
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

  // Gentle 1.0 -> 1.05 Ken Burns zoom over the sequence window when enabled.
  const kenBurnsScale =
    asset.kenBurns !== false
      ? interpolate(frame, [0, Math.max(1, durationInFrames)], [1.0, 1.05], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        })
      : 1.0;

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
          transform: `scale(${kenBurnsScale})`,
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
}

/** Full-body cutaway media card (`cutaway`) with 0.35s fade-in/out and Ken Burns motion. */
export const CutawayMediaPanel: React.FC<CutawayMediaPanelProps> = ({
  asset,
  palette,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const mediaNode = renderMediaPrimitive(asset);
  if (mediaNode === null) {
    return null;
  }

  // Clamp fade duration safely so short sequences never produce inverted interpolate ranges.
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

  // Center-anchored 1.0 -> 1.08 Ken Burns zoom across the beat sequence.
  const kenBurnsScale =
    asset.kenBurns !== false
      ? interpolate(frame, [0, Math.max(1, durationInFrames)], [1.0, 1.08], {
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
