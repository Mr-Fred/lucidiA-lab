/**
 * @fileoverview Curated 15-preset executable Motion Grammar Library helpers
 * (camera moves, choreography, atmospheres, bracket lock-on, and numeric roll-up).
 * Pure, deterministic, zero-Math.sin, FPS-scaled, and RTL-aware.
 */

import { interpolate, spring } from "remotion";
import { LucidiaPalette, ScriptDirection } from "./tokens";

/** Curated beat-level spatial camera move presets (5 presets). */
export type CameraMovePreset =
  | "spatial_pan_left"
  | "spatial_pan_right"
  | "depth_zoom_push"
  | "isometric_tilt_3d"
  | "parallax_drift";

/** Curated component-level choreography presets (4 presets). */
export type ChoreographyPreset =
  | "spring_cascade"
  | "bracket_lock_on"
  | "clip_mask_wipe"
  | "metric_roll_up";

/** Curated ambient background atmosphere presets (3 presets). */
export type AtmospherePreset =
  | "glass_bokeh_particles"
  | "circuit_grid_parallax"
  | "editorial_paper_grain";

/** Active card/node spotlight style selector. */
export type SpotlightStyle = "glow" | "bracket_lock_on";

/** Procedural micro-SFX preset identifiers mirrored by Python `ffmpeg_postprod`. */
export type MicroSfxPreset = "camera_whoosh" | "ui_tick" | "lock_on_ping";

/** Resolved per-frame camera transform and parallax drift offsets for `StageFrame`. */
export interface CameraTransformResult {
  readonly opacity: number;
  readonly transform: string;
  readonly backdropOffsetX: number;
  readonly foregroundOffsetX: number;
  readonly depthShadow: boolean;
}

/** Resolved corner-bracket lock-on geometry and bloom parameters. */
export interface BracketStyleResult {
  readonly visible: boolean;
  readonly opacity: number;
  readonly insetPx: number;
  readonly armPx: number;
  readonly thicknessPx: number;
  readonly glowColor: string;
}

/** Resolved cascade/clip-wipe entrance style for card/node/window items. */
export interface CascadeEntryResult {
  readonly opacity: number;
  readonly translateY: number;
  readonly scale: number;
  readonly clipPath?: string;
}

/**
 * Normalize explicit or blueprint-derived cameraMove strings cleanly into one of the 5 presets.
 */
export function normalizeCameraMove(
  raw: string | undefined,
  isOpeningBeat: boolean,
): CameraMovePreset {
  if (
    raw === "spatial_pan_left" ||
    raw === "spatial_pan_right" ||
    raw === "depth_zoom_push" ||
    raw === "isometric_tilt_3d" ||
    raw === "parallax_drift"
  ) {
    return raw;
  }
  if (raw === "focus_zoom") {
    return "depth_zoom_push";
  }
  if (raw === "dock_and_zoom") {
    return "isometric_tilt_3d";
  }
  if (raw === "step_reveal") {
    return "spatial_pan_left";
  }
  return isOpeningBeat ? "depth_zoom_push" : "spatial_pan_left";
}

/** Detect whether a `LucidiaPalette` is a dark studio theme. */
export function isDarkPalette(palette: LucidiaPalette): boolean {
  const name = (palette.name || "").toLowerCase();
  if (name.includes("dark")) {
    return true;
  }
  if (name.includes("light") || name.includes("editorial")) {
    return false;
  }
  return palette.background.toUpperCase() === "#0B1120";
}

/** Resolve default ambient atmosphere preset from palette mood. */
export function defaultAtmosphereForPalette(palette: LucidiaPalette): AtmospherePreset {
  return isDarkPalette(palette) ? "glass_bokeh_particles" : "editorial_paper_grain";
}

/** Resolve default active spotlight style from palette mood. */
export function defaultSpotlightForPalette(palette: LucidiaPalette): SpotlightStyle {
  return isDarkPalette(palette) ? "bracket_lock_on" : "glow";
}

