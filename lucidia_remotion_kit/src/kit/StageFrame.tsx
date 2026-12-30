/**
 * @fileoverview Editorial layout frame applying transparent crossfade layering, LTR/RTL
 * direction, safe-zone insets, beat-local media slots, caption clearance, progress bar,
 * and a steady two-column brand/attribution footer.
 */

import React from "react";
import { AbsoluteFill, interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { AmbientBackdrop } from "./AmbientBackdrop";
import {
  AtmospherePreset,
  CameraMovePreset,
  EnergyTier,
  normalizeAtmosphere,
  normalizeCameraMove,
  resolveCameraTransform,
  resolveEnergyTier,
  springConfigForTier,
} from "./motionPresets";
import {
  BackdropMediaLayer,
  BeatDurationProvider,
  EnergyTierProvider,
  CutawayMediaPanel,
  MediaAssetsContext,
  SplitMediaPanel,
  SplitPaneContext,
  resolveBeatMediaAndDuration,
} from "./MediaLayer";
import {
  AspectProfile,
  BeatMediaAsset,
  LucidiaPalette,
  SAFE_ZONES,
  ScriptDirection,
} from "./tokens";

/** Props accepted by `StageFrame`. */
export interface StageFrameProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly direction: ScriptDirection;
  readonly fontFamily?: string;
  readonly header?: string;
  readonly progress: number;
  readonly attributionFooter: string;
  readonly beatMedia?: BeatMediaAsset;
  readonly beatDurationInFrames?: number;
  readonly isOpeningBeat?: boolean;
  readonly isClosingBeat?: boolean;
  readonly transitionFrames?: number;
  readonly hasBottomCaption?: boolean;
  readonly cameraMove?: CameraMovePreset;
  readonly atmosphere?: AtmospherePreset;
  readonly energyTier?: EnergyTier;
  readonly children: React.ReactNode;
}

/**
 * Wrap one beat's visual component inside consistent brand chrome, crossfades, and safe margins.
 */
