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

export const GeneratedScene: React.FC<SceneInputProps> = (props) => {
  const frame = useCurrentFrame();
  const palette = resolvePalette(props.palette);
  const clock = createBeatClock(props.alignment, props.fps);
  const t = createStringLookup(props.strings);
  const progress = clock.progressAtFrame(frame);

  const b1 = clock.beatWindow("b1_intro_hook");
  const b2 = clock.beatWindow("b2_features");

  return (
    <>
      <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>
        <StageFrame
          palette={palette}
          aspectProfile={props.aspectProfile}
          direction={props.direction}
          fontFamily={props.fontFamily}
          progress={progress}
          attributionFooter={props.attributionFooter}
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
