# UI Microcopy & Internationalization

Standards for crisp on-screen labels, zero duplication, and multilingual layout safety.

## 1. Microcopy Budgets

- **Titles & Headers (`*_title`):** `2–5` crisp words (`<= 80` chars, ideally `<= 42` chars on `16:9` and `<= 28` chars on `9:16`).
- **Node & Card Labels (`*_label`, `*_node_*`):** `1–4` concrete words — nouns or short verb phrases, never trailing periods.
- **Card Bodies (`*_body`, `*_caption`):** `4–9` scannable words (`<= 120` chars).
- **Anti-Sentence-Dump Rule:** Never copy a verbatim spoken narration sentence (`>= 5` words **and** `>= 30` chars) into an on-screen `strings` value. Summarize the concept visually while narration explains the nuance.
- **Zero Duplicate Keys:** Every key in `strings` must carry distinct copy — never reuse a beat header word-for-word inside a card or node body.

## 2. Locale Expansion & RTL Framing

- **French (`fr-FR`):** Expect **`+20%` to `+25%` longer text** than English equivalents. Trim filler articles (`de la`, `des`) inside compact badges and node labels while keeping natural grammar in `narration_beats`.
- **Arabic (`ar-MA` / RTL):** Keep phrases concise, preserve `X1000X` standalone uppercase tokens with clean surrounding spaces, and avoid mixing unpunctuated multi-word Latin runs inside short Arabic badges.
- **Plain Unicode Only:** Keep all text normalized to Unicode NFC with zero emojis (icons come from `lucide_icon`).

## 3. Phonetic Glossary Discipline

- Add a `phonetic_glossary` entry whenever an acronym or English technical term appears in non-English narration (e.g., `term`, `display`, `tts_hint`).
- Keep `tts_hint` strictly phonetic and concise so TTS speaks the term cleanly without altering on-screen `display` spelling.
