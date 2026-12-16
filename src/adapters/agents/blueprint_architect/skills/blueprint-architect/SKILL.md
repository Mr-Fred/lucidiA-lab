---
name: blueprint-architect
description: Storyboard pacing, beat key naming, and preserved technical term rules for clean-room Lucidia Lab scenes.
---

# Blueprint Architect Skill

## Pacing & Beat Decomposition
- Aim for 2 to 5 focused visual beats per short-form (`20s-60s`) explainer.
- Put conceptual hooks first, structural diagrams or code walkthroughs in middle beats, and takeaways at the end.
- Keep `string_keys` stable snake or dotted identifiers (`intro.title`, `beat1.caption`) with zero UI prose embedded in keys.

## Technical Term & Code Integrity
- Every term listed in `preserved_tech_terms` MUST appear verbatim inside at least one beat's `visual_intent` so downstream narration stays grounded.
- Set `code_snippet` or `math_tex` only when concrete code or LaTeX illuminates the beat; otherwise pass `null`.
- Respect `16:9` vs `9:16` layout constraints when describing spatial arrangement in `visual_intent`.
