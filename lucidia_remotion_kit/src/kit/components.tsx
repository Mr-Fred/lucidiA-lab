/**
 * @fileoverview Clean-room SaaS/editorial Remotion motion components
 * (`HeroCallout`, `ComparisonSplit`, `FeatureGrid`) plus internal re-exports of
 * `FlowDiagram`, `CodeWindow`, `MetricBars`, and `MockupFrame` (16 exports locked).
 */

import React from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { CornerBrackets, GhostCardSkeleton } from "./AmbientBackdrop";
import { LucideGlyph, LucideIconName } from "./icons";
import { BeatDurationContext, EnergyTierContext } from "./MediaLayer";
import {
  ChoreographyPreset,
  SpotlightStyle,
  activeIndexForFrame,
  computeBeatStagger,
  defaultSpotlightForPalette,
  isBracketSpotlight,
  isDarkPalette,
  isGhostSlot,
  resolveCascadeEntry,
  resolveGhostSlotStyle,
  resolveIconPopScale,
  resolveProgressiveCardEntry,
  resolveSpotlightProgress,
  springConfigForTier,
} from "./motionPresets";
import { AspectProfile, EDITORIAL_LIGHT, LucidiaPalette } from "./tokens";

export { activeIndexForFrame, computeBeatStagger };

/** Props for `HeroCallout`. */
export interface HeroCalloutProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly title: string;
  readonly subtitle?: string;
  readonly icon?: LucideIconName;
  readonly badge?: string;
}

