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
export function isDarkPalette(palette: LucidiaPalette | undefined): boolean {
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
  // Continuous normalized beat timeline [0..1] preventing static mid-beat holds.
  const lifeT = interpolate(safeFrame, [0, Math.max(1, beatDur)], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });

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
    const lifeScale = interpolate(lifeT, [0, 1], [0.985, 1.016]);
    return {
      opacity,
      transform: `translateX(${txPct.toFixed(2)}%) scale(${lifeScale.toFixed(4)})`,
      backdropOffsetX: -txPct * 1.2 - lifeT * 18 * dirSign,
      foregroundOffsetX: txPct * 4,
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
    const lifeScale = interpolate(lifeT, [0, 1], [0.988, 1.016]);
    const lifeY = interpolate(lifeT, [0, 1], [5, -5]);
    return {
      opacity: isOpeningBeat ? 1 : Math.min(Math.max(0.2, fadeIn), fadeOut),
      transform: `translateY(${lifeY.toFixed(2)}px) scale(${lifeScale.toFixed(4)})`,
      clipPath,
      backdropOffsetX: -lifeT * 16 * dirSign,
      foregroundOffsetX: 0,
      depthShadow: false,
    };
  }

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
    const lifeScale = interpolate(lifeT, [0, 1], [0.988, 1.015]);
    const lifeY = interpolate(lifeT, [0, 1], [5, -5]);
    const combinedScale = scale * lifeScale;
    return {
      opacity,
      transform: `translateX(${tx.toFixed(2)}px) translateY(${lifeY.toFixed(2)}px) scale(${combinedScale.toFixed(4)})`,
      backdropOffsetX: -tx * 0.18 - lifeT * 16 * panSign,
      foregroundOffsetX: tx,
      depthShadow: false,
    };
  }

  if (preset === "depth_zoom_push") {
    // Safety-capped 0.92 -> 1.0 incoming / 1.0 -> 1.08 outgoing Z-depth push (never 4.5x).
    const pushFrames = Math.max(tf, Math.round(safeFps * 0.6));
    const startScale = isOpeningBeat ? 0.95 : 0.92;
    const pushT = easeOutCubic(
      interpolate(safeFrame, [0, pushFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const inScale = interpolate(pushT, [0, 1], [startScale, 1.0]);
    const holdScale = interpolate(lifeT, [0, 1], [1.0, 1.028]);
    const outScale = interpolate(exitT, [0, 1], [1.0, 1.05]);
    const scale = Math.min(1.08, Math.max(0.92, inScale * holdScale * outScale));
    return {
      opacity,
      transform: `scale(${scale.toFixed(4)})`,
      backdropOffsetX: 0,
      foregroundOffsetX: 0,
      depthShadow: false,
    };
  }

  if (preset === "isometric_tilt_3d" || preset === "isometric_hud_tilt") {
    // Safety-capped HUD tilt: rotateX(6deg -> 2deg) rotateY(-8deg -> -2deg), never 45deg.
    const settleFrames = Math.max(tf, Math.round(beatDur * 0.4));
    const tiltT = easeOutCubic(
      interpolate(safeFrame, [0, settleFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }),
    );
    const rotX = interpolate(tiltT, [0, 1], [6, 2]);
    const rotY = interpolate(tiltT, [0, 1], [-8 * dirSign, -2 * dirSign]);
    return {
      opacity,
      transform: `perspective(1200px) scale(0.95) rotateX(${rotX.toFixed(2)}deg) rotateY(${rotY.toFixed(2)}deg)`,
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
  const fgX = interpolate(driftT, [0, 1], [-10 * dirSign, 16 * dirSign]);
  const bgX = interpolate(driftT, [0, 1], [22 * dirSign, -26 * dirSign]);
  const lifeScale = interpolate(driftT, [0, 1], [0.99, 1.016]);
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
/** Computed 4-stage kinetic entrance & living hold transforms for `HeroCallout`. */
export interface HeroChoreographyResult {
  readonly cardOpacity: number;
  readonly cardScale: number;
  readonly cardY: number;
  readonly iconScale: number;
  readonly iconRotateDeg: number;
  readonly badgeOpacity: number;
  readonly badgeY: number;
  readonly titleClipPath: string;
  readonly titleY: number;
  readonly ruleScaleX: number;
  readonly subtitleOpacity: number;
  readonly subtitleY: number;
  readonly sheenPct: number;
}

/**
 * Compute staggered 4-stage `HeroCallout` entrance, continuous push, and mid-beat sheen.
 */
export function resolveHeroChoreography(params: {
  readonly frame: number;
  readonly fps: number;
  readonly beatDurationInFrames: number;
  readonly energyTier?: EnergyTier;
}): HeroChoreographyResult {
  const { frame, fps, beatDurationInFrames, energyTier = "cinematic_dramatic" } = params;
  const safeFps = safePositive(fps, 60);
  const safeFrame = safeFinite(frame, 0);
  const beatDur = Math.max(1, safePositive(beatDurationInFrames, Math.round(safeFps * 6)));
  const cfg = ENERGY_SPRING_CONFIGS[energyTier];

  const cardEnter = spring({ frame: Math.max(0, safeFrame), fps: safeFps, config: cfg });
  const iconEnter = spring({
    frame: Math.max(0, safeFrame - Math.round(safeFps * 0.08)),
    fps: safeFps,
    config: cfg,
  });
  const badgeEnter = spring({
    frame: Math.max(0, safeFrame - Math.round(safeFps * 0.16)),
    fps: safeFps,
    config: cfg,
  });
  const titleDelay = Math.round(safeFps * 0.2);
  const titleWipe = easeOutCubic(
    interpolate(safeFrame, [titleDelay, titleDelay + Math.max(8, Math.round(safeFps * 0.36))], [0, 1], {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    }),
  );
  const ruleDelay = Math.round(safeFps * 0.34);
  const ruleScaleX = easeOutCubic(
    interpolate(safeFrame, [ruleDelay, ruleDelay + Math.max(8, Math.round(safeFps * 0.32))], [0, 1], {
      extrapolateLeft: "clamp",
      extrapolateRight: "clamp",
    }),
  );
  const subEnter = spring({
    frame: Math.max(0, safeFrame - Math.round(safeFps * 0.42)),
    fps: safeFps,
    config: cfg,
  });
  // Continuous subtle push & mid-beat luminous sheen sweep keep Beat 1 alive across hold.
  const holdPush = interpolate(safeFrame, [0, beatDur], [1.0, 1.026], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const sheenStart = Math.round(beatDur * 0.22);
  const sheenEnd = Math.max(sheenStart + 12, Math.round(beatDur * 0.72));
  const sheenPct = interpolate(safeFrame, [sheenStart, sheenEnd], [-135, 135], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const hiddenBottom = ((1 - titleWipe) * 100).toFixed(2);
  return {
    cardOpacity: interpolate(cardEnter, [0, 1], [0.72, 1]),
    cardScale: interpolate(cardEnter, [0, 1], [0.94, 1.0]) * holdPush,
    cardY: interpolate(cardEnter, [0, 1], [24, 0]),
    iconScale: interpolate(iconEnter, [0, 1], [0.68, 1.0]),
    iconRotateDeg: interpolate(iconEnter, [0, 1], [-8, 0]),
    badgeOpacity: badgeEnter,
    badgeY: interpolate(badgeEnter, [0, 1], [14, 0]),
    titleClipPath: `inset(0% 0% ${hiddenBottom}% 0%)`,
    titleY: interpolate(titleWipe, [0, 1], [20, 0]),
    ruleScaleX,
    subtitleOpacity: subEnter,
    subtitleY: interpolate(subEnter, [0, 1], [16, 0]),
    sheenPct,
  };
}

/**
 * Compute smooth `0..1` active spotlight progress bar fill over an item's cue span.
 */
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
  const safeStart = safeFinite(startFrame, 0);
  const safeEnd = Math.max(safeStart + 1, safeFinite(endFrame, safeStart + 60));
  return interpolate(safeFinite(frame, 0), [safeStart, safeEnd], [0.06, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
}

/**
 * Compute tactile spring icon scale pop when a card or diagram node enters spotlight.
 */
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
  return interpolate(pop, [0, 0.55, 1], [0.84, 1.09, 1.0]);
}
