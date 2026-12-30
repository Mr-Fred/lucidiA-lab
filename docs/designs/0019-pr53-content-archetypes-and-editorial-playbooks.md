---
tier: full
status: active
id: 0019-pr53-content-archetypes-and-editorial-playbooks
---

# PR #53 — Content Archetypes (Context A -> B) & Modular Editorial Voice Playbooks

## Context & Goals

A single engineering RSS feed (Google Developers, Chrome, Anthropic) publishes deep architecture papers, terse API release notes, hands-on tutorials, and benchmark studies. Routing script voice by feed domain fails; routing by article content archetype succeeds. Live PR #51–52 renders also exposed spoken comprehension friction when narration compresses technical abstracts verbatim (acronym overload, reading sub-spec tables aloud, promotional "[Source] presents..." openings, or stale AI clichés).

This Tier 3 design closes both gaps on `feat/pr53-content-archetypes-and-editorial-playbooks` at `$0.00` marginal cost with 100% backwards compatibility:
1. **Context A Classification & Gate 1 Override:** Classify each article once during Stage-1 triage (`$0.00` extra LLM call) into a closed 4-value `ContentArchetype` enum, persist it via an idempotent SQLite migration, display `Archetype:` in `gate1_digest.md`, and allow explicit human override via `lucidia_tool approve <id> --archetype <VALUE|auto>`.
2. **Context B Modular Editorial Playbooks:** Add topic-neutral `references/editorial_playbooks.md` to `blueprint_architect` and a byte-identical mirror to `locale_translator` (indexed in both `SKILL.md` files), propagate `content_archetype=` into `blueprint_architect`, `locale_translator`, and `episode_planner` prompts (plus chapter and smoke briefs), inline concise archetype hints into skill-less `episode_planner/prompt.md`, and enforce the Global Lucidia Lab Spoken Voice Contract across all 4 archetypes.
3. **Authorized Scope & Protected Invariants:** Explicitly unlocks ONLY `src/curation/content_models.py`, `src/curation/triage_scoring.py`, `src/curation/synthesis_brief.py` (plus `src/curation/test_curation.py`), keeping `src/curation/` 100% pure (`deps = []`). Strictly `0` diff (and zero untracked files) on `src/studio/static_guard.py`, `src/studio/graph.py`, `src/studio/model_routing.py`, `src/studio/remotion_linter.py`, `lucidia_remotion_kit/`, and `lucidia_manim_kit/`.

## Architecture & Interfaces

```mermaid
flowchart LR
  Triage["Context A Triage (agy/ollama/gemini)"] --> Score["triage_scoring.py (ContentArchetype)"]
  Score --> DB["SQLite TRIAGE_EVALUATIONS (+BEGIN IMMEDIATE ALTER)"]
  DB --> Digest["gate1_digest.md (Format + Archetype)"]
  DB --> Approve["lucidia_tool approve --archetype"]
  Approve --> Brief["SynthesisBrief (content_archetype + legacy SHA256)"]
  Brief --> EpPlan["episode_planner + chapter/smoke briefs"]
  Brief --> BP["blueprint_architect (editorial_playbooks.md)"]
  Brief --> LT["locale_translator (editorial_playbooks.md)"]
```

### Pillar A — Context A Classification, SQLite Migration & HITL Gate 1

- **Closed 4-Archetype Taxonomy (`src/curation/content_models.py`):**
  - Add `class ContentArchetype(StrEnum)` below `VideoFormat` with 4 values: `CONCEPT_EXPLAINER`, `RELEASE_BRIEF`, `HOW_TO_TUTORIAL`, `BENCHMARK_BREAKDOWN`.
  - Add pure `normalize_content_archetype(raw: object) -> ContentArchetype` (strips/uppercases strings, deterministically falls back to `CONCEPT_EXPLAINER` on `None`, blank, non-string, or unrecognized values) so triage validation and SQLite hydration share one pure rule. Export all public symbols alphabetically in `__all__` (all existing 7 classes + `ContentArchetype` + `normalize_content_archetype`).
