---
id: "0011"
title: "Phase 3 Track A — Remotion Motion Graphics Engine"
tier: full
status: draft
branch: feat/remotion-pure-linter-and-kit
owner: opatesttest100976-lang
---

# 0011 — Phase 3 Track A: Remotion Motion Graphics Engine

## 1. Context & Goals

**Lucidia Lab** already supports technical diagram and equation explainers via `VisualStyle.MANIM_TECHNICAL` (`lucidia_manim_kit` + `ManimRendererAdapter`). To produce crisp, UI/SaaS-style animated product demos and editorial motion graphics without sacrificing hexagonal purity, multi-lingual rendering, or sandbox security, **Track A** adds **`VisualStyle.REMOTION_MOTION`** as a clean-room sibling engine behind the existing `RendererPort` and `SceneCoderPort` contracts.

Key goals:
1. **Zero-Touch Manim Firewall:** Existing `MANIM_TECHNICAL` scenes, linters, skills, and renders remain untouched.
2. **4-Agent-Per-Run Topology:** Keep any single video run at 4 agents by deterministically routing `MANIM_TECHNICAL -> scene_coder` and `REMOTION_MOTION -> remotion_coder` in `StudioLlmAdapter`.
3. **Shared FFmpeg Finalization:** Reuse the engine-agnostic `ffprobe` → `tpad` → `loudnorm`/BGM → `.srt`/burned captions → `Nx2` contact sheet → Gate A luma telemetry pipeline across both Manim and Remotion.
4. **Multi-Lingual & Palette Parity:** Preserve `EDITORIAL_LIGHT` / `STUDIO_DARK` palettes, `16:9` / `9:16` safe zones, LTR/RTL `dir`, externalized `strings` keys, CC-BY-4.0 footers, and inline `LucideGlyph` parity with `SUPPORTED_LUCIDE_ICONS`.
5. **Strict Static Sandboxing & Hermetic Tests:** Harden `validate_js_scene_source` (`P2-EC-02`), lint TSX imports/keys/prose/motion/R3 duplicates deterministically in pure Python, run child processes with `shell=False` and scrubbed environments, and keep unit tests `< 2s` with zero real sockets or Node/FFmpeg binaries required.

---

## 2. Architecture & 3-PR Atomic Plan

```mermaid
flowchart LR
    BP["SceneBlueprint\n(VisualStyle.REMOTION_MOTION)"] --> RC["remotion_coder\n(Layer 2 slice, PR A3)"]
    RC --> SG["static_guard.validate_js_scene_source\n+ remotion_linter (PR A1)"]
    SG --> ART["graph_artifacts.py\n{locale}/scene.tsx (PR A1)"]
    SG --> RR["RemotionRendererAdapter\n(shell=False, scrubbed env, PR A2)"]
    RR --> FIN["ffmpeg_media_finalizer.py\n(tpad, loudnorm, .srt, Nx2, Gate A, PR A2)"]
    FIN --> GB["Zero-History Gate B\nvision_critic"]
```

| PR | Branch | Scope |
| :--- | :--- | :--- |
| **PR A1** | `feat/remotion-pure-linter-and-kit` | This design spec (`0011`), `.gitignore` (`node_modules/`), hardened `validate_js_scene_source`, pure `src/studio/remotion_linter.py` wired into `scene_linter.py`, style-aware `scene.tsx` artifact persistence in `graph_artifacts.py`, clean-room `lucidia_remotion_kit/`, purity lock update (`17 -> 18`), and hermetic unit/parity tests. |
| **PR A2** | `feat/remotion-renderer-adapter` | Extract engine-agnostic `src/adapters/ffmpeg_media_finalizer.py` from `manim_renderer_adapter.py`, add `RemotionRendererAdapter` (defaulting to `--gl=swangle` on headless Linux) + `StyleDispatchRendererAdapter` behind `RendererPort` (`480p@15fps` preview → `1080p@60fps` final), wire `--style REMOTION_MOTION` in `studio_cli_runner.py`, and update Colab notebook Chromium/Remotion bootstrap (`Cell 2` & `Cell 5`). |
| **PR A3** | `feat/remotion-coder-agent-slice` | Add isolated Layer 2 slice `src/adapters/agents/remotion_coder/` (`config.toml`, `prompt.md`, `schemas.py`, `tools.py`, `agent.py`, `skills/remotion-scene-coder/`), dispatch `REMOTION_MOTION` in `StudioLlmAdapter`, update `test_antipatterns.py`, and verify end-to-end ADK Stage A/B/C dry-runs (`16:9` & `9:16`, `fr-FR` + `en-US` reuse). |

