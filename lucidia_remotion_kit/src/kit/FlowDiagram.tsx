/**
 * @fileoverview Clean-room directional `FlowDiagram` component with progressive
 * cue-synced node reveals, locked downward vertical chevrons (`rotate(90deg)`),
 * live SVG `strokeDashoffset` connector drawing, and `packet_pulse_flow` dots.
 */

import React from "react";
import { interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { CornerBrackets, GhostCardSkeleton } from "./AmbientBackdrop";
import { LucideGlyph, LucideIconName } from "./icons";
import { BeatDurationContext, EnergyTierContext, SplitPaneContext } from "./MediaLayer";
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
} from "./motionPresets";
import { AspectProfile, EDITORIAL_LIGHT, LucidiaPalette, ScriptDirection } from "./tokens";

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
  readonly direction: ScriptDirection;
  readonly nodes: readonly FlowNode[];
  readonly edges?: readonly (readonly [string, string])[];
  readonly cueFrames?: readonly number[];
  readonly spotlightStyle?: SpotlightStyle;
  readonly choreography?: ChoreographyPreset;
}

/** Horizontal (16:9) or vertical (9:16) flow diagram with progressive reveals & live SVG arrows. */
export const FlowDiagram: React.FC<FlowDiagramProps> = ({
  palette = EDITORIAL_LIGHT,
  aspectProfile,
  direction,
  nodes,
  edges,
  cueFrames,
  spotlightStyle,
  choreography,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const inSplitPane = React.useContext(SplitPaneContext);
  const isPortrait =
    aspectProfile === "PORTRAIT_9X16" ||
    (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  // Stack vertically on 9:16 portrait or compact 16:9 split-pane layouts to prevent squeeze.
  const stackVertical = isPortrait || inSplitPane;
  const compactSplit = inSplitPane && !isPortrait;
  const isRtlLandscape = direction === "RTL" && !stackVertical;

  // Guard optional nodes array so undefined runtime props fail gracefully.
  const safeNodes = nodes ?? [];
  const beatDur = Math.max(1, beatDurCtx ?? compDuration);
  const defaultStagger = computeBeatStagger(fps, beatDur, safeNodes.length);
  // Auto-distribute spotlight & progressive reveal cues across ~55% of beat duration.
  const effectiveCues =
    cueFrames && cueFrames.length > 0
      ? cueFrames
      : safeNodes.map((_, idx) => idx * defaultStagger);
  const activeIdx = activeIndexForFrame(frame, effectiveCues, safeNodes.length);
  const edgeSet = new Set((edges ?? []).map(([a, b]) => `${a}->${b}`));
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
        gap: compactSplit ? 10 : isPortrait ? 14 : 20,
        width: "100%",
      }}
    >
      {safeNodes.map((node, idx) => {
        const cue = effectiveCues[idx] ?? idx * defaultStagger;
        const nextCue = effectiveCues[idx + 1] ?? (idx + 1) * defaultStagger;
        const isCurrent = idx === activeIdx;
        // Progressive beat-synced entrance keeping node 0 visible at frame 0 (never blank).
        const prog = resolveProgressiveCardEntry({
          frame,
          fps,
          index: idx,
          cueFrame: cue,
          energyTier,
        });
        const nextProg =
          idx < safeNodes.length - 1
            ? resolveProgressiveCardEntry({
                frame,
                fps,
                index: idx + 1,
                cueFrame: nextCue,
                energyTier,
              })
            : { opacity: 1, translateY: 0, scale: 1 };
        const cascade = choreography
          ? resolveCascadeEntry({
              frame,
              fps,
              index: idx,
              cueFrame: cue,
              choreography,
              direction,
              isActive: isCurrent,
              energyTier,
            })
          : undefined;
        const hasNextEdge =
          idx < safeNodes.length - 1 &&
          (edgeSet.size === 0 || edgeSet.has(`${node.id}->${safeNodes[idx + 1].id}`));

        // Draw SVG connector line smoothly as narration advances from node i to node i + 1.
        const drawStart = Math.max(0, nextCue - Math.round(fps * 0.25));
        const drawFrames = Math.max(8, Math.round(fps * 0.35));
        const drawProgress = interpolate(
          frame,
          [drawStart, drawStart + drawFrames],
          [0, 1],
          { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
        );
        const strokeColor =
          drawProgress > 0.05 ? palette.accent_primary : palette.border;

        // Traveling glowing SVG data-packet pulse synchronized to the active connector draw.
        const pulseWindow = Math.max(12, Math.round(fps * 0.55));
        const pulseT = interpolate(
          frame,
          [drawStart, drawStart + pulseWindow],
          [0, 1],
          { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
        );
        const packetX = interpolate(pulseT, [0, 1], [6, 28]);
        const packetOpacity =
          pulseT > 0.02 && pulseT < 0.98
            ? interpolate(pulseT, [0.02, 0.22, 0.78, 0.98], [0, 1, 1, 0], {
                extrapolateLeft: "clamp",
                extrapolateRight: "clamp",
              })
            : 0;
        // Lock vertical connector strictly to 90deg downward for all states (never flashes upward).
        const arrowTransform = stackVertical
          ? "rotate(90deg)"
          : isRtlLandscape
            ? "scaleX(-1)"
            : undefined;
        const arrowSize = compactSplit ? 30 : 44;
        // Show low-contrast dashed wireframe ghost slots until each node's cue fires.
        const isGhost = isGhostSlot(idx, activeIdx, prog.opacity);
        // Keep connectors to unrevealed nodes on faint dashed guide strokes.
        const nextIsGhost =
          idx < safeNodes.length - 1 && isGhostSlot(idx + 1, activeIdx, nextProg.opacity);
        const ghostStyle = resolveGhostSlotStyle(palette, dark);
        // Render faint dashed guide connectors (0.2) into ghost slots until target node activates.
        const guideOpacity = nextIsGhost
          ? 0.2
          : idx === 0
            ? Math.max(0.32, nextProg.opacity)
            : Math.max(0.18, nextProg.opacity);
        const cardOpacity =
          choreography === "focus_dimming_spotlight" && cascade
            ? prog.opacity * (isCurrent ? 1 : 0.72)
            : prog.opacity * (cascade ? Math.min(1, cascade.opacity + 0.38) : 1);

        return (
          <React.Fragment key={node.id}>
            <div
              data-slot-state={isGhost ? "ghost" : "active"}
              aria-hidden={isGhost ? "true" : undefined}
              style={{
                position: "relative",
                flex: stackVertical ? undefined : 1,
                width: stackVertical ? "96%" : undefined,
                boxSizing: "border-box",
                minHeight: compactSplit ? 84 : isPortrait ? 116 : 168,
                padding: compactSplit ? "16px 24px" : isPortrait ? "24px 28px" : "28px 24px",
                borderRadius: 20,
                backgroundColor: isGhost
                  ? ghostStyle.backgroundColor
                  : isCurrent && !dark
                    ? "#EFF6FF"
                    : palette.surface,
                border: isGhost
                  ? ghostStyle.border
                  : `3px solid ${isCurrent ? palette.accent_primary : palette.border}`,
                boxShadow: isGhost
                  ? ghostStyle.boxShadow
                  : isCurrent
                    ? dark
                      ? "0 16px 36px rgba(15, 23, 42, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.14)"
                      : "0 14px 32px rgba(37, 99, 235, 0.16)"
                    : dark
                      ? "0 8px 22px rgba(2, 6, 23, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.08)"
                      : "0 6px 18px rgba(15, 23, 42, 0.05)",
                display: "flex",
                flexDirection: stackVertical ? "row" : "column",
                alignItems: "center",
                justifyContent: "center",
                gap: compactSplit ? 14 : 16,
                opacity: isGhost ? ghostStyle.opacity : cardOpacity,
                transform: isGhost
                  ? "none"
                  : `translateY(${prog.translateY}px) scale(${prog.scale * (isCurrent ? 1.02 : 1)})`,
                clipPath: isGhost ? undefined : cascade?.clipPath,
                filter: isGhost ? undefined : cascade?.filter,
              }}
            >
              {/* Ghost slots render neutral skeleton bars with zero spoiler text. */}
              {isGhost ? (
                <GhostCardSkeleton
                  palette={palette}
                  compact={compactSplit}
                  centered={!stackVertical}
                />
              ) : (
                <>
                  <CornerBrackets
                    active={isCurrent && isBracketSpotlight(resolvedSpotlight)}
                    accent={palette.accent_primary}
                    cueFrame={cue}
                    isDark={dark}
                  />
                  {node.icon ? (
                    <span
                      style={{
                        display: "inline-flex",
                        transform: `scale(${resolveIconPopScale({ frame, fps, cueFrame: cue, isActive: isCurrent, energyTier }).toFixed(3)})`,
                      }}
                    >
                      <LucideGlyph
                        name={node.icon}
                        color={isCurrent ? palette.accent_primary : palette.text_secondary}
                        size={compactSplit ? 32 : isPortrait ? 38 : 42}
                      />
                    </span>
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
                  {isCurrent ? (
                    <div
                      aria-hidden="true"
                      style={{
                        position: "absolute",
                        left: 16,
                        right: 16,
                        bottom: 6,
                        height: 4,
                        borderRadius: 999,
                        backgroundColor: `${palette.accent_primary}24`,
                        overflow: "hidden",
                      }}
                    >
                      <div
                        style={{
                          width: `${(resolveSpotlightProgress({ frame, startFrame: cue, endFrame: idx < safeNodes.length - 1 ? nextCue : beatDur, isActive: isCurrent }) * 100).toFixed(1)}%`,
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
            {hasNextEdge ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                  transform: arrowTransform,
                  opacity: guideOpacity,
                }}
              >
                {/* Live SVG stroke-draw connector with locked downward chevron and packet pulse */}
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
                    strokeDasharray={nextIsGhost ? "4 4" : undefined}
                  />
                  <path
                    d="M22 10 L31 18 L22 26"
                    stroke={palette.border}
                    strokeWidth={3.5}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    opacity={0.45}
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
                    stroke={strokeColor}
                    strokeWidth={3.5}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    opacity={Math.min(1, Math.max(0, (drawProgress - 0.5) / 0.5))}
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