export const StageFrame: React.FC<StageFrameProps> = ({
  palette,
  aspectProfile,
  direction,
  fontFamily,
  header,
  progress,
  attributionFooter,
  beatMedia,
  beatDurationInFrames,
  isOpeningBeat: explicitOpeningBeat,
  isClosingBeat: explicitClosingBeat,
  transitionFrames = 14,
  hasBottomCaption = true,
  cameraMove,
  atmosphere,
  energyTier,
  children,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const mediaCtx = React.useContext(MediaAssetsContext);
  // Fall back to canvas dimensions if an LLM passes undefined or shorthand aspectProfile.
  const resolvedAspect: AspectProfile =
    aspectProfile === "PORTRAIT_9X16" || aspectProfile === "LANDSCAPE_16X9"
      ? aspectProfile
      : height > width
        ? "PORTRAIT_9X16"
        : "LANDSCAPE_16X9";
  const safe = SAFE_ZONES[resolvedAspect];
  const isPortrait = resolvedAspect === "PORTRAIT_9X16";
  // Clamp normalized progress so bar width never overflows or reverses.
  const clampedProgress = Number.isFinite(progress) ? Math.min(1, Math.max(0, progress)) : 0;
  // Map chapter-local progress [0..1] into episode-wide [start, end] when rendering episodes.
  const epRange = mediaCtx.episodeProgressRange;
  const hasValidEpRange =
    Array.isArray(epRange) &&
    epRange.length === 2 &&
    Number.isFinite(epRange[0]) &&
    Number.isFinite(epRange[1]) &&
    epRange[0] >= 0 &&
    epRange[1] <= 1 &&
    epRange[1] > epRange[0];
  const barProgress = hasValidEpRange
    ? Math.min(1, Math.max(0, epRange[0] + clampedProgress * (epRange[1] - epRange[0])))
    : clampedProgress;
  // Resolve explicit or context-matched media asset and beat-local duration together.
  const resolved = resolveBeatMediaAndDuration(
    beatMedia,
    beatDurationInFrames,
    clampedProgress,
    mediaCtx,
  );
  const activeMedia = resolved.asset;
  const rawBeatDur = resolved.durationInFrames ?? compDuration;
  const beatDur = Number.isFinite(rawBeatDur) && rawBeatDur > 0 ? Math.max(1, rawBeatDur) : Math.max(1, compDuration);

  // Guard opening & closing beats against fading dark palettes into blackdetect frames.
  const totalFrames = Math.max(1, mediaCtx.clock?.totalFrames ?? compDuration);
  const estGlobalFrame = Math.round(clampedProgress * totalFrames);
  const seqStart = Math.max(0, estGlobalFrame - frame);
  // Explicit opening/closing overrides keep fades exact even when progress is constant.
  const isOpeningBeat = explicitOpeningBeat ?? seqStart <= 1;
  const isClosingBeat = explicitClosingBeat ?? seqStart + beatDur >= totalFrames - 1;
  // Scale transition duration with fps and resolve Motion Grammar camera & atmosphere defaults.
  const safeTfProp = Number.isFinite(transitionFrames) && transitionFrames > 0 ? transitionFrames : 14;
  const scaledTf = Math.max(2, Math.round((safeTfProp / 60) * fps));
  const resolvedEnergyTier: EnergyTier = resolveEnergyTier(energyTier, resolvedAspect);
  const resolvedCameraMove: CameraMovePreset = normalizeCameraMove(cameraMove, isOpeningBeat);
  const resolvedAtmosphere: AtmospherePreset = normalizeAtmosphere(atmosphere, palette);
  const cam = resolveCameraTransform({
    preset: resolvedCameraMove,
    frame,
    fps,
    beatDurationInFrames: beatDur,
    transitionFrames: scaledTf,
    isOpeningBeat,
    isClosingBeat,
    direction,
    aspectProfile,
  });
  const contentOpacity = cam.opacity;

  // Lift progress bar & footer inside Gate A's 4% safe margin (and clear Shorts UI in 9:16).
  const bottomChromeOffset = isPortrait
    ? Math.max(96, safe.paddingBottom - safe.footerHeight - 12)
    : 60;
  const footerBottom = bottomChromeOffset;
  const progressBottom = footerBottom + safe.footerHeight;
  // Reserve clean vertical room for the floating kinetic caption pill on both aspects.
  const contentBottomPadding = isPortrait
    ? hasBottomCaption
      ? 380
      : progressBottom + 24
    : progressBottom + (hasBottomCaption ? 104 : 24);

  // Smooth spring entrance for the optional beat header bar.
  const headerEnter = spring({
    frame,
    fps,
    config: springConfigForTier(resolvedEnergyTier),
  });
  const headerY = interpolate(headerEnter, [0, 1], [-18, 0]);
  const dirAttr = direction === "RTL" ? "rtl" : "ltr";

  return (
    <AbsoluteFill
      dir={dirAttr}
      style={{
        backgroundColor: "transparent",
        color: palette.text_primary,
        fontFamily: fontFamily || mediaCtx.fontFamily || "Noto Sans, sans-serif",
        overflow: "hidden",
      }}
    >
      {/* Fading beat media & content layer enabling smooth overlapping crossfades */}
      <AbsoluteFill style={{ opacity: contentOpacity }}>
        {/* Full-bleed backdrop media & radial scrim sitting underneath foreground chrome */}
        {activeMedia?.mode === "backdrop" ? (
          <BackdropMediaLayer
            asset={activeMedia}
            palette={palette}
            beatDurationInFrames={beatDur}
          />
        ) : null}

        {/* Studio atmosphere layer (bokeh particles, circuit grid, or editorial paper grain) */}
        <AmbientBackdrop
          preset={resolvedAtmosphere}
          palette={palette}
          parallaxOffsetX={cam.backdropOffsetX}
          direction={direction}
        />

        {/* Safe-zone content container carrying spatial camera transform clear of outer chrome */}
        <div
          style={{
            position: "absolute",
            inset: 0,
            zIndex: 2,
            display: "flex",
            flexDirection: "column",
            paddingLeft: safe.paddingX + (isPortrait ? 12 : 28),
            paddingRight: safe.paddingX + (isPortrait ? 12 : 28),
            paddingTop: safe.paddingTop,
            paddingBottom: contentBottomPadding,
            boxSizing: "border-box",
            gap: isPortrait ? 28 : 24,
            transform: cam.transform,
            clipPath: cam.clipPath,
            transformOrigin: "center center",
            filter: cam.depthShadow
              ? "drop-shadow(0 22px 42px rgba(15, 23, 42, 0.24))"
              : undefined,
          }}
        >
          {header ? (
            <div
              style={{
                position: "relative",
                minHeight: safe.headerHeight,
                display: "flex",
                alignItems: "center",
                borderBottom: `2px solid ${palette.border}`,
                paddingBottom: 14,
                opacity: headerEnter,
                transform: `translateY(${headerY}px)`,
              }}
            >
              {/* Animated vertical header accent bar growing crisply on beat entry */}
              <div
                style={{
                  width: 8,
                  height: isPortrait ? 48 : 42,
                  borderRadius: 4,
                  backgroundColor: palette.accent_primary,
                  marginInlineEnd: 18,
                  flexShrink: 0,
                  transform: `scaleY(${Math.min(1, Math.max(0, headerEnter)).toFixed(3)})`,
                  transformOrigin: "top center",
                }}
              />
              <span
                style={{
                  fontSize: isPortrait ? 42 : 38,
                  fontWeight: 700,
                  letterSpacing: -0.6,
                  lineHeight: 1.15,
                }}
              >
                {header}
              </span>
              {/* Animated bottom header accent wipe sweeping cleanly from inline-start */}
              <div
                aria-hidden="true"
                style={{
                  position: "absolute",
                  insetInline: 0,
                  bottom: -2,
                  height: 2.5,
                  background: `linear-gradient(${direction === "RTL" ? "270deg" : "90deg"}, ${palette.accent_primary}, transparent 68%)`,
                  transform: `scaleX(${Math.min(1, Math.max(0, headerEnter)).toFixed(3)})`,
                  transformOrigin: direction === "RTL" ? "right center" : "left center",
                }}
              />
            </div>
          ) : null}

          {activeMedia?.mode === "pip_card" ? (
            <div
              style={{
                flex: 1,
                display: "flex",
                flexDirection: isPortrait ? "column" : "row",
                gap: isPortrait ? 28 : 36,
                minHeight: 0,
              }}
            >
              <div
                style={{
                  flex: isPortrait ? "1 1 56%" : "1.12 1 0%",
                  minWidth: 0,
                  minHeight: 0,
                  overflow: "hidden",
                  display: "flex",
                  flexDirection: "column",
                  justifyContent: "center",
                  ...(isPortrait ? { width: "100%" } : {}),
                }}
              >
                <EnergyTierProvider energyTier={resolvedEnergyTier}>
                  <BeatDurationProvider durationInFrames={beatDur}>
                    <SplitPaneContext.Provider value={true}>{children}</SplitPaneContext.Provider>
                  </BeatDurationProvider>
                </EnergyTierProvider>
              </div>
              <div
                style={{
                  flex: isPortrait ? "0 0 40%" : "0.95 1 0%",
                  minWidth: 0,
                  minHeight: 0,
                  ...(isPortrait ? { width: "100%" } : {}),
                }}
              >
                <SplitMediaPanel
                  asset={activeMedia}
                  palette={palette}
                  aspectProfile={resolvedAspect}
                  direction={direction}
                  beatDurationInFrames={beatDur}
                />
              </div>
            </div>
          ) : activeMedia?.mode === "cutaway" ? (
            <div
              style={{
                flex: 1,
                width: "100%",
                minHeight: 0,
              }}
            >
              <CutawayMediaPanel
                asset={activeMedia}
                palette={palette}
                beatDurationInFrames={beatDur}
              />
            </div>
          ) : (
            <div
              style={{
                flex: 1,
                display: "flex",
                flexDirection: "column",
                justifyContent: "center",
                alignItems: "stretch",
                minHeight: 0,
              }}
            >
              <EnergyTierProvider energyTier={resolvedEnergyTier}>
                <BeatDurationProvider durationInFrames={beatDur}>{children}</BeatDurationProvider>
              </EnergyTierProvider>
            </div>
          )}
        </div>
      </AbsoluteFill>

      {/* Steady monotonic progress track outside the fading wrapper */}
      <div
        style={{
          position: "absolute",
          zIndex: 5,
          left: safe.paddingX,
          right: safe.paddingX,
          bottom: progressBottom,
          height: 6,
          backgroundColor: palette.border,
          borderRadius: 999,
          overflow: "hidden",
        }}
      >
        <div
          style={{
            width: `${barProgress * 100}%`,
            height: "100%",
            backgroundColor: palette.accent_primary,
          }}
        />
      </div>

      {/* Steady two-column brand & attribution footer inset clear of Gate A safe margins */}
      <div
        style={{
          position: "absolute",
          zIndex: 5,
          left: safe.paddingX,
          right: safe.paddingX,
          bottom: footerBottom,
          height: safe.footerHeight,
          backgroundColor: palette.footer_bg,
          color: palette.footer_text,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 16,
          paddingInline: 24,
          fontSize: isPortrait ? 20 : 18,
          fontWeight: 500,
          border: `1px solid ${palette.border}`,
          borderRadius: 10,
        }}
      >
        <span style={{ fontWeight: 700, flexShrink: 0, letterSpacing: -0.2 }}>
          Lucidia Lab
        </span>
        <span
          style={{
            opacity: 0.88,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
            minWidth: 0,
          }}
        >
          {attributionFooter || mediaCtx.attributionFooter || ""}
        </span>
      </div>
    </AbsoluteFill>
  );
};