- **Resilient Triage Parsing & Scoring (`src/curation/triage_scoring.py`):**
  - Add `content_archetype: ContentArchetype = ContentArchetype.CONCEPT_EXPLAINER` to `LlmTriageItem` with `@field_validator("content_archetype", mode="before")` delegating to `normalize_content_archetype` (preventing small Ollama models from failing batch parsing).
  - Add `recommended_archetype: ContentArchetype = ContentArchetype.CONCEPT_EXPLAINER` as the final field on `TriageEvaluation` and propagate `llm_item.content_archetype` inside `evaluate_triage_item(...)`.
- **Backwards-Compatible `SynthesisBrief`, Canonical Hashing & Digest (`src/curation/synthesis_brief.py`, `src/studio/episode_models.py`, `src/adapters/studio_cli_runner.py`):**
  - Add `content_archetype: ContentArchetype = ContentArchetype.CONCEPT_EXPLAINER` to `SynthesisBrief`.
  - Expose `compute_brief_sha256(unsigned: Mapping[str, Any]) -> str` in `synthesis_brief.py` and reuse it in `build_synthesis_brief`, `build_chapter_synthesis_brief`, and `build_smoke_brief` so all live emitters include `"content_archetype"` in canonical SHA-256 hashing.
  - Extend `build_synthesis_brief(..., content_archetype: ContentArchetype | None = None)` resolving `content_archetype if content_archetype is not None else evaluation.recommended_archetype` so direct callers never silently drop `evaluation.recommended_archetype`.
  - **Cryptographic Legacy Compatibility (`verify_brief_integrity`):** Compare `brief.brief_sha256` against `compute_brief_sha256(brief.model_dump(mode="json", exclude={"brief_sha256"}))` via `hmac.compare_digest`. If unequal AND `brief.content_archetype is ContentArchetype.CONCEPT_EXPLAINER`, also accept `hmac.compare_digest` against the pre-PR-#53 payload (`exclude={"brief_sha256", "content_archetype"}`). Legacy JSONs verify cleanly and survive `model_dump_json()` -> `model_validate_json()` round-trips; any tampered field, escalated archetype, or downgraded PR #53 non-default brief fails closed.
  - In `render_gate1_digest_markdown(...)`, append `| **Archetype:** \`{ev.recommended_archetype.value}\`` onto the item metadata line (`- **Item ID:** ... | **State:** ...`) alongside the heading format badge so existing heading assertions stay intact.
- **Triage Schema & Prompt (`src/adapters/agy_triage_transport.py`, `src/adapters/gemini_triage_adapter.py`):**
  - Import `ContentArchetype` in `agy_triage_transport.py`; add `"content_archetype": {"type": "string", "enum": [a.value for a in ContentArchetype]}` to `TRIAGE_BATCH_JSON_SCHEMA` item `properties` and `required`.
  - Update `_build_system_instruction(...)` in `gemini_triage_adapter.py` with `"content_archetype"` and 4 concise 1-line definitions while preserving the exact `<untrusted_source_content>` IPI isolation sentence.
- **Idempotent SQLite Migration (`src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`):**
  - Add `recommended_archetype TEXT NOT NULL DEFAULT 'CONCEPT_EXPLAINER'` to `TRIAGE_EVALUATIONS` DDL and define `ALTER_EVALS_ADD_ARCHETYPE_SQL`.
  - Update `UPSERT_EVAL_SQL` to 15 columns / 15 `?` with `recommended_archetype=excluded.recommended_archetype` in `ON CONFLICT(eval_id) DO UPDATE SET`.
  - Update `SELECT_LATEST_EVALS_BY_ITEMS_SQL` in both outer and inner `SELECT` projections (`e.recommended_archetype`).
  - In `SqliteRepository.__init__`, run `PRAGMA table_info(TRIAGE_EVALUATIONS)` + `ALTER_EVALS_ADD_ARCHETYPE_SQL` inside a `BEGIN IMMEDIATE` transaction (handling concurrent `duplicate column name` safely) strictly **before** `self.commit_count = 0` (`EC-09`), leaving `conn.in_transaction is False`.
  - Persist `ev.recommended_archetype.value` in `save_triage_evaluations()` and convert `TriageEvaluation(...)` in `get_latest_evaluations_by_item_ids()` from 12 positional args to keyword args, logging a lazy `WARNING` before calling `normalize_content_archetype` on corrupt/unexpected DB values.