/** Staggered opening hero card with 0ms/80ms/160ms kinetic choreography and light sheen. */
export const HeroCallout: React.FC<HeroCalloutProps> = ({
  palette = EDITORIAL_LIGHT,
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
  const beatDur = Math.max(1, beatDurCtx ?? compDuration);
  const isPortrait =
    aspectProfile === "PORTRAIT_9X16" ||
    (aspectProfile !== "LANDSCAPE_16X9" && height > width);

  // Staggered kinetic choreography: icon (0ms) -> title clip-reveal (80ms) -> subtitle (160ms).
  const cfg = springConfigForTier(energyTier);
  const iconPop = spring({ frame: Math.max(0, frame), fps, config: cfg });
  const titleDelay = Math.max(2, Math.round(fps * 0.08));
  const subDelay = Math.max(4, Math.round(fps * 0.16));
  const titleEnter = spring({ frame: Math.max(0, frame - titleDelay), fps, config: cfg });
  const subEnter = spring({ frame: Math.max(0, frame - subDelay), fps, config: cfg });
  // Keep frame 0 shell immediately visible (>= 0.92) while accent bar & sheen glide across beat.
  const cardOpacity = interpolate(iconPop, [0, 1], [0.92, 1]);
  const livingScale = interpolate(frame, [0, beatDur], [0.99, 1.015], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  // Reveal headline via vertical clip-path wipe synchronized to titleEnter.
  const titleClipPct = Math.max(0, (1 - titleEnter) * 100);
  // Expand gradient accent bar from 0% -> 100% beneath the opening title.
  const accentRulePct = interpolate(titleEnter, [0, 1], [0, 100], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const sheenX = interpolate(frame, [Math.round(beatDur * 0.28), Math.round(beatDur * 0.72)], [-40, 140], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });

  const isEditorialLight =
    palette?.name === "editorial_light" ||
    (palette?.background || "").toUpperCase() === "#FAF7F2";
  // Translucent card lets vivid Beat 1 margin artwork frame the headline cleanly.
  const cardBg = isEditorialLight
    ? "rgba(255, 255, 255, 0.90)"
    : "rgba(15, 23, 42, 0.86)";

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
        gap: isPortrait ? 26 : 22,
        padding: isPortrait ? 44 : 56,
        backgroundColor: cardBg,
        border: `2px solid ${palette.border}`,
        borderRadius: 28,
        boxShadow: isEditorialLight
          ? "0 22px 54px rgba(15, 23, 42, 0.10)"
          : "0 22px 54px rgba(2, 6, 23, 0.45)",
        opacity: cardOpacity,
        transform: `scale(${livingScale.toFixed(4)})`,
      }}
    >
      {/* Mid-beat diagonal light-sheen sweep keeping opening hero frame alive */}
      <div
        aria-hidden="true"
        style={{
          position: "absolute",
          inset: 0,
          pointerEvents: "none",
          background: isEditorialLight
            ? `linear-gradient(115deg, transparent ${sheenX - 18}%, rgba(37,99,235,0.08) ${sheenX}%, transparent ${sheenX + 18}%)`
            : `linear-gradient(115deg, transparent ${sheenX - 18}%, rgba(255,255,255,0.08) ${sheenX}%, transparent ${sheenX + 18}%)`,
        }}
      />
      <div
        style={{
          width: isPortrait ? 96 : 104,
          height: isPortrait ? 96 : 104,
          borderRadius: 24,
          backgroundColor: palette.surface_alt,
          border: `2px solid ${palette.accent_primary}`,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          transform: `scale(${interpolate(iconPop, [0, 1], [0.84, 1]).toFixed(3)}) rotate(${interpolate(iconPop, [0, 1], [-8, 0]).toFixed(2)}deg)`,
        }}
      >
        <LucideGlyph name={icon} color={palette.accent_primary} size={isPortrait ? 48 : 54} />
      </div>
      {badge ? (
        <span
          style={{
            padding: "8px 20px",
            borderRadius: 999,
            backgroundColor: palette.surface_alt,
            color: palette.accent_primary,
            fontSize: isPortrait ? 22 : 20,
            fontWeight: 700,
            letterSpacing: 0.4,
            opacity: interpolate(iconPop, [0, 1], [0.85, 1]),
            transform: `translateY(${interpolate(iconPop, [0, 1], [10, 0]).toFixed(1)}px)`,
          }}
        >
          {badge}
        </span>
      ) : null}
      <div
        style={{
          fontSize: isPortrait ? 58 : 64,
          fontWeight: 800,
          lineHeight: 1.1,
          letterSpacing: -1.1,
          color: palette.text_primary,
          maxWidth: isPortrait ? 820 : 980,
          clipPath: `inset(0% 0% ${titleClipPct.toFixed(1)}% 0%)`,
          transform: `translateY(${interpolate(titleEnter, [0, 1], [14, 0]).toFixed(1)}px)`,
        }}
      >
        {title}
      </div>
      {/* Animated expanding gradient accent bar (width 0% -> 100%) */}
      <div
        aria-hidden="true"
        style={{
          width: isPortrait ? 220 : 280,
          height: 5,
          borderRadius: 999,
          backgroundColor: `${palette.accent_primary}20`,
          overflow: "hidden",
        }}
      >
        <div
          style={{
            width: `${accentRulePct.toFixed(1)}%`,
            height: "100%",
            borderRadius: 999,
            background: `linear-gradient(90deg, ${palette.accent_primary}, ${palette.accent_secondary})`,
          }}
        />
      </div>
      {subtitle ? (
        <div
          style={{
            fontSize: isPortrait ? 30 : 31,
            lineHeight: 1.38,
            color: palette.text_secondary,
            maxWidth: isPortrait ? 780 : 920,
            opacity: interpolate(subEnter, [0, 1], [0.2, 1]),
            transform: `translateY(${interpolate(subEnter, [0, 1], [16, 0]).toFixed(1)}px)`,
          }}
        >
          {subtitle}
        </div>
      ) : null}
    </div>
  );
};

/** Semantic accent polarity for each side of `ComparisonSplit`. */
export type ComparisonTone = "neutral" | "positive" | "warning" | "negative";

/** Props for `ComparisonSplit`. */
export interface ComparisonSplitProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly leftTitle: string;
  readonly leftItems?: readonly string[];
  readonly leftBody?: string;
  readonly rightTitle: string;
  readonly rightItems?: readonly string[];
  readonly rightBody?: string;
  readonly leftIcon?: LucideIconName;
  readonly rightIcon?: LucideIconName;
  readonly leftTone?: ComparisonTone;
  readonly rightTone?: ComparisonTone;
  readonly cueFrames?: readonly number[];
  readonly spotlightStyle?: SpotlightStyle;
  readonly choreography?: ChoreographyPreset;
}

