---
tier: full
status: active
id: 0018-pr52-media-rag-and-mixed-episode
---

# PR #52 — Track C Palette-Aware Media RAG Reuse, Blueprint `media_mode` & Mixed-Engine `editorial_light` Episode E2E

## Context & Goals

PR #51 delivered ubiquitous zero-cost `agy` defaults (`$0.00`), `--keyframes auto`, `--remotion-gl auto`, and 9:16 polish. Three gaps remain:
1. Repeated concepts across chapters/episodes regenerate identical FLUX keyframes because no content-addressed Track C Media RAG index exists over `ArtifactStorePort`.
2. `blueprint_architect` cannot emit bounded per-beat `media_mode` (`"none"`, `"keyframe"`, `"broll_hero"`) with deterministic planner caps across Shorts (`<= 1`) and episodes (`<= 2`).
3. `lucidia_manim_kit` still defaults `resolve_palette(None)` to `STUDIO_DARK` (with dark fallbacks in `dim_and_reveal_tex`, `architecture_dag`, `media.py`) and `ManimRendererAdapter` does not propagate `--palette`, causing dark-to-light whiplash in mixed-engine episodes; PR #51 `editorial_light` ghost slots (`opacity: 0.22`) are also slightly faint on bright mobile screens.

This Tier 3 design closes all three pillars on `feat/pr52-media-rag-and-mixed-episode` while preserving every protected invariant:
- `0` diff on `src/studio/static_guard.py`, `src/studio/graph.py`, `src/studio/model_routing.py`, `src/curation/`, `src/studio/remotion_linter.py`, and `lucidia_remotion_kit/src/kit/index.ts`.
- `REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`, zero `Math.sin(`/`Math.cos(`/`Math.random`/`blur(`/`feTurbulence`, `suppressions <= 6`, `>= 5.0%` comment density, `lucidia_tool.py <= 350` non-empty lines, and all new/modified non-test `.py` files `<= 700` logical LOC.

## Architecture & Interfaces

```mermaid
flowchart LR
  CLI["lucidia_tool.py (--media-rag --palette)"] --> Planner["plan_media_enrichment (media_mode guardrails)"]
  Planner --> Enricher["StudioMediaEnricher (prepare_assets)"]
  Enricher --> RagStore["MediaRagStore (media_rag_library)"]
  RagStore --> ArtPort["ArtifactStorePort (shared --artifacts-dir)"]
  Enricher --> Worker["FLUX Worker (on RAG miss)"]
  Enricher --> Audit["work_dir/media_rag_audit.json"]
  CLI --> ManimAdp["ManimRendererAdapter (palette -> scene_workspace.json)"]
  ManimAdp --> ManimKit["lucidia_manim_kit (EDITORIAL_LIGHT default)"]
  CLI --> EpOrch["EpisodeOrchestrator (shared store + broll cap)"]
```

