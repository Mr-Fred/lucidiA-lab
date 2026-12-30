# Execution Plan: PR #53 — Content Archetypes (Context A -> B) & Modular Editorial Voice Playbooks

- **Design Document:** `0019-pr53-content-archetypes-and-editorial-playbooks.md`
- **Tier:** `full`
- **Total Slices:** 4
- **Total Est. LOC:** 700
- **Max Slice LOC:** 220

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1a | Pure Curation Domain & Brief Hashing | `src/curation/content_models.py`, `src/curation/triage_scoring.py`, `src/curation/synthesis_brief.py`, `src/studio/episode_models.py`, `src/adapters/studio_cli_runner.py`, `src/curation/test_curation.py`, `src/studio/test_episode_models.py` | `.venv/bin/pytest -q src/curation/test_curation.py src/studio/test_episode_models.py` | 185 |
| S2 | Slice 1b | Triage Transport, SQLite Migration & CLI | `src/adapters/agy_triage_transport.py`, `src/adapters/gemini_triage_adapter.py`, `src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`, `src/application/curation_pipeline.py`, `lucidia_tool.py`, `src/adapters/test_agy_triage_transport.py`, `src/adapters/test_adapters.py`, `src/application/test_pipelines.py` | `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/adapters/test_adapters.py src/application/test_pipelines.py` | 210 |
| S3 | Slice 2 | Context B Playbooks & Prompt Propagation | `blueprint_architect/.../references/editorial_playbooks.md`, `locale_translator/.../references/editorial_playbooks.md`, both `SKILL.md` files, `blueprint_architect/{prompt.md,schemas.py,agent.py}`, `locale_translator/prompt.md`, `src/adapters/studio_json_transport.py`, `episode_planner/{prompt.md,schemas.py}`, `src/adapters/agents/test_studio_agents.py`, `src/adapters/agents/test_episode_planner.py`, `src/adapters/test_studio_adapters.py` | `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py src/adapters/agents/test_episode_planner.py src/adapters/test_studio_adapters.py` | 220 |
| S4 | Slice 3 | Docs, Wiki, Scorecard Receipts & Gate Sweep | `docs/designs/0019-pr53-content-archetypes-and-editorial-playbooks.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md` | `.venv/bin/pytest -q` | 85 |

## Execution Checklist

### S1: Slice 1a (Pure Curation Domain & Brief Hashing, ~185 LOC)
- [ ] Implement scoped files: `src/curation/content_models.py`, `src/curation/triage_scoring.py`, `src/curation/synthesis_brief.py`, `src/studio/episode_models.py`, `src/adapters/studio_cli_runner.py`, `src/curation/test_curation.py`, `src/studio/test_episode_models.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/curation/test_curation.py src/studio/test_episode_models.py`

### S2: Slice 1b (Triage Transport, SQLite Migration & CLI, ~210 LOC)
- [ ] Implement scoped files: `src/adapters/agy_triage_transport.py`, `src/adapters/gemini_triage_adapter.py`, `src/adapters/sqlite_schema.py`, `src/adapters/sqlite_repository.py`, `src/application/curation_pipeline.py`, `lucidia_tool.py`, `src/adapters/test_agy_triage_transport.py`, `src/adapters/test_adapters.py`, `src/application/test_pipelines.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/adapters/test_adapters.py src/application/test_pipelines.py`

### S3: Slice 2 (Context B Playbooks & Prompt Propagation, ~220 LOC)
- [ ] Implement scoped files: `blueprint_architect/.../references/editorial_playbooks.md`, `locale_translator/.../references/editorial_playbooks.md`, both `SKILL.md` files, `blueprint_architect/{prompt.md,schemas.py,agent.py}`, `locale_translator/prompt.md`, `src/adapters/studio_json_transport.py`, `episode_planner/{prompt.md,schemas.py}`, `src/adapters/agents/test_studio_agents.py`, `src/adapters/agents/test_episode_planner.py`, `src/adapters/test_studio_adapters.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py src/adapters/agents/test_episode_planner.py src/adapters/test_studio_adapters.py`

