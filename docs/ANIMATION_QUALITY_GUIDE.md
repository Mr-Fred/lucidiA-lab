# Animation Quality Diagnostic Guide (Beginner-Friendly)

> A plain-English summary of why `lucidiA-lab`'s videos (`demo-7.mp4`) don't look publish-ready yet, what 9 standout Manim projects do better, how to fix things in order, and how to handle open-weight thinking timeouts and future engine choices.

- **Audited baseline:** `lucidiA-lab` at `HEAD 9216072` (branch `feat/multi-model-profiles-and-vram-flush`)
- **Sample video reviewed:** `demo-7.mp4` (`00:00`–`01:02`, 7 scenes)
- **Phase 2B status:** `P0` + `P1` implemented across `PR #26`–`PR #28` on `feat/phase2b-publishing-quality` (see [0010 — Phase 2B Publishing-Quality Roadmap](designs/0010-phase2b-publishing-quality-roadmap.md))
- **Reference corpus:** 9 Manim/animation repositories (listed in [References](#references))

---

## 1. The Big Picture & What Went Wrong in `demo-7.mp4`

**In one sentence:** Right now, your engine acts like a **strict PowerPoint generator** instead of an **animation studio**. Its safety rules stop crashes, but they also accidentally block almost everything that makes videos feel smooth and engaging.

When we inspected `demo-7.mp4` frame by frame, a viewer runs into these issues right away:

- **It feels like static slides:** Every ~8–10 seconds, the whole screen fades out and a new static screen fades in. Nothing moves during the voiceover except a thin cyan progress bar at the bottom—and even that bar appears late (`00:29`), jumps backwards twice (`00:37`, `00:45`), and disappears completely on the last scene (`00:55`).
- **Broken layouts slipped past checks:**
  - `00:10`: Two outer rounded boxes are **completely empty** (missing their labels).
  - `00:19`: A horizontal white line **cuts straight through the words** like a strikethrough.
  - `00:37`: Two labels (`Life Events` and `Milestones`) sit on the **exact same coordinates**, overlapping into illegible text.
  - `00:55`: Text **spills out** the left and right edges of a small blue circle.
- **Hard-to-read code and footer:**
  - On dark code cards (`00:29`, `00:45`), the syntax highlighter uses light-theme colors on a dark `#0F172A` card—making code comments almost invisible.
  - The full raw source URL is squeezed into one tiny pill stretching across ~90% of the bottom edge.
- **Repeated/leaked labels:** Beat 1 labels (`Short-term Focus`, `Traditional Eval Limitation`) are reused in later beats, and `00:22` reads `"sees sensor data only"` verbatim from the card into the spoken narration.
- **Flat, cut-off audio:** One continuous monotone TTS read with zero pauses between scenes, no background music or sound effects, and an abrupt **mid-word cut** (`"real us..."`) at `01:02`.

---

## 2. What the 9 Reference Repos Do Better

Across the 9 studied repositories, great programmatic animations come down to **5 simple habits**:

1. **Morph instead of erasing:** Instead of clearing the canvas between ideas, they shrink a diagram to the side, slide a highlight box to the next equation/line, or smoothly transform one shape into the next (`01`, `03`, `05`).
2. **Move the camera:** They zoom into details and pan across diagrams (`MovingCameraScene`, `ZoomedScene`, picture-in-picture lenses) instead of holding one fixed camera angle for the whole video (`04`, `08`, `09`).
3. **Use meaningful color and real visuals:** They assign consistent colors to roles (e.g., red = weights, blue = biases, green = outputs/results) and draw actual diagrams, charts, and code walkthroughs instead of putting text inside plain boxes (`01`, `02`, `05`).
4. **Time visuals and subtle sound effects to the voice:** Words and highlights appear right when the narrator mentions them, with natural pauses between scenes and crisp little `"click"` / `"pop"` sounds on key transitions (`01`, `02`, `09`).
5. **Build smart reusable parts and render in HD:** Helper components automatically resize labels so text never overflows or crosses lines (`07`, `08`). Low resolution (`480p`) is only for quick drafts—final videos are exported in sharp `1080p60` (`04`, `07`, `09`).

---

## 3. Why `lucidiA-lab` Currently Blocks This

Four hidden bottlenecks in the codebase keep videos stuck in "slide mode":

1. **Overly strict safety rules:**
   - `src/studio/scene_linter.py` only allows Manim's basic static `Scene` (blocking `MovingCameraScene`, `ZoomedScene`, and `ThreeDScene`), omits camera/`add_sound` methods, and blocks `Create`/`Write` on kit containers.
   - `src/adapters/agents/scene_coder/prompt.md` bans `VGroup` and tells the AI to keep `construct()` under `120` lines.
   - `lucidia_manim_kit/stage.py` (`BeatStage`) only fades one centered group in/out while stretching a 4 px bottom progress line.
2. **Blind spots in the automatic QA checkers:**
   - **Gate A (`lucidia_manim_kit/telemetry.py`):** `_framed_card_label()` skips overlap checks *inside* grouped cards and only checks whether text *centers* sit inside a frame (missing edge overflows). Connector lines (`Line`/`Arrow`) are skipped (`00:19`), and empty shapes aren't flagged (`00:10`).
   - **Gate B (`src/adapters/manim_renderer_adapter.py`):** Only captures **4 downscaled frames** (`tile=2x2`) for the whole video—so on a 7-beat clip, the vision critic literally never sees 3 of the beats!
3. **A sneaky audio ordering bug and draft render defaults:**
   - `src/studio/locale_pack.py` sorts `narration_beats` **alphabetically by beat ID** (so `conclusion_takeaway` can sort before `intro_hook`!), and `src/adapters/studio_audio_adapter.py` glues them together with `" "` into one flat TTS call with zero pauses.
   - `src/studio/audio_qa.py` scores word overlap without checking order (`Counter` multiset).
   - `src/adapters/studio_cli_runner.py` defaults to preview quality (`-ql`, `480p15`) instead of promoting passing videos to `1080p60`, and FFmpeg has no loudness normalization, music bed, or SFX mixing.
4. **AI agents are working blindfolded:**
   - `blueprint_architect` has no visual archetype or label-slot contract (forcing missing or reused labels).
   - `locale_translator` has no character-length limits per UI slot or cross-key duplicate checks.
   - `scene_coder` isn't passed actual localized text lengths or `alignment.words` timestamps—so it guesses box sizes and timing—and retries wipe prior skill history (`backends/google_adk/backend.py`). When `MAX_TOKENS` hits, `base_llm.py` tells it to write *"shorter code"*.
   - `vision_critic` only checks basic legibility/clipping on 4 tiles (no style, contrast, or monotony rubric).
   - `src/studio/model_routing.py` sends `SCENE_CODER_ESCALATION` to the **same model** as the initial attempt in `local_*_v2` and `cloud_gemini_v1`.

*(Note: Some visual polish defects from `demo-7.mp4` were partially hardened in commits `a6618f4`–`9216072`, but all structural ceilings above remain on `HEAD 9216072`.)*

---

## 4. Simple 3-Phase Fix Roadmap (`P0` → `P1` → `P2`)

### Phase 1 (`P0`) — Stop the Glitches (Blocking Publishing Standard — Shipped in `PR #26` & `PR #27`)

- [x] **P0-1 `[Engine]` — Fix dark code-card colors & compact footer:** Pass an explicit dark Pygments style (`formatter_style="monokai"`) in `lucidia_manim_kit/components.py` (`code_card()`) so comments are readable on `#0F172A`. Shorten `attribution_footer()` to `<Source> • CC-BY-4.0 • <domain>` (keep the full URL in the video description). *(Shipped in `PR #26`.)*
- [x] **P0-2 `[Engine]` — Close Gate A blind spots:** Update `lucidia_manim_kit/telemetry.py` (`_framed_card_label()`) to check full text bounding boxes and overlaps *inside* grouped cards; update `src/studio/pixel_qa.py` to catch empty shapes (`00:10`) and `divider:*` lines cutting across text (`00:19`). *(Shipped in `PR #26`.)*
- [x] **P0-3 `[Engine]` — Fix alphabetical narration order & end cutoff:** Stop sorting `narration_beats` alphabetically in `src/studio/locale_pack.py` (`PR #26`) and upgrade `src/studio/audio_qa.py` to ordered `difflib.SequenceMatcher` alignment (`PR #26`). Synthesize per-beat audio with `0.45s` inter-beat pauses + `0.40s` tail silence via `src/adapters/wav_stitcher.py` so the ending never clips mid-word (`PR #27`).
- [x] **P0-4 `[Engine]` — Let Gate B see every beat:** Replace the 4-frame `2x2` contact sheet in `src/adapters/ffmpeg_frame_telemetry.py` and `manim_renderer_adapter.py` with a labeled `Nx2` sheet showing **100% of `beat_spans` midpoints** (under `5 MB`, with matching luma telemetry frames). *(Shipped in `PR #26`.)*
- [x] **P0-5 `[Agents/Prompts]` — Add visual slots & length limits:** Add optional `visual_archetype` / `camera_action` fields to `SceneBeatSpec` (`src/studio/models.py`). Give `blueprint_architect` explicit per-slot key rules (`*_title`, `*_label`, `*_body`, `*_caption`, `*_node_*`), and make `locale_translator` enforce max character budgets (`80`/`120`) and reject duplicate labels or multi-word card-label leaks into narration. *(Shipped in `PR #26`.)*
- [x] **P0-6 `[Agents/Prompts]` — Upgrade `vision_critic` rubric:** Update `src/adapters/agents/vision_critic/` (`think = false`) to read dynamic `Nx2` beat sheets (`beat_count`, `tile_order`) and trigger `REVISE` for blank tiles, empty boxes, text-cutting lines, low-contrast code comments, repeated static templates (`>= 3`), raw URL footers, or text-only cards when a diagram was requested. *(Shipped in `PR #26`.)*

### Phase 2 (`P1`) — Make It Feel Alive (Motion, Audio & HD Quality — Shipped in `PR #27` & `PR #28`)

- [x] **P1-1 `[Engine]` — Kit-owned camera motion & `VDict` sub-parts *(Locked Guardrail)*:** Unlock `MovingCameraScene` **exclusively wrapped inside `lucidia_manim_kit/camera_stage.py` (`CameraStage`)** with camera-pinned HUD + strictly monotonic progress bar, `focus_zoom()`, `step_reveal()`, `dock_and_zoom()`, and `reveal_vdict_part()` (`VDict["part"]`). **Raw `ThreeDScene`, `MultiCamera`, and freehand `always_redraw` lambdas remain intentionally withheld/blocked from 12B–30B local models** in `src/studio/scene_linter.py` and `scene_coder/prompt.md`. *(Shipped in `PR #28`.)*
- [x] **P1-2 `[Agents/Prompts]` — Feed word timing & fix retries/escalation:** Pass `alignment.words` and localized `strings` (text + lengths) into `scene_coder` (`PR #26`), teach `CameraStage` motion archetypes and modular helper methods (replacing `"shorter code"` on `MAX_TOKENS`), and wire distinct Attempt-3 `SCENE_CODER_ESCALATION` in `src/studio/model_routing.py` (`qwen3-coder:30b` → `gemma4:31b` on A100, `gemma4:26b` on L4, `240s` `HEAVY_REASONING_VISION` on T4). *(Shipped in `PR #26` & `PR #28`.)*
- [x] **P1-3 `[Engine]` — Promote to `1080p60` & add broadcast audio polish:** Use `-ql` (`480p15`) for Gate A/B drafts, then promote Gate B `APPROVE` renders to `-qh` (`1080p60`) via two-pass `promote_final` orchestration (`PR #27`). Add Apache 2.0 `src/adapters/kokoro_tts_adapter.py` (`en-US`/`fr-FR` + Piper fallback), `src/adapters/ffmpeg_postprod.py` (`loudnorm=I=-16:TP=-1.5:LRA=11`, BGM `sidechaincompress` ducking, SFX mixing), and punctuation-aware `.srt` captions in `lucidia_manim_kit/captions.py`. *(Shipped in `PR #27`.)*
- [x] **P1-4 `[Engine]` — Editorial palettes, text & diagram parts:** Add `lucidia_manim_kit/palettes.py` (`EDITORIAL_LIGHT` warm editorial theme, `STUDIO_DARK` default, MIT-style `lucide_icon()` glyphs) and `lucidia_manim_kit/diagrams.py` (`markup_highlight()`, CAD-style auto-scaling `callout_pointer()`), upgrade `feature_cards()` to 2D `cols` grids, and make `telemetry.py` camera-frame-aware for `MovingCameraScene`. *(Shipped in `PR #28`.)*

### Phase 3 (`P2`) — Scale Smoothly & Prevent Regressions

- [ ] **P2-1 `[Agents/Prompts]` — GPU-tier context scaling *(Shipped)* & targeted line-patch repairs *(Planned)*:** `PR #28` scales `OLLAMA_CONTEXT_LENGTH` and `num_ctx` strictly by GPU tier (**`16384` on T4**, **`24576` on L4**, **`32768` on A100**). Implementing Design `0009`'s `ArtifactStorePort` so `scene_coder` patches broken lines instead of rewriting whole files remains planned next.
- [ ] **P2-2 `[Agents/Prompts]` — Render-aware model benchmarks:** Upgrade `src/adapters/studio_model_bench.py` to actually render `-ql` clips and report Gate A/B pass rates instead of only static lint pass rates.
- [ ] **P2-3 `[Engine]` — Clean-room primitives & visual regression tests:** Add clean-room CAD/motion helpers (auto-fitting pointers, smooth rounded corners, constant-speed drawing, spotlight cutouts) inside `lucidia_manim_kit/` and add automated frame/timeline snapshot tests in CI.

---

## 5. Practical Note: Solving Open-Weight Thinking-Mode Timeouts

Turning `think = false` after hitting timeouts was a sensible call. Open-weight thinking models (like **Qwen3** and **DeepSeek-R1**) can get trapped in **"overthinking loops"**—re-checking themselves inside `<think>...</think>` for thousands of tokens until the request times out.

> **Locked Phase 2B Guardrail:** Local Ollama strictly enforces `think = false` (`src/adapters/agent_runtime/transport.py` and `vision_critic/config.toml`), with `OLLAMA_CONTEXT_LENGTH` / `num_ctx` scaled by GPU tier (`16384` T4, `24576` L4, `32768` A100). Bounded reasoning (`thinking_token_budget` in `0..8192`) is reserved for cloud Gemini (`_gemini_chat.py`) or future vLLM deployments.

Here are the 5 patterns developers use to get better reasoning **without** constant timeouts:

1. **Turn thinking on only where it matters:** Keep `think = false` for fast mechanical steps (formatting JSON, translating short text, simple checks). Only enable it for genuinely hard steps (planning a scene layout or repairing a failed render).
2. **Use a hard "thinking token budget" (best fix):**
   - **vLLM** (`--reasoning-parser qwen3` + `thinking_token_budget: 1024`) and **llama.cpp** (`--reasoning-budget 1024`) cut off runaway reasoning at a strict token count and force the closing `</think>` tag so the model immediately writes its final answer.
   - **Ollama note:** Ollama's native runner does *not* enforce a hard cutoff token budget yet. You can pass `"think": "low"` (or `reasoning_effort: "low"` on `/v1/chat/completions`) to nudge shorter thinking, though loops can still happen occasionally. (Design `0009` already tracks adding an optional vLLM backend later.)
3. **Stream responses with a watchdog instead of a flat timeout:** A flat 60-second timeout kills healthy thinking on smaller GPUs. Streaming (`stream: true`) lets your Python code abort early only if **no tokens arrive** for 20–30 seconds (hung server) or if the thinking stream passes a cap (e.g., 1,500–2,000 tokens → retry with `think = false`).
4. **Lower the temperature:** High temperatures (`0.7–1.0`) commonly trigger self-doubt loops on Qwen3/DeepSeek-R1. Dropping to **`0.2–0.5`** (with a light repetition penalty around `1.05–1.1`) makes thinking traces shorter and far more reliable.
5. **The `"plan"` field trick (zero timeout risk):** Even with `think = false`, put a short `"plan"` field (2–3 sentences) as the **first key** in your JSON schema before the layout or code fields. It forces a brief ~50–100 token sanity check with no runaway `<think>` loop.

---

## 6. Engine Strategy for This Niche: Manim MVP vs. Remotion

`lucidiA-lab` targets **CS, AI, Chrome, Android, and developer-blog explainers**, published across **multiple languages (`fr`, `en`, `pt`, `es`, `sw`, `ar` RTL)** in both **16:9 YouTube deep dives** and **9:16 Shorts**.

| Need | Manim CE (Python) | Remotion (React + CSS + SVG) |
| :--- | :--- | :--- |
| **Dev/AI diagrams, UI mockups & code cards** | Possible, but manual and stiff | **Best fit** — built for cards, flows, mockups & Shiki/Prism code |
| **Preventing overlapping/clipped text** | Hard (manual `(x, y)` coordinates) | **Automatic** (CSS Flexbox/Grid wrapping & padding) |
| **Multi-lingual (`fr` +25% length, `ar` RTL)** | Brittle in Cairo/Pango | **Strong** (real Chromium browser layout + `dir="rtl"`) |
| **Responsive `16:9` + `9:16` layouts** | Manual per-aspect positioning | Simple responsive CSS (`flex-row` ↔ `flex-col`) |
| **LLM code generation accuracy** | Lower (less Manim training data) | Much higher (LLMs excel at React + Tailwind + SVG) |
| **Pure math / equation morphing / 3D** | **Unbeatable** | Clunkier for smooth equation morphs |

*(Remotion is free for solo creators and teams up to 3 people; larger organizations require a commercial license.)*

Because `RendererPort` already separates your upstream pipeline (scraping → scripts → multi-lingual packs → TTS → Whisper timing) from the renderer, neither path wastes work:

- **Path A — Lean Manim MVP first (fastest to Video #1):** Ship only **Phase 1 (`P0`) fixes** in Manim to get clean, publishable MVP videos quickly, then avoid over-investing in heavy `P1`/`P2` Manim layout engineering if Remotion will handle dev/AI explainers later.
- **Path B — Add a template-driven Remotion adapter behind `RendererPort`:** Build ~8–10 polished React/SVG templates (title card, 2.5D keycap flow, architecture diagram, code walkthrough, comparison split, bar chart, callout) and have the AI populate structured JSON props + word timestamps. Keep Manim strictly for math/ML-heavy episodes.

---

## References

1. [JonathanWoollett-Light/a-little-more-than-an-introduction-to](https://github.com/JonathanWoollett-Light/a-little-more-than-an-introduction-to) — Semantic role colors, 2.5D stacked tensors, persistent equation rail, `manim-voiceover` per-beat sync.
2. [behackl/manim-with-ease](https://github.com/behackl/manim-with-ease) — `ValueTracker` + `always_redraw`, event-driven `self.add_sound()` click cues, `ManimColor` palettes, Reveal.js themes.
3. [ta4anx/BitDahi-YouTube](https://github.com/ta4anx/BitDahi-YouTube) — Unicode-safe matrix cells, dock-and-zoom split framing, visual patch-to-data grounding.
4. [chilaochen/manim_projects/tree/main/scenes](https://github.com/chilaochen/manim_projects/tree/main/scenes) — Explicit dark `monokai` `Code()` styling, `STAGE_*` subtitle-safe margin, `MultiZoomedScene`, `next_section()` chunking.
5. [donaldssh/LoRA.rar_manim_presentation](https://github.com/donaldssh/LoRA.rar_manim_presentation) — Dual-color semantic gradients, responsive frame grids, cross-beat morph continuity.
6. [ManimCommunity/awesome-manim](https://github.com/ManimCommunity/awesome-manim) — Community directory and anti-"mass-generated" video quality bar.
7. [GarryBGoode/Manim_CAD_Drawing_utils](https://github.com/GarryBGoode/Manim_CAD_Drawing_utils) — Auto-scaling CAD callouts/pointers, `VDict` named sub-parts, constant-speed `equalize_rate_func`.
8. [GarryBGoode/manim-GearBox](https://github.com/GarryBGoode/manim-GearBox) — Exact parametric geometry, invisible reference anchor trick, `MovingCameraScene` close-ups.
9. [ManimCommunity/manim/tree/main/docs](https://github.com/ManimCommunity/manim/tree/main/docs) — `Code(formatter_style=...)`, `MovingCameraScene`/`ZoomedScene`/`ThreeDScene`, `MarkupText`/`Typst`, `Manager.evaluate()`, `--timeline-output timeline.json`, `add_sound()`/`add_subcaption()`, and `[video_encoder]` quality settings.