### Pillar A — Track C Palette-Aware Media RAG Reuse
- **`src/adapters/media_rag_store.py` (`<= 280` logical LOC, Pydantic v2 JSON models + stdlib):**
  - Constants: `MEDIA_RAG_SESSION_ID = "media_rag_library"`, `MEDIA_RAG_CATALOG_FILENAME = "media/rag_catalog_v1.json"`, `DEFAULT_MEDIA_RAG_MIN_SIMILARITY = 0.55`, `_MAX_CATALOG_BYTES = 2 MiB`, `_MAX_CATALOG_ENTRIES = 5000`, `_MAX_RAG_BLOB_BYTES = 50 MiB`. All keys satisfy `AdkArtifactStoreAdapter` (`<= 128` session ID, `<= 96` segment, `<= 4` segments).
  - Strict Pydantic v2 models (`extra="forbid", frozen=True`): `MediaRagEntry(asset_id, artifact_filename, sha256, palette_mood, modality, slot_mode, width, height, broll_preset_id=None, concept_tokens=(), source_brief_id="", created_at_utc="", reuse_count=0)`, `MediaRagBeatAudit(beat_id, status: "hit"|"miss"|"skipped", matched_asset_id=None, similarity_score=0.0)`, and `MediaRagAuditReceipt(enabled, palette_mood, queries_total, hits, misses, indexed_new, cross_palette_filtered, beats)` with `write_media_rag_audit(work_dir, receipt)` reusing `atomic_write_text()`.
  - Internal `@dataclass(frozen=True, slots=True)`: `MediaRagQuery` and `MediaRagMatch`.
  - Pure helpers:
    - `extract_concept_tokens(*texts) -> tuple[str, ...]`: NFC-normalize, lowercase tokens (`len >= 2`), strip stop-words & shared `art_direction_seed` style boilerplate (`ceramic`, `aluminum`, `frosted`, `glass`, `ivory`, `obsidian`, `editorial`, `minimalist`, `studio`, `isometric`, `porcelain`, `bright`, `dark`, `light`, `clean`, `paper`, `warm`, `subtle`, `crisp`), safe plural normalization (`ies->y` for `len >= 6`; trailing `s` for `len >= 5` except `ss`/`us`/`is`/`as`), sorted unique tuple.
    - `score_media_rag_match(entry, query) -> float | None`: hard partition on `palette_mood`, `modality`, `slot_mode`, `(width, height)`. Computes `0.75 * jaccard` (`0.0` if both empty) + `0.25` exact non-null `broll_preset_id` bonus.
    - `select_best_rag_match(entries, query, *, min_similarity=0.55)`: counts `cross_palette_filtered` (entries matching `(modality, slot_mode, w, h)` rejected by `palette_mood`), filters `>= min_similarity`, deterministic tie-break `(-round(score, 6), not exact_preset, asset_id)`.
  - `MediaRagStore(artifact_store)`:
    - Strict `validate_rag_blob_bytes(data, modality)` (8-byte PNG `\x89PNG\r\n\x1a\n` `len>=24`, JPEG `\xff\xd8\xff` `len>=4`, WebP `RIFF..WEBP` `len>=12`, MP4 `ftyp` `len>=12`); derives extension solely from verified magic bytes.
    - `load_catalog()` catches `StudioError`, `OSError`, `UnicodeDecodeError`, `json.JSONDecodeError`, `ValidationError` and enforces size/entry caps, degrading cleanly to `[]`.
    - `lookup_and_materialize(...)`: skips materialization if `work_dir is None`; verifies blob cap, `sha256`, and magic bytes; sanitizes `beat_id` to `[A-Za-z0-9._-]` + 6-char SHA-256 suffix on modification; rejects pre-existing `dest.is_symlink()` before `.resolve()` and checks `is_relative_to(work_dir)`; writes atomically to `rag_hit_<safe_beat_id><ext>` and increments `reuse_count` in-memory.
    - `index_asset(...)` + `save_catalog(...)`: deduplicates `(asset_id, palette_mood)` blobs in `media/rag_<palette>_<asset_id><ext>`; `prepare_assets()` flushes catalog at most once per scene run (no per-hit version sprawl).
- **Enricher, CLI & Episode Wiring (`lucidia_tool.py`, `studio_media_enricher.py`, `_enriching_renderer_adapter.py`, `episode_orchestrator.py`, `episode_models.py`, `ffmpeg_episode_assembler.py`):**
  - Add `("--media-rag", {"choices": ("auto", "on", "off"), "default": "auto"})` to `_STUDIO_COMMON_FLAGS`: `"auto"` enables when `artifact_store is not None`; `"on"` fails closed (`StudioError`) if `artifact_store is None`; `"off"` disables reads/writes (`enabled=False`); missing attr defaults to `"auto"`, invalid raises `StudioError`. Unreachable worker under `--keyframes auto` still falls back to procedural (`inner` untouched).
  - Extend `MediaEnrichmentConfig` with `enable_media_rag: bool = True`, `media_rag_min_similarity: float = 0.55` (`(0.0, 1.0]`, finite non-bool), `max_broll_hero: int = 1` (`[0, 4]`, non-bool int).
  - Store `media_rag_audit: MediaRagAuditReceipt | None = None` on `MediaEnrichmentResult` with `@property` `media_rag_hits` / `media_rag_misses`.
  - Add `audit_work_dir: Path | None = None` to `StudioMediaEnricher.prepare_assets()` so all 3 paths (`_render_remotion_enriched`, `_render_manim_enriched`, `enrich_rendered_video` incl. `compose_video=False`) write `work_dir/media_rag_audit.json` in one place.
  - Add optional `media_rag_hits=0`, `media_rag_misses=0`, `broll_hero_count=0` to `ChapterArtifact` and `media_rag_hits=0`, `media_rag_misses=0` to `EpisodeManifest`.
  - In `episode_orchestrator.py`: share ONE `ArtifactStorePort` (`args.artifacts_dir`, or `FakeArtifactStorePort()` on dry-run) across all chapters; track `remaining = max(0, 2 - sum(c.broll_hero_count for c in completed))` across chapters & restarts; populate chapter RAG/broll counts and sum onto `EpisodeManifest` + INFO logs.

