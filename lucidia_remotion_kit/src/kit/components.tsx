/**
 * @fileoverview Clean-room SaaS/editorial Remotion motion components
 * (`HeroCallout`, `FlowDiagram`, `ComparisonSplit`, `FeatureGrid`, `CodeWindow`,
 * `MetricBars`, `MockupFrame`) driven by crisp spring choreography, beat-paced
 * spotlights, and animated SVG data-packet connectors.
 */

import React from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { CornerBrackets } from "./AmbientBackdrop";
import { LucideGlyph, LucideIconName } from "./icons";
import {
  ChoreographyPreset,
  SpotlightStyle,
  defaultSpotlightForPalette,
  isBracketSpotlight,
  isDarkPalette,
  resolveCascadeEntry,
  resolveMetricRollUp,
  springConfigForTier,
} from "./motionPresets";
import { BeatDurationContext, EnergyTierContext, MediaAssetsContext, SplitPaneContext } from "./MediaLayer";
import { AspectProfile, LucidiaPalette, ScriptDirection } from "./tokens";

// Distribute omitted item cues evenly across 75% of the active beat window.
export function computeBeatStagger(fps: number, beatDurationInFrames: number, count: number): number {
  const safeBeatDur = Math.max(1, beatDurationInFrames);
  return Math.max(
    Math.round(fps * 0.45),
    Math.floor((safeBeatDur * 0.75) / Math.max(1, count)),
  );
}

// Resolve the active spotlight item index for the current beat-local frame.
export function activeIndexForFrame(
  frame: number,
  cueFrames: readonly number[] | undefined,
  count: number,
): number {
  if (!cueFrames || cueFrames.length === 0 || count === 0) {
    return count - 1;
  }
  // Return -1 before the first cue so items start dimmed until cued.
  let idx = -1;
  for (let i = 0; i < Math.min(cueFrames.length, count); i += 1) {
    if (frame >= cueFrames[i]) {
      idx = i;
    }
  }
  return idx;
}

/** Props for `HeroCallout`. */
export interface HeroCalloutProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly title: string;
  readonly subtitle?: string;
  readonly icon?: LucideIconName;
  readonly badge?: string;
}

/** Translucent opening hero card letting outer backdrop artwork frame the headline cleanly. */
export const HeroCallout: React.FC<HeroCalloutProps> = ({
  palette,
  aspectProfile,
  title,
  subtitle,
  icon = "cpu",
  badge,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Crisp spring entrance with zero ambient sine wobble.
  const enter = spring({ frame, fps, config: { damping: 16, stiffness: 120 } });
  const scale = interpolate(enter, [0, 1], [0.94, 1]);
  const isEditorialLight =
    palette.name === "editorial_light" ||
    palette.background.toUpperCase() === "#FAF7F2";
  // Translucent card lets vivid Beat 1 margin artwork peek around the frame.
  const cardBg = isEditorialLight
    ? "rgba(255, 255, 255, 0.88)"
    : "rgba(15, 23, 42, 0.86)";

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        alignSelf: "center",
        textAlign: "center",
        width: "100%",
        maxWidth: isPortrait ? 900 : 1120,
        boxSizing: "border-box",
        gap: isPortrait ? 28 : 24,
        padding: isPortrait ? 44 : 56,
        backgroundColor: cardBg,
        border: `2px solid ${palette.border}`,
        borderRadius: 28,
        boxShadow: "0 20px 54px rgba(15, 23, 42, 0.14)",
        opacity: enter,
        transform: `scale(${scale})`,
      }}
    >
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
        }}
      >
        {title}
      </div>
      {subtitle ? (
        <div
          style={{
            fontSize: isPortrait ? 30 : 31,
            lineHeight: 1.38,
            color: palette.text_secondary,
            maxWidth: isPortrait ? 780 : 920,
          }}
        >
          {subtitle}
        </div>
      ) : null}
    </div>
  );
};

/** Single node descriptor rendered by `FlowDiagram`. */
export interface FlowNode {
  readonly id: string;
  readonly label: string;
  readonly icon?: LucideIconName;
}

