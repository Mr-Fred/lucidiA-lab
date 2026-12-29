---
tier: full
status: active
id: 0016-pr49-kinetic-light-and-polish
---

# PR #49 — Light-First Aesthetic, Kinetic Motion v3, Motion Telemetry & Cumulative Polish

## Context & Goals

PRs #45–#48 established Motion Grammar v2, native Manim `ImageMobject` framing, mixed-engine episodes, and `$0.00` frontier synthesis via `hybrid_agy_v1`. Live MP4 audits exposed four gaps: (1) dark defaults leaked into playbooks, B-roll presets, and `resolvePalette()` when `editorial_light` was intended, (2) Remotion beats felt stiff after entry due to static mid-beat framing, zero Ken Burns panning, and static card rendering, (3) `remotion_coder` collapsed multi-beat scenes onto a shared `const shell = { cameraMove: "parallax_drift", ... }` spread object with zero telemetry receipt, and (4) six recurring Remotion, Manim, and Kokoro TTS polish nits remained open.

This Tier 3 design closes all four pillars on `feat/pr49-kinetic-light-and-polish` while strictly preserving architectural invariants:
- `0` diff on `src/studio/static_guard.py`, `src/studio/graph.py`, `src/studio/model_routing.py`, `src/curation/`, `src/studio/remotion_linter.py`, and `lucidia_remotion_kit/src/kit/index.ts`.
- `REMOTION_KIT_EXPORTS` remains locked at `16` runtime exports; zero new `# noqa`/`# type: ignore` suppressions (`<= 6` cap).
- Zero `Math.sin(`, `Math.cos(`, CSS `blur(`, or SVG `feTurbulence` across all `lucidia_remotion_kit/src/kit/*.ts(x)`.
- Every file remains under `hb arch-check --strict .` thresholds (`< 1000` hard cap, cohesive internal modules).

## Architecture & Interfaces

```mermaid
flowchart LR
  CLI["CLI / Planners (editorial_light default)"] --> Planner["Media Planner + Palette B-Roll Map"]
  CLI --> Coder["remotion_coder (varied camera + atmosphere)"]
  Coder --> AuditLib["motion_audit.py (O(n) scanner + spread resolver)"]
  AuditLib --> Lint["motion_lint.py (anti-monotony gate)"]
  AuditLib --> Render["RemotionRendererAdapter -> motion_audit.json"]
  Render --> Kit["Remotion Kit v3 (16 locked exports)"]
  CLI --> TTS["wav_stitcher (en-* TTS phonetics)"]
  CLI --> Manim["lucidia_manim_kit (2-col footer + TeX scrub)"]
```

### Pillar A — Light-First Editorial Default (`editorial_light`)
- **`lucidia_remotion_kit/src/kit/tokens.ts`:** Flip `resolvePalette(palette)` nullish/unknown fallback from `STUDIO_DARK` to `EDITORIAL_LIGHT` (`#FAF7F2` ivory, `#1E293B` ink — preserving locked 14-field TS/Python parity); keep `"studio_dark"` / `"dark"` explicit overrides verbatim.
- **`lucidia_tool.py` & `src/adapters/studio_cli_runner.py`:** Add `"auto"` to `--palette` choices `("auto", "editorial_light", "studio_dark")` with `default="editorial_light"`, resolving `"auto"` and omitted values to `"editorial_light"` and keeping `"studio_dark"` explicit (`lucidia_tool.py` stays at `324 <= 350` logical LOC).
- **Planners & Motion Grammar Catalog (`episode_planner/prompt.md`, `blueprint_architect/prompt.md`, `motion_grammar_v2.json`, `motion_catalog.md`, `_motion_grammar_catalog.py`, `_media_enrichment_planner.py`):** Add `"default_palette": "editorial_light"` and `"alt_atmosphere"` to Playbooks 1–5 with bright light-first `broll_presets` (`isometric_chip_cutaway`, `cellular_network_drift`, `factory_belt_isometric`, `blueprint_grid_pan`, `museum_pedestal_dolly`), keeping all 13 Bucket B templates intact. Add `resolve_palette_broll_preset(broll_preset_id, palette_mood)` in `_motion_grammar_catalog.py` called by `_compose_prompt()` in `_media_enrichment_planner.py`: under `editorial_light`, dark-only presets map deterministically (`macro_silicon_flyover -> isometric_chip_cutaway`, `dark_glass_caustics -> cellular_network_drift`, `server_rack_dolly_in -> factory_belt_isometric`, `fiber_optic_surge -> isometric_chip_cutaway`, `neon_wireframe_tunnel -> blueprint_grid_pan`), unknown IDs return `None`, and explicit `studio_dark` passes dark presets verbatim.
- **`CodeAndMetrics.tsx` & `MockupFrame.tsx`:** Keep dark-slate code/terminal/diff surfaces softly elevated on `editorial_light` with warm studio drop shadow (`0 18px 40px rgba(15, 23, 42, 0.14)`) and crisp slate framing.

