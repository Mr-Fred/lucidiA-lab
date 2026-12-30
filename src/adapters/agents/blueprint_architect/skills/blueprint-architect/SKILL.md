---
name: blueprint-architect
description: Storyboard pacing, beat key naming, and preserved technical term rules for clean-room Lucidia Lab scenes.
---

# Blueprint Architect Skill

## Pacing & Beat Decomposition
- Consult `references/visual_storytelling_playbook.md` (narrative arcs, Variety Audit, macro tempo curve, 6-element cap), `references/dual_format_and_pruning.md` (core-insight pruning, `9:16` vs. `16:9` pacing), `references/motion_catalog.md` (15-preset Motion Grammar Library topic-to-mood pairings), and `references/editorial_playbooks.md` (4-archetype routing and Spoken Voice Contract).
- Aim for 2 to 5 focused visual beats per short-form (`20s-60s`) explainer.
- **Mandatory Beat 1 (`b1_intro_hook`):** Always set `beats[0].beat_id = "b1_intro_hook"` with at least 1 `string_key` (`intro_title` / `hook_label`) for a Topic Intro / Title Hook (1-sentence topic introduction + title/icon visual) BEFORE presenting the problem statement in Beat 2+.
- Put structural diagrams or code walkthroughs in middle beats and takeaways at the end.
- Keep every `beat_id` and `string_keys` item a concise lowercase ASCII snake_case identifier using `[a-z0-9]` segments joined by `_` (e.g., `b1_intro_hook`, `intro_title`, `beat_2`), never dots, hyphens, spaces, punctuation, or UI prose.
- Use slot-typed `string_keys` suffixes so downstream localization and layout sizing match each visual role:
  - `*_title` for beat headers or card titles
  - `*_label` for short badges or axis/tag labels
  - `*_body` for concise card descriptions
  - `*_caption` for formula/code takeaways
  - `*_node_*` for individual DAG or pipeline node labels
- **Required choreography:** Set `visual_archetype` (`"cards"`, `"dag"`, `"code"`, `"equation"`, `"timeline"`, `"diagram"`, `"callout"`, `"comparison"`) and non-static `camera_action` (`"focus_zoom"`, `"dock_and_zoom"`, or `"step_reveal"` — NEVER `"static"`) on EVERY beat so scenes animate dynamically without repeating static card templates.
- **Per-archetype `string_keys` budgets (non-hook beats) & disjoint keys:** `"cards"` `>= 5` unique keys (1 header + `>= 2` cards × `(title, body)`), `"comparison"` `>= 5` (1 header + left/right titles & bodies), `"dag"` `>= 4` (1 header + `>= 3` distinct node labels), `"timeline"` `>= 3` (1 header + `>= 2` distinct steps). On `b1_intro_hook`, provide `>= 2` keys (topic title + hook subtitle). Every beat MUST declare disjoint `string_keys` (never reuse keys across beats).

## Technical Term & Code Integrity
- Every term listed in `preserved_tech_terms` MUST appear verbatim inside at least one beat's `visual_intent` so downstream narration stays grounded.
- Set `code_snippet` or `math_tex` only when concrete code or LaTeX illuminates the beat; otherwise pass `null`.
- Respect `16:9` vs `9:16` layout constraints when describing spatial arrangement in `visual_intent`.
- For optional `media_cue.prompt`, describe a concrete physical/technical subject tied directly to the source technology (never generic abstract cubes, prisms, orbs, text, numbers, quoted titles, ratios, or UI layout words).