/** Props for `FlowDiagram`. */
export interface FlowDiagramProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly nodes: readonly FlowNode[];
  readonly edges: readonly (readonly [string, string])[];
  readonly cueFrames?: readonly number[];
  readonly direction?: ScriptDirection;
  readonly spotlightStyle?: SpotlightStyle;
  readonly choreography?: ChoreographyPreset;
}

/** Responsive flow diagram with animated SVG path-draw connectors and RTL mirroring. */
export const FlowDiagram: React.FC<FlowDiagramProps> = ({
  palette,
  aspectProfile,
  nodes,
  edges,
  cueFrames,
  direction = "LTR",
  spotlightStyle,
  choreography,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const inSplitPane = React.useContext(SplitPaneContext);
  const beatDurCtx = React.useContext(BeatDurationContext);
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Stack vertically inside portrait Shorts and narrow 16:9 split panes to prevent overflow.
  const stackVertical = isPortrait || inSplitPane;
  const isRtlLandscape = !stackVertical && direction === "RTL";
  // Guard optional array props so runtime undefined inputs never crash bundle evaluation.
  const safeNodes = nodes ?? [];
  const safeEdges = edges ?? [];
  const defaultStagger = computeBeatStagger(fps, beatDurCtx ?? compDuration, safeNodes.length);
  // Auto-distribute spotlight & connector cues across the beat when cueFrames is omitted.
  const effectiveCues =
    cueFrames && cueFrames.length > 0
      ? cueFrames
      : safeNodes.map((_, idx) => idx * defaultStagger);
  const activeIdx = activeIndexForFrame(frame, effectiveCues, safeNodes.length);
  // Index declared edges once for O(1) connector arrow lookups while rendering nodes.
  const edgeSet = new Set(safeEdges.map(([from, to]) => `${from}->${to}`));
  const compactSplit = inSplitPane && !isPortrait;
  const dark = isDarkPalette(palette);
  const energyTier = React.useContext(EnergyTierContext);
  const resolvedSpotlight = spotlightStyle ?? defaultSpotlightForPalette(palette);

  return (
    <div
      style={{
        display: "flex",
        flexDirection: stackVertical ? "column" : "row",
        alignItems: "center",
        justifyContent: "center",
        gap: compactSplit ? 10 : isPortrait ? 18 : 20,
        width: "100%",
        boxSizing: "border-box",
      }}
    >
      {safeNodes.map((node, idx) => {
        const cue = effectiveCues[idx] ?? idx * defaultStagger;
        const isCurrent = idx === activeIdx;
        const entry = resolveCascadeEntry({
          frame,
          fps,
          index: idx,
          cueFrame: cue,
          choreography,
          direction,
          isActive: isCurrent,
          energyTier,
        });
        const hasNextEdge =
          idx < safeNodes.length - 1 && edgeSet.has(`${node.id}->${safeNodes[idx + 1].id}`);
        // Drive SVG connector draw and glowing data-packet pulse across the transition window.
        const nextCue = effectiveCues[idx + 1] ?? (idx + 1) * defaultStagger;
        const drawProgress = interpolate(frame, [nextCue - 22, nextCue + 6], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
        const pulseStart = Math.max(cue, Math.min(cue + Math.round(fps * 0.15), nextCue - 2));
        const pulseEnd = Math.max(pulseStart + 1, nextCue + Math.round(fps * 0.12));
        const packetProgress = interpolate(frame, [pulseStart, pulseEnd], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
        const packetX = interpolate(packetProgress, [0, 1], [4, 30]);
        const packetOpacity = interpolate(packetProgress, [0, 0.08, 0.9, 1], [0, 1, 1, 0], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
        const strokeColor =
          isCurrent || drawProgress >= 0.99
            ? palette.accent_primary
            : palette.text_secondary;
        // Rotate arrow down in stacked flows; mirror horizontally in RTL landscape (reverses pulse).
        const arrowTransform = stackVertical
          ? "rotate(90deg)"
          : isRtlLandscape
            ? "scaleX(-1)"
            : undefined;
        const arrowSize = compactSplit ? 30 : 44;

        return (
          <React.Fragment key={node.id}>
            <div
              style={{
                position: "relative",
                flex: stackVertical ? undefined : 1,
                width: stackVertical ? "96%" : undefined,
                boxSizing: "border-box",
                minHeight: compactSplit ? 84 : isPortrait ? 116 : 168,
                padding: compactSplit ? "16px 24px" : isPortrait ? "24px 28px" : "28px 24px",
                borderRadius: 20,
                backgroundColor: palette.surface,
                border: `3px solid ${isCurrent ? palette.accent_primary : palette.border}`,
                boxShadow: isCurrent
                  ? dark
                    ? `0 16px 36px rgba(15, 23, 42, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.14)`
                    : "0 14px 32px rgba(37, 99, 235, 0.16)"
                  : dark
                    ? "0 8px 22px rgba(2, 6, 23, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.08)"
                    : "0 6px 18px rgba(15, 23, 42, 0.05)",
                display: "flex",
                flexDirection: stackVertical ? "row" : "column",
                alignItems: "center",
                justifyContent: "center",
                gap: compactSplit ? 14 : 16,
                opacity: entry.opacity,
                transform: `translateY(${entry.translateY}px) scale(${entry.scale * (isCurrent ? 1.02 : 1)})`,
                clipPath: entry.clipPath,
                filter: entry.filter,
              }}
            >
              <CornerBrackets
                active={isCurrent && isBracketSpotlight(resolvedSpotlight)}
                accent={palette.accent_primary}
                cueFrame={cue}
                isDark={dark}
              />
              {node.icon ? (
                <LucideGlyph
                  name={node.icon}
                  color={isCurrent ? palette.accent_primary : palette.text_secondary}
                  size={compactSplit ? 32 : isPortrait ? 38 : 42}
                />
              ) : null}
              <span
                style={{
                  fontSize: compactSplit ? 26 : isPortrait ? 30 : 28,
                  fontWeight: 700,
                  textAlign: "center",
                  color: palette.text_primary,
                }}
              >
                {node.label}
              </span>
            </div>
            {hasNextEdge ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                  transform: arrowTransform,
                }}
              >
                {/* Animated SVG stroke-draw connector synced to spoken cue progression */}
                <svg
                  width={arrowSize}
                  height={arrowSize}
                  viewBox="0 0 36 36"
                  fill="none"
                  aria-hidden="true"
                >
                  <line
                    x1="4"
                    y1="18"
                    x2="30"
                    y2="18"
                    stroke={palette.border}
                    strokeWidth={3.5}
                    strokeLinecap="round"
                  />
                  <path
                    d="M4 18 H30"
                    pathLength={1}
                    stroke={strokeColor}
                    strokeWidth={3.5}
                    strokeLinecap="round"
                    strokeDasharray="1"
                    strokeDashoffset={1 - drawProgress}
                  />
                  <path
                    d="M22 10 L31 18 L22 26"
                    pathLength={1}
                    stroke={strokeColor}
                    strokeWidth={3.5}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeDasharray="1"
                    strokeDashoffset={1 - Math.min(1, Math.max(0, (drawProgress - 0.55) / 0.45))}
                  />
                  {/* Glowing data-packet pulse traveling start->end (mirrored cleanly in RTL) */}
                  {packetOpacity > 0.01 ? (
                    <>
                      <circle
                        cx={packetX}
                        cy={18}
                        r={5.8}
                        fill={palette.accent_primary}
                        opacity={packetOpacity * 0.28}
                      />
                      <circle
                        cx={packetX}
                        cy={18}
                        r={3.1}
                        fill={palette.accent_primary}
                        opacity={packetOpacity}
                      />
                    </>
                  ) : null}
                </svg>
              </div>
            ) : null}
          </React.Fragment>
        );
      })}
    </div>
  );
};

/** Semantic accent polarity for each side of `ComparisonSplit`. */
export type ComparisonTone = "neutral" | "positive" | "warning";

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

// Resolve accent color and default icon for a ComparisonSplit column tone.
function resolveComparisonStyle(
  tone: ComparisonTone,
  side: "left" | "right",
  palette: LucidiaPalette,
): { readonly accent: string; readonly defaultIcon: LucideIconName } {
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

/** Vertically balanced comparison cards with BeatDurationContext 2-step spotlight and semantic tones. */
export const ComparisonSplit: React.FC<ComparisonSplitProps> = ({
  palette,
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
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Accept both array items and singular body strings so LLM prop drift never crashes runtime.
  const resolvedLeft = leftItems ?? (leftBody ? [leftBody] : []);
  const resolvedRight = rightItems ?? (rightBody ? [rightBody] : []);
  const beatDur = Math.max(1, beatDurCtx ?? compDuration);
  // Hand off active focus from left to right at ~48% of beat duration (or explicit cueFrames[1]).
  const firstCue = cueFrames?.[0] ?? 0;
  const secondCue = cueFrames?.[1] ?? Math.max(firstCue + Math.round(fps * 0.45), Math.round(beatDur * 0.48));
  const rightEnterDelay = Math.min(secondCue, firstCue + Math.round(fps * 0.55));
  const transitionHalf = Math.max(4, Math.round(fps * 0.14));
  const rightFocusWeight = interpolate(
    frame,
    [secondCue - transitionHalf, secondCue + transitionHalf],
    [0, 1],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
  );
  const leftFocusWeight = 1 - rightFocusWeight;

  const leftStyle = resolveComparisonStyle(leftTone, "left", palette);
  const rightStyle = resolveComparisonStyle(rightTone, "right", palette);
  const dark = isDarkPalette(palette);
  const energyTier = React.useContext(EnergyTierContext);
  const resolvedSpotlight = spotlightStyle ?? defaultSpotlightForPalette(palette);

  // Shared column renderer keeping inactive side crisp (>= 0.76 opacity) while elevating active focus.
  const renderColumn = (
    title: string,
    items: readonly string[],
    icon: LucideIconName,
    accent: string,
    delay: number,
    focusWeight: number,
    colIdx: number,
    bracketCue: number,
  ) => {
    const isSpot = focusWeight >= 0.5;
    const enter = spring({
      frame: Math.max(0, frame - delay),
      fps,
      config: springConfigForTier(energyTier),
    });
    const cascade = choreography
      ? resolveCascadeEntry({ frame, fps, index: colIdx, cueFrame: delay, choreography, isActive: isSpot, energyTier })
      : undefined;
    // Keep inactive column fully legible (>= 0.76 >= 0.72 minimum) while visibly shifting spotlight.
    const focusOpacity = interpolate(focusWeight, [0, 1], [0.76, 1]);
    const focusScale = interpolate(focusWeight, [0, 1], [0.99, 1.016]);
    const focusLift = interpolate(focusWeight, [0, 1], [0, -4]);
    return (
      <div
        style={{
          position: "relative",
          flex: 1,
          minWidth: 0,
          minHeight: isPortrait ? 240 : 320,
          backgroundColor: palette.surface,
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
          opacity:
            choreography === "focus_dimming_spotlight" && cascade
              ? cascade.opacity
              : (cascade ? cascade.opacity : enter) * focusOpacity,
          transform: `translateY(${(cascade ? cascade.translateY : interpolate(enter, [0, 1], [20, 0])) + focusLift}px) scale(${focusScale})`,
          clipPath: cascade?.clipPath,
          filter: cascade?.filter,
        }}
      >
        <CornerBrackets
          active={isSpot && isBracketSpotlight(resolvedSpotlight)}
          accent={accent}
          cueFrame={bracketCue}
          isDark={dark}
        />
        <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
          <LucideGlyph name={icon} color={accent} size={34} />
          <span
            style={{
              fontSize: isPortrait ? 32 : 30,
              fontWeight: 800,
              color: palette.text_primary,
            }}
          >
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
      )}
      {renderColumn(
        rightTitle,
        resolvedRight,
        rightIcon ?? rightStyle.defaultIcon,
        rightStyle.accent,
        rightEnterDelay,
        rightFocusWeight,
        1,
        secondCue,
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

/** Responsive 2-column (16:9) or single-column (9:16) feature card grid with cue spotlighting. */
export const FeatureGrid: React.FC<FeatureGridProps> = ({
  palette,
  aspectProfile,
  cards,
  cueFrames,
  spotlightStyle,
  choreography,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Guard optional cards array so undefined runtime props fail gracefully.
  const safeCards = cards ?? [];
  const defaultStagger = computeBeatStagger(fps, beatDurCtx ?? compDuration, safeCards.length);
  // Auto-distribute card spotlights across the beat when cueFrames is omitted.
  const effectiveCues =
    cueFrames && cueFrames.length > 0
      ? cueFrames
      : safeCards.map((_, idx) => idx * defaultStagger);
  // Highlight whichever card matches the latest elapsed narration cue timestamp.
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
        const isSpot = idx === activeIdx;
        const entry = resolveCascadeEntry({
          frame,
          fps,
          index: idx,
          cueFrame: cue,
          choreography: choreography ?? "spring_cascade",
          isActive: isSpot,
          energyTier,
        });
        // Static crisp spotlight scale elevation without sine-wave wobble.
        const spotScale = isSpot ? 1.018 : 1;
        // Omit redundant body line when a generated scene mirrors title verbatim.
        const cardTitle = typeof card.title === "string" ? card.title.trim() : "";
        const cardBody = typeof card.body === "string" ? card.body.trim() : "";
        const hasBody = cardBody.length > 0 && cardBody.toLowerCase() !== cardTitle.toLowerCase();
        return (
          <div
            key={`${card.title}-${idx}`}
            style={{
              position: "relative",
              backgroundColor: palette.surface,
              border: `3px solid ${isSpot ? palette.accent_primary : palette.border}`,
              borderRadius: 22,
              padding: isPortrait ? 28 : 34,
              boxShadow: isSpot
                ? dark
                  ? "0 18px 38px rgba(2, 6, 23, 0.50), inset 0 1px 0 rgba(255, 255, 255, 0.14)"
                  : "0 16px 36px rgba(37, 99, 235, 0.14)"
                : dark
                  ? "0 8px 22px rgba(2, 6, 23, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.08)"
                  : "0 6px 18px rgba(15, 23, 42, 0.05)",
              display: "flex",
              flexDirection: "column",
              justifyContent: hasBody ? "flex-start" : "center",
              gap: hasBody ? 14 : 0,
              opacity: entry.opacity,
              transform: `translateY(${entry.translateY + (isSpot ? -3 : 0)}px) scale(${entry.scale * spotScale})`,
              clipPath: entry.clipPath,
              filter: entry.filter,
            }}
          >
            <CornerBrackets
              active={isSpot && isBracketSpotlight(resolvedSpotlight)}
              accent={palette.accent_primary}
              cueFrame={cue}
              isDark={dark}
            />
            <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
              {card.icon ? (
                <LucideGlyph
                  name={card.icon}
                  color={isSpot ? palette.accent_primary : palette.accent_secondary}
                  size={30}
                />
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
          </div>
        );
      })}
    </div>
  );
};

/** Props for `CodeWindow`. */
export interface CodeWindowProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly codeFontFamily: string;
  readonly code: string;
  readonly language?: string;
  readonly highlightRanges?: readonly (readonly [number, number])[];
  readonly cueFrames?: readonly number[];
  readonly choreography?: ChoreographyPreset;
}

// Lightweight dependency-free syntax tinting preserving >= 5.5:1 WCAG contrast on dark slate.
const _CODE_TOKEN_RE =
  /(\/\/.*$|#.*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\b(?:const|let|var|function|async|await|return|if|else|for|while|def|class|import|from|export|try|catch|finally|new|true|false|null|None|SELECT|FROM|WHERE|JOIN|LIMIT)\b)/g;

function renderHighlightedCodeLine(line: string): React.ReactNode {
  if (!line) {
    return " ";
  }
  const trimmed = line.trimStart();
  if (trimmed.startsWith("//") || trimmed.startsWith("#")) {
    return <span style={{ color: "#A5B4FC", fontStyle: "italic" }}>{line}</span>;
  }
  const parts: React.ReactNode[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  _CODE_TOKEN_RE.lastIndex = 0;
  while ((match = _CODE_TOKEN_RE.exec(line)) !== null) {
    if (match.index > lastIndex) {
      parts.push(line.slice(lastIndex, match.index));
    }
    const tok = match[0];
    let color = "#7DD3FC";
    if (tok.startsWith("//") || tok.startsWith("#")) {
      color = "#A5B4FC";
    } else if (tok.startsWith('"') || tok.startsWith("'") || tok.startsWith("`")) {
      color = "#86EFAC";
    }
    parts.push(
      <span key={`${match.index}-${tok}`} style={{ color }}>
        {tok}
      </span>,
    );
    lastIndex = match.index + tok.length;
  }
  if (lastIndex < line.length) {
    parts.push(line.slice(lastIndex));
  }
  return parts.length > 0 ? parts : line;
}

/** Dark Monokai code window strictly isolated in LTR with BeatDurationContext highlight auto-advance. */
export const CodeWindow: React.FC<CodeWindowProps> = ({
  palette,
  aspectProfile,
  codeFontFamily,
  code,
  language = "ts",
  highlightRanges,
  cueFrames,
  choreography,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const mediaCtx = React.useContext(MediaAssetsContext);
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  const enter = spring({ frame, fps, config: { damping: 18, stiffness: 130 } });
  const cascade = choreography
    ? resolveCascadeEntry({ frame, fps, index: 0, cueFrame: 0, choreography })
    : undefined;
  const resolvedCodeFont = codeFontFamily || mediaCtx.codeFontFamily || "DejaVu Sans Mono, monospace";
  const lines = (code ?? "").split("\n");
  const safeRanges = highlightRanges ?? [];
  // Auto-distribute highlightRanges across 75% of beat duration when cueFrames is omitted.
  const defaultStagger = computeBeatStagger(fps, beatDurCtx ?? compDuration, safeRanges.length);
  const effectiveCues =
    cueFrames && cueFrames.length > 0
      ? cueFrames
      : safeRanges.map((_, idx) => idx * defaultStagger);
  const rangeIdx = activeIndexForFrame(frame, effectiveCues, safeRanges.length);
  const activeRange = rangeIdx >= 0 ? safeRanges[rangeIdx] : undefined;
  // Support 0-based ranges gracefully if an LLM emits [0, 1] instead of 1-based [1, 2].
  const zeroBasedOffset = safeRanges.some(([start]) => start === 0) ? 1 : 0;

  // Isolate code direction strictly as LTR to preserve syntax & line-number order in RTL.
  return (
    <div
      dir="ltr"
      style={{
        width: "100%",
        unicodeBidi: "isolate",
        backgroundColor: "#1E1F29",
        borderRadius: 22,
        border: `2px solid ${palette.border}`,
        overflow: "hidden",
        opacity: cascade ? cascade.opacity : enter,
        transform: `translateY(${cascade ? cascade.translateY : interpolate(enter, [0, 1], [18, 0])}px)`,
        clipPath: cascade?.clipPath,
      }}
    >
      {/* Window chrome header bar with language badge */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "14px 22px",
          backgroundColor: "#14151C",
          borderBottom: "1px solid #334155",
        }}
      >
        <div style={{ display: "flex", gap: 10 }}>
          <span style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: "#F87171" }} />
          <span style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: "#FBBF24" }} />
          <span style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: "#34D399" }} />
        </div>
        <span style={{ fontFamily: resolvedCodeFont, fontSize: 18, color: "#CBD5E1" }}>
          {language}
        </span>
      </div>
      {/* Scroll-free wrapped code lines with active cue band and high-contrast syntax tinting */}
      <div
        style={{
          padding: isPortrait ? "24px 20px" : "28px 30px",
          fontFamily: resolvedCodeFont,
          fontSize: isPortrait ? 23 : 24,
          lineHeight: 1.55,
          color: "#F8FAFC",
        }}
      >
        {lines.map((line, idx) => {
          const lineNo = idx + 1;
          const highlighted =
            !activeRange ||
            (lineNo >= activeRange[0] + zeroBasedOffset &&
              lineNo <= activeRange[1] + zeroBasedOffset);
          const isBand = Boolean(activeRange && highlighted);
          return (
            <div
              key={lineNo}
              style={{
                display: "flex",
                gap: 20,
                padding: "3px 12px",
                borderRadius: 6,
                borderLeft: isBand ? "3px solid #38BDF8" : "3px solid transparent",
                backgroundColor: isBand ? "rgba(56, 189, 248, 0.20)" : "transparent",
                opacity: highlighted ? 1 : 0.72,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
              }}
            >
              <span style={{ color: "#94A3B8", minWidth: 32, textAlign: "right", flexShrink: 0 }}>
                {lineNo}
              </span>
              <span>{renderHighlightedCodeLine(line)}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
};

/** Single quantitative bar datum rendered by `MetricBars`. */
export interface MetricBarItem {
  readonly label: string;
  readonly value: number;
  readonly unit?: string;
}

/** Props for `MetricBars`. */
export interface MetricBarsProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly bars: readonly MetricBarItem[];
  readonly cueFrames?: readonly number[];
  readonly animateNumbers?: boolean;
}

/** Animated horizontal bar chart scaled relative to the maximum bar value with metric roll-up. */
export const MetricBars: React.FC<MetricBarsProps> = ({
  palette,
  aspectProfile,
  bars,
  cueFrames,
  animateNumbers = true,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Guard maxVal >= 1 and optional bars array so empty or undefined charts never throw.
  const safeBars = bars ?? [];
  const maxVal = Math.max(1, ...safeBars.map((bar) => Math.max(0, bar.value)));
  const beatDur = Math.max(1, beatDurCtx ?? compDuration);
  const cueWindowFrames = Math.max(
    Math.round(fps * 0.6),
    Math.floor(beatDur / Math.max(1, safeBars.length)),
  );

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: isPortrait ? 24 : 26,
        padding: isPortrait ? 32 : 40,
        borderRadius: 24,
        backgroundColor: palette.surface,
        border: `2px solid ${palette.border}`,
        width: "100%",
      }}
    >
      {safeBars.map((bar, idx) => {
        const cue = cueFrames?.[idx] ?? idx * Math.round(fps * 0.2);
        const grow = spring({
          frame: Math.max(0, frame - cue),
          fps,
          config: { damping: 20, stiffness: 110 },
        });
        const pct = Math.min(100, Math.max(0, (bar.value / maxVal) * 100 * grow));
        const displayVal = resolveMetricRollUp({
          targetValue: bar.value,
          frame,
          fps,
          cueFrame: cue,
          cueWindowFrames,
          animateNumbers,
        });
        // Emphasize the final bar with positive emerald accent for contrast.
        const fill = idx === safeBars.length - 1 ? palette.accent_positive : palette.accent_primary;
        return (
          <div key={`${bar.label}-${idx}`} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
              <span style={{ fontSize: isPortrait ? 28 : 26, fontWeight: 700, color: palette.text_primary }}>
                {bar.label}
              </span>
              <span style={{ fontSize: isPortrait ? 28 : 26, fontWeight: 800, color: fill }}>
                {`${displayVal}${bar.unit ?? ""}`}
              </span>
            </div>
            <div
              style={{
                width: "100%",
                height: isPortrait ? 28 : 30,
                borderRadius: 999,
                backgroundColor: palette.surface_alt,
                overflow: "hidden",
              }}
            >
              <div
                style={{
                  width: `${pct}%`,
                  height: "100%",
                  borderRadius: 999,
                  backgroundColor: fill,
                }}
              />
            </div>
          </div>
        );
      })}
    </div>
  );
};

// Re-export MockupFrame cleanly for callers importing directly from "./components".
export { MockupFrame } from "./MockupFrame";
export type { MockupFrameProps, MockupVariant } from "./MockupFrame";