// Resolve column accent and icon polarity — never force emerald/check unless tone === "positive".
function resolveComparisonStyle(
  tone: ComparisonTone,
  side: "left" | "right",
  palette: LucidiaPalette,
  dark: boolean,
): { readonly accent: string; readonly defaultIcon: LucideIconName } {
  // Negative tone renders coral/rose with alert glyph (never emerald/check).
  if (tone === "negative") {
    return { accent: dark ? "#FB7185" : "#E11D48", defaultIcon: "alert" };
  }
  if (tone === "warning") {
    return { accent: palette.accent_warning, defaultIcon: "alert" };
  }
  if (tone === "positive") {
    return { accent: palette.accent_positive, defaultIcon: "check" };
  }
  return side === "left"
    ? { accent: palette.accent_primary, defaultIcon: "layers" }
    : { accent: palette.accent_secondary, defaultIcon: "arrow_right" };
}

/** Progressive comparison cards with BeatDurationContext 2-step spotlight and semantic tones. */
export const ComparisonSplit: React.FC<ComparisonSplitProps> = ({
  palette = EDITORIAL_LIGHT,
  aspectProfile,
  leftTitle,
  leftItems,
  leftBody,
  rightTitle,
  rightItems,
  rightBody,
  leftIcon,
  rightIcon,
  leftTone = "neutral",
  rightTone = "neutral",
  cueFrames,
  spotlightStyle,
  choreography,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const isPortrait =
    aspectProfile === "PORTRAIT_9X16" ||
    (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Accept both array items and singular body strings so LLM prop drift never crashes runtime.
  const resolvedLeft = leftItems ?? (leftBody ? [leftBody] : []);
  const resolvedRight = rightItems ?? (rightBody ? [rightBody] : []);
  const beatDur = Math.max(1, beatDurCtx ?? compDuration);
  // Hand off active focus from left to right at ~48% of beat duration (or explicit cueFrames[1]).
  const firstCue = cueFrames?.[0] ?? 0;
  const secondCue =
    cueFrames?.[1] ??
    Math.max(firstCue + Math.round(fps * 0.45), Math.round(beatDur * 0.48));
  // Spring the right card progressively onto canvas when its narration phase begins (~22% or cue).
  const rightRevealCue = Math.min(
    secondCue,
    Math.max(firstCue + Math.round(fps * 0.35), Math.round(beatDur * 0.22)),
  );
  const transitionHalf = Math.max(4, Math.round(fps * 0.14));
  // Cross-transition active spotlight smoothly from left card to right card.
  const rightFocusWeight = interpolate(
    frame,
    [secondCue - transitionHalf, secondCue + transitionHalf],
    [0, 1],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
  );
  const leftFocusWeight = 1 - rightFocusWeight;

  const dark = isDarkPalette(palette);
  const leftStyle = resolveComparisonStyle(leftTone, "left", palette, dark);
  const rightStyle = resolveComparisonStyle(rightTone, "right", palette, dark);
  const energyTier = React.useContext(EnergyTierContext);
  const resolvedSpotlight = spotlightStyle ?? defaultSpotlightForPalette(palette);

  // Shared column renderer keeping left card visible at frame 0 and springing right progressively.
  const renderColumn = (
    title: string,
    items: readonly string[],
    icon: LucideIconName,
    accent: string,
    revealCue: number,
    focusWeight: number,
    colIdx: number,
    railStart: number,
    railEnd: number,
  ) => {
    const isSpot = focusWeight >= 0.5;
    const prog = resolveProgressiveCardEntry({
      frame,
      fps,
      index: colIdx,
      cueFrame: revealCue,
      energyTier,
    });
    const cascade = choreography
      ? resolveCascadeEntry({
          frame,
          fps,
          index: colIdx,
          cueFrame: revealCue,
          choreography,
          isActive: isSpot,
          energyTier,
        })
      : undefined;
    // Keep inactive column fully legible (>= 0.76) while visibly shifting active spotlight.
    const focusOpacity = interpolate(focusWeight, [0, 1], [0.76, 1]);
    const focusScale = interpolate(focusWeight, [0, 1], [0.99, 1.016]);
    const focusLift = interpolate(focusWeight, [0, 1], [0, -4]);
    // Combine progressive entry with spotlight dimming while keeping text crisp.
    const colOpacity =
      choreography === "focus_dimming_spotlight"
        ? prog.opacity * (isSpot ? 1 : 0.72)
        : prog.opacity * focusOpacity;

    return (
      <div
        style={{
          position: "relative",
          flex: 1,
          minWidth: 0,
          minHeight: isPortrait ? 240 : 320,
          backgroundColor: isSpot && !dark ? "#EFF6FF" : palette.surface,
          border: `3px solid ${isSpot ? accent : palette.border}`,
          borderTop: `8px solid ${accent}`,
          borderRadius: 22,
          padding: isPortrait ? 34 : 42,
          boxShadow: isSpot
            ? dark
              ? `0 20px 44px rgba(2, 6, 23, 0.52), 0 0 0 2px ${accent}44, inset 0 1px 0 rgba(255, 255, 255, 0.14)`
              : `0 18px 40px rgba(15, 23, 42, 0.16), 0 0 0 2px ${accent}33`
            : "0 6px 18px rgba(15, 23, 42, 0.05)",
          display: "flex",
          flexDirection: "column",
          justifyContent: "flex-start",
          gap: 24,
          opacity: colOpacity,
          transform: `translateY(${prog.translateY + focusLift}px) scale(${(prog.scale * focusScale).toFixed(4)})`,
          clipPath: cascade?.clipPath,
          filter: cascade?.filter,
        }}
      >
        <CornerBrackets
          active={isSpot && isBracketSpotlight(resolvedSpotlight)}
          accent={accent}
          cueFrame={railStart}
          isDark={dark}
        />
        <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
          <span
            style={{
              display: "inline-flex",
              transform: `scale(${resolveIconPopScale({ frame, fps, cueFrame: railStart, isActive: isSpot, energyTier }).toFixed(3)})`,
            }}
          >
            <LucideGlyph name={icon} color={accent} size={34} />
          </span>
          <span style={{ fontSize: isPortrait ? 34 : 32, fontWeight: 800, color: palette.text_primary }}>
            {title}
          </span>
        </div>
        <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          {items.map((item, idx) => (
            <div
              key={`${title}-${idx}`}
              style={{
                padding: "16px 20px",
                borderRadius: 14,
                backgroundColor: palette.surface_alt,
                fontSize: isPortrait ? 25 : 23,
                lineHeight: 1.38,
                color: palette.text_secondary,
              }}
            >
              {item}
            </div>
          ))}
        </div>
        {isSpot ? (
          <div
            aria-hidden="true"
            style={{
              position: "absolute",
              left: 20,
              right: 20,
              bottom: 8,
              height: 4,
              borderRadius: 999,
              backgroundColor: `${accent}24`,
              overflow: "hidden",
            }}
          >
            <div
              style={{
                width: `${(resolveSpotlightProgress({ frame, startFrame: railStart, endFrame: railEnd, isActive: isSpot }) * 100).toFixed(1)}%`,
                height: "100%",
                borderRadius: 999,
                backgroundColor: accent,
              }}
            />
          </div>
        ) : null}
      </div>
    );
  };

  return (
    <div
      style={{
        display: "flex",
        flexDirection: isPortrait ? "column" : "row",
        alignItems: "stretch",
        gap: isPortrait ? 22 : 32,
        width: "100%",
      }}
    >
      {renderColumn(
        leftTitle,
        resolvedLeft,
        leftIcon ?? leftStyle.defaultIcon,
        leftStyle.accent,
        firstCue,
        leftFocusWeight,
        0,
        firstCue,
        secondCue,
      )}
      {renderColumn(
        rightTitle,
        resolvedRight,
        rightIcon ?? rightStyle.defaultIcon,
        rightStyle.accent,
        rightRevealCue,
        rightFocusWeight,
        1,
        secondCue,
        beatDur,
      )}
    </div>
  );
};

/** Single card entry rendered by `FeatureGrid`. */
export interface FeatureCardItem {
  readonly title: string;
  readonly body?: string;
  readonly icon?: LucideIconName;
}

/** Props for `FeatureGrid`. */
export interface FeatureGridProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly cards: readonly FeatureCardItem[];
  readonly cueFrames?: readonly number[];
  readonly spotlightStyle?: SpotlightStyle;
  readonly choreography?: ChoreographyPreset;
}

/** Responsive 2-column (16:9) or single-column (9:16) feature grid with progressive reveals. */
export const FeatureGrid: React.FC<FeatureGridProps> = ({
  palette = EDITORIAL_LIGHT,
  aspectProfile,
  cards,
  cueFrames,
  spotlightStyle,
  choreography,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const isPortrait =
    aspectProfile === "PORTRAIT_9X16" ||
    (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Guard optional cards array so undefined runtime props fail gracefully.
  const safeCards = cards ?? [];
  const beatDur = Math.max(1, beatDurCtx ?? compDuration);
  const defaultStagger = computeBeatStagger(fps, beatDur, safeCards.length);
  // Auto-distribute card reveals & spotlights across ~55% of beat when cueFrames is omitted.
  const effectiveCues =
    cueFrames && cueFrames.length > 0
      ? cueFrames
      : safeCards.map((_, idx) => idx * defaultStagger);
  const activeIdx = activeIndexForFrame(frame, effectiveCues, safeCards.length);
  const dark = isDarkPalette(palette);
  const energyTier = React.useContext(EnergyTierContext);
  const resolvedSpotlight = spotlightStyle ?? defaultSpotlightForPalette(palette);

  const gridCols = isPortrait
    ? "1fr"
    : safeCards.length === 3
      ? "repeat(3, minmax(0, 1fr))"
      : "repeat(2, minmax(0, 1fr))";

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: gridCols,
        gap: isPortrait ? 20 : 28,
        width: "100%",
      }}
    >
      {safeCards.map((card, idx) => {
        const cue = effectiveCues[idx] ?? idx * defaultStagger;
        const nextCue = effectiveCues[idx + 1] ?? beatDur;
        const isSpot = idx === activeIdx;
        const prog = resolveProgressiveCardEntry({
          frame,
          fps,
          index: idx,
          cueFrame: cue,
          energyTier,
        });
        const cascade = choreography
          ? resolveCascadeEntry({
              frame,
              fps,
              index: idx,
              cueFrame: cue,
              choreography,
              isActive: isSpot,
              energyTier,
            })
          : undefined;
        // Static crisp spotlight scale elevation without sine-wave wobble.
        // Apply crisp spotlight elevation without trig wobble or blur.
        const spotScale = isSpot ? 1.018 : 1;
        // Omit redundant body line when a generated scene mirrors title verbatim.
        const cardTitle = typeof card.title === "string" ? card.title.trim() : "";
        const cardBody = typeof card.body === "string" ? card.body.trim() : "";
        const hasBody = cardBody.length > 0 && cardBody.toLowerCase() !== cardTitle.toLowerCase();
        const isGhost = isGhostSlot(idx, activeIdx, prog.opacity);
        const ghostStyle = resolveGhostSlotStyle(palette, dark);
        const cardOpacity =
          choreography === "focus_dimming_spotlight"
            ? prog.opacity * (isSpot ? 1 : 0.72)
            : prog.opacity;
        return (
          <div
            key={`${card.title}-${idx}`}
            data-slot-state={isGhost ? "ghost" : "active"}
            aria-hidden={isGhost ? "true" : undefined}
            style={{
              position: "relative",
              minHeight: isPortrait ? 132 : 164,
              backgroundColor: isGhost
                ? ghostStyle.backgroundColor
                : isSpot && !dark
                  ? "#EFF6FF"
                  : palette.surface,
              border: isGhost
                ? ghostStyle.border
                : `3px solid ${isSpot ? palette.accent_primary : palette.border}`,
              borderRadius: 22,
              padding: isPortrait ? 28 : 34,
              boxShadow: isGhost
                ? ghostStyle.boxShadow
                : isSpot
                  ? dark
                    ? "0 18px 38px rgba(2, 6, 23, 0.50), inset 0 1px 0 rgba(255, 255, 255, 0.14)"
                    : "0 16px 36px rgba(37, 99, 235, 0.14)"
                  : dark
                    ? "0 8px 22px rgba(2, 6, 23, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.08)"
                    : "0 6px 18px rgba(15, 23, 42, 0.05)",
              display: "flex",
              flexDirection: "column",
              justifyContent: isGhost ? "center" : hasBody ? "flex-start" : "center",
              gap: hasBody ? 14 : 0,
              opacity: isGhost ? ghostStyle.opacity : cardOpacity,
              transform: isGhost
                ? "none"
                : `translateY(${prog.translateY + (isSpot ? -3 : 0)}px) scale(${(prog.scale * spotScale).toFixed(4)})`,
              clipPath: isGhost ? undefined : cascade?.clipPath,
              filter: isGhost ? undefined : cascade?.filter,
            }}
          >
            {isGhost ? (
              <GhostCardSkeleton palette={palette} />
            ) : (
              <>
                <CornerBrackets
                  active={isSpot && isBracketSpotlight(resolvedSpotlight)}
                  accent={palette.accent_primary}
                  cueFrame={cue}
                  isDark={dark}
                />
                <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
                  {card.icon ? (
                    <span
                      style={{
                        display: "inline-flex",
                        transform: `scale(${resolveIconPopScale({ frame, fps, cueFrame: cue, isActive: isSpot, energyTier }).toFixed(3)})`,
                      }}
                    >
                      <LucideGlyph
                        name={card.icon}
                        color={isSpot ? palette.accent_primary : palette.accent_secondary}
                        size={30}
                      />
                    </span>
                  ) : null}
                  <span
                    style={{
                      fontSize: isPortrait ? 30 : 28,
                      fontWeight: 800,
                      color: palette.text_primary,
                    }}
                  >
                    {card.title}
                  </span>
                </div>
                {hasBody ? (
                  <div
                    style={{
                      fontSize: isPortrait ? 25 : 23,
                      lineHeight: 1.4,
                      color: palette.text_secondary,
                    }}
                  >
                    {card.body}
                  </div>
                ) : null}
                {/* Active spotlight progress rail filling smoothly across card cue window */}
                {isSpot ? (
                  <div
                    aria-hidden="true"
                    style={{
                      position: "absolute",
                      left: 18,
                      right: 18,
                      bottom: 8,
                      height: 4,
                      borderRadius: 999,
                      backgroundColor: `${palette.accent_primary}24`,
                      overflow: "hidden",
                    }}
                  >
                    <div
                      style={{
                        width: `${(resolveSpotlightProgress({ frame, startFrame: cue, endFrame: nextCue, isActive: isSpot }) * 100).toFixed(1)}%`,
                        height: "100%",
                        borderRadius: 999,
                        backgroundColor: palette.accent_primary,
                      }}
                    />
                  </div>
                ) : null}
              </>
            )}
          </div>
        );
      })}
    </div>
  );
};

// Re-export extracted FlowDiagram, CodeWindow, MetricBars, and MockupFrame (16 exports locked).
export { FlowDiagram } from "./FlowDiagram";
export type { FlowDiagramProps, FlowNode } from "./FlowDiagram";
export { CodeWindow, MetricBars } from "./CodeAndMetrics";
export type { CodeWindowProps, MetricBarItem, MetricBarsProps } from "./CodeAndMetrics";
export { MockupFrame } from "./MockupFrame";
export type { MockupFrameProps, MockupVariant } from "./MockupFrame";
