# Visual Storytelling Playbook

Clean-room storyboarding principles for turning technical briefs into clear, dynamic multi-beat explainers.

## 1. Narrative Arcs

Pick one arc matched to the source concept:
- **Discovery:** Hook with a surprising gap -> inspect how the mechanism works -> reveal the hidden rule -> summarize takeaway.
- **Problem-Solution:** Hook with the topic -> show why naive approaches break -> introduce the core mechanism -> compare outcomes.
- **Comparison:** Hook with the tradeoff -> isolate Approach A vs. Approach B -> inspect a concrete example -> state when to use each.
- **Build-Up:** Hook with the end goal -> layer components one by one -> trace live data/control flow -> verify with metrics or code.

## 2. Variety Audit (Zero Monotony)

- Never place two adjacent beats using the exact same `visual_archetype` **and** layout template.
- Avoid repeating the same 2-column split silhouette (`comparison`) twice inside a 5–7 beat video unless contrasting two completely separate boundaries; prefer mixing `comparison`, `dag`, `code` (a crisp 4–6 line Markdown/pseudocode/config snippet), and `cards` or `timeline` for strong visual contrast.
- Rotate accent emphasis across beats (primary -> secondary -> positive/warning) so the viewer immediately senses forward progression.
- Every non-hook beat must pair its header (`*_title`) with a concrete visual structure (`dag`, `comparison`, `cards`, `code`, `timeline`, `equation`, `diagram`) — never a plain text bullet list.

## 3. Macro Tempo Curve

- **Opening Hook (`b1_intro_hook`):** Crisp 1-sentence setup (`4–6s`) with a clear topic title, short hook subtitle, and strong anchor visual.
- **Core Mechanism (`Beats 2..N-1`):** Steady paced progression (`8–14s` per beat) using `focus_zoom`, `dock_and_zoom`, or `step_reveal` aligned to spoken anchor words.
- **Payoff / Takeaway (Final Beat):** Tight synthesis (`6–9s`) crystallizing the single memorable rule before ending cleanly.

## 4. Spatial Consistency & Complexity Cap

- **Spatial Continuity:** If a component lives on the left in Beat 2, keep its mental position on the left when zooming or referencing it in Beat 3.
- **6-Element Cap:** Cap each beat at `<= 6` distinct visual elements (nodes, cards, or bars) so `480p`–`1080p` viewers read every label effortlessly.
- **Unique Slot Keys:** Give every header, node, card, comparison side, and timeline step its own distinct `string_keys` entry so downstream scenes never recycle or duplicate labels.