### Pillar B — Bounded Per-Beat `media_mode` in `blueprint_architect`
- **`src/studio/models.py` (`BeatMediaCue`):** Add `media_mode: Literal["none", "keyframe", "broll_hero"] | None = None`; default `kind = "keyframe"` and `prompt = ""` so `{"media_mode": "none"}` validates cleanly; reject blank `prompt` whenever `media_mode != "none"` and reject `kind == "sfx"` with visual `media_mode`.
- **`blueprint_architect/prompt.md` & `tools.py`:** Document `media_mode` (`"none"` on `code`/`equation`/`dag`/`comparison`; `"keyframe"` on `callout`/`diagram`/`cards`; `"broll_hero"` on atmospheric `b1_intro_hook`/`diagram`), add `"media_mode"` to `_OPTIONAL_CUE_FIELDS`, and update error hints.
- **`src/adapters/_media_enrichment_planner.py`:** Add `broll_preset_id: str | None = None` and raw `concept_text: str = ""` to `PlannedVisualJob` (keeping planner decoupled from `media_rag_store`). Guardrails:
  1. `media_mode == "none"` (non-SFX) skips visual selection unconditionally (SFX unaffected).
  2. Precedence: `media_mode == "keyframe"` forces keyframe; `media_mode == "broll_hero"`, legacy `(media_mode is None and cue.kind == "broll")`, and B-roll backfill enter the `broll_hero` gate.
  3. Allowlist: `broll_hero`/`broll` permitted only on `(visual_archetype in {"callout", "diagram"} or beat_id == "b1_intro_hook") and not code_snippet and not math_tex`; violations log `WARNING` and downgrade to `"keyframe"` (`ken_burns=True`).
  4. Per-run cap: cap at `config.max_broll_hero` (`1` single / `max(0, 2 - used)` episode); excess downgrades to `"keyframe"`.
  5. Flag precedence: when `enable_broll=False`, downgrade `broll_hero` cleanly to `"keyframe"` (`ken_burns=True`) if `enable_keyframes=True`.

### Pillar C — Mixed-Engine `editorial_light` Parity & Ghost-Slot Contrast Polish
- **`lucidia_manim_kit/` (`palettes.py`, `media.py`, `layout.py`, `stage.py`, `components.py`):**
  - Flip `resolve_palette(None)` to `EDITORIAL_LIGHT` (`#FAF7F2` / `#1E293B` / `#2563EB` / `#D97706` / `#059669`), keeping explicit `STUDIO_DARK` unchanged. Default `lucide_icon(..., color=None)` to `(get_active_palette() or EDITORIAL_LIGHT).accent_primary`.
  - In `media.py`: single `_read_workspace_payload(base)` helper + `load_workspace_palette(work_dir) -> str | None` failing closed (`RenderError`) on non-null invalid/non-string `"palette"`; update `framed_media_card` / `media_backdrop_layer` to respect `get_active_palette()`.
  - In `layout.py`: `load_scene_workspace()` resets `set_active_palette(None)` upfront, then applies `load_workspace_palette(base)`.
  - In `stage.py`: resolve `palette if palette is not None else get_active_palette()`, and map default `#38BDF8` accent to `self._palette.accent_primary`.
  - In `components.py`: remove unused `STUDIO_DARK` import; align `safe_text`, `architecture_dag` (`node_fill` & `edge_color`), `feature_cards` accent, and `dim_and_reveal_tex` (`pal = resolve_palette(eff_pal)` so equations render dark ink on ivory!). Keep `code_card` dark `#0F172A` with `monokai`.
- **`manim_renderer_adapter.py`, `studio_cli_runner.py`, `manim_coder/prompt.md`, `episode_planner/prompt.md`:**
  - Add fail-closed `palette: Literal["editorial_light", "studio_dark"] = "editorial_light"` to `ManimRendererAdapter`, write `"palette"` to `scene_workspace.json` (zero `SAFE_SUBPROCESS_ENV_KEYS` edits), pass `palette=palette_mood` from `studio_cli_runner.py`, and align prompts on `editorial_light`.
- **Ghost-Slot Contrast (`motionPresets.ts`, `AmbientBackdrop.tsx`, `verify_pr49_kit.mjs`):**
  - Set `resolveGhostSlotStyle` to `opacity: isDark ? 0.24 : 0.30`, light dashed border `#94A3B8`, light fill `rgba(15, 23, 42, 0.045)`, and `GhostCardSkeleton` bar opacities `0.82` / `0.58`. Update `verify_pr49_kit.mjs` (`REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`).

