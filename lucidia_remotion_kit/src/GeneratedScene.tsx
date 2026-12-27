/**
 * @fileoverview Default clean-room two-beat Remotion scene proving `lucidia_remotion_kit`
 * passes `validate_js_scene_source` and `lint_remotion_source` with overlapping crossfades.
 */

import React from "react";
import { Sequence, useCurrentFrame } from "remotion";
import {
  FeatureGrid,
  HeroCallout,
  StageFrame,
  createBeatClock,
  createStringLookup,
  resolvePalette,
} from "./kit";
import type { SceneInputProps } from "./kit";

/**
 * Render the default two-beat editorial showcase synchronized to `props.alignment`.
 */
export const GeneratedScene: React.FC<SceneInputProps> = (props) => {
  // Resolve active palette, audio-first beat clock, and localized lookup helper.
  const frame = useCurrentFrame();
  const palette = resolvePalette(props.palette);
  const clock = createBeatClock(props.alignment, props.fps);
  const t = createStringLookup(props.strings);
  const progress = clock.progressAtFrame(frame);

  // Map blueprint beat IDs to frame-accurate Sequence windows with a 10-frame crossfade overlap.
  const b1 = clock.beatWindow("b1_intro_hook");
  const b1Dur = b1.durationInFrames + 10;
  const b2 = clock.beatWindow("b2_features");

  // Keep every UI string externalized through `t(...)` with distinct header/body keys.
  return (
    <>
      <Sequence from={b1.from} durationInFrames={b1Dur}>
        <StageFrame
          palette={palette}
          aspectProfile={props.aspectProfile}
          direction={props.direction}
          fontFamily={props.fontFamily}
          progress={progress}
          attributionFooter={props.attributionFooter}
          beatMedia={props.mediaAssets?.["b1_intro_hook"]}
          beatDurationInFrames={b1Dur}
        >
          <HeroCallout
            palette={palette}
            aspectProfile={props.aspectProfile}
            icon="cpu"
            badge={t("b1_badge")}
            title={t("b1_title")}
            subtitle={t("b1_subtitle")}
          />
        </StageFrame>
      </Sequence>

      <Sequence from={b2.from} durationInFrames={b2.durationInFrames}>
        <StageFrame
          palette={palette}
          aspectProfile={props.aspectProfile}
          direction={props.direction}
          fontFamily={props.fontFamily}
          header={t("b2_header")}
          progress={progress}
          attributionFooter={props.attributionFooter}
          beatMedia={props.mediaAssets?.["b2_features"]}
          beatDurationInFrames={b2.durationInFrames}
        >
          <FeatureGrid
            palette={palette}
            aspectProfile={props.aspectProfile}
            cards={[
              { title: t("b2_c1_title"), body: t("b2_c1_body"), icon: "layers" },
              { title: t("b2_c2_title"), body: t("b2_c2_body"), icon: "check" },
            ]}
          />
        </StageFrame>
      </Sequence>
    </>
  );
};
