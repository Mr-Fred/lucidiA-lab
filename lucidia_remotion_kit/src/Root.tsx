/**
 * @fileoverview Root Remotion composition registering `LucidiaScene` with dynamic
 * aspect-ratio dimensions, persistent palette background, media context, and kinetic captions.
 */

import React from "react";
import { AbsoluteFill, Composition } from "remotion";
import { GeneratedScene } from "./GeneratedScene";
import { ASPECT_DIMENSIONS, SceneInputProps, resolvePalette } from "./kit";
import { KineticCaptions } from "./kit/KineticCaptions";
import { MediaAssetsProvider } from "./kit/MediaLayer";

// Default production framerate matching Manim `-qh` output (1080p60).
const DEFAULT_FPS = 60;

// Sample props used when previewing or rendering the standalone kit directly.
const DEFAULT_PROPS: SceneInputProps = {
  sceneId: "lucidia-demo",
  locale: "fr-FR",
  direction: "LTR",
  fontFamily: "Inter, Noto Sans, sans-serif",
  codeFontFamily: "DejaVu Sans Mono, monospace",
  aspectProfile: "LANDSCAPE_16X9",
  palette: "editorial_light",
  attributionFooter: "Source: Lucidia Lab · CC-BY-4.0",
  strings: {
    b1_badge: "Studio",
    b1_title: "Lucidia Motion",
    b1_subtitle: "Editorial motion graphics",
    b2_header: "Architecture",
    b2_c1_title: "Hexagonal",
    b2_c1_body: "Pure domain core",
    b2_c2_title: "Verified",
    b2_c2_body: "Deterministic lint checks",
  },
  alignment: {
    locale: "fr-FR",
    words: [],
    total_duration_seconds: 8.0,
    beat_spans: [
      { beat_id: "b1_intro_hook", start_seconds: 0.0, end_seconds: 4.0 },
      { beat_id: "b2_features", start_seconds: 4.0, end_seconds: 8.0 },
    ],
  },
  fps: DEFAULT_FPS,
};

// Internal composition wrapper keeping a persistent palette background, media context, and captions.
const SceneWithMediaContext: React.FC<SceneInputProps> = (props) => {
  // Paint the palette canvas outside beat `<Sequence>` blocks so pauses never flash black.
  const palette = resolvePalette(props.palette);
  return (
    <AbsoluteFill style={{ backgroundColor: palette.background }}>
      <MediaAssetsProvider
        mediaAssets={props.mediaAssets}
        alignment={props.alignment}
        fps={props.fps}
        attributionFooter={props.attributionFooter}
        fontFamily={props.fontFamily}
        codeFontFamily={props.codeFontFamily}
        episodeProgressRange={props.episodeProgressRange}
      >
        <GeneratedScene {...props} />
        <KineticCaptions
          words={props.alignment?.words ?? []}
          aspectProfile={props.aspectProfile}
          direction={props.direction}
          fontFamily={props.fontFamily}
        />
      </MediaAssetsProvider>
    </AbsoluteFill>
  );
};

/**
 * Root composition component wiring dynamic width, height, fps, and duration.
 */
export const LucidiaRoot: React.FC = () => {
  // Compute composition dimensions & duration directly from `input_props.json`.
  return (
    <Composition
      id="LucidiaScene"
      component={SceneWithMediaContext as unknown as React.FC<Record<string, unknown>>}
      defaultProps={DEFAULT_PROPS as unknown as Record<string, unknown>}
      fps={DEFAULT_FPS}
      width={ASPECT_DIMENSIONS.LANDSCAPE_16X9.width}
      height={ASPECT_DIMENSIONS.LANDSCAPE_16X9.height}
      durationInFrames={Math.ceil(DEFAULT_PROPS.alignment.total_duration_seconds * DEFAULT_FPS)}
      calculateMetadata={({ props }) => {
        const typed = props as unknown as SceneInputProps;
        const dims = ASPECT_DIMENSIONS[typed.aspectProfile] ?? ASPECT_DIMENSIONS.LANDSCAPE_16X9;
        const fps = Math.max(1, typed.fps || DEFAULT_FPS);
        const totalSeconds = Math.max(0.5, typed.alignment?.total_duration_seconds ?? 8.0);
        return {
          fps,
          width: dims.width,
          height: dims.height,
          durationInFrames: Math.max(1, Math.ceil(totalSeconds * fps)),
        };
      }}
    />
  );
};