## Alternatives Considered

1. **Separate LLM "Media Decision Maker" agent:** Rejected — adds latency/cost and touches protected `graph.py`.
2. **Vector DB / embedding model (FAISS/SentenceTransformers):** Rejected — consumes L4 VRAM and adds heavy deps; concept-token Jaccard + preset bonus runs in `< 5 ms` with zero VRAM.
3. **Per-hit catalog writes in `lookup_and_materialize`:** Rejected — `AdkArtifactStoreAdapter` is append-only versioned; one batched flush per `prepare_assets()` preserves `reuse_count` without version sprawl.
4. **Manim palette env var in `SAFE_SUBPROCESS_ENV_KEYS`:** Rejected — `scene_workspace.json` avoids weakening `P2-EC-12`.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1a | Pure Track C Media RAG Store | `src/adapters/media_rag_store.py`, `src/adapters/test_media_rag_store.py` | `.venv/bin/pytest -q src/adapters/test_media_rag_store.py` | 320 |
| Slice 1b | Enricher, CLI & Shared Episode Wiring | `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/ffmpeg_episode_assembler.py`, `src/studio/episode_models.py`, `lucidia_tool.py`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/test_episode_orchestrator.py` | `.venv/bin/pytest -q src/adapters/test_media_rag_store.py src/adapters/test_studio_media_enricher.py src/adapters/test_episode_orchestrator.py` | 220 |
| Slice 2 | Bounded `media_mode` & Guardrails | `src/studio/models.py`, `src/adapters/_media_enrichment_planner.py`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/blueprint_architect/tools.py`, `src/studio/test_studio_core.py`, `src/adapters/test_studio_media_enricher.py`, `src/adapters/agents/test_studio_agents.py` | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py` | 190 |
| Slice 3 | Manim `editorial_light` & Ghost Contrast | `lucidia_manim_kit/palettes.py`, `lucidia_manim_kit/media.py`, `lucidia_manim_kit/layout.py`, `lucidia_manim_kit/stage.py`, `lucidia_manim_kit/components.py`, `lucidia_manim_kit/test_manim_kit.py`, `src/adapters/manim_renderer_adapter.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/agents/manim_coder/prompt.md`, `src/adapters/agents/episode_planner/prompt.md`, `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py src/adapters/test_episode_orchestrator.py` | 250 |
| Slice 4 | Docs, Wiki & Final Gate Sweep | `docs/designs/0018-pr52-media-rag-and-mixed-episode.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/bin/pytest -q` | 90 |

## Verification Plan

- **Offline Automated Gates:** `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, `hb check .`, `hb doctor .`, plus zero-diff check on all 6 protected paths.
- **Live Colab L4 E2E (`$0.00`, zero extra flags):**
  - **Check 1 (3–4 min Mixed-Engine `editorial_light` Episode, 16:9):** Run `studio-draft brief-item-19e5bf25f88546e5.json --mode episode --target-minutes 3.5 --aspect 16:9 --artifacts-dir <shared>` (zero `--profile`/`--palette`/`--enable-keyframes`/`--remotion-gl`). Verify `>= 3` chapters (`REMOTION_MOTION` + `>= 1` `MANIM_TECHNICAL`), `1920x1080 @ 60/1 fps`, `bt709`, `180–240s`, `aac 48kHz 2ch` + `mov_text`, `0` black frames, `0` silence gaps (`>= 1.0s`), `-14.2 ± 0.5 LUFS`, unified `#FAF7F2` backgrounds & two-column footers across Remotion & Manim contact sheets, continuous progress bar, and `media_rag_audit.json` indexing `editorial_light` keyframes.
  - **Check 2 (Cross-Run RAG Hit & Palette Isolation):** Run a second `editorial_light` scene sharing TPU/MoE concepts (`--media-rag auto`, same `--artifacts-dir`) verifying `hits >= 1` with `0` GPU calls for matched beat; run `--palette studio_dark` against the same `--artifacts-dir` verifying `cross_palette_filtered >= 1` and `hits == 0`.

## Risks, Security & Rollback

