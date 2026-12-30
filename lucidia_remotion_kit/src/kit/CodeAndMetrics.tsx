/**
 * @fileoverview Extracted internal `CodeWindow` and `MetricBars` Remotion components
 * keeping `components.tsx` well under the 1,000-LOC arch ceiling with zero export churn.
 */

import React from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { BeatDurationContext, MediaAssetsContext } from "./MediaLayer";
import {
  ChoreographyPreset,
  activeIndexForFrame,
  computeBeatStagger,
  isDarkPalette,
  resolveCascadeEntry,
  resolveMetricRollUp,
} from "./motionPresets";
import { AspectProfile, EDITORIAL_LIGHT, LucidiaPalette } from "./tokens";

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
  palette = EDITORIAL_LIGHT,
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

  const dark = isDarkPalette(palette);
  const activeCueFrame = rangeIdx >= 0 ? (effectiveCues[rangeIdx] ?? 0) : 0;
  const bandSweep = spring({
    frame: Math.max(0, frame - activeCueFrame),
    fps,
    config: { damping: 22, stiffness: 160 },
  });

  // Isolate code direction strictly as LTR; softly elevate slate surface on editorial_light.
  return (
    <div
      dir="ltr"
      style={{
        width: "100%",
        unicodeBidi: "isolate",
        backgroundColor: dark ? "#1E1F29" : "#1E2430",
        borderRadius: 22,
        border: `2px solid ${dark ? palette.border : "#CBD5E1"}`,
        boxShadow: dark
          ? "0 18px 42px rgba(2, 6, 23, 0.45)"
          : "0 18px 40px rgba(15, 23, 42, 0.16)",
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
                position: "relative",
                display: "flex",
                gap: 20,
                padding: "3px 12px",
                borderRadius: 6,
                borderLeft: isBand ? "3px solid #38BDF8" : "3px solid transparent",
                overflow: "hidden",
                opacity: highlighted ? 1 : 0.72,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
              }}
            >
              {isBand ? (
                <div
                  aria-hidden="true"
                  style={{
                    position: "absolute",
                    inset: 0,
                    backgroundColor: "rgba(56, 189, 248, 0.20)",
                    transform: `scaleX(${Math.min(1, Math.max(0.05, bandSweep)).toFixed(3)})`,
                    transformOrigin: "left center",
                    pointerEvents: "none",
                  }}
                />
              ) : null}
              <span style={{ position: "relative", color: "#94A3B8", minWidth: 32, textAlign: "right", flexShrink: 0 }}>
                {lineNo}
              </span>
              <span style={{ position: "relative" }}>{renderHighlightedCodeLine(line)}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
};

// Compact measurement suffixes attached tightly without space (checked before prose word regex).
const COMPACT_METRIC_UNITS = new Set([
  "%", "x", "×", "ms", "s", "k", "K", "M", "B", "T",
  "KB", "MB", "GB", "TB", "Hz", "kHz", "MHz", "GHz", "fps", "px", "em", "rem", "dB", "dBFS", "LUFS",
]);

/** Format numeric metric value with smart spacing for compact units vs prose descriptions. */
export function formatMetricValue(displayVal: number, unit?: string): string {
  const raw = unit ?? "";
  if (!raw) {
    return `${displayVal}`;
  }
  if (/^\s/.test(raw)) {
    return `${displayVal}${raw}`;
  }
  if (COMPACT_METRIC_UNITS.has(raw)) {
    return `${displayVal}${raw}`;
  }
  if (/^[A-Za-z]{3,}/.test(raw)) {
    return `${displayVal} ${raw}`;
  }
  return `${displayVal}${raw}`;
}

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
  palette = EDITORIAL_LIGHT,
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
                {formatMetricValue(displayVal, bar.unit)}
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
