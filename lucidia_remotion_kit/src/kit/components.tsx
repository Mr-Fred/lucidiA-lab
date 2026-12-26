/**
 * @fileoverview Clean-room SaaS/editorial Remotion motion components
 * (`HeroCallout`, `FlowDiagram`, `ComparisonSplit`, `FeatureGrid`, `CodeWindow`,
 * `MetricBars`) driven purely by Remotion frame hooks.
 */

import React from "react";
import { interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import { LucideGlyph, LucideIconName } from "./icons";
import { AspectProfile, LucidiaPalette, ScriptDirection } from "./tokens";

// Resolve the active spotlight item index for the current beat-local frame.
function activeIndexForFrame(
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

/** High-impact opening hero card with icon badge and spring zoom entrance. */
export const HeroCallout: React.FC<HeroCalloutProps> = ({
  palette,
  aspectProfile,
  title,
  subtitle,
  icon = "cpu",
  badge,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  // Gentle spring scale-in plus subtle ambient breath prevents static frozen frames.
  const enter = spring({ frame, fps, config: { damping: 16, stiffness: 120 } });
  const tSec = frame / Math.max(1, fps);
  const breath = 1 + 0.006 * Math.sin(tSec * Math.PI * 1.2);
  const scale = interpolate(enter, [0, 1], [0.92, 1]) * breath;

  // Centered surface card framing the hero icon, optional pill badge, title, and subtitle.
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        textAlign: "center",
        gap: isPortrait ? 28 : 24,
        padding: isPortrait ? 44 : 56,
        backgroundColor: palette.surface,
        border: `2px solid ${palette.border}`,
        borderRadius: 28,
        boxShadow: "0 18px 48px rgba(15, 23, 42, 0.08)",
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
          transform: `translateY(${Math.sin(tSec * Math.PI * 1.5) * 3}px)`,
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
          fontSize: isPortrait ? 58 : 66,
          fontWeight: 800,
          lineHeight: 1.1,
          letterSpacing: -1.1,
          color: palette.text_primary,
          maxWidth: isPortrait ? 820 : 1240,
        }}
      >
        {title}
      </div>
      {subtitle ? (
        <div
          style={{
            fontSize: isPortrait ? 30 : 32,
            lineHeight: 1.38,
            color: palette.text_secondary,
            maxWidth: isPortrait ? 780 : 1080,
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
}

/** Responsive flow diagram laying out horizontally in 16:9 and vertically in 9:16. */
export const FlowDiagram: React.FC<FlowDiagramProps> = ({
  palette,
  aspectProfile,
  nodes,
  edges,
  cueFrames,
  direction = "LTR",
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  const isRtlLandscape = !isPortrait && direction === "RTL";
  const activeIdx = activeIndexForFrame(frame, cueFrames, nodes.length);
  // Index declared edges once for O(1) connector arrow lookups while rendering nodes.
  const edgeSet = new Set(edges.map(([from, to]) => `${from}->${to}`));

  return (
    <div
      style={{
        display: "flex",
        flexDirection: isPortrait ? "column" : "row",
        alignItems: "center",
        justifyContent: "center",
        gap: isPortrait ? 18 : 20,
        width: "100%",
      }}
    >
      {nodes.map((node, idx) => {
        const cue = cueFrames?.[idx] ?? idx * 8;
        const enter = spring({
          frame: Math.max(0, frame - cue),
          fps,
          config: { damping: 18, stiffness: 150 },
        });
        const isCurrent = idx === activeIdx;
        const hasNextEdge =
          idx < nodes.length - 1 && edgeSet.has(`${node.id}->${nodes[idx + 1].id}`);
        // Drive continuous subtle pulse on the active node and directional connector nudge.
        const tSec = frame / Math.max(1, fps);
        const activePulse = isCurrent ? 1 + 0.015 * Math.sin(tSec * Math.PI * 2) : 1;
        const flowNudge = isCurrent ? Math.sin(tSec * Math.PI * 3) * 4 : 0;
        // Rotate arrow down in portrait Shorts; mirror horizontally in RTL landscape.
        const arrowTransform = isPortrait
          ? `translateY(${flowNudge}px) rotate(90deg)`
          : isRtlLandscape
            ? `translateX(${-flowNudge}px) scaleX(-1)`
            : `translateX(${flowNudge}px)`;

        return (
          <React.Fragment key={node.id}>
            <div
              style={{
                flex: isPortrait ? undefined : 1,
                width: isPortrait ? "100%" : undefined,
                minHeight: isPortrait ? 116 : 168,
                padding: isPortrait ? "24px 28px" : "28px 24px",
                borderRadius: 20,
                backgroundColor: palette.surface,
                border: `3px solid ${isCurrent ? palette.accent_primary : palette.border}`,
                boxShadow: isCurrent
                  ? "0 14px 32px rgba(37, 99, 235, 0.16)"
                  : "0 6px 18px rgba(15, 23, 42, 0.05)",
                display: "flex",
                flexDirection: isPortrait ? "row" : "column",
                alignItems: "center",
                justifyContent: "center",
                gap: 16,
                opacity: interpolate(enter, [0, 1], [0.62, 1]),
                transform: `scale(${interpolate(enter, [0, 1], [0.96, isCurrent ? 1.03 : 1]) * activePulse})`,
              }}
            >
              {node.icon ? (
                <LucideGlyph
                  name={node.icon}
                  color={isCurrent ? palette.accent_primary : palette.text_secondary}
                  size={isPortrait ? 38 : 42}
                />
              ) : null}
              <span
                style={{
                  fontSize: isPortrait ? 30 : 28,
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
                  transform: arrowTransform,
                  opacity: interpolate(enter, [0, 1], [0.55, 1]),
                }}
              >
                <LucideGlyph
                  name="arrow_right"
                  color={isCurrent ? palette.accent_primary : palette.text_secondary}
                  size={34}
                />
              </div>
            ) : null}
          </React.Fragment>
        );
      })}
    </div>
  );
};

/** Props for `ComparisonSplit`. */
export interface ComparisonSplitProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly leftTitle: string;
  readonly leftItems: readonly string[];
  readonly rightTitle: string;
  readonly rightItems: readonly string[];
  readonly leftIcon?: LucideIconName;
  readonly rightIcon?: LucideIconName;
  readonly cueFrames?: readonly number[];
}

/** Two-column (16:9) or stacked (9:16) before/after comparison panel. */
export const ComparisonSplit: React.FC<ComparisonSplitProps> = ({
  palette,
  aspectProfile,
  leftTitle,
  leftItems,
  rightTitle,
  rightItems,
  leftIcon = "alert",
  rightIcon = "check",
  cueFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";

  // Shared column renderer keeping warning/positive contrast accents symmetrical.
  const renderColumn = (
    title: string,
    items: readonly string[],
    icon: LucideIconName,
    accent: string,
    delay: number,
  ) => {
    // Animate each comparison column vertically upward with subtle spring damping.
    const enter = spring({
      frame: Math.max(0, frame - delay),
      fps,
      config: { damping: 18, stiffness: 130 },
    });
    return (
      <div
        style={{
          flex: 1,
          backgroundColor: palette.surface,
          border: `2px solid ${palette.border}`,
          borderTop: `8px solid ${accent}`,
          borderRadius: 22,
          padding: isPortrait ? 32 : 36,
          display: "flex",
          flexDirection: "column",
          gap: 20,
          opacity: enter,
          transform: `translateY(${interpolate(enter, [0, 1], [24, 0])}px)`,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
          <LucideGlyph name={icon} color={accent} size={34} />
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
                fontSize: isPortrait ? 26 : 24,
                lineHeight: 1.35,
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
        gap: isPortrait ? 24 : 32,
        width: "100%",
      }}
    >
      {renderColumn(leftTitle, leftItems, leftIcon, palette.accent_warning, cueFrames?.[0] ?? 0)}
      {renderColumn(rightTitle, rightItems, rightIcon, palette.accent_positive, cueFrames?.[1] ?? 10)}
    </div>
  );
};

/** Single card entry rendered by `FeatureGrid`. */
export interface FeatureCardItem {
  readonly title: string;
  readonly body: string;
  readonly icon?: LucideIconName;
}

/** Props for `FeatureGrid`. */
export interface FeatureGridProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly cards: readonly FeatureCardItem[];
  readonly cueFrames?: readonly number[];
}

/** Responsive 2-column (16:9) or single-column (9:16) feature card grid with spotlighting. */
export const FeatureGrid: React.FC<FeatureGridProps> = ({
  palette,
  aspectProfile,
  cards,
  cueFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  // Highlight whichever card matches the latest elapsed narration cue timestamp.
  const activeIdx = activeIndexForFrame(frame, cueFrames, cards.length);

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: isPortrait ? "1fr" : "repeat(2, minmax(0, 1fr))",
        gap: isPortrait ? 20 : 28,
        width: "100%",
      }}
    >
      {cards.map((card, idx) => {
        const cue = cueFrames?.[idx] ?? idx * 8;
        const enter = spring({
          frame: Math.max(0, frame - cue),
          fps,
          config: { damping: 18, stiffness: 140 },
        });
        const isSpot = idx === activeIdx;
        // Keep inactive cards legible (0.62) and add subtle continuous spotlight elevation.
        const tSec = frame / Math.max(1, fps);
        const spotScale = isSpot ? 1.015 + 0.008 * Math.sin(tSec * Math.PI * 1.8) : 1;
        const hasBody = card.body.trim().length > 0;
        return (
          <div
            key={`${card.title}-${idx}`}
            style={{
              backgroundColor: palette.surface,
              border: `3px solid ${isSpot ? palette.accent_primary : palette.border}`,
              borderRadius: 22,
              padding: isPortrait ? 28 : 34,
              boxShadow: isSpot
                ? "0 16px 36px rgba(37, 99, 235, 0.14)"
                : "0 6px 18px rgba(15, 23, 42, 0.05)",
              display: "flex",
              flexDirection: "column",
              justifyContent: hasBody ? "flex-start" : "center",
              gap: hasBody ? 14 : 0,
              opacity: interpolate(enter, [0, 1], [0.62, 1]),
              transform: `translateY(${isSpot ? -3 : 0}px) scale(${interpolate(enter, [0, 1], [0.96, 1]) * spotScale})`,
            }}
          >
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
}

/** Dark Monokai code window strictly isolated in LTR so RTL locales never mirror code. */
export const CodeWindow: React.FC<CodeWindowProps> = ({
  palette,
  aspectProfile,
  codeFontFamily,
  code,
  language = "ts",
  highlightRanges,
  cueFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  const enter = spring({ frame, fps, config: { damping: 18, stiffness: 130 } });
  const lines = code.split("\n");
  const rangeIdx = activeIndexForFrame(frame, cueFrames, highlightRanges?.length ?? 0);
  const activeRange = rangeIdx >= 0 ? highlightRanges?.[rangeIdx] : undefined;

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
        opacity: enter,
        transform: `translateY(${interpolate(enter, [0, 1], [18, 0])}px)`,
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
        <span style={{ fontFamily: codeFontFamily, fontSize: 18, color: "#94A3B8" }}>
          {language}
        </span>
      </div>
      {/* Scroll-free wrapped code lines with active cue band */}
      <div
        style={{
          padding: isPortrait ? "24px 20px" : "28px 30px",
          fontFamily: codeFontFamily,
          fontSize: isPortrait ? 22 : 24,
          lineHeight: 1.55,
          color: "#F8F8F2",
        }}
      >
        {lines.map((line, idx) => {
          const lineNo = idx + 1;
          const highlighted =
            !activeRange || (lineNo >= activeRange[0] && lineNo <= activeRange[1]);
          return (
            <div
              key={lineNo}
              style={{
                display: "flex",
                gap: 20,
                padding: "2px 10px",
                borderRadius: 6,
                backgroundColor:
                  activeRange && highlighted ? "rgba(56, 189, 248, 0.16)" : "transparent",
                opacity: highlighted ? 1 : 0.55,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
              }}
            >
              <span style={{ color: "#64748B", minWidth: 32, textAlign: "right" }}>
                {lineNo}
              </span>
              <span>{line || " "}</span>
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
}

/** Animated horizontal bar chart scaled relative to the maximum bar value. */
export const MetricBars: React.FC<MetricBarsProps> = ({
  palette,
  aspectProfile,
  bars,
  cueFrames,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  // Guard maxVal >= 1 so empty or zero-value charts never divide by zero.
  const maxVal = Math.max(1, ...bars.map((bar) => Math.max(0, bar.value)));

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
      {bars.map((bar, idx) => {
        const cue = cueFrames?.[idx] ?? idx * 8;
        const grow = spring({
          frame: Math.max(0, frame - cue),
          fps,
          config: { damping: 20, stiffness: 110 },
        });
        const pct = Math.min(100, Math.max(0, (bar.value / maxVal) * 100 * grow));
        // Emphasize the final bar with positive emerald accent for contrast.
        const fill = idx === bars.length - 1 ? palette.accent_positive : palette.accent_primary;
        return (
          <div key={`${bar.label}-${idx}`} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
              <span style={{ fontSize: isPortrait ? 28 : 26, fontWeight: 700, color: palette.text_primary }}>
                {bar.label}
              </span>
              <span style={{ fontSize: isPortrait ? 28 : 26, fontWeight: 800, color: fill }}>
                {`${Math.round(bar.value * 10) / 10}${bar.unit ?? ""}`}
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