- **Containment & Integrity:** Pre-resolve `is_symlink()` check, `is_relative_to(work_dir)`, 6-char SHA-256 collision-safe `beat_id`, catalog (`2 MiB`/`5000` entries) & blob (`50 MiB`) caps, full `sha256` + strict magic bytes, fail-safe cache-miss degradation.
- **Palette Isolation & LOC Safety:** Hard `palette_mood` partition + `art_direction_seed` boilerplate filtering; `media_rag_store.py` keeps all new/modified `.py` files `<= 700` logical LOC (`lucidia_tool.py <= 350`) with `>= 5.0%` comment density.
- **Rollback:** Five atomic `< 350`-LOC slices, optional default fields, zero DB or protected-file changes.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `MediaRagStore` enforces hard `palette_mood`/`modality`/`slot_mode`/`(w,h)` partitioning, `sha256` + strict 8-byte PNG/JPEG/WebP/MP4 magic bytes (corrupt/truncated/missing blob, `StudioError`, corrupt JSON, and size caps degrade cleanly to miss), symlink/traversal/collision (`b/1` vs `b_1`, `work_dir=None`) safety, `jaccard((), ())==0.0`, style-token exclusion, `min_similarity=0.55` & tie-break determinism, atomic `media_rag_audit.json` across native Remotion + native Manim + FFmpeg (`compose_video=False`), `--media-rag auto\|on\|off`, single batched catalog flush per `prepare_assets`, and shared episode cross-chapter reuse & `EpisodeManifest` totals | `.venv/bin/pytest -q src/adapters/test_media_rag_store.py src/adapters/test_studio_media_enricher.py src/adapters/test_episode_orchestrator.py` |
| R2 | `BeatMediaCue.media_mode` (`"none"\|"keyframe"\|"broll_hero"\|None`, minimal `{"media_mode":"none"}`, blank prompt rejected when `media_mode!="none"`, `kind="sfx"` rejects visual `media_mode`, `tools.py` strips null); `plan_media_enrichment` suppresses `media_mode="none"` (SFX intact), enforces `(kind, media_mode)` precedence, downgrades non-allowlisted `broll_hero` to `"keyframe"` with warning, enforces `<= 1` single & `<= 2` cross-chapter episode `broll_hero` cap (preserved across resume, `max_broll_hero=0` valid), and downgrades `broll_hero` to `"keyframe"` (`ken_burns=True`) when `enable_broll=False` | `.venv/bin/pytest -q src/studio/test_studio_core.py src/adapters/test_studio_media_enricher.py src/adapters/agents/test_studio_agents.py` |
| R3 | `resolve_palette(None)` defaults to `EDITORIAL_LIGHT` preserving explicit `STUDIO_DARK`; `ManimRendererAdapter` validates `palette` fail-closed and writes `"palette"` to `scene_workspace.json` without changing `SAFE_SUBPROCESS_ENV_KEYS`; `load_workspace_palette` fails closed (`RenderError`) on invalid values; `load_scene_workspace`, `BeatStage`, `CameraStage`, `safe_text`, `architecture_dag` (`node_fill` & `edge_color`), `feature_cards`, `dim_and_reveal_tex`, `lucide_icon`, and `media.py` inherit active/default `EDITORIAL_LIGHT`; `manim_coder` & `episode_planner` prompts align | `.venv/bin/pytest -q lucidia_manim_kit/test_manim_kit.py src/adapters/test_studio_adapters.py` |
| R4 | Remotion kit passes strict TypeScript typecheck with zero errors | `npm --prefix lucidia_remotion_kit run typecheck` |
| R5 | Node SSR probe confirms `REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`, zero banned tokens, `editorial_light` ghost slots (`opacity: 0.30`, `#94A3B8` dashed border, skeleton bars `0.82`/`0.58`), and `studio_dark` (`opacity: 0.24`) | `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs` |
| R6 | Full offline hermetic test suite passes with zero regressions (`lucidia_tool.py <= 350`, `>= 5.0%` comments, new/modified `.py <= 700` LOC) | `.venv/bin/pytest -q` |
| R7a | Ruff lint passes cleanly across the entire repository | `.venv/bin/ruff check .` |
| R7b | Ruff formatting check passes cleanly across the entire repository | `.venv/bin/ruff format --check .` |
| R8 | Strict `mypy --strict` passes with zero errors across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` | `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py` |
| R9 | Architecture check passes strictly (`suppressions <= 6`, zero errors) | `hb arch-check --strict .` |
| R10 | Living code wiki matches generated output (`hb wiki --check .`) | `hb wiki --check .` |
| R11 | Protected invariant paths have strictly zero diff against `origin/main` | `git diff --exit-code origin/main -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/curation src/studio/remotion_linter.py lucidia_remotion_kit/src/kit/index.ts` |