### Pillar B — Kinetic Motion v3 (Zero New Runtime Exports)
- **`motionPresets.ts`, `StageFrame.tsx`, `AmbientBackdrop.tsx`:** Add continuous beat-long `lifeT` scale (`0.985 -> 1.015` on standard presets, keeping `16:9` top margin `48.7px >= 43.2px` and horizontal margin `>= 93.3px >= 76.8px` with `±10px` clamped X drift) without multiplying on top of `depth_zoom_push` exit `1.08` or `isometric_tilt_3d` (`scale <= 0.92` on `16:9` perspective). Move `activeIndexForFrame` and `computeBeatStagger` (~27 pure lines) into `motionPresets.ts` to eliminate circular imports, add shared `resolveSpotlightProgress` and `resolveIconPopScale`, keep `resolveCascadeEntry`'s `[0.62, 1]` opacity floor (`test_remotion_renderer.py:604`), and keep `palette?.name` null-safe. Animate `editorial_paper_grain` (drifting dot grid, sunlit warm orbs, `[6%, 94%]` `overflow: "hidden"` top-rule bead centered via `translateX(-50%)`), `3.6s` `radial_spotlight_sweep`, and RTL-aware `StageFrame` vertical accent bar (`scaleY`) + bottom header wipe (`insetInline: 0`, `scaleX`).
- **`MediaLayer.tsx`:** Apply continuous Ken Burns zoom (`1.05 -> 1.11`) + directional pan (`±16px`) inside `overflow: "hidden"` frames for both `BackdropMediaLayer` and `SplitMediaPanel` (`pip_card`), guaranteeing `(scale - 1) * width / 2 > |pan|` at frame `0` (zero blank gutter edges).
- **`FlowDiagram.tsx`, `components.tsx`, `MockupFrame.tsx`, `CodeAndMetrics.tsx`:** Extract `FlowDiagram` into internal `lucidia_remotion_kit/src/kit/FlowDiagram.tsx` re-exported from `components.tsx` (dropping `components.tsx` below `580` logical LOC while keeping `REMOTION_KIT_EXPORTS == 16` and `ts_files == 16`). Inline `HeroCallout`'s staggered kinetic entrance (0ms icon pop -> 80ms title clip-reveal -> 160ms subtitle lift + `0% -> 100%` accent bar + mid-beat sheen, non-blank at frame 0) inside `components.tsx`. In `ComparisonSplit`, `FeatureGrid`, and `FlowDiagram`, render item `0` visible at frame `0` and spring items `idx >= 1` onto canvas progressively (`opacity: 0 -> 1`, `translateY: 22px -> 0`, `scale: 0.96 -> 1.0`) across `0..55%` of beat duration (so `early@25%` is well-populated, connectors never dangle, and `late@78%` shows full progression) with active `0 -> 100%` spotlight rails, spring icon pop, and `#EFF6FF` cobalt light-mode active surface tint. Add left-to-right `+` highlight sweep + soft `-` strikethrough/dimming on `MockupFrame` (`variant="diff"`) and progressive highlight sweep on `CodeWindow`.

