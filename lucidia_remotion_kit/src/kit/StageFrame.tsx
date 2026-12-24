/**
 * @fileoverview Editorial layout frame applying palette backdrop, LTR/RTL direction,
 * safe-zone insets, animated header, progress bar, and CC-BY-4.0 footer.
 */

import React from "react";
import { AbsoluteFill, interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import {
  AspectProfile,
  LucidiaPalette,
  SAFE_ZONES,
  ScriptDirection,
} from "./tokens";

/** Props accepted by `StageFrame`. */
export interface StageFrameProps {
  readonly palette: LucidiaPalette;
  readonly aspectProfile: AspectProfile;
  readonly direction: ScriptDirection;
  readonly fontFamily: string;
  readonly header?: string;
  readonly progress: number;
  readonly attributionFooter: string;
  readonly children: React.ReactNode;
}

/**
 * Wrap one beat's visual component inside consistent brand chrome and safe margins.
 */
export const StageFrame: React.FC<StageFrameProps> = ({
  palette,
  aspectProfile,
  direction,
  fontFamily,
  header,
  progress,
  attributionFooter,
  children,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const safe = SAFE_ZONES[aspectProfile];
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  // Clamp normalized progress so bar width never overflows or reverses.
  const clampedProgress = Math.min(1, Math.max(0, progress));

  // Lift progress bar & footer inside Gate A's 4% safe margin (and clear Shorts UI in 9:16).
  const bottomChromeOffset = isPortrait
    ? Math.max(96, safe.paddingBottom - safe.footerHeight - 12)
    : 60;
  const footerBottom = bottomChromeOffset;
  const progressBottom = footerBottom + safe.footerHeight;
  const contentBottomPadding = progressBottom + 24;

  // Smooth spring entrance for the optional beat header bar.
  const headerEnter = spring({
    frame,
    fps,
    config: { damping: 20, stiffness: 140 },
  });
  const headerY = interpolate(headerEnter, [0, 1], [-18, 0]);
  const dirAttr = direction === "RTL" ? "rtl" : "ltr";

  return (
    <AbsoluteFill
      dir={dirAttr}
      style={{
        backgroundColor: palette.background,
        color: palette.text_primary,
        fontFamily,
        overflow: "hidden",
      }}
    >
      {/* Safe-zone content container keeping visuals clear of header and footer chrome */}
      <div
        style={{
          position: "absolute",
          inset: 0,
          display: "flex",
          flexDirection: "column",
          paddingLeft: safe.paddingX,
          paddingRight: safe.paddingX,
          paddingTop: safe.paddingTop,
          paddingBottom: contentBottomPadding,
          boxSizing: "border-box",
          gap: isPortrait ? 28 : 24,
        }}
      >
        {header ? (
          <div
            style={{
              minHeight: safe.headerHeight,
              display: "flex",
              alignItems: "center",
              borderBottom: `2px solid ${palette.border}`,
              paddingBottom: 14,
              opacity: headerEnter,
              transform: `translateY(${headerY}px)`,
            }}
          >
            {/* Logical inline-end margin flips cleanly between LTR and RTL */}
            <div
              style={{
                width: 8,
                height: isPortrait ? 48 : 42,
                borderRadius: 4,
                backgroundColor: palette.accent_primary,
                marginInlineEnd: 18,
                flexShrink: 0,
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
          </div>
        ) : null}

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
          {children}
        </div>
      </div>

      {/* Monotonic progress track inset within horizontal safe margins */}
      <div
        style={{
          position: "absolute",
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
            width: `${clampedProgress * 100}%`,
            height: "100%",
            backgroundColor: palette.accent_primary,
          }}
        />
      </div>

      {/* Persistent attribution footer inset clear of Gate A safe margins and Shorts UI */}
      <div
        style={{
          position: "absolute",
          left: safe.paddingX,
          right: safe.paddingX,
          bottom: footerBottom,
          height: safe.footerHeight,
          backgroundColor: palette.footer_bg,
          color: palette.footer_text,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          paddingInline: 24,
          fontSize: isPortrait ? 20 : 18,
          fontWeight: 500,
          border: `1px solid ${palette.border}`,
          borderRadius: 10,
        }}
      >
        <span>{attributionFooter}</span>
      </div>
    </AbsoluteFill>
  );
};
