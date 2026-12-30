/**
 * @fileoverview Motion Grammar Library v2 executable helpers: calibrated 3-tier spring
 * physics (`calm_editorial`, `cinematic_dramatic`, `punchy_explainer`), 75ms staggered
 * spring cascade, QA-sanitized camera moves, choreography, atmospheres, and RTL parity.
 * Pure, deterministic, zero-Math.sin, zero-Math.cos, and FPS-scaled.
 */

import { interpolate, spring } from "remotion";
import { AspectProfile, LucidiaPalette, ScriptDirection } from "./tokens";

/** Three calibrated physics energy tiers governing Remotion spring feel. */
export type EnergyTier = "calm_editorial" | "cinematic_dramatic" | "punchy_explainer";

/** Spring configuration triple consumed by Remotion `spring()`. */
export interface SpringPhysicsConfig {
  readonly stiffness: number;
  readonly damping: number;
  readonly mass: number;
}

/** Calibrated spring physics table for the 3 PR #47 Energy Tiers. */
export const ENERGY_SPRING_CONFIGS: Readonly<Record<EnergyTier, SpringPhysicsConfig>> = {
  calm_editorial: { stiffness: 60, damping: 14, mass: 1 },
  cinematic_dramatic: { stiffness: 170, damping: 26, mass: 1 },
  punchy_explainer: { stiffness: 300, damping: 30, mass: 1 },
};

/** Standardized cascade spring config and 75ms (~4.5f @ 60fps) stagger cadence. */
export const CASCADE_SPRING_CONFIG: SpringPhysicsConfig = {
  stiffness: 150,
  damping: 22,
  mass: 1,
};
export const CASCADE_STAGGER_MS = 75;

/** Curated beat-level spatial camera move presets (v1 + v2 QA-sanitized moves & aliases). */
export type CameraMovePreset =
  | "spatial_pan_left"
  | "spatial_pan_right"
  | "depth_zoom_push"
  | "isometric_tilt_3d"
  | "isometric_hud_tilt"
  | "parallax_drift"
  | "whip_slide_transition"
  | "directional_curtain_wipe";

/** Curated component-level choreography presets (v1 + v2 presets & playbook aliases). */
export type ChoreographyPreset =
  | "spring_cascade"
  | "staggered_spring_cascade"
  | "bracket_lock_on"
  | "luminous_bracket_lock_on"
  | "clip_mask_wipe"
  | "clip_path_mask_reveal"
  | "metric_roll_up"
  | "numeric_counter_rollup"
  | "focus_dimming_spotlight"
  | "packet_pulse_flow";

/** Curated ambient background atmosphere presets (v1 + v2 presets & playbook aliases). */
export type AtmospherePreset =
  | "glass_bokeh_particles"
  | "drifting_bokeh_particles"
  | "circuit_grid_parallax"
  | "architectural_parallax_grid"
  | "editorial_paper_grain"
  | "radial_spotlight_sweep";

/** Active card/node spotlight style selector. */
export type SpotlightStyle = "glow" | "bracket_lock_on" | "luminous_bracket_lock_on";

/** Procedural micro-SFX preset identifiers mirrored by Python `ffmpeg_postprod` (`_micro_sfx`). */
export type MicroSfxPreset =
  | "camera_whoosh"
  | "whoosh_tactile_paper"
  | "ui_tick"
  | "ui_tick_crisp"
  | "lock_on_ping"
  | "lock_on_ping_glass"
  | "chapter_riser_subbass";