### Pillar C — Verifiable `motion_audit.json` & Anti-Monotony Guard
- **`src/adapters/agents/remotion_coder/motion_audit.py` (`<= 280` LOC, stdlib `@dataclass(frozen=True)`):** House shared O(n) quote-aware TSX scanners (`_line_no`, `_strip_ts_comments`, `_string_mask`, `_find_matching`, `_scan_jsx_open_tag`, `_VALID_MOTION_PROPS`) deduplicated from `motion_lint.py`. Resolve shared `const <ident> = { ... }` spread objects using O(n) balanced-brace depth-1 scanning (handling TS type annotations, `as const`, `satisfies`, spread chaining, and JSX left-to-right override precedence), canonicalize v2 aliases (`isometric_hud_tilt == isometric_tilt_3d`, etc.) before distinct counts, optionally join `blueprint.beats[*].media_cue.broll_preset_id`, and compute `beat_count`, `distinct_camera_moves`, `distinct_atmospheres`, `distinct_choreographies`, and `v2_preset_coverage_pct`.
- **`motion_lint.py`, `remotion_renderer_adapter.py`, `remotion_coder/prompt.md`, `motion_patterns.md`, `kit_components.md`:** Import shared lexical helpers from `motion_audit.py` (shrinking `motion_lint.py`), validate spread-resolved motion props against `_VALID_MOTION_PROPS`, reject `>= 3`-beat scenes when canonical `distinct_camera_moves < 2` or `distinct_atmospheres < 2` (leaving 1–2 beat scenes unaffected), unlink stale `motion_audit.json` before render and write fresh `work_dir / "motion_audit.json"` via `atomic_write_text`, and document per-beat `cameraMove` + `atmosphere` pairing plus `ComparisonTone` `"negative"`.

### Pillar D — Cumulative Polish (Nits 1–6)
1. **`FlowDiagram` vertical chevron lock (`FlowDiagram.tsx`):** Lock vertical arrow container strictly to `rotate(90deg)` across inactive/active/completed states with muted downward guide chevron + opacity-faded active chevron + live `strokeDashoffset` + glowing `packet_pulse_flow` dot.
2. **`MetricBars` smart unit spacing (`CodeAndMetrics.tsx`):** Add `formatMetricValue(displayVal, unit)` checking compact suffix allowlist (`%`, `x`, `×`, `ms`, `s`, `k`, `M`, `B`, `KB`, `MB`, `GB`, `TB`, `Hz`, `GHz`, `fps`, `px`) **before** matching `^[A-Za-z]{3,}` without leading space (`4.3x`, `60fps`, `1 Maps supply`).
3. **`ComparisonSplit` polarity (`components.tsx`):** Extend `ComparisonTone` to `"neutral" | "positive" | "warning" | "negative"` (`#E11D48`/`#FB7185` + `"alert"` icon); never force emerald accent or `"check"` icon unless `tone === "positive"`.
4. **Manim two-column footer (`lucidia_manim_kit/components.py`):** Render `Lucidia Lab` (inline-start) and `Source: <compact>` (inline-end, RTL-swapped) on one baseline inside `attribution_footer` using only `move_to` + `_dim` (leaving `stage.py` and `camera_stage.py` untouched), preserving `_lucidia_atomic_box = True`, `_lucidia_label = "footer:CC-BY-4.0"`, and narrow `9:16` width caps.
5. **Deterministic English TTS phonetic normalization (`src/adapters/wav_stitcher.py`, `locale_translator/prompt.md`):** Add `normalize_tts_technical_tokens(text, *, locale="en-US")` gated strictly to `locale.lower().startswith("en")`, skipping URLs (`https?://\S+`), converting `\b([1-9]\d*)x([A-Z][A-Za-z0-9]*)\b` -> `\1 times \2` (`2xPP8` -> `2 times PP8`; never `0xFF`) and `(?<![A-Za-z0-9/\.])([A-Za-z][A-Za-z0-9]{0,12}-|[A-Z]{2,}\s+|v)(\d+)\.(\d+)(?!\.\d|\w)` -> `\1\2 point \3` (`GLM-5.3` -> `GLM-5 point 3`, `v2.0` -> `v2 point 0`; never `v2.5.1`, `costs 2.5`, or `fr-FR`). Apply exact-match glossary keys first, then deterministic normalization, then remaining glossary tokens; on-screen `strings` remain verbatim.
6. **Manim `\text{...}` nested-brace scrubbing (`lucidia_manim_kit/components.py`):** Add O(n) balanced-brace helper `_sanitize_tex_text_underscores(expr)` in `dim_and_reveal_tex` replacing `\_` and raw `_` inside `\text{...}` (skipping `\{`/`\}` and nested `$...$` math) with spaces, avoiding `scene_linter.py` bloat or false-blocking valid scenes.

