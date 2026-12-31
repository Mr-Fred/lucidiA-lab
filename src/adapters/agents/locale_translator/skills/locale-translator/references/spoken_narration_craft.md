# Spoken Narration Craft

Writing guidelines for crisp, natural TTS narration that locks tightly to visual animations.

## 1. Speaking Rate & Rhythm

- Target **`~2.5 words/sec`** for Chatterbox TTS (`15 words` ≈ `6s`; `25 words` ≈ `10s`).
- Prefer short, active spoken sentences (`8–18` words) over nested written-essay clauses.
- Use punctuation intentionally: commas create subtle breaths, periods create clear pauses for visual reveals.

## 2. "See Then Hear" Synchronization

- Name the exact noun or step the viewer is about to see (`"First, the router..."`, `"Notice the middle layer..."`, `"Then the verifier checks..."`).
- Include concrete, unique **anchor words** inside each beat's narration so `scene_coder` can schedule motion precisely with `clock.at("<word>")`.
- Avoid burying key steps inside pronouns (`"it does this next"`) — say the component name so visual spotlighting lands on the exact spoken word.

## 3. Engaging Beat-to-Beat Bridges

- Close or open transitions with light forward momentum:
  - *Problem -> Mechanism:* `"So how do we fix that blind spot?"`
  - *Mechanism -> Boundary:* `"There is one strict rule keeping it honest."`
  - *Example -> Takeaway:* `"Put together, those three pieces give you..."`
- Avoid robotic signposting like `"In this beat we will now discuss..."` or `"Moving on to slide three."`

## 4. TTS Pronunciation Hygiene

- Expand ambiguous symbols in spoken prose (`"->"` -> `"leads to"`, `">="` -> `"at least"`, `"x2"` -> `"twice"`).
- Put brand names, acronyms, and preserved English terms in `phonetic_glossary` with phonetic `tts_hint` values when native pronunciation risks mangling them.
- **French (`fr-FR`) Homographs & Acronyms:** Prefer natural French wording over English loanwords whose French homographs mislead TTS (e.g., use `"la conversation"` or `"les échanges"` instead of `"le chat"`). Add spaced phonetic `tts_hint` entries in `phonetic_glossary` for short uppercase acronyms (e.g., `"IA"` -> `"I. A."`, `"API"` -> `"A. P. I."`) so voices articulate every letter clearly instead of slurring them into the preceding word.
- **Dense ML & Hardware Acronyms (Chatterbox / Piper):** Prefer plain English in spoken prose when introducing `MoE` or other dense acronyms for the first time (e.g., `"Mixture of Experts"` instead of bare `"MoE"` while keeping `MoE` on-screen). When an acronym or compound model name stays in spoken narration, emit spaced-period `tts_hint` entries in `phonetic_glossary` (e.g., `MoE` -> `"M. O. E."`, `TTFT` -> `"T. T. F. T."`, `SGLang` -> `"S. G. Lang"`, `TP8` -> `"T. P. 8"`)—never hyphenated `"M-O-E"`—so neural TTS never garbles them into pseudo-words like `"mow-ee"` or `"SG Langorch"`.
