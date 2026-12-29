/**
 * @fileoverview Internal GPU-friendly ambient studio atmosphere textures
 * (`glass_bokeh_particles`, `circuit_grid_parallax`, `editorial_paper_grain`) and
 * `CornerBrackets` HUD lock-on overlay. Zero `Math.sin`, zero heavy software blurs,
 * and never re-exported from `kit/index.ts` so `REMOTION_KIT_EXPORTS` stays at 16.
 */

import React from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { EnergyTierContext } from "./MediaLayer";
import {
  AtmospherePreset,
  isDarkPalette,
  normalizeAtmosphere,
  resolveBracketStyle,
} from "./motionPresets";
import { LucidiaPalette, ScriptDirection } from "./tokens";

/** Props accepted by internal `AmbientBackdrop`. */
export interface AmbientBackdropProps {
  readonly preset: AtmospherePreset;
  readonly palette: LucidiaPalette;
  readonly parallaxOffsetX?: number;
  readonly direction?: ScriptDirection;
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
  { x0: 14, y0: 18, vx: 0.9, vy: -0.5, size: 18, alpha: 0.36, warm: false },
  { x0: 27, y0: 74, vx: -0.7, vy: -0.6, size: 14, alpha: 0.3, warm: true },
  { x0: 41, y0: 28, vx: 0.6, vy: 0.4, size: 22, alpha: 0.26, warm: false },
  { x0: 58, y0: 66, vx: -0.8, vy: -0.4, size: 16, alpha: 0.34, warm: false },
  { x0: 72, y0: 22, vx: 0.7, vy: 0.5, size: 20, alpha: 0.28, warm: true },
  { x0: 84, y0: 54, vx: -0.6, vy: -0.7, size: 14, alpha: 0.32, warm: false },
  { x0: 19, y0: 48, vx: 0.5, vy: 0.6, size: 24, alpha: 0.22, warm: false },
  { x0: 63, y0: 36, vx: -0.5, vy: 0.5, size: 16, alpha: 0.3, warm: true },
  { x0: 35, y0: 82, vx: 0.8, vy: -0.3, size: 18, alpha: 0.28, warm: false },
  { x0: 79, y0: 78, vx: -0.7, vy: -0.5, size: 22, alpha: 0.24, warm: false },
];

// Wrap percentage coordinate linearly inside [8, 92] so motes stay clear of Gate A 4% border.
function wrapSafePercent(value: number): number {
  const span = 84;
  const shifted = (((value - 8) % span) + span) % span;
  return 8 + shifted;
}

/**
 * Render subtle, deterministic, fast-composited ambient studio texture behind beat content.
 */
export const AmbientBackdrop: React.FC<AmbientBackdropProps> = ({
  preset,
  palette,
  parallaxOffsetX = 0,
  direction = "LTR",
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const elapsedSec = frame / Math.max(1, fps);
  const safeParallax = Number.isFinite(parallaxOffsetX) ? parallaxOffsetX : 0;
  const dark = isDarkPalette(palette);
  const canonPreset = normalizeAtmosphere(preset, palette);

  if (canonPreset === "glass_bokeh_particles") {
    return (
      <AbsoluteFill
        style={{
          zIndex: 0,
          pointerEvents: "none",
          overflow: "hidden",
          transform: `translate3d(${safeParallax.toFixed(2)}px, 0, 0)`,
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
        {/* Deterministic linear wrap-around bokeh spots using fast radial gradients (zero blur) */}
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
                background: `radial-gradient(circle, ${color} 0%, ${color}55 38%, transparent 72%)`,
                opacity: dark ? mote.alpha : mote.alpha * 0.72,
              }}
            />
          );
        })}
      </AbsoluteFill>
    );
  }

  if (canonPreset === "radial_spotlight_sweep") {
    // Lightweight CSS radial gradient sweeping -35% -> +35% over 1200ms (RTL mirrors X; zero SVG filter noise).
    const dirSign = direction === "RTL" ? -1 : 1;
    const sweepFrames = Math.max(12, Math.round(Math.max(1, fps) * 1.2));
    const sweepT = interpolate(frame, [0, sweepFrames], [0, 1], {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    });
    const sweepPct = interpolate(sweepT, [0, 1], [-35 * dirSign, 35 * dirSign]);
    const glowAlpha = dark ? "26" : "14";
    return (
      <AbsoluteFill
        style={{
          zIndex: 0,
          pointerEvents: "none",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            position: "absolute",
            inset: "4.5% 4.5%",
            overflow: "hidden",
            borderRadius: 24,
          }}
        >
          <div
            style={{
              position: "absolute",
              inset: 0,
              background: `radial-gradient(ellipse 52% 60% at 50% 42%, ${palette.accent_primary}${glowAlpha} 0%, transparent 72%)`,
              transform: `translate3d(${sweepPct.toFixed(2)}%, 0, 0)`,
            }}
          />
        </div>
      </AbsoluteFill>
    );
  }

  if (canonPreset === "circuit_grid_parallax") {
    // Fast CSS-gradient tiled circuit/dot grid with slow diagonal linear drift (zero SVG raster).
    const tile = 64;
    const dx = (((elapsedSec * 9) % tile) + safeParallax * 0.4) % tile;
    const dy = (elapsedSec * 6) % tile;
    const lineColor = dark ? "rgba(56, 189, 248, 0.085)" : "rgba(37, 99, 235, 0.068)";
    const dotColor = dark ? "rgba(129, 140, 248, 0.15)" : "rgba(37, 99, 235, 0.11)";
    return (
      <AbsoluteFill
        style={{
          zIndex: 0,
          pointerEvents: "none",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            position: "absolute",
            inset: "4.5% 4.5%",
            overflow: "hidden",
            borderRadius: 16,
          }}
        >
          <div
            style={{
              position: "absolute",
              inset: -tile,
              backgroundImage:
                `radial-gradient(circle at 1px 1px, ${dotColor} 2px, transparent 2.5px), ` +
                `linear-gradient(to right, ${lineColor} 1px, transparent 1px), ` +
                `linear-gradient(to bottom, ${lineColor} 1px, transparent 1px)`,
              backgroundSize: `${tile}px ${tile}px`,
              transform: `translate3d(${dx.toFixed(2)}px, ${dy.toFixed(2)}px, 0)`,
            }}
          />
        </div>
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
        transform: `translate3d(${(safeParallax * 0.35).toFixed(2)}px, 0, 0)`,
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
  const energyTier = React.useContext(EnergyTierContext);
  const spec = resolveBracketStyle({
    accent,
    isActive: active,
    frame,
    fps,
    cueFrame,
    isDark,
    energyTier,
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
