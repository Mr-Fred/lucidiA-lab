# Dual-Format Pacing & Core-Insight Pruning

Rules for pruning dense articles into crisp, watchable storyboards for both `9:16` Shorts and `16:9` Deep Dives.

## 1. Core-Insight Pruning

- **One Thesis per Video:** Identify the single core mental model a viewer should remember tomorrow; cut tangential benchmarks, version histories, and side footnotes.
- **Show, Don't List:** Replace multi-sentence paragraphs with a visual contrast (`comparison`), flow path (`dag`), or 5–8 line focused snippet (`code`).
- **One Idea per Beat:** If a beat's `visual_intent` needs the word "and also," split it into two focused beats or trim the secondary point.

## 2. Format Pacing Matrix

| Dimension | `PORTRAIT_9X16` (Shorts) | `LANDSCAPE_16X9` (Explainers) |
| :--- | :--- | :--- |
| **Beat Count** | `4–6` tight beats | `5–8` structured beats |
| **Card Grid** | `cols=1` stacked vertically | `cols=2` balanced horizontal grid |
| **Flow Direction** | Top-to-bottom vertical pipelines | Left-to-right horizontal pipelines |
| **Label Length** | Compact `<= 28` chars per node/card label | Concise `<= 40` chars per node/card label |
| **Code Snippet** | `<= 6` short lines (`<= 38` chars/line) | `<= 10` crisp lines (`<= 64` chars/line) |
| **Total Target Duration** | `40–75s` | `60–120s` (or multi-chapter for deep dives) |

## 3. Aspect-Safe Visual Intent Notes

- Explicitly mention vertical vs. horizontal arrangement inside `visual_intent` so `scene_coder` picks matching safe-zone geometry immediately.
- Reserve Beat 1 (`b1_intro_hook`) for a clean title + icon hook; push problem details, comparisons, and architecture flows to Beat 2 onward.