---

## 3. Clean-Room `lucidia_remotion_kit/` Contract

The Remotion kit lives under `lucidia_remotion_kit/` as a standalone private TypeScript package (`@lucidia-lab/remotion-kit`, React `18.3.1`, Remotion `4.0.242`, TypeScript `5.7.3`):

- **`src/kit/tokens.ts`:**
  - `LucidiaPalette` matching all 14 fields of `lucidia_manim_kit/palettes.py` (`EDITORIAL_LIGHT`, `STUDIO_DARK`, `resolvePalette`).
  - `ASPECT_DIMENSIONS` (`LANDSCAPE_16X9`: `1920x1080`; `PORTRAIT_9X16`: `1080x1920`) and `SAFE_ZONES`.
  - `AlignmentTrack` / `BeatSpan` / `WordTiming` matching Pydantic snake_case fields (`locale`, `words`, `total_duration_seconds`, `beat_spans` with `beat_id`, `start_seconds`, `end_seconds`).
  - `SceneInputProps` (`sceneId`, `locale`, `direction`, `fontFamily`, `codeFontFamily`, `aspectProfile`, `palette`, `attributionFooter`, `strings`, `alignment`, `fps`).
  - `createBeatClock(alignment, fps)` (`secToFrame`, `beatWindow`, `wordFrame`, `progressAtFrame`, `totalFrames`) and `createStringLookup(strings)`.
- **`src/kit/icons.tsx`:** Clean-room inline `<svg>` `LucideGlyph` supporting the exact 8 icons in `SUPPORTED_LUCIDE_ICONS` (`alert`, `arrow_right`, `check`, `clock`, `code`, `cpu`, `database`, `layers`) with zero remote requests.
- **`src/kit/StageFrame.tsx`:** Editorial shell applying LTR/RTL `dir`, palette backdrop, optional animated header, safe-zone inner viewport, monotonic bottom progress bar, and persistent CC-BY-4.0 `attributionFooter`.
- **`src/kit/components.tsx`:** Original SaaS/UI motion components (`HeroCallout`, `FlowDiagram`, `ComparisonSplit`, `FeatureGrid`, `CodeWindow`, `MetricBars`) driven strictly by `useCurrentFrame`, `useVideoConfig`, `spring`, and `interpolate`.
- **`src/kit/index.ts`:** Barrel exporting the exact 15 runtime symbols locked to `REMOTION_KIT_EXPORTS` in `src/studio/remotion_linter.py`.
- **`src/GeneratedScene.tsx` / `src/Root.tsx` / `src/index.ts`:** Valid default multi-beat scene and `LucidiaScene` composition entrypoint reading dynamic dimensions and duration via `calculateMetadata`.

---

## 4. Security, Linting & Artifact Invariants

1. **JS/TS Static Guard (`src/studio/static_guard.py`, `P2-EC-02`):**
   - Rejects `node:`, `bun:`, and `deno:` protocol specifiers and dangerous runtime globals (`Deno.`, `Bun.`, `globalThis['eval'|'Function'|'fetch'|'process']`).
   - Blocks CommonJS `require(...)` and ESM `import`/`from` of `child_process`, `fs`, `net`, `http`, `https`, `os`, `path`, `vm`, `worker_threads`, `cluster`, `dgram`, `dns`, `tls`, `inspector`, `module`, and `process`.
   - Blocks `process.env`, `fetch(`, `XMLHttpRequest`, `WebSocket`, `eval`, `Function`, dynamic `import(`, `dangerouslySetInnerHTML`, `window.open(`, `document.cookie`, `<iframe`, remote `<script src=...>`, remote `<img src=...>`, remote CSS `@import` / `url(...)`, and external ESM URL imports.
