/**
 * @fileoverview Internal ambient studio atmosphere textures (`glass_bokeh_particles`,
 * `circuit_grid_parallax`, `editorial_paper_grain`) and `CornerBrackets` HUD lock-on
 * overlay. Never re-exported from `kit/index.ts` so `REMOTION_KIT_EXPORTS` stays at 16.
 */

import React from "react";
import { AbsoluteFill, useCurrentFrame, useVideoConfig } from "remotion";
import {
  AtmospherePreset,
  isDarkPalette,
  resolveBracketStyle,
} from "./motionPresets";
import { LucidiaPalette } from "./tokens";

/** Props accepted by internal `AmbientBackdrop`. */
export interface AmbientBackdropProps {
  readonly preset: AtmospherePreset;
  readonly palette: LucidiaPalette;
  readonly parallaxOffsetX?: number;
}

// Deterministic seeded bokeh dust motes positioned strictly inside safe central margins.
const BOKEH_MOTES: readonly {
  readonly x0: number;
  readonly y0: number;
  readonly vx: number;
  readonly vy: number;
  readonly size: number;
  readonly alpha: number;
  readonly warm: boolean;
}[] = [
  { x0: 14, y0: 18, vx: 0.9, vy: -0.5, size: 7, alpha: 0.28, warm: false },
  { x0: 27, y0: 74, vx: -0.7, vy: -0.6, size: 5, alpha: 0.22, warm: true },
  { x0: 41, y0: 28, vx: 0.6, vy: 0.4, size: 9, alpha: 0.18, warm: false },
  { x0: 58, y0: 66, vx: -0.8, vy: -0.4, size: 6, alpha: 0.26, warm: false },
  { x0: 72, y0: 22, vx: 0.7, vy: 0.5, size: 8, alpha: 0.2, warm: true },
  { x0: 84, y0: 54, vx: -0.6, vy: -0.7, size: 5, alpha: 0.24, warm: false },
  { x0: 19, y0: 48, vx: 0.5, vy: 0.6, size: 11, alpha: 0.14, warm: false },
  { x0: 63, y0: 36, vx: -0.5, vy: 0.5, size: 6, alpha: 0.22, warm: true },
  { x0: 35, y0: 82, vx: 0.8, vy: -0.3, size: 7, alpha: 0.2, warm: false },
  { x0: 79, y0: 78, vx: -0.7, vy: -0.5, size: 9, alpha: 0.16, warm: false },
  { x0: 49, y0: 16, vx: 0.4, vy: 0.7, size: 5, alpha: 0.24, warm: true },
  { x0: 88, y0: 31, vx: -0.5, vy: 0.4, size: 6, alpha: 0.18, warm: false },
];

// Wrap percentage coordinate linearly inside [8, 92] so motes stay clear of Gate A 4% border.
function wrapSafePercent(value: number): number {
  const span = 84;
  const shifted = (((value - 8) % span) + span) % span;
  return 8 + shifted;
}

/**
 * Render subtle, deterministic ambient studio texture behind beat content.
 */
