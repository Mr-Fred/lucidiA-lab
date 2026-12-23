import React from "react";
import { AbsoluteFill, interpolate, spring, useCurrentFrame, useVideoConfig } from "remotion";
import {
  AspectProfile,
  LucidiaPalette,
  SAFE_ZONES,
  ScriptDirection,
} from "./tokens";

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
  const clampedProgress = Math.min(1, Math.max(0, progress));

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
      <div
        style={{
          position: "absolute",
          inset: 0,
          display: "flex",
          flexDirection: "column",
          paddingLeft: safe.paddingX,
          paddingRight: safe.paddingX,
          paddingTop: safe.paddingTop,
          paddingBottom: safe.paddingBottom,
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

      <div
        style={{
          position: "absolute",
          left: 0,
          right: 0,
          bottom: safe.footerHeight,
          height: 6,
          backgroundColor: palette.border,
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

      <div
        style={{
          position: "absolute",
          left: 0,
          right: 0,
          bottom: 0,
          height: safe.footerHeight,
          backgroundColor: palette.footer_bg,
          color: palette.footer_text,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          paddingInline: safe.paddingX,
          fontSize: isPortrait ? 20 : 18,
          fontWeight: 500,
          borderTop: `1px solid ${palette.border}`,
        }}
      >
        <span>{attributionFooter}</span>
      </div>
    </AbsoluteFill>
  );
};