/** Resolved per-frame camera transform, optional curtain clip-path, and parallax offsets. */
export interface CameraTransformResult {
  readonly opacity: number;
  readonly transform: string;
  readonly clipPath?: string;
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

/** Resolved cascade, clip-wipe, and focus-dimming entrance style for child items. */
export interface CascadeEntryResult {
  readonly opacity: number;
  readonly translateY: number;
  readonly scale: number;
  readonly clipPath?: string;
  readonly filter?: string;
}

/** Default `EnergyTier` by aspect ratio (`punchy_explainer` on 9:16, `cinematic_dramatic` on 16:9). */
export function defaultEnergyTierForAspect(aspectProfile: AspectProfile): EnergyTier {
  return aspectProfile === "PORTRAIT_9X16" ? "punchy_explainer" : "cinematic_dramatic";
}

/** Resolve valid `EnergyTier` string or aspect-based default. */
export function resolveEnergyTier(
  raw: string | undefined,
  aspectProfile: AspectProfile,
): EnergyTier {
  if (raw === "calm_editorial" || raw === "cinematic_dramatic" || raw === "punchy_explainer") {
    return raw;
  }
  return defaultEnergyTierForAspect(aspectProfile);
}

/** Return calibrated Remotion `spring()` physics config for an `EnergyTier`. */
export function springConfigForTier(tier: EnergyTier): SpringPhysicsConfig {
  return ENERGY_SPRING_CONFIGS[tier];
}

/** Normalize explicit or playbook cameraMove strings cleanly into canonical executable moves. */
export function normalizeCameraMove(
  raw: string | undefined,
  isOpeningBeat: boolean,
): CameraMovePreset {
  if (
    raw === "spatial_pan_left" ||
    raw === "spatial_pan_right" ||
    raw === "depth_zoom_push" ||
    raw === "isometric_tilt_3d" ||
    raw === "parallax_drift" ||
    raw === "whip_slide_transition" ||
    raw === "directional_curtain_wipe"
  ) {
    return raw;
  }
  if (raw === "isometric_hud_tilt" || raw === "dock_and_zoom") {
    return "isometric_tilt_3d";
  }
  if (raw === "focus_zoom") {
    return "depth_zoom_push";
  }
  if (raw === "step_reveal") {
    return "spatial_pan_left";
  }
  return isOpeningBeat ? "depth_zoom_push" : "spatial_pan_left";
}

/** Normalize v1/v2 atmosphere alias names into canonical `AmbientBackdrop` render modes. */
export function normalizeAtmosphere(
  raw: string | undefined,
  palette: LucidiaPalette,
): AtmospherePreset {
  if (raw === "drifting_bokeh_particles" || raw === "glass_bokeh_particles") {
    return "glass_bokeh_particles";
  }
  if (raw === "architectural_parallax_grid" || raw === "circuit_grid_parallax") {
    return "circuit_grid_parallax";
  }
  if (raw === "editorial_paper_grain" || raw === "radial_spotlight_sweep") {
    return raw;
  }
  return defaultAtmosphereForPalette(palette);
}

/** Return True when a spotlight style enables luminous corner brackets. */
export function isBracketSpotlight(style: SpotlightStyle): boolean {
  return style === "bracket_lock_on" || style === "luminous_bracket_lock_on";
}

/** Detect whether a `LucidiaPalette` is a dark studio theme. */
export function isDarkPalette(palette?: LucidiaPalette | null): boolean {
  const name = (palette?.name || "").toLowerCase();
  if (name.includes("dark")) {
    return true;
  }
  if (name.includes("light") || name.includes("editorial")) {
    return false;
  }
  return (palette?.background || "").toUpperCase() === "#0B1120";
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

// Deterministic cubic Bezier easing solver in [0, 1] without trig oscillation.
function evalCubicBezier(t: number, x1: number, y1: number, x2: number, y2: number): number {
  const clamped = Math.min(1, Math.max(0, t));
  if (clamped <= 0) {
    return 0;
  }
  if (clamped >= 1) {
    return 1;
  }
  const cx = 3 * x1;
  const bx = 3 * (x2 - x1) - cx;
  const ax = 1 - cx - bx;
  const cy = 3 * y1;
  const by = 3 * (y2 - y1) - cy;
  const ay = 1 - cy - by;
  // 5 fixed Newton-Raphson iterations converge to < 1e-6 for monotonic CSS easing curves.
  let u = clamped;
  for (let i = 0; i < 5; i += 1) {
    const x = ((ax * u + bx) * u + cx) * u - clamped;
    const dx = (3 * ax * u + 2 * bx) * u + cx;
    if (Math.abs(dx) < 1e-6) {
      break;
    }
    u = Math.min(1, Math.max(0, u - x / dx));
  }
  return ((ay * u + by) * u + cy) * u;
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
 * Compute per-frame beat opacity, CSS transform, optional clipPath, and parallax offsets.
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
  readonly aspectProfile?: AspectProfile;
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
    aspectProfile,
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

  // Beat-long living push (0.985 -> 1.015) & clamped micro-drift (±8px) strictly within Gate A 4% bounds.
  const lifeT = easeOutCubic(
    interpolate(safeFrame, [0, Math.max(1, beatDur)], [0, 1], {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    }),
  );
  const lifeScale = interpolate(lifeT, [0, 1], [0.985, 1.015]);
  const lifeDriftX = interpolate(lifeT, [0, 1], [-8 * dirSign, 8 * dirSign]);
  const lifeBgX = interpolate(lifeT, [0, 1], [10 * dirSign, -14 * dirSign]);

  if (preset === "whip_slide_transition") {
    // QA-sanitized 250ms cubic-bezier(0.16, 1, 0.3, 1) viewport-relative (+28% -> 0 / 0 -> -24%).
    const whipFrames = Math.max(4, Math.round(safeFps * 0.25));
    const whipOutStart = Math.max(0, beatDur - whipFrames);
    const inRaw = isOpeningBeat
      ? 1
      : interpolate(safeFrame, [0, whipFrames], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
    const outRaw = isClosingBeat
      ? 0
      : interpolate(safeFrame, [whipOutStart, beatDur], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
    const inEase = evalCubicBezier(inRaw, 0.16, 1, 0.3, 1);
    const outEase = evalCubicBezier(outRaw, 0.16, 1, 0.3, 1);
    const inPct = isOpeningBeat ? 0 : (1 - inEase) * 28 * dirSign;
    const outPct = outEase * -24 * dirSign;
    const txPct = inPct + outPct;
    return {
      opacity,
      transform: `translateX(${txPct.toFixed(2)}%) translateX(${lifeDriftX.toFixed(2)}px) scale(${lifeScale.toFixed(4)})`,
      backdropOffsetX: -txPct * 1.2 + lifeBgX,
      foregroundOffsetX: txPct * 4 + lifeDriftX,
      depthShadow: false,
    };
  }

  if (preset === "directional_curtain_wipe") {
    // QA-sanitized 600ms cubic-bezier(0.65, 0, 0.35, 1) directional inset curtain wipe.
    const wipeFrames = Math.max(6, Math.round(safeFps * 0.6));
    const rawWipe = isOpeningBeat
      ? 1
      : interpolate(safeFrame, [0, wipeFrames], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
    const wipeT = evalCubicBezier(rawWipe, 0.65, 0, 0.35, 1);
    const hiddenPct = ((1 - wipeT) * 100).toFixed(2);
    const clipPath = isOpeningBeat
      ? undefined
      : direction === "RTL"
        ? `inset(0% 0% 0% ${hiddenPct}%)`
        : `inset(0% ${hiddenPct}% 0% 0%)`;
    return {
      opacity: isOpeningBeat ? 1 : Math.min(Math.max(0.2, fadeIn), fadeOut),
      transform: `translateX(${(lifeDriftX * 0.75).toFixed(2)}px) scale(${lifeScale.toFixed(4)})`,
      clipPath,
      backdropOffsetX: lifeBgX,
      foregroundOffsetX: lifeDriftX * 0.75,
      depthShadow: false,
    };
  }

  if (preset === "spatial_pan_left" || preset === "spatial_pan_right") {
    const panSign = preset === "spatial_pan_left" ? dirSign : -dirSign;
    const enterX = isOpeningBeat ? 0 : (1 - enterT) * 140 * panSign;
    const exitX = exitT * -120 * panSign;
    const tx = enterX + exitX + lifeDriftX * (preset === "spatial_pan_left" ? 1 : -1);
    // Continuous Gate-A-safe beat-long push without multiplying on top of exit scales.
    const settleFrames = Math.max(4, Math.round(safeFps * 0.45));
    const entryDip = isOpeningBeat
      ? 0
      : interpolate(safeFrame, [0, tf, tf + settleFrames], [0, -0.01, 0], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
    const scale = Math.min(1.015, Math.max(0.975, lifeScale + entryDip));
    return {
      opacity,
      transform: `translateX(${tx.toFixed(2)}px) scale(${scale.toFixed(4)})`,
      backdropOffsetX: -tx * 0.18 + lifeBgX * 0.5,
      foregroundOffsetX: tx,
      depthShadow: false,
    };
  }

  if (preset === "depth_zoom_push") {
    // Safety-capped Z-depth push kept strictly inside Gate A 4% margins (never 4.5x).
    const pushFrames = Math.max(tf, Math.round(safeFps * 0.6));
    const startScale = isOpeningBeat ? 0.96 : 0.93;
    const pushT = easeOutCubic(
      interpolate(safeFrame, [0, pushFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const holdPush = interpolate(lifeT, [0, 1], [0, 0.012]);
    const inScale = interpolate(pushT, [0, 1], [startScale, 1.0]) + holdPush;
    const outScale = interpolate(exitT, [0, 1], [1.0, 1.008]);
    const scale = Math.min(1.08, Math.max(0.92, inScale * outScale));
    return {
      opacity,
      transform: `scale(${scale.toFixed(4)})`,
      backdropOffsetX: lifeBgX * 0.6,
      foregroundOffsetX: 0,
      depthShadow: false,
    };
  }

  if (preset === "isometric_tilt_3d" || preset === "isometric_hud_tilt") {
    // Safety-capped HUD tilt (scale 0.91 on 16:9 / 0.95 on 9:16) settling smoothly across beat.
    const isoScaleToken = aspectProfile === "PORTRAIT_9X16" ? "scale(0.95)" : "scale(0.91)";
    const tiltT = easeOutCubic(
      interpolate(safeFrame, [0, Math.max(tf, Math.round(beatDur * 0.85))], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const rotX = interpolate(tiltT, [0, 1], [6, 2]);
    const rotY = interpolate(tiltT, [0, 1], [-8 * dirSign, -2 * dirSign]);
    return {
      opacity,
      transform: `perspective(1200px) ${isoScaleToken} rotateX(${rotX.toFixed(2)}deg) rotateY(${rotY.toFixed(2)}deg)`,
      backdropOffsetX: lifeBgX * 0.8,
      foregroundOffsetX: 0,
      depthShadow: true,
    };
  }

  // parallax_drift: calm living push + clamped ±9px horizontal foreground / opposite backdrop drift.
  const driftT = interpolate(safeFrame, [0, Math.max(1, beatDur)], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const fgX = interpolate(driftT, [0, 1], [-9 * dirSign, 9 * dirSign]);
  const bgX = interpolate(driftT, [0, 1], [12 * dirSign, -18 * dirSign]);
  return {
    opacity,
    transform: `translateX(${fgX.toFixed(2)}px) scale(${lifeScale.toFixed(4)})`,
    backdropOffsetX: bgX,
    foregroundOffsetX: fgX,
    depthShadow: false,
  };
}

/**
 * Compute snapping L-shaped corner bracket parameters calibrated by `EnergyTier`.
 */
export function resolveBracketStyle(params: {
  readonly accent: string;
  readonly isActive: boolean;
  readonly frame: number;
  readonly fps: number;
  readonly cueFrame: number;
  readonly isDark: boolean;
  readonly energyTier?: EnergyTier;
}): BracketStyleResult {
  const {
    accent,
    isActive,
    frame,
    fps,
    cueFrame,
    isDark,
    energyTier = "cinematic_dramatic",
  } = params;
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
    config: ENERGY_SPRING_CONFIGS[energyTier],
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
 * Compute staggered spring cascade (75ms, 150/22/1), clip-path wipe, or focus-dimming spotlight.
 * `focus_dimming_spotlight` keeps inactive siblings crisp (`opacity: 0.72`, `saturate(0.7)`,
 * strictly zero CSS blur filter so Gate B never flags blurry text).
 */
export function resolveCascadeEntry(params: {
  readonly frame: number;
  readonly fps: number;
  readonly index: number;
  readonly cueFrame: number;
  readonly choreography?: ChoreographyPreset;
  readonly direction?: ScriptDirection;
  readonly isActive?: boolean;
  readonly energyTier?: EnergyTier;
}): CascadeEntryResult {
  const {
    frame,
    fps,
    index,
    cueFrame,
    choreography,
    direction = "LTR",
    isActive = true,
    energyTier = "cinematic_dramatic",
  } = params;
  const safeFps = safePositive(fps, 60);
  const safeFrame = safeFinite(frame, 0);
  const safeCue = Math.max(0, safeFinite(cueFrame, 0));
  const isCascade =
    choreography === "spring_cascade" || choreography === "staggered_spring_cascade";
  const isClipWipe =
    choreography === "clip_mask_wipe" || choreography === "clip_path_mask_reveal";
  const isFocusDim = choreography === "focus_dimming_spotlight";

  // Standardize staggered cascade at 75ms (~4.5 frames @ 60fps) with 150/22/1 spring config.
  const cascadeDelay = isCascade ? Math.round((safeFps * CASCADE_STAGGER_MS) / 1000) * index : 0;
  const effectiveDelay = Math.max(0, safeCue + cascadeDelay);
  const enter = spring({
    frame: Math.max(0, safeFrame - effectiveDelay),
    fps: safeFps,
    config: isCascade ? CASCADE_SPRING_CONFIG : ENERGY_SPRING_CONFIGS[energyTier],
  });

  if (isClipWipe) {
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

  const baseOpacity = interpolate(enter, [0, 1], [0.62, 1]);
  if (isFocusDim) {
    return {
      opacity: isActive ? baseOpacity : Math.min(baseOpacity, 0.72),
      translateY: 0,
      scale: interpolate(enter, [0, 1], [0.97, 1]),
      filter: isActive ? undefined : "saturate(0.7)",
    };
  }

  return {
    opacity: baseOpacity,
    translateY: isCascade ? interpolate(enter, [0, 1], [18, 0]) : 0,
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


/** Compute beat-local stagger interval spanning ~55% of beat so early/late frames show growth. */
export function computeBeatStagger(
  fps: number,
  beatDurationInFrames: number | undefined,
  itemCount: number,
): number {
  const fallback = Math.round(safePositive(fps, 60) * 0.35);
  if (!beatDurationInFrames || beatDurationInFrames <= 0 || itemCount <= 1) {
    return fallback;
  }
  return Math.max(10, Math.round((beatDurationInFrames * 0.55) / itemCount));
}

/** Return the highest cue index whose cueFrame is <= current frame (or -1 if empty). */
export function activeIndexForFrame(
  frame: number,
  cueFrames: readonly number[] | undefined,
  count: number,
): number {
  if (count <= 0) {
    return -1;
  }
  if (!cueFrames || cueFrames.length === 0) {
    return count - 1;
  }
  let active = 0;
  for (let i = 0; i < Math.min(count, cueFrames.length); i += 1) {
    if (frame >= cueFrames[i]) {
      active = i;
    }
  }
  return active;
}

/** Progress fraction in [0, 1] filling an active card's bottom spotlight rail across its cue span. */
export function resolveSpotlightProgress(params: {
  readonly frame: number;
  readonly startFrame: number;
  readonly endFrame: number;
  readonly isActive: boolean;
}): number {
  const { frame, startFrame, endFrame, isActive } = params;
  if (!isActive) {
    return 0;
  }
  const span = Math.max(1, safeFinite(endFrame, startFrame + 1) - safeFinite(startFrame, 0));
  return interpolate(safeFinite(frame, 0), [startFrame, startFrame + span], [0.06, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
}

/** Crisp spring icon scale pop when an item takes active spotlight focus. */
export function resolveIconPopScale(params: {
  readonly frame: number;
  readonly fps: number;
  readonly cueFrame: number;
  readonly isActive: boolean;
  readonly energyTier?: EnergyTier;
}): number {
  const { frame, fps, cueFrame, isActive, energyTier = "cinematic_dramatic" } = params;
  if (!isActive) {
    return 1;
  }
  const pop = spring({
    frame: Math.max(0, safeFinite(frame, 0) - Math.max(0, safeFinite(cueFrame, 0))),
    fps: safePositive(fps, 60),
    config: ENERGY_SPRING_CONFIGS[energyTier],
  });
  return interpolate(pop, [0, 0.55, 1], [0.88, 1.12, 1.04], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
}

/** Progressive cue-synced card entrance keeping item 0 visible at frame 0 (never blank). */
export function resolveProgressiveCardEntry(params: {
  readonly frame: number;
  readonly fps: number;
  readonly index: number;
  readonly cueFrame: number;
  readonly energyTier?: EnergyTier;
}): { readonly opacity: number; readonly translateY: number; readonly scale: number } {
  const { frame, fps, index, cueFrame, energyTier = "cinematic_dramatic" } = params;
  const safeFrame = safeFinite(frame, 0);
  const safeFps = safePositive(fps, 60);
  // Keep Beat-0 item immediately visible on frame 0 so Gate A never observes a blank opening frame.
  if (index <= 0) {
    const settle = spring({
      frame: Math.max(0, safeFrame),
      fps: safeFps,
      config: ENERGY_SPRING_CONFIGS[energyTier],
    });
    return {
      opacity: interpolate(settle, [0, 1], [0.94, 1]),
      translateY: interpolate(settle, [0, 1], [8, 0]),
      scale: interpolate(settle, [0, 1], [0.985, 1]),
    };
  }
  const safeCue = Math.max(0, safeFinite(cueFrame, 0));
  if (safeFrame < safeCue) {
    return { opacity: 0, translateY: 22, scale: 0.96 };
  }
  const enter = spring({
    frame: Math.max(0, safeFrame - safeCue),
    fps: safeFps,
    config: ENERGY_SPRING_CONFIGS[energyTier],
  });
  return {
    opacity: Math.min(1, Math.max(0, enter)),
    translateY: interpolate(enter, [0, 1], [22, 0]),
    scale: interpolate(enter, [0, 1], [0.96, 1]),
  };
}


/** Return true when a progressive-reveal slot is still awaiting its cue and should show a ghost wireframe. */
export function isGhostSlot(index: number, activeIndex: number, revealOpacity: number): boolean {
  return index > activeIndex && revealOpacity < 0.05;
}

/** Low-contrast wireframe slot styles balancing progressive-reveal canvases from frame 0. */
export function resolveGhostSlotStyle(
  palette: LucidiaPalette | undefined,
  isDark: boolean,
): {
  readonly opacity: number;
  readonly border: string;
  readonly backgroundColor: string;
  readonly boxShadow: string;
} {
  const borderColor = isDark ? (palette?.border ?? "#334155") : "#94A3B8";
  return {
    opacity: isDark ? 0.24 : 0.3,
    border: `1.5px dashed ${borderColor}`,
    backgroundColor: isDark ? "rgba(148, 163, 184, 0.06)" : "rgba(15, 23, 42, 0.045)",
    boxShadow: "none",
  };
}
