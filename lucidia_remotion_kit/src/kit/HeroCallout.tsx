/**
 * @fileoverview Choreographed opening `HeroCallout` component with 4-stage spring
 * entrance, headline clip-mask reveal, expanding accent bar, continuous push, and
 * mid-beat luminous light-sheen sweep (zero `Math.sin`, internal re-export only).
 */

import React from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";
import { LucideGlyph, LucideIconName } from "./icons";
import { BeatDurationContext, EnergyTierContext } from "./MediaLayer";
import { resolveHeroChoreography } from "./motionPresets";
import { AspectProfile, LucidiaPalette } from "./tokens";

/** Props for `HeroCallout`. */
export interface HeroCalloutProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly title: string;
  readonly subtitle?: string;
  readonly icon?: LucideIconName;
  readonly badge?: string;
}

/** Choreographed opening hero card with staggered reveal and living mid-beat sheen. */
export const HeroCallout: React.FC<HeroCalloutProps> = ({
  palette,
  aspectProfile,
  title,
  subtitle,
  icon = "cpu",
  badge,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const energyTier = React.useContext(EnergyTierContext);
  const isPortrait =
    aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  const isEditorialLight =
    palette?.name === "editorial_light" || (palette?.background || "").toUpperCase() === "#FAF7F2";
  // Drive multi-stage entrance + continuous hold push from BeatDurationContext & EnergyTier.
  const choreo = resolveHeroChoreography({
    frame,
    fps,
    beatDurationInFrames: beatDurCtx ?? compDuration,
    energyTier,
  });
  const cardBg = isEditorialLight ? "rgba(255, 255, 255, 0.90)" : "rgba(15, 23, 42, 0.86)";
  const sheenColor = isEditorialLight ? `${palette.accent_primary}1A` : "rgba(255, 255, 255, 0.12)";

  return (
    <div
      style={{
        position: "relative",
        overflow: "hidden",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        alignSelf: "center",
        textAlign: "center",
        width: "100%",
        maxWidth: isPortrait ? 900 : 1120,
        boxSizing: "border-box",
        gap: isPortrait ? 24 : 22,
        padding: isPortrait ? 44 : 56,
        backgroundColor: cardBg,
        border: `2px solid ${isEditorialLight ? `${palette.accent_primary}33` : palette.border}`,
        borderRadius: 28,
        boxShadow: isEditorialLight
          ? "0 24px 60px rgba(37, 99, 235, 0.12), 0 6px 20px rgba(15, 23, 42, 0.06)"
          : "0 22px 58px rgba(2, 6, 23, 0.45)",
        opacity: choreo.cardOpacity,
        transform: `translateY(${choreo.cardY.toFixed(2)}px) scale(${choreo.cardScale.toFixed(4)})`,
      }}
    >
      {/* Mid-beat diagonal luminous sheen gliding cleanly across the translucent hero card */}
      <div
        aria-hidden="true"
        style={{
          position: "absolute",
          inset: 0,
          pointerEvents: "none",
          background: `linear-gradient(115deg, transparent 34%, ${sheenColor} 50%, transparent 66%)`,
          transform: `translateX(${choreo.sheenPct.toFixed(1)}%)`,
        }}
      />
      {/* Stage 1: Icon badge pops in with tactile spring rotation settle */}
      <div
        style={{
          position: "relative",
          width: isPortrait ? 96 : 104,
          height: isPortrait ? 96 : 104,
          borderRadius: 24,
          backgroundColor: isEditorialLight ? "#EFF6FF" : palette.surface_alt,
          border: `2.5px solid ${palette.accent_primary}`,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          transform: `scale(${choreo.iconScale.toFixed(4)}) rotate(${choreo.iconRotateDeg.toFixed(2)}deg)`,
        }}
      >
        <LucideGlyph name={icon} color={palette.accent_primary} size={isPortrait ? 48 : 54} />
      </div>
      {/* Stage 2: Optional badge pill glides in smoothly */}
      {badge ? (
        <span
          style={{
            position: "relative",
            padding: "8px 22px",
            borderRadius: 999,
            backgroundColor: isEditorialLight ? "#EFF6FF" : palette.surface_alt,
            border: `1.5px solid ${palette.accent_primary}44`,
            color: palette.accent_primary,
            fontSize: isPortrait ? 22 : 20,
            fontWeight: 700,
            letterSpacing: 0.4,
            opacity: choreo.badgeOpacity,
            transform: `translateY(${choreo.badgeY.toFixed(2)}px)`,
          }}
        >
          {badge}
        </span>
      ) : null}
      {/* Stage 3: Headline unveils via clean upward clip-mask wipe */}
      <div
        style={{
          position: "relative",
          fontSize: isPortrait ? 58 : 64,
          fontWeight: 800,
          lineHeight: 1.1,
          letterSpacing: -1.1,
          color: palette.text_primary,
          maxWidth: isPortrait ? 820 : 980,
          clipPath: choreo.titleClipPath,
          transform: `translateY(${choreo.titleY.toFixed(2)}px)`,
        }}
      >
        {title}
      </div>
      {/* Animated horizontal accent rule expanding from center between headline and subtitle */}
      <div
        aria-hidden="true"
        style={{
          position: "relative",
          width: isPortrait ? 136 : 164,
          height: 5,
          borderRadius: 999,
          background: `linear-gradient(90deg, ${palette.accent_primary}, ${palette.accent_secondary})`,
          transform: `scaleX(${choreo.ruleScaleX.toFixed(4)})`,
          transformOrigin: "center center",
        }}
      />
      {/* Stage 4: Subtitle glides smoothly into resting position */}
      {subtitle ? (
        <div
          style={{
            position: "relative",
            fontSize: isPortrait ? 30 : 31,
            lineHeight: 1.38,
            color: palette.text_secondary,
            maxWidth: isPortrait ? 780 : 920,
            opacity: choreo.subtitleOpacity,
            transform: `translateY(${choreo.subtitleY.toFixed(2)}px)`,
          }}
        >
          {subtitle}
        </div>
      ) : null}
    </div>
  );
};
