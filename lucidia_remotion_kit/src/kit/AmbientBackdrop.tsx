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
          const leftPct = wrapSafePercent(mote.x0 + mote.vx * 1.8 * elapsedSec);
          const topPct = wrapSafePercent(mote.y0 + mote.vy * 1.8 * elapsedSec);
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
    // Lightweight CSS radial gradient sweeping -35% -> +35% on a 3.6s loop (RTL mirrors X; zero SVG filter noise).
    const dirSign = direction === "RTL" ? -1 : 1;
    const cycleFrames = Math.max(36, Math.round(Math.max(1, fps) * 3.6));
    const cyclePos = ((frame % cycleFrames) + cycleFrames) % cycleFrames;
    const sweepT = cyclePos / cycleFrames;
    const sweepPct = interpolate(sweepT, [0, 1], [-35 * dirSign, 35 * dirSign]);
    const sweepFade = interpolate(sweepT, [0, 0.14, 0.86, 1], [0.25, 1, 1, 0.25], {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    });
    const glowAlpha = dark ? "26" : "1C";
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
              opacity: sweepFade,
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

  // editorial_paper_grain: living architectural dot drift + warm sunlit orbs + gliding rule bead.
  const dotTile = 56;
  const dotDx = (((elapsedSec * 12) % dotTile) + safeParallax * 0.35) % dotTile;
  const dotDy = (elapsedSec * 8) % dotTile;
  const orb1X = wrapSafePercent(22 + elapsedSec * 2.4);
  const orb1Y = wrapSafePercent(26 + elapsedSec * 1.1);
  const orb2X = wrapSafePercent(78 - elapsedSec * 2.1);
  const orb2Y = wrapSafePercent(72 - elapsedSec * 1.3);
  const beadPct = (((elapsedSec * 16) % 100) + 100) % 100;
  const dotInk = dark ? "rgba(56, 189, 248, 0.11)" : "rgba(37, 99, 235, 0.10)";
  return (
    <AbsoluteFill
      style={{
        zIndex: 0,
        pointerEvents: "none",
        overflow: "hidden",
      }}
    >
      {/* Clipped strictly inside 4.5% safe margins so Gate A outer border stays spotless */}
      <div
        style={{
          position: "absolute",
          inset: "4.5% 4.5%",
          overflow: "hidden",
          borderRadius: 24,
          background: dark
            ? "radial-gradient(ellipse at 50% 45%, rgba(56, 189, 248, 0.06) 0%, rgba(11, 17, 32, 0.22) 100%)"
            : "radial-gradient(ellipse at 50% 42%, rgba(255, 255, 255, 0.62) 0%, rgba(214, 207, 194, 0.18) 100%)",
        }}
      >
        <div
          style={{
            position: "absolute",
            inset: -dotTile,
            backgroundImage: `radial-gradient(circle at 1.5px 1.5px, ${dotInk} 1.8px, transparent 2.2px)`,
            backgroundSize: `${dotTile}px ${dotTile}px`,
            transform: `translate3d(${dotDx.toFixed(2)}px, ${dotDy.toFixed(2)}px, 0)`,
          }}
        />
        <div
          style={{
            position: "absolute",
            left: `${orb1X.toFixed(2)}%`,
            top: `${orb1Y.toFixed(2)}%`,
            width: 340,
            height: 340,
            marginLeft: -170,
            marginTop: -170,
            borderRadius: 999,
            background: `radial-gradient(circle, ${palette.accent_primary}${dark ? "1A" : "18"} 0%, transparent 68%)`,
          }}
        />
        <div
          style={{
            position: "absolute",
            left: `${orb2X.toFixed(2)}%`,
            top: `${orb2Y.toFixed(2)}%`,
            width: 300,
            height: 300,
            marginLeft: -150,
            marginTop: -150,
            borderRadius: 999,
            background: `radial-gradient(circle, ${palette.accent_warning}14 0%, transparent 68%)`,
          }}
        />
      </div>
      {/* Clipped [6%, 94%] top editorial rule track so gliding bead never breaches Gate A 4% border */}
      <div
        style={{
          position: "absolute",
          top: "6%",
          left: "6%",
          right: "6%",
          height: 4,
          overflow: "hidden",
        }}
      >
        <div
          style={{
            position: "absolute",
            top: 1,
            left: 0,
            right: 0,
            height: 1.5,
            backgroundColor: palette.border,
            opacity: 0.42,
          }}
        />
        <div
          style={{
            position: "absolute",
            top: 0,
            left: `${beadPct.toFixed(2)}%`,
            width: 44,
            height: 3,
            borderRadius: 999,
            transform: "translateX(-50%)",
            background: `linear-gradient(90deg, transparent, ${palette.accent_primary}, transparent)`,
            opacity: dark ? 0.85 : 0.72,
          }}
        />
      </div>
      <div
        style={{
          position: "absolute",
          bottom: "6%",
          left: "6%",
          right: "6%",
          height: 1,
          backgroundColor: palette.border,
          opacity: 0.34,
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


/** Subtle spoiler-free skeleton bars rendered inside unrevealed progressive ghost slots. */
export const GhostCardSkeleton: React.FC<{
  readonly palette?: LucidiaPalette;
  readonly compact?: boolean;
  readonly centered?: boolean;
}> = ({ palette, compact = false, centered = false }) => {
  const barHeight = compact ? 11 : 14;
  const barColor = palette?.border ?? "#D6CFC2";
  return (
    <div
      aria-hidden="true"
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: centered ? "center" : "flex-start",
        justifyContent: "center",
        gap: compact ? 8 : 12,
        width: "100%",
      }}
    >
      <div
        style={{
          width: centered ? "58%" : "52%",
          height: barHeight,
          borderRadius: 999,
          backgroundColor: barColor,
          opacity: 0.72,
        }}
      />
      <div
        style={{
          width: centered ? "76%" : "78%",
          height: Math.max(8, barHeight - 4),
          borderRadius: 999,
          backgroundColor: barColor,
          opacity: 0.45,
        }}
      />
    </div>
  );
};