// Guard against LLM-emitted NaN/Infinity numeric props before passing ranges to interpolate().
function safePositive(value: number, fallback: number): number {
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

function safeFinite(value: number, fallback: number): number {
  return Number.isFinite(value) ? value : fallback;
}

// Smooth deterministic cubic ease-out in [0, 1] without trig oscillation.
function easeOutCubic(t: number): number {
  const clamped = Math.min(1, Math.max(0, t));
  const inv = 1 - clamped;
  return 1 - inv * inv * inv;
}

// Smooth deterministic cubic ease-in in [0, 1] for outgoing beat pans.
function easeInCubic(t: number): number {
  const clamped = Math.min(1, Math.max(0, t));
  return clamped * clamped * clamped;
}

/**
 * Compute per-frame beat opacity, CSS transform, and parallax offsets for a `CameraMovePreset`.
 * Opening/closing beats stay opaque at global boundaries so Gate A never detects black frames.
 */
export function resolveCameraTransform(params: {
  readonly preset: CameraMovePreset;
  readonly frame: number;
  readonly fps: number;
  readonly beatDurationInFrames: number;
  readonly transitionFrames: number;
  readonly isOpeningBeat: boolean;
  readonly isClosingBeat: boolean;
  readonly direction: ScriptDirection;
}): CameraTransformResult {
  const {
    preset,
    frame,
    fps,
    beatDurationInFrames,
    transitionFrames,
    isOpeningBeat,
    isClosingBeat,
    direction,
  } = params;
  const safeFrame = safeFinite(frame, 0);
  const safeFps = safePositive(fps, 60);
  const beatDur = Math.max(1, safePositive(beatDurationInFrames, 60));
  const rawTf = safePositive(transitionFrames, Math.max(2, Math.round((14 / 60) * safeFps)));
  const tf = Math.max(1, Math.min(rawTf, Math.max(1, Math.floor(beatDur / 3))));
  // Mirror horizontal motion signs cleanly for RTL scripts.
  const dirSign = direction === "RTL" ? -1 : 1;

  // Compute fade envelope guarding opening/closing beats against blackdetect frames.
  const fadeOutStart = Math.max(0, beatDur - tf);
  const fadeOutEnd = Math.max(fadeOutStart + 1, beatDur);
  const fadeIn = isOpeningBeat
    ? 1
    : interpolate(safeFrame, [0, tf], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      });
  const fadeOut = isClosingBeat
    ? 1
    : interpolate(safeFrame, [fadeOutStart, fadeOutEnd], [1, 0], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      });
  const opacity = beatDur <= 2 ? 1 : Math.min(fadeIn, fadeOut);

  const enterT = easeOutCubic(fadeIn);
  const exitT = isClosingBeat
    ? 0
    : easeInCubic(
        interpolate(safeFrame, [fadeOutStart, fadeOutEnd], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        }),
      );

  if (preset === "spatial_pan_left" || preset === "spatial_pan_right") {
    const panSign = preset === "spatial_pan_left" ? dirSign : -dirSign;
    const enterX = isOpeningBeat ? 0 : (1 - enterT) * 140 * panSign;
    const exitX = exitT * -120 * panSign;
    const tx = enterX + exitX;
    // Subtle 1.0 -> 0.985 settle over beat entry returning smoothly to 1.0 at mid-beat.
    const settleFrames = Math.max(4, Math.round(safeFps * 0.45));
    const scale = isOpeningBeat
      ? 1
      : interpolate(safeFrame, [0, tf, tf + settleFrames], [1.0, 0.985, 1.0], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
    return {
      opacity,
      transform: `translateX(${tx.toFixed(2)}px) scale(${scale.toFixed(4)})`,
      backdropOffsetX: -tx * 0.18,
      foregroundOffsetX: tx,
      depthShadow: false,
    };
  }

  if (preset === "depth_zoom_push") {
    // Smooth 0.93 -> 1.0 Z-depth push-in over beat entry (0.95 -> 1.0 on opening beat).
    const pushFrames = Math.max(tf, Math.round(safeFps * 0.6));
    const startScale = isOpeningBeat ? 0.95 : 0.93;
    const pushT = easeOutCubic(
      interpolate(safeFrame, [0, pushFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const scale = interpolate(pushT, [0, 1], [startScale, 1.0]);
    return {
      opacity,
      transform: `scale(${scale.toFixed(4)})`,
      backdropOffsetX: 0,
      foregroundOffsetX: 0,
      depthShadow: false,
    };
  }

  if (preset === "isometric_tilt_3d") {
    // Perspective HUD tilt settling smoothly from (6deg, -5deg) toward (2deg, -2deg).
    const settleFrames = Math.max(tf, Math.round(beatDur * 0.4));
    const tiltT = easeOutCubic(
      interpolate(safeFrame, [0, settleFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const rotX = interpolate(tiltT, [0, 1], [6, 2]);
    const rotY = interpolate(tiltT, [0, 1], [-5 * dirSign, -2 * dirSign]);
    return {
      opacity,
      transform: `perspective(1200px) rotateX(${rotX.toFixed(2)}deg) rotateY(${rotY.toFixed(2)}deg)`,
      backdropOffsetX: 0,
      foregroundOffsetX: 0,
      depthShadow: true,
    };
  }

  // parallax_drift: foreground drifts +18px while backdrop drifts -24px across the beat.
  const driftT = interpolate(safeFrame, [0, Math.max(1, beatDur)], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const fgX = interpolate(driftT, [0, 1], [-6 * dirSign, 12 * dirSign]);
  const bgX = interpolate(driftT, [0, 1], [8 * dirSign, -16 * dirSign]);
  return {
    opacity,
    transform: `translateX(${fgX.toFixed(2)}px)`,
    backdropOffsetX: bgX,
    foregroundOffsetX: fgX,
    depthShadow: false,
  };
}

/**
 * Compute snapping L-shaped corner bracket parameters around an active spotlighted card/node.
 */
export function resolveBracketStyle(params: {
  readonly accent: string;
  readonly isActive: boolean;
  readonly frame: number;
  readonly fps: number;
  readonly cueFrame: number;
  readonly isDark: boolean;
}): BracketStyleResult {
  const { accent, isActive, frame, fps, cueFrame, isDark } = params;
  if (!isActive) {
    return {
      visible: false,
      opacity: 0,
      insetPx: -10,
      armPx: 22,
      thicknessPx: 3,
      glowColor: accent,
    };
  }
  const snap = spring({
    frame: Math.max(0, frame - cueFrame),
    fps,
    config: { damping: 16, stiffness: 185 },
  });
  return {
    visible: true,
    opacity: interpolate(snap, [0, 1], [0.25, isDark ? 0.98 : 0.88]),
    insetPx: interpolate(snap, [0, 1], [-12, -5]),
    armPx: 22,
    thicknessPx: 3.5,
    glowColor: accent,
  };
}

/**
 * Compute staggered spring cascade or directional clip-mask wipe entrance for child items.
 */
export function resolveCascadeEntry(params: {
  readonly frame: number;
  readonly fps: number;
  readonly index: number;
  readonly cueFrame: number;
  readonly choreography?: ChoreographyPreset;
  readonly direction?: ScriptDirection;
}): CascadeEntryResult {
  const { frame, fps, index, cueFrame, choreography, direction = "LTR" } = params;
  // Stagger spring_cascade items by ~120ms scaled cleanly to FPS.
  const cascadeDelay =
    choreography === "spring_cascade" ? Math.round(fps * 0.12) * index : 0;
  const safeFps = safePositive(fps, 60);
  const safeFrame = safeFinite(frame, 0);
  const safeCue = Math.max(0, safeFinite(cueFrame, 0));
  const effectiveDelay = Math.max(0, safeCue + cascadeDelay);
  const enter = spring({
    frame: Math.max(0, safeFrame - effectiveDelay),
    fps: safeFps,
    config: { damping: 18, stiffness: 145 },
  });

  if (choreography === "clip_mask_wipe") {
    const wipeFrames = Math.max(6, Math.round(safeFps * 0.32));
    const wipeT = easeOutCubic(
      interpolate(safeFrame, [effectiveDelay, effectiveDelay + wipeFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const hiddenPct = ((1 - wipeT) * 100).toFixed(2);
    const clipPath =
      direction === "RTL"
        ? `inset(0% 0% 0% ${hiddenPct}%)`
        : `inset(0% ${hiddenPct}% 0% 0%)`;
    return {
      opacity: Math.max(0.25, wipeT),
      translateY: 0,
      scale: 1,
      clipPath,
    };
  }

  return {
    opacity: interpolate(enter, [0, 1], [0.62, 1]),
    translateY: choreography === "spring_cascade" ? interpolate(enter, [0, 1], [18, 0]) : 0,
    scale: interpolate(enter, [0, 1], [0.96, 1]),
  };
}

/**
 * Compute smooth 0 -> target numeric roll-up over the first 40% of a bar's cue window.
 */
export function resolveMetricRollUp(params: {
  readonly targetValue: number;
  readonly frame: number;
  readonly fps: number;
  readonly cueFrame: number;
  readonly cueWindowFrames: number;
  readonly animateNumbers: boolean;
}): number {
  const { targetValue, frame, fps, cueFrame, cueWindowFrames, animateNumbers } = params;
  if (!animateNumbers) {
    return Math.round(targetValue * 10) / 10;
  }
  const safeFps = safePositive(fps, 60);
  const safeFrame = safeFinite(frame, 0);
  const safeCue = Math.max(0, safeFinite(cueFrame, 0));
  const safeWin = safePositive(cueWindowFrames, Math.round(safeFps * 0.6));
  const rollFrames = Math.max(1, Math.round(safeFps * 0.35), Math.round(safeWin * 0.4));
  const rawT = interpolate(safeFrame, [safeCue, safeCue + rollFrames], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const current = targetValue * easeOutCubic(rawT);
  return Math.round(current * 10) / 10;
}