## Alternatives Considered

1. **Extracting Both `HeroCallout.tsx` and `FlowDiagram.tsx`:** Rejected — extracting `FlowDiagram.tsx` alone drops `components.tsx` below `580` logical LOC while keeping `ts_files == 16` and saving diff volume; inlining `HeroCallout` stagger keeps `motionPresets.ts` lean.
2. **Duplicating TSX Lexers Inside `motion_audit.py`:** Rejected — deduplicating shared O(n) scanners into `motion_audit.py` and importing them from `motion_lint.py` shrinks `motion_lint.py` and prevents lexer drift.
3. **Adding a Hard Blocking Check to `scene_linter.py` for `\text{\_}`:** Rejected — `SceneLintReport` has no warning channel (`passed = len(issues) == 0`); deterministic runtime scrubbing in `dim_and_reveal_tex` guarantees clean rendering with zero coder retry churn.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | Light Default & B-Roll | `lucidia_remotion_kit/src/kit/tokens.ts`, `lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/_motion_grammar_catalog.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/episode_planner/prompt.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_grammar_v2.json`, `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/motion_catalog.md`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/agents/test_studio_agents.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py` | 210 |
| Slice 2 | Kinetic Motion v3 Kit | `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/StageFrame.tsx`, `lucidia_remotion_kit/src/kit/MediaLayer.tsx`, `lucidia_remotion_kit/src/kit/FlowDiagram.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/src/kit/CodeAndMetrics.tsx`, `lucidia_remotion_kit/src/kit/MockupFrame.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/studio/test_remotion_linter.py`, `src/adapters/agents/test_remotion_coder.py` | `npm --prefix lucidia_remotion_kit run typecheck && .venv/bin/pytest -q src/studio/test_remotion_linter.py src/adapters/test_remotion_renderer.py` | 320 |
| Slice 3 | Motion Audit & Lint | `src/adapters/agents/remotion_coder/motion_audit.py`, `src/adapters/agents/remotion_coder/motion_lint.py`, `src/adapters/remotion_renderer_adapter.py`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/kit_components.md`, `src/adapters/agents/test_remotion_coder.py`, `src/adapters/test_remotion_renderer.py` | `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/adapters/test_remotion_renderer.py` | 210 |
| Slice 4 | Polish (Manim & TTS) | `lucidia_manim_kit/components.py`, `lucidia_manim_kit/test_manim_kit.py`, `src/adapters/wav_stitcher.py`, `src/adapters/agents/locale_translator/prompt.md`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py` | 150 |

## Verification Plan

- **Offline Automated Gates:** Run `ruff check .`, `ruff format --check .`, `mypy src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `pytest -q`, committed Node/esbuild SSR probe `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `hb verify docs/plans/scorecard.json`, `hb check --strict .`, `hb arch-check --strict .`, and `hb wiki --check .`.
- **Live Colab L4 E2E Benchmarks (`$0.00` via `hybrid_agy_v1`):**
  - **R1 (`9:16 editorial_light` default — `view-transitions-mock`):** Verify default `editorial_light`, `motion_audit.json` (`distinct_camera_moves >= 2`, `distinct_atmospheres >= 2`), progressive card reveals, live SVG arrow draw with zero `↑` flash, continuous Ken Burns/camera drift, and FFmpeg telemetry (`1080×1920 @ 60/1 fps`, `bt709`, `0` blackdetect, `0` silencedetect, `-14.0 ± 0.5 LUFS`, peak `<= -1.5 dBFS`, `vision_critic APPROVE`).
  - **R2 (`16:9 editorial_light` — `glm-53-flash-ironwood-tpu`):** Verify `GLM-5 point 3` and `2 times PP8` spoken TTS phrasing, clean `MetricBars` spacing, `motion_audit.json` camera/atmosphere variety (`isometric_hud_tilt`, `whip_slide_transition`), zero Gate A clipping, and FFmpeg telemetry (`1920×1080 @ 60/1 fps`, `bt709`, `0` black/silence, `-14.0 ± 0.5 LUFS`, peak `<= -1.5 dBFS`, `vision_critic APPROVE`).

## Risks, Security & Rollback

- **Gate A Border Clipping:** Continuous `lifeT` scale (`0.985 -> 1.015`) never multiplies on `depth_zoom_push` (`1.08`) or `isometric_tilt_3d` (`<= 0.92` on `16:9`); Ken Burns starts at `1.05 -> 1.11` inside `overflow: "hidden"` so pan (`±16px`) never exposes blank gutters; `editorial_paper_grain` top-rule bead stays clipped inside `[6%, 94%]`. Verified deterministically in `verify_pr49_kit.mjs`.
- **ReDoS & Path Containment:** `motion_audit.py` and `_sanitize_tex_text_underscores` use O(n) balanced-brace scanners (zero nested quantifiers). `motion_audit.json` unlinks stale artifacts and writes exclusively via `atomic_write_text(work_dir / "motion_audit.json", work_dir, ...)` blocking symlink escapes.
- **TTS Normalization Scope & Audio QA:** Deterministic TTS regexes run only on `en-*` spoken narration beats (never URLs, hex `0xFF`, 3-part semver, non-English locales, or on-screen `strings`) and preserve exact-match glossary precedence.
- **Rollback:** Atomic per-pillar commits with zero DB/schema migrations; reverting any commit restores prior behavior cleanly.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `resolvePalette()` defaults to `EDITORIAL_LIGHT` (`#FAF7F2`/`#1E293B`), CLI `--palette` accepts `auto`/`editorial_light`/`studio_dark` defaulting to `editorial_light`, Playbooks 1–5 carry `default_palette: editorial_light` + `alt_atmosphere`, and `resolve_palette_broll_preset` maps dark-only presets on light while preserving `studio_dark` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py` |
| R2 | Kinetic Motion v3 kit keeps `REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`, zero `Math.sin`/`Math.cos`/`blur(`/`feTurbulence` across all kit files, and passes Node SSR probes for Gate A margins, Ken Burns pan floor, `[6%, 94%]` bead clipping, `FlowDiagram` `rotate(90deg)` lock, `formatMetricValue`, and `ComparisonSplit` `negative` tone | `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs` |
| R3 | `motion_audit.py` resolves `{...shell}` spreads with override precedence & alias canonicalization, `RemotionRendererAdapter` writes `work_dir/motion_audit.json` atomically, anti-monotony rejects `>= 3`-beat uniform scenes and passes `1–2`-beat fixtures | `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/adapters/test_remotion_renderer.py` |
| R4 | Manim two-column footer aligns `Lucidia Lab` + `Source: ...` preserving `footer:CC-BY-4.0`, `dim_and_reveal_tex` scrubs nested `\text{...\_...}`, and English-gated TTS normalization speaks `GLM-5.3` / `2xPP8` while leaving `0xFF`, URLs, `v2.5.1`, `fr-FR`, and on-screen strings untouched | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py` |
| R5 | Full static, type, unit, architecture, and wiki gates pass with zero new suppressions and zero diff on protected files (`static_guard.py`, `graph.py`, `model_routing.py`, `src/curation/`, `remotion_linter.py`, `kit/index.ts`) | `.venv/bin/pytest -q` |
| R6 | Strict architecture, linter, typecheck, and wiki checks exit 0 on `feat/pr49-kinetic-light-and-polish` | `hb arch-check --strict .` |
