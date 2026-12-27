/**
 * @fileoverview Internal kinetic word-highlighted caption pill synced to `AlignmentTrack.words`.
 * Mounted once inside `Root.tsx` (never re-exported from `kit/index.ts` to keep 15 exports).
 */

import React from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";
import { AspectProfile, SAFE_ZONES, ScriptDirection, WordTiming } from "./tokens";

// Pause threshold (seconds) forcing a clean phrase break between spoken utterances.
const MAX_WORD_GAP_SECONDS = 0.32;
// Subtle lead-in and trail-out padding around each phrase for comfortable reading.
const PHRASE_LEAD_IN_SECONDS = 0.05;
const PHRASE_TRAIL_OUT_SECONDS = 0.16;

// Internal timed phrase group holding 1..maxWords consecutive spoken tokens.
interface CaptionPhrase {
  readonly words: readonly WordTiming[];
  readonly displayStart: number;
  readonly displayEnd: number;
}

/** Props accepted by `KineticCaptions`. */
export interface KineticCaptionsProps {
  readonly words: readonly WordTiming[];
  readonly aspectProfile: AspectProfile;
  readonly direction: ScriptDirection;
  readonly fontFamily: string;
}

// Partition word timings into crisp short phrases without crossing inter-beat pauses.
function groupWordsIntoPhrases(
  words: readonly WordTiming[],
  maxWords: number,
): readonly CaptionPhrase[] {
  if (words.length === 0) {
    return [];
  }
  const rawGroups: WordTiming[][] = [];
  let current: WordTiming[] = [];

  for (const token of words) {
    const prev = current.length > 0 ? current[current.length - 1] : undefined;
    const gapExceeded = prev !== undefined && token.start - prev.end > MAX_WORD_GAP_SECONDS;
    if (current.length >= maxWords || gapExceeded) {
      if (current.length > 0) {
        rawGroups.push(current);
      }
      current = [token];
    } else {
      current.push(token);
    }
  }
  if (current.length > 0) {
    rawGroups.push(current);
  }

  // Clamp padded display windows against adjacent phrases so pills never collide.
  return rawGroups.map((group, idx) => {
    const prevGroup = idx > 0 ? rawGroups[idx - 1] : undefined;
    const nextGroup = idx < rawGroups.length - 1 ? rawGroups[idx + 1] : undefined;
    const rawStart = Math.max(0, group[0].start - PHRASE_LEAD_IN_SECONDS);
    const rawEnd = group[group.length - 1].end + PHRASE_TRAIL_OUT_SECONDS;
    const prevEndBound = prevGroup ? prevGroup[prevGroup.length - 1].end : 0;
    const nextStartBound = nextGroup ? nextGroup[0].start : Number.POSITIVE_INFINITY;
    return {
      words: group,
      displayStart: Math.max(prevEndBound, rawStart),
      displayEnd: Math.min(nextStartBound, Math.max(rawEnd, group[group.length - 1].end)),
    };
  });
}

/**
 * Floating high-contrast caption pill highlighting the active spoken word in `#60A5FA`.
 */
export const KineticCaptions: React.FC<KineticCaptionsProps> = ({
  words,
  aspectProfile,
  direction,
  fontFamily,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const isPortrait = aspectProfile === "PORTRAIT_9X16";
  const safe = SAFE_ZONES[aspectProfile];
  // Use shorter 5-word lines on 9:16 Shorts and 7-word lines on 16:9 landscape.
  const maxWords = isPortrait ? 5 : 7;

  const phrases = React.useMemo(
    () => groupWordsIntoPhrases(words, maxWords),
    [words, maxWords],
  );
  if (phrases.length === 0) {
    return null;
  }

  const currentTime = frame / Math.max(1, fps);
  const activePhrase = phrases.find(
    (phrase) => currentTime >= phrase.displayStart && currentTime < phrase.displayEnd,
  );
  if (!activePhrase) {
    return null;
  }

  // Highlight the latest word whose start time has elapsed (default to word 0 in pre-roll).
  let activeWordIdx = 0;
  for (let i = 0; i < activePhrase.words.length; i += 1) {
    if (currentTime >= activePhrase.words[i].start) {
      activeWordIdx = i;
    }
  }

  // Keep caption pill cleanly above the progress track and footer on both aspects.
  return (
    <div
      style={{
        position: "absolute",
        left: safe.paddingX,
        right: safe.paddingX,
        bottom: isPortrait ? 276 : 124,
        zIndex: 10,
        display: "flex",
        justifyContent: "center",
        pointerEvents: "none",
      }}
    >
      <div
        dir={direction === "RTL" ? "rtl" : "ltr"}
        style={{
          backgroundColor: "rgba(30, 41, 59, 0.90)",
          border: "1px solid rgba(148, 163, 184, 0.28)",
          borderRadius: 16,
          padding: isPortrait ? "12px 22px" : "10px 26px",
          boxShadow: "0 10px 28px rgba(15, 23, 42, 0.28)",
          maxWidth: isPortrait ? 900 : 1360,
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "center",
          alignItems: "center",
          gap: isPortrait ? "6px 10px" : "6px 11px",
          fontFamily,
          fontSize: isPortrait ? 28 : 26,
          lineHeight: 1.28,
          letterSpacing: -0.1,
        }}
      >
        {activePhrase.words.map((entry, idx) => {
          const isActive = idx === activeWordIdx;
          return (
            <span
              key={`${entry.start}-${idx}`}
              style={{
                color: isActive ? "#60A5FA" : "#F8FAFC",
                fontWeight: isActive ? 800 : 700,
              }}
            >
              {entry.word}
            </span>
          );
        })}
      </div>
    </div>
  );
};
