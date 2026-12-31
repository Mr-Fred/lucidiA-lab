# Editorial Voice Playbooks & Archetype Routing

Route storyboard pacing, visual anchors, and spoken narration by `content_archetype` (never by RSS feed domain). Every scene and episode chapter obeys the Global Spoken Voice Contract below unless explicitly overridden by `human_notes`.

## Global Lucidia Lab Spoken Voice Contract (All 4 Archetypes)

1. **ELI15 Plain English:** Favor short, active-voice sentences (~2.0 spoken words/second cadence). Explain the underlying mechanism in plain English before introducing technical jargon.
2. **9:16 Opening Hook Cap (`b1_intro_hook`):** Target `4.5-6.5s` (`10-14` words, hard cap `<= 15` hyphen-split spoken words) so Beat 2 lands before viewer drop-off. `16:9` explainers may take `6-9s`.
3. **Journalistic Source Attribution:** Credit the publishing team naturally in Beat 1 of standalone Shorts and **Chapter 1 ONLY** of multi-chapter episodes (e.g., `"In a new [Source] engineering post..."` or `"[Source] just shared..."`). For **Chapters `2/N` through `N/N`**, NEVER repeat `"In a new ... post"` or re-introduce the article—open directly from `Opening handoff from previous chapter` to continue the story seamlessly. Strictly forbid promotional phrasing (`"[Source] presents..."`, `"brought to you by..."`).
4. **Hard Acronym Budget (`<= 2` New Acronyms):** Introduce at most `<= 2` new technical acronyms per chapter or Short inside `narration_beats`, explaining each in plain English before naming it. Never carpet-bomb listeners with stacked unexplained acronyms.
5. **"Show the Specs, Speak the Story":** Place dense sub-specs, secondary parameter tables, hardware dimensions, and configuration lists on on-screen visual `strings` (cards, metric bars, diagrams). Keep `narration_beats` focused on the causal story and `1-2` headline numbers per chapter—never read visual cards verbatim.
6. **Everyday-Object Analogies & Moderate Cliché Use:** Draw analogies primarily from everyday physical objects any non-engineer instantly recognizes (household tools, workshop basics, sports, travel gear—e.g., *a sledgehammer and watchmaker's tweezers sharing one workbench*, *a moving truck and a bike courier sharing one narrow doorway*). Strictly avoid niche factory machinery (`slab rolling mill`, `rotary indexing turntable`, `stamping press`, `CNC gantry`). Use familiar classic analogies (`chef/kitchen/restaurant`, `highway/traffic/cars`, `librarian/library`, `conductor/orchestra`, `post office/mailroom`) **sparingly (medium use)**—only when one genuinely fits the exact technical mechanism better than an everyday object, and never reflexively or twice in the same episode.
7. **`human_notes` Override:** Explicit reviewer guidance in `human_notes` (such as `"tone: technical_direct"` or custom archetype framing) always supersedes default playbook styling.

## Closed 4-Archetype Playbook Cards

### 1. `CONCEPT_EXPLAINER` (Default)
- **Best For:** Architecture deep dives, ML mechanics, systems internals, and technical papers.
- **Narrative Arc:** `Problem -> 1-Sentence Analogy -> Mechanism -> 1 Headline Payoff`.
- **Beat 2 Analogy Policy:** **ON.** Write 1 fresh, concrete everyday-object analogy sentence (`<= 22` words, zero niche industrial machinery; use classic clichés only sparingly when they fit the mechanism best) in Beat 2 narration synced directly to Beat 2's FLUX `pip_card` visual (`media_mode="keyframe"`, `mode="pip_card"`).
- **Primary Visual Anchors:** `FlowDiagram`, Beat 2 FLUX `pip_card` metaphor, `MANIM_TECHNICAL` (for formal derivations in episodes).

### 2. `RELEASE_BRIEF`
- **Best For:** Product launches, changelogs, SDK updates, and API release notes.
- **Narrative Arc:** `What Shipped -> Top 2-3 Before/After Deltas -> Who It Impacts`.
- **Beat 2 Analogy Policy:** **OFF.** Skip analogies completely; open straight into crisp Before -> After deltas without forcing a Beat 2 `pip_card` metaphor.
- **Primary Visual Anchors:** `ComparisonSplit`, `FeatureGrid`, `MetricBars`.

### 3. `HOW_TO_TUTORIAL`
- **Best For:** CLI setups, API recipes, test mocks, and hands-on coding workflows.
- **Narrative Arc:** `Concrete Pain -> Step 1 -> Step 2 -> Step 3 -> Clean Result`.
- **Beat 2 Analogy Policy:** **OFF.** Skip analogies completely; keep every step sequential, concrete, and copyable (prefer `media_mode="none"` on code and step beats).
- **Primary Visual Anchors:** `CodeWindow`, `MockupFrame`, step `FlowDiagram`.

### 4. `BENCHMARK_BREAKDOWN`
- **Best For:** Model evaluations, latency/throughput studies, and cost tradeoffs.
- **Narrative Arc:** `Headline Result -> Test Setup -> Key Tradeoff -> Practical Caveat`.
- **Beat 2 Analogy Policy:** **OPTIONAL.** At most 1 short intuition line solely to explain why the winner wins; never force an extended metaphor.
- **Primary Visual Anchors:** `MetricBars`, `ComparisonSplit`, `HeroCallout`.