2. **Pure Remotion Linter (`src/studio/remotion_linter.py`):**
   - Strips `//` and `/* */` comments outside strings while preserving line numbers.
   - Allowlists only `react`, `remotion`, `./kit`, and `./kit/<subpath>` (rejecting `..` traversal) and verifies every named `./kit` import against `REMOTION_KIT_EXPORTS`.
   - Requires `export const GeneratedScene`, `export function GeneratedScene`, or `export default`.
   - Verifies balanced `{}`, `()`, `[]` delimiters outside strings/templates.
   - Validates literal keys from `strings["k"]`, `props.strings["k"]`, `strings.get("k")`, and `t("k")` against `allowed_string_keys`.
   - Flags hardcoded UI prose (`>= 4` chars with letters) in JSX UI attributes and text nodes, validates Lucide icon names against `SUPPORTED_LUCIDE_ICONS`, requires at least one motion/choreography token, and catches R3 duplicate header-vs-body keys inside `<StageFrame>`.
3. **Versioned Artifact Persistence (`src/studio/graph_artifacts.py`):**
   - Saves `{locale}/scene.tsx` (`text/tsx`) for `REMOTION_MOTION`, `{locale}/scene.js` (`text/javascript`) for `CANVAS_THEATER`, and `{locale}/scene.py` (`text/x-python`) for `MANIM_TECHNICAL`.
4. **Verification:**
   - All Python checks (`ruff check`, `ruff format --check`, `mypy --strict src`, `mypy src lucidia_manim_kit lucidia_tool.py`, `pytest -q`) remain hermetic (`< 2s`, zero real sockets).
   - Live parity tests verify `lucidia_remotion_kit/src/kit/index.ts`, `icons.tsx`, and `tokens.ts` stay synchronized with Python constants, and `GeneratedScene.tsx` passes both `validate_js_scene_source` and `lint_remotion_source`.

---

## 5. Colab Ubuntu 24.04 Runtime & Notebook Prerequisites (PR A2 / PR A3)

Live verification on Colab's base Ubuntu 24.04 runtime identified the following requirements for Remotion's bundled `chrome-headless-shell` and the runbook's fail-closed `git:clean_tree` gates:

1. **Clean-Tree & Lockfile Hygiene:**
   - `.gitignore` ignores `node_modules/`, `lucidia_remotion_kit/out/`, and `*.tsbuildinfo` so Cell 5 / Cell 11 `git:clean_tree` assertions in `notebooks/colab_gpu_studio_runbook.ipynb` are not tripped after `npm install`.
   - Generate and commit `lucidia_remotion_kit/package-lock.json` via real `npm install --package-lock-only` on a Node 20+ machine or Colab so Colab/CI can run deterministic `npm ci`. Until the lockfile is committed, use `npm install --no-package-lock` to avoid untracked lockfile drift.
2. **Cell 2 (`APT_PACKAGES`):**
   - `libcairo2-dev` and `libpango1.0-dev` do not pull in the ATK/X11 libraries required by `chrome-headless-shell`. Add:
     `libatk1.0-0`, `libatk-bridge2.0-0`, `libatspi2.0-0`, `libxcomposite1`, `libxdamage1`, `libgbm1`, `libnss3`, `libxfixes3`, `libxrandr2`, and `fonts-noto-core`.
3. **Cell 2 & Cell 5 Bootstrap / Preflight:**
   - Pass `-e lucidia_remotion_kit/node_modules` to Cell 2's `git clean -fd` step so re-running Cell 2 preserves installed packages and the cached headless browser.
   - Run `npm ci` and `npx remotion browser ensure` inside `lucidia_remotion_kit/`, and add `node`/`npx` checks to Cell 5's preflight gate.
4. **`RemotionRendererAdapter` (PR A2):**
   - Default to `--gl=swangle` on headless Linux containers without a display server so WebGL/canvas frames render reliably.
   - Surface an actionable hint listing the missing ATK/X11 shared libraries whenever `chrome-headless-shell` fails to launch.

---

## 6. Licensing Boundary

- **Lucidia Lab Codebase (MIT):** All original Python modules, design specs, and clean-room `lucidia_remotion_kit/` React/TypeScript components are licensed under the repository's **MIT** license.
- **Remotion Runtime Dependency (`https://remotion.dev/license`):** The optional `remotion` and `@remotion/cli` dependencies in `lucidia_remotion_kit/package.json` are governed by the **Remotion License** — free for individuals and teams of up to **3** people, while organizations of **4+** people require a Remotion Company License. Because Remotion is isolated behind `RendererPort` (`VisualStyle.REMOTION_MOTION`), teams without a Remotion license can use `VisualStyle.MANIM_TECHNICAL` (MIT/GPL-free pure Python kit) exclusively.
