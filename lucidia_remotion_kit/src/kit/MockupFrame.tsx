/**
 * @fileoverview Clean-room vector `MockupFrame` component (`browser`, `terminal`, `diff`)
 * driven by `BeatDurationContext` progressive line reveals with WCAG >= 4.5:1 contrast.
 */

import React from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { BeatDurationContext, EnergyTierContext, MediaAssetsContext } from "./MediaLayer";
import {
  ChoreographyPreset,
  activeIndexForFrame,
  computeBeatStagger,
  resolveCascadeEntry,
  springConfigForTier,
} from "./motionPresets";
import { AspectProfile, LucidiaPalette } from "./tokens";

/** Presentation chrome variant supported by `MockupFrame`. */
export type MockupVariant = "browser" | "terminal" | "diff";

/** Props for `MockupFrame`. */
export interface MockupFrameProps {
  readonly variant: MockupVariant;
  readonly title: string;
  readonly lines: readonly string[];
  readonly highlightLineIndices?: readonly number[];
  readonly cueFrames?: readonly number[];
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly codeFontFamily?: string;
  readonly choreography?: ChoreographyPreset;
  readonly children?: React.ReactNode;
}

/** Crisp vector browser, terminal, or code-diff frame with BeatDurationContext line reveal. */
export const MockupFrame: React.FC<MockupFrameProps> = ({
  variant,
  title,
  lines,
  highlightLineIndices,
  cueFrames,
  palette,
  aspectProfile,
  codeFontFamily,
  choreography,
  children,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames: compDuration } = useVideoConfig();
  const beatDurCtx = React.useContext(BeatDurationContext);
  const mediaCtx = React.useContext(MediaAssetsContext);
  const isPortrait = aspectProfile === "PORTRAIT_9X16" || (aspectProfile !== "LANDSCAPE_16X9" && height > width);
  const energyTier = React.useContext(EnergyTierContext);
  const enter = spring({ frame, fps, config: springConfigForTier(energyTier) });
  const cascade = choreography
    ? resolveCascadeEntry({ frame, fps, index: 0, cueFrame: 0, choreography, energyTier })
    : undefined;

  const safeLines = lines ?? [];
  const defaultStagger = computeBeatStagger(fps, beatDurCtx ?? compDuration, safeLines.length);
  // Auto-distribute line reveals across 75% of beat duration when cueFrames is omitted.
  const effectiveCues =
    cueFrames && cueFrames.length > 0
      ? cueFrames
      : safeLines.map((_, idx) => idx * defaultStagger);
  const activeIdx = activeIndexForFrame(frame, effectiveCues, safeLines.length);
  const highlightSet = new Set(highlightLineIndices ?? []);

  // Resolve editorial light vs dark slate polarity for browser chrome surfaces.
  const isEditorialLight =
    palette.name === "editorial_light" ||
    palette.background.toUpperCase() === "#FAF7F2";
  const isMonospaceVariant = variant === "terminal" || variant === "diff";
  const monoFont = codeFontFamily || mediaCtx.codeFontFamily || "DejaVu Sans Mono, monospace";

  // Select WCAG >= 4.5:1 surfaces for browser (theme-matched) vs terminal/diff (high-contrast dark).
  const frameBg =
    variant === "browser"
      ? palette.surface
      : variant === "terminal"
        ? "#0F172A"
        : "#161B22";
  const chromeBg =
    variant === "browser"
      ? palette.surface_alt
      : variant === "terminal"
        ? "#1E293B"
        : "#0D1117";
  const chromeBorder = isMonospaceVariant ? "#334155" : palette.border;
  const bodyColor = isMonospaceVariant ? "#F1F5F9" : palette.text_primary;
  const mutedColor = isMonospaceVariant ? "#94A3B8" : palette.text_secondary;
  // Keep title/URL pill contrast crisp on both Editorial Light and Studio Dark.
  const pillBg =
    variant === "browser"
      ? isEditorialLight
        ? "#FFFFFF"
        : "#1E293B"
      : "#0B1120";

  return (
    <div
      dir={isMonospaceVariant ? "ltr" : undefined}
      style={{
        width: "100%",
        boxSizing: "border-box",
        unicodeBidi: isMonospaceVariant ? "isolate" : undefined,
        backgroundColor: frameBg,
        borderRadius: 22,
        border: `2px solid ${isEditorialLight && isMonospaceVariant ? "#CBD5E1" : chromeBorder}`,
        boxShadow: isEditorialLight
          ? "0 18px 42px rgba(15, 23, 42, 0.16)"
          : "0 18px 44px rgba(2, 6, 23, 0.45)",
        overflow: "hidden",
        opacity: cascade ? cascade.opacity : enter,
        transform: `translateY(${cascade ? cascade.translateY : interpolate(enter, [0, 1], [16, 0])}px)`,
        clipPath: cascade?.clipPath,
      }}
    >
      {/* Crisp vector window chrome bar (traffic lights + URL/prompt/filename pill) */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 16,
          padding: isPortrait ? "14px 20px" : "14px 24px",
          backgroundColor: chromeBg,
          borderBottom: `1px solid ${chromeBorder}`,
        }}
      >
        <div style={{ display: "flex", gap: 9, flexShrink: 0 }}>
          <span style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: "#EF4444" }} />
          <span style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: "#F59E0B" }} />
          <span style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: "#10B981" }} />
        </div>
        <div
          style={{
            flex: 1,
            minWidth: 0,
            display: "flex",
            alignItems: "center",
            gap: 10,
            padding: "7px 16px",
            borderRadius: 999,
            backgroundColor: pillBg,
            border: `1px solid ${chromeBorder}`,
          }}
        >
          {variant === "terminal" ? (
            <span
              style={{
                fontFamily: monoFont,
                fontSize: 18,
                fontWeight: 800,
                color: "#34D399",
                flexShrink: 0,
              }}
            >
              $
            </span>
          ) : variant === "diff" ? (
            <span
              style={{
                fontFamily: monoFont,
                fontSize: 16,
                fontWeight: 800,
                color: "#38BDF8",
                flexShrink: 0,
              }}
            >
              +/-
            </span>
          ) : (
            <span
              style={{
                width: 10,
                height: 10,
                borderRadius: 5,
                backgroundColor: palette.accent_positive,
                flexShrink: 0,
              }}
            />
          )}
          <span
            style={{
              fontFamily: isMonospaceVariant ? monoFont : undefined,
              fontSize: isPortrait ? 20 : 19,
              fontWeight: 600,
              color: bodyColor,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {title || ""}
          </span>
        </div>
      </div>

      {/* Progressive BeatDurationContext body rows (or graceful children fallback) */}
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: isPortrait ? 12 : 10,
          padding: isPortrait ? "24px 22px" : "26px 28px",
          fontFamily: isMonospaceVariant ? monoFont : undefined,
          fontSize: isPortrait ? 26 : 24,
          lineHeight: 1.45,
          color: bodyColor,
        }}
      >
        {safeLines.length === 0 && children ? children : safeLines.map((rawLine, idx) => {
          // Spring-reveal each body row smoothly in step with its beat-local cue frame.
          const lineCue = effectiveCues[idx] ?? idx * defaultStagger;
          const lineEnter = spring({
            frame: Math.max(0, frame - lineCue),
            fps,
            config: { damping: 18, stiffness: 150 },
          });
          const isCurrent = idx === activeIdx;
          const isRevealed = idx <= activeIdx;
          const isPinnedHighlight = highlightSet.has(idx);
          const trimmed = rawLine.trimStart();
          const isAdd = variant === "diff" && trimmed.startsWith("+");
          const isDel = variant === "diff" && trimmed.startsWith("-");

          // Compute crisp diff/spotlight row tinting with WCAG >= 4.5:1 foreground contrast.
          let rowBg = "transparent";
          let leftBorderColor = "transparent";
          let gutterGlyph = variant === "terminal" ? ">" : `${idx + 1}`;
          let gutterColor = mutedColor;

          if (isAdd) {
            rowBg = isCurrent ? "rgba(16, 185, 129, 0.28)" : "rgba(16, 185, 129, 0.16)";
            leftBorderColor = "#10B981";
            gutterGlyph = "+";
            gutterColor = "#34D399";
          } else if (isDel) {
            rowBg = isCurrent ? "rgba(244, 63, 94, 0.28)" : "rgba(244, 63, 94, 0.16)";
            leftBorderColor = "#F43F5E";
            gutterGlyph = "-";
            gutterColor = "#FB7185";
          } else if (isCurrent || isPinnedHighlight) {
            rowBg = isMonospaceVariant
              ? "rgba(56, 189, 248, 0.18)"
              : isEditorialLight
                ? "rgba(37, 99, 235, 0.10)"
                : "rgba(56, 189, 248, 0.16)";
            leftBorderColor = palette.accent_primary;
            gutterColor = palette.accent_primary;
          } else if (variant === "browser") {
            rowBg = palette.surface_alt;
          }

          // Display body without duplicating leading diff symbol in the gutter.
          const displayLine = isAdd || isDel ? rawLine.replace(/^\s*[+-]/, "") : rawLine;
          // Keep unrevealed rows softly visible; softly dim & strike-through revealed `-` deletions.
          const rowOpacity = isRevealed
            ? isDel
              ? interpolate(lineEnter, [0, 1], [0.85, 0.68])
              : interpolate(lineEnter, [0, 1], [0.55, 1])
            : 0.36;
          const addSweepScale = isAdd && isRevealed ? Math.min(1, Math.max(0.05, lineEnter)) : 0;

          return (
            <div
              key={`${idx}-${rawLine.slice(0, 16)}`}
              style={{
                position: "relative",
                overflow: "hidden",
                display: "flex",
                alignItems: "baseline",
                gap: 16,
                padding: isPortrait ? "10px 14px" : "9px 16px",
                borderRadius: 10,
                borderLeft: `4px solid ${leftBorderColor}`,
                backgroundColor: isAdd ? "transparent" : rowBg,
                opacity: rowOpacity,
                transform: `translateX(${isRevealed ? interpolate(lineEnter, [0, 1], [10, 0]) : 10}px)`,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
              }}
            >
              {isAdd ? (
                <div
                  aria-hidden="true"
                  style={{
                    position: "absolute",
                    inset: 0,
                    backgroundColor: rowBg,
                    transform: `scaleX(${addSweepScale.toFixed(3)})`,
                    transformOrigin: "left center",
                    pointerEvents: "none",
                  }}
                />
              ) : null}
              <span
                style={{
                  position: "relative",
                  minWidth: 24,
                  textAlign: "right",
                  fontWeight: 800,
                  color: gutterColor,
                  flexShrink: 0,
                }}
              >
                {gutterGlyph}
              </span>
              <span
                style={{
                  position: "relative",
                  flex: 1,
                  minWidth: 0,
                  fontWeight: isCurrent ? 700 : 500,
                  textDecoration: isDel && isRevealed ? "line-through" : undefined,
                }}
              >
                {displayLine || " "}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
};