- **HITL Gate 1 Override (`src/application/curation_pipeline.py`, `lucidia_tool.py`):**
  - Extend `approve_and_export_brief(..., content_archetype: ContentArchetype | None = None)` forwarding `content_archetype` into `build_synthesis_brief` (re-running `approve` updates the exported brief consistently with `--format`).
  - Add `--archetype` (`default="auto"`, case-normalized to `"auto"` or `ContentArchetype` values) to `_FLAGS["approve"]` in `lucidia_tool.py` using `ContentArchetype` as single source of truth (`<= 350` non-blank lines).

### Pillar B — Context B Modular Editorial Playbooks & Spoken Voice Contract

- **Modular Craft Reference (`editorial_playbooks.md`):**
  - Create topic-neutral `src/adapters/agents/blueprint_architect/skills/blueprint-architect/references/editorial_playbooks.md` and byte-identical mirror `src/adapters/agents/locale_translator/skills/locale-translator/references/editorial_playbooks.md` (linked from both `SKILL.md` files; zero banned topic-leakage strings; `[Source]` placeholders; consistent `~2.0` WPS cadence).
  - **Global Lucidia Lab Spoken Voice Contract (all 4 archetypes):**
    1. **ELI15 Plain English:** Short active-voice sentences; explain mechanisms before naming jargon.
    2. **9:16 Hook Cap:** Beat 1 (`b1_intro_hook`) `4.5-6.5s`, `10-14` target, hard cap `<= 15` hyphen-split spoken words (matching `locale_translator/schemas.py`).
    3. **Journalistic Source Attribution:** Credit the source organization naturally in Beat 1 / Chapter 1 (`"In a new [Source] engineering post..."`, `"[Source] just shared..."`); strictly forbid promotional misattribution (`"[Source] presents..."`, `"brought to you by..."`).
    4. **Hard Acronym Budget:** `<= 2` new technical acronyms per chapter/Short in `narration_beats`; translate in plain English first.
    5. **"Show the Specs, Speak the Story":** Put dense sub-specs and secondary tables on on-screen `strings`; spoken `narration_beats` narrates the causal story + `1-2` headline numbers per chapter, never reading cards verbatim.
    6. **Hard Banned AI Clichés:** Forbid `chef/kitchen/restaurant`, `highway/traffic/cars`, `librarian/library`, `conductor/orchestra`, and `post office/mailroom`.
    7. **`human_notes` Override:** Reviewer guidance (e.g., `"tone: technical_direct"`) always supersedes default archetype styling.
  - **4 Archetype Playbook Cards:**
    - `CONCEPT_EXPLAINER` (default): `Problem -> 1-Sentence Analogy -> Mechanism -> 1 Headline Payoff`; Beat 2 analogy ON (`<= 22` words synced to Beat 2's FLUX `pip_card`); anchors `FlowDiagram`, FLUX metaphor, `MANIM_TECHNICAL`.
    - `RELEASE_BRIEF`: `What Shipped -> Top 2-3 Before/After Deltas -> Who It Impacts`; Beat 2 analogy OFF; anchors `ComparisonSplit`, `FeatureGrid`, `MetricBars`.
    - `HOW_TO_TUTORIAL`: `Concrete Pain -> Step 1 -> Step 2 -> Step 3 -> Clean Result`; Beat 2 analogy OFF; anchors `CodeWindow`, `MockupFrame`, step `FlowDiagram`.
    - `BENCHMARK_BREAKDOWN`: `Headline Result -> Test Setup -> Key Tradeoff -> Practical Caveat`; Beat 2 analogy OPTIONAL (1 short intuition line only); anchors `MetricBars`, `ComparisonSplit`, `HeroCallout`.
- **Prompt Propagation & Directives (Zero `graph.py` Edits):**
  - Emit `content_archetype={brief.content_archetype.value}` before `<untrusted_source_content>` in `blueprint_architect/schemas.py:build_blueprint_prompt`, `studio_json_transport.py:build_localize_prompt`, and `episode_planner/schemas.py:build_episode_planner_prompt` (adding explanatory `#` comment to stay `> 5.5%` density).
  - Update `blueprint_architect/prompt.md` (and `agent.py` Ollama hint so Beat 2 `pip_card` is scoped to `CONCEPT_EXPLAINER`, not forced on `RELEASE_BRIEF`/`HOW_TO_TUTORIAL`) and `locale_translator/prompt.md` pointing to `references/editorial_playbooks.md` while preserving all existing required test tokens and zero `{var}` placeholders.
  - Update skill-less `episode_planner/prompt.md` (`<= 25` lines, zero `{var}`) with an inline 2-line `content_archetype` chapter-arc map and global voice guardrails (zero phantom file references).

## Alternatives Considered

1. **Separate Context A classifier LLM call:** Rejected — doubles triage latency/calls when Stage-1 triage already reads the full article.
2. **Routing voice by RSS feed domain:** Rejected — one feed publishes architecture papers, release notes, and tutorials simultaneously.
3. **Adding `SkillToolset` to `episode_planner`:** Rejected — adds unnecessary tool-turn overhead when a 2-line inline arc table fits cleanly within `<= 25` lines.
4. **Separate `content_archetype` parameter on `StudioGraphOrchestrator` (`graph.py`):** Rejected — `SynthesisBrief` already flows cleanly into all Context B agents with zero edits to protected `graph.py`.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1a | Pure Curation Domain & Brief Hashing | `src/curation/content_models.py`, `src/curation/triage_scoring.py`, `src/curation/synthesis_brief.py`, `src/studio/episode_models.py`, `src/adapters/studio_cli_runner.py`, `src/curation/test_curation.py`, `src/studio/test_episode_models.py` | `.venv/bin/pytest -q src/curation/test_curation.py src/studio/test_episode_models.py` | 185 |
| Slice 1b | Triage Transport, SQLite Migration & CLI | `src/adapters/agy_triage_transport.py`, `src/adapters/gemini_triage_adapter.py`, `src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`, `src/application/curation_pipeline.py`, `lucidia_tool.py`, `src/adapters/test_agy_triage_transport.py`, `src/adapters/test_adapters.py`, `src/application/test_pipelines.py` | `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/adapters/test_adapters.py src/application/test_pipelines.py` | 210 |
| Slice 2 | Context B Playbooks & Prompt Propagation | `blueprint_architect/.../references/editorial_playbooks.md`, `locale_translator/.../references/editorial_playbooks.md`, both `SKILL.md` files, `blueprint_architect/{prompt.md,schemas.py,agent.py}`, `locale_translator/prompt.md`, `src/adapters/studio_json_transport.py`, `episode_planner/{prompt.md,schemas.py}`, `src/adapters/agents/test_studio_agents.py`, `src/adapters/agents/test_episode_planner.py`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py src/adapters/agents/test_episode_planner.py src/adapters/test_studio_adapters.py` | 220 |
| Slice 3 | Docs, Wiki, Scorecard Receipts & Gate Sweep | `docs/designs/0019-pr53-content-archetypes-and-editorial-playbooks.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/bin/pytest -q` | 85 |

## Verification Plan

- **Offline Automated Gates:** `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, `hb check .`, `hb doctor .`, plus zero-diff & zero-untracked check on all 6 protected paths.
- **Live `$0.00` Colab L4 Verification:**
  - **Check 1 (Context A Triage + Gate 1):** Run `lucidia_tool.py triage --limit 4` (auto `agy`), confirm `recommended_archetype` persisted in SQLite and shown in `gate1_digest.md`, and run `lucidia_tool.py approve <id> --archetype CONCEPT_EXPLAINER` verifying checksum-valid immutable JSON export.
  - **Check 2 (Gate 2 Script Contrast):** Run `studio-draft` to HITL Gate 2 on `GLM-5.3 Ironwood TPU` (`CONCEPT_EXPLAINER`: journalistic Google intro, never "presents", `<= 2` new acronyms in spoken narration, dense specs offloaded to `strings`, 1 fresh non-cliché Beat 2 analogy synced to Beat 2's FLUX `pip_card`) and on `view-transitions-mock` (`HOW_TO_TUTORIAL`: crisp problem -> steps -> result with zero forced analogy).
  - **Check 3 (Optional 1-Short Render):** Resume the `CONCEPT_EXPLAINER` Short to MP4 on Colab L4 (`$0.00`).

## Risks, Security & Rollback

- **Legacy Checksum & Concurrency Safety:** `verify_brief_integrity` preserves cryptographic tamper detection on both legacy and PR #53 JSONs while surviving round-trips via `hmac.compare_digest`; `BEGIN IMMEDIATE` guards concurrent pre-PR-#53 SQLite WAL upgrades cleanly before resetting `commit_count`.
- **Hexagonal Purity & Prompt Hygiene:** Zero I/O imports in `src/curation/`; zero bare `{var}` ADK template strings across all 3 `prompt.md` files; zero banned topic-leakage words; `>= 5.0%` comment density; `lucidia_tool.py <= 350` non-blank lines; `sqlite_repository.py <= 700` LOC.
- **Rollback:** Four atomic `< 250`-LOC slices with backwards-compatible defaults and zero protected-file edits.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `ContentArchetype` (4 values) + `normalize_content_archetype` fallback (omitted/`None`/blank/int/dict/lowercase/unknown), `evaluate_triage_item` propagation, `SynthesisBrief` legacy JSON verify + round-trip + tamper/escalation/downgrade fail-closed, `build_synthesis_brief(content_archetype=None)` inheriting `evaluation.recommended_archetype`, `build_chapter_synthesis_brief` & `build_smoke_brief` non-default/PR53 hashing, and `render_gate1_digest_markdown` displaying `Archetype:` | `.venv/bin/pytest -q src/curation/test_curation.py src/studio/test_episode_models.py` |
| R2 | `TRIAGE_BATCH_JSON_SCHEMA` (`properties`, `required`, 4 enum values) + `_build_system_instruction` (4 definitions + IPI fence), idempotent `BEGIN IMMEDIATE` SQLite migration on pre-PR-#53 DB opened twice (`ON CONFLICT` update, non-default round-trip, corrupt/NULL hydration warning, `EC-09`), and `approve --archetype` (`auto`, case-insensitive explicit override, invalid exit-2) | `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/adapters/test_adapters.py src/application/test_pipelines.py` |
| R3 | Byte-identical mirrored `editorial_playbooks.md` (linked in both `SKILL.md` files, zero topic leakage across refs/`SKILL.md`/prompts), `content_archetype=` emitted before `<untrusted_source_content>` for non-default archetype across `blueprint_architect`/`locale_translator`/`episode_planner`, `episode_planner/prompt.md <= 25` lines & zero `{var}` across all 3 prompts, and prompt contracts enforcing 4 archetypes, `<= 2` acronyms, show-specs/speak-story, journalistic attribution, and banned clichés | `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py src/adapters/agents/test_episode_planner.py src/adapters/test_studio_adapters.py` |
| R4 | Full offline hermetic test suite passes with zero regressions (`lucidia_tool.py <= 350`, `>= 5.0%` comments, modified `.py <= 700` LOC) | `.venv/bin/pytest -q` |
| R5a | Ruff lint passes cleanly across the entire repository | `.venv/bin/ruff check .` |
| R5b | Ruff formatting check passes cleanly across the entire repository | `.venv/bin/ruff format --check .` |
| R6 | Strict mypy type-checking passes across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` | `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py` |
| R7 | Remotion kit TypeScript typecheck passes cleanly (zero diff) | `npm --prefix lucidia_remotion_kit run typecheck` |
| R8a | Harness architecture checks pass cleanly in strict mode | `hb arch-check --strict .` |
| R8b | Code wiki verification passes cleanly | `hb wiki --check .` |
| R9a | Zero diff against `origin/main` on all 6 protected paths | `git diff --exit-code origin/main -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/studio/remotion_linter.py lucidia_remotion_kit lucidia_manim_kit` |
| R9b | Zero untracked or modified entries under all 6 protected paths | `.venv/bin/python -c "import subprocess, sys; out = subprocess.check_output(['git', 'status', '--porcelain', '--', 'src/studio/static_guard.py', 'src/studio/graph.py', 'src/studio/model_routing.py', 'src/studio/remotion_linter.py', 'lucidia_remotion_kit', 'lucidia_manim_kit'], text=True); sys.exit(1 if out.strip() else 0)"` |
