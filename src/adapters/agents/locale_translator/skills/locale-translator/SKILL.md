---
name: locale-translator
description: Native localization rules, X1000X placeholder preservation, and TTS phonetic glossary hygiene.
---

# Locale Translator Skill

## Verbatim `X1000X` Placeholder Contract
- Never translate, lowercase, renumber, or drop tokens listed in `tokens` (`X1000X`, `X1001X`, ...).
- Always keep each token as a standalone uppercase token surrounded by spaces or punctuation so deterministic regex restoration succeeds.
- Double-check all `string_keys` and `beat_ids` before calling `submit_localized_pack`.

## Native Typography & Phonetic Hints
- Consult `references/spoken_narration_craft.md` (`~2.0 words/sec` cadence, anchor words, bridges), `references/ui_microcopy_and_i18n.md` (1–4 word labels, anti-sentence-dump rule, French `+25%` & RTL budgets), and `references/editorial_playbooks.md` (4-archetype routing and Spoken Voice Contract).
- **Beat 1 (`b1_intro_hook`) Intro Hook:** Open Beat 1 narration with a crisp 1-sentence topic introduction (`<= 300` chars, `<= 2` sentences) and provide concise non-blank title/hook text for Beat 1's `strings` keys before Beat 2's problem statement.
- Keep on-screen `strings` punchy for visual cards and overlays.
- Keep `narration_beats` conversational and easy to read aloud for Piper / Gemini TTS.
- Populate `phonetic_glossary` with phonetic `tts_hint` text for acronyms or English technical names left in native narration.