### S4: Slice 3 (Docs, Wiki, Scorecard Receipts & Gate Sweep, ~85 LOC)
- [ ] Implement scoped files: `docs/designs/0019-pr53-content-archetypes-and-editorial-playbooks.md`, `docs/plans/PLAN.md`, `docs/plans/scorecard.json`, `docs/CODE_WIKI.md`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q`

## Acceptance Rubric

- [ ] **R1:** R1 — `ContentArchetype` (4 values) + `normalize_content_archetype` fallback (omitted/`None`/blank/int/dict/lowercase/unknown), `evaluate_triage_item` propagation, `SynthesisBrief` legacy JSON verify + round-trip + tamper/escalation/downgrade fail-closed, `build_synthesis_brief(content_archetype=None)` inheriting `evaluation.recommended_archetype`, `build_chapter_synthesis_brief` & `build_smoke_brief` non-default/PR53 hashing, and `render_gate1_digest_markdown` displaying `Archetype:` — `.venv/bin/pytest -q src/curation/test_curation.py src/studio/test_episode_models.py`
- [ ] **R2:** R2 — `TRIAGE_BATCH_JSON_SCHEMA` (`properties`, `required`, 4 enum values) + `_build_system_instruction` (4 definitions + IPI fence), idempotent `BEGIN IMMEDIATE` SQLite migration on pre-PR-#53 DB opened twice (`ON CONFLICT` update, non-default round-trip, corrupt/NULL hydration warning, `EC-09`), and `approve --archetype` (`auto`, case-insensitive explicit override, invalid exit-2) — `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/adapters/test_adapters.py src/application/test_pipelines.py`
- [ ] **R3:** R3 — Byte-identical mirrored `editorial_playbooks.md` (linked in both `SKILL.md` files, zero topic leakage across refs/`SKILL.md`/prompts), `content_archetype=` emitted before `<untrusted_source_content>` for non-default archetype across `blueprint_architect`/`locale_translator`/`episode_planner`, `episode_planner/prompt.md <= 25` lines & zero `{var}` across all 3 prompts, and prompt contracts enforcing 4 archetypes, `<= 2` acronyms, show-specs/speak-story, journalistic attribution, and banned clichés — `.venv/bin/pytest -q src/adapters/agents/test_studio_agents.py src/adapters/agents/test_episode_planner.py src/adapters/test_studio_adapters.py`
- [ ] **R4:** R4 — Full offline hermetic test suite passes with zero regressions (`lucidia_tool.py <= 350`, `>= 5.0%` comments, modified `.py <= 700` LOC) — `.venv/bin/pytest -q`
- [ ] **R5:** R5a — Ruff lint passes cleanly across the entire repository — `.venv/bin/ruff check .`
- [ ] **R6:** R5b — Ruff formatting check passes cleanly across the entire repository — `.venv/bin/ruff format --check .`
- [ ] **R7:** R6 — Strict mypy type-checking passes across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` — `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`
- [ ] **R8:** R7 — Remotion kit TypeScript typecheck passes cleanly (zero diff) — `npm --prefix lucidia_remotion_kit run typecheck`
- [ ] **R9:** R8a — Harness architecture checks pass cleanly in strict mode — `hb arch-check --strict .`
- [ ] **R10:** R8b — Code wiki verification passes cleanly — `hb wiki --check .`
- [ ] **R11:** R9a — Zero diff against `origin/main` on all 6 protected paths — `git diff --exit-code origin/main -- src/studio/static_guard.py src/studio/graph.py src/studio/model_routing.py src/studio/remotion_linter.py lucidia_remotion_kit lucidia_manim_kit`
- [ ] **R12:** R9b — Zero untracked or modified entries under all 6 protected paths — `.venv/bin/python -c "import subprocess, sys; out = subprocess.check_output(['git', 'status', '--porcelain', '--', 'src/studio/static_guard.py', 'src/studio/graph.py', 'src/studio/model_routing.py', 'src/studio/remotion_linter.py', 'lucidia_remotion_kit', 'lucidia_manim_kit'], text=True); sys.exit(1 if out.strip() else 0)"`