export const AmbientBackdrop: React.FC<AmbientBackdropProps> = ({
  preset,
  palette,
  parallaxOffsetX = 0,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const elapsedSec = frame / Math.max(1, fps);
  const dark = isDarkPalette(palette);

  if (preset === "glass_bokeh_particles") {
    return (
      <AbsoluteFill
        style={{
          zIndex: 0,
          pointerEvents: "none",
          overflow: "hidden",
          transform: `translateX(${parallaxOffsetX.toFixed(2)}px)`,
        }}
      >
        {/* Subtle top radial studio glow staying well inside Gate A safe bounds */}
        <div
          style={{
            position: "absolute",
            inset: "5% 5%",
            borderRadius: 28,
            background: dark
              ? `radial-gradient(ellipse at 50% 18%, ${palette.accent_primary}1A 0%, transparent 66%)`
              : `radial-gradient(ellipse at 50% 18%, ${palette.accent_primary}12 0%, transparent 66%)`,
          }}
        />
        {/* Deterministic linear wrap-around dust motes (zero Math.sin) */}
        {BOKEH_MOTES.map((mote, idx) => {
          const leftPct = wrapSafePercent(mote.x0 + mote.vx * elapsedSec);
          const topPct = wrapSafePercent(mote.y0 + mote.vy * elapsedSec);
          const color = mote.warm ? palette.accent_secondary : palette.accent_primary;
          return (
            <div
              key={idx}
              style={{
                position: "absolute",
                left: `${leftPct.toFixed(2)}%`,
                top: `${topPct.toFixed(2)}%`,
                width: mote.size,
                height: mote.size,
                borderRadius: 999,
                backgroundColor: color,
                opacity: dark ? mote.alpha : mote.alpha * 0.72,
                boxShadow: `0 0 ${mote.size * 2.2}px ${color}`,
              }}
            />
          );
        })}
      </AbsoluteFill>
    );
  }

  if (preset === "circuit_grid_parallax") {
    // Slow diagonal linear drift wrapped cleanly to the 64px tile period.
    const tile = 64;
    const dx = ((elapsedSec * 9) % tile) + parallaxOffsetX * 0.4;
    const dy = (elapsedSec * 6) % tile;
    const strokeOpacity = dark ? 0.085 : 0.068;
    const gridColor = dark ? palette.accent_primary : palette.text_secondary;
    return (
      <AbsoluteFill
        style={{
          zIndex: 0,
          pointerEvents: "none",
          overflow: "hidden",
        }}
      >
        <svg
          width="100%"
          height="100%"
          style={{
            position: "absolute",
            inset: "4.5% 4.5%",
            width: "91%",
            height: "91%",
            opacity: strokeOpacity,
          }}
          aria-hidden="true"
        >
          <defs>
            <pattern
              id="lucidia-circuit-grid"
              width={tile}
              height={tile}
              patternUnits="userSpaceOnUse"
              patternTransform={`translate(${dx.toFixed(2)} ${dy.toFixed(2)})`}
            >
              <path
                d={`M ${tile} 0 L 0 0 0 ${tile}`}
                fill="none"
                stroke={gridColor}
                strokeWidth="1"
              />
              <circle cx="0" cy="0" r="2.2" fill={palette.accent_primary} />
              <path
                d="M 16 32 H 36 V 48"
                fill="none"
                stroke={palette.accent_secondary}
                strokeWidth="1"
              />
              <circle cx="36" cy="48" r="1.8" fill={palette.accent_secondary} />
            </pattern>
          </defs>
          <rect width="100%" height="100%" fill="url(#lucidia-circuit-grid)" />
        </svg>
      </AbsoluteFill>
    );
  }

  // editorial_paper_grain: warm radial studio vignette + crisp micro-rule accent lines.
  return (
    <AbsoluteFill
      style={{
        zIndex: 0,
        pointerEvents: "none",
        overflow: "hidden",
        transform: `translateX(${(parallaxOffsetX * 0.35).toFixed(2)}px)`,
      }}
    >
      <div
        style={{
          position: "absolute",
          inset: "5% 5%",
          borderRadius: 24,
          background: dark
            ? "radial-gradient(ellipse at 50% 45%, rgba(56, 189, 248, 0.05) 0%, rgba(11, 17, 32, 0.22) 100%)"
            : "radial-gradient(ellipse at 50% 42%, rgba(255, 255, 255, 0.55) 0%, rgba(214, 207, 194, 0.20) 100%)",
        }}
      />
      {/* Crisp subtle editorial registration rules inset safely clear of outer margins */}
      <div
        style={{
          position: "absolute",
          top: "6%",
          left: "6%",
          right: "6%",
          height: 1,
          backgroundColor: palette.border,
          opacity: 0.32,
        }}
      />
      <div
        style={{
          position: "absolute",
          bottom: "6%",
          left: "6%",
          right: "6%",
          height: 1,
          backgroundColor: palette.border,
          opacity: 0.28,
        }}
      />
    </AbsoluteFill>
  );
};

/** Props accepted by internal `CornerBrackets` spotlight HUD overlay. */
export interface CornerBracketsProps {
  readonly active: boolean;
  readonly accent: string;
  readonly cueFrame: number;
  readonly isDark: boolean;
}

/**
 * Render 4 luminous L-shaped HUD corner brackets snapping onto an active card or node.
 */
export const CornerBrackets: React.FC<CornerBracketsProps> = ({
  active,
  accent,
  cueFrame,
  isDark,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const spec = resolveBracketStyle({
    accent,
    isActive: active,
    frame,
    fps,
    cueFrame,
    isDark,
  });
  if (!spec.visible) {
    return null;
  }
  const common: React.CSSProperties = {
    position: "absolute",
    width: spec.armPx,
    height: spec.armPx,
    pointerEvents: "none",
    opacity: spec.opacity,
    filter: `drop-shadow(0 0 6px ${spec.glowColor})`,
  };
  const borderSpec = `${spec.thicknessPx}px solid ${spec.glowColor}`;
  return (
    <>
      <span
        aria-hidden="true"
        style={{
          ...common,
          top: spec.insetPx,
          left: spec.insetPx,
          borderTop: borderSpec,
          borderLeft: borderSpec,
          borderTopLeftRadius: 6,
        }}
      />
      <span
        aria-hidden="true"
        style={{
          ...common,
          top: spec.insetPx,
          right: spec.insetPx,
          borderTop: borderSpec,
          borderRight: borderSpec,
          borderTopRightRadius: 6,
        }}
      />
      <span
        aria-hidden="true"
        style={{
          ...common,
          bottom: spec.insetPx,
          left: spec.insetPx,
          borderBottom: borderSpec,
          borderLeft: borderSpec,
          borderBottomLeftRadius: 6,
        }}
      />
      <span
        aria-hidden="true"
        style={{
          ...common,
          bottom: spec.insetPx,
          right: spec.insetPx,
          borderBottom: borderSpec,
          borderRight: borderSpec,
          borderBottomRightRadius: 6,
        }}
      />
    </>
  );
};
