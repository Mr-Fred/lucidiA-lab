# Execution Plan: PR #51 — Ubiquitous `agy` (Context A + B), De-Facto `$0.00` Defaults & PR #50 Retention Polish

- **Design Document:** `0017-pr51-ubiquitous-agy-defaults-and-polish.md`
- **Tier:** `full`
- **Total Slices:** 4
- **Total Est. LOC:** 920
- **Max Slice LOC:** 280

## Slice Summary

| ID | Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- | --- |
| S1 | Slice 1 | Context A `agy` Triage & Resolver | `src/adapters/agent_runtime/_agy_cli_chat.py`, `src/adapters/ollama_transport.py`, `src/adapters/agy_triage_transport.py`, `lucidia_tool.py`, `src/adapters/test_agy_triage_transport.py`, `src/application/test_pipelines.py` | `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/application/test_pipelines.py` | 280 |
| S2 | Slice 2a | Studio `$0` Profile & Style Defaults | `lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_model_bench.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/test_remotion_renderer.py`, `src/adapters/test_episode_orchestrator.py` | `.venv/bin/pytest -q src/adapters/test_studio_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_episode_orchestrator.py` | 180 |
| S3 | Slice 2b | Media Worker `/health` & `--keyframes auto` | `lucidia_tool.py`, `src/adapters/media_worker_http_adapter.py`, `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/adapters/test_studio_media_enricher.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py` | 240 |
| S4 | Slice 3 | PR #50 Retention & Kinetic Polish | `src/adapters/agents/remotion_coder/motion_audit.py`, `src/adapters/agents/remotion_coder/motion_lint.py`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/locale_translator/prompt.md`, `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/FlowDiagram.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/adapters/agents/test_remotion_coder.py` | `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/studio/test_remotion_linter.py` | 220 |

## Execution Checklist

### S1: Slice 1 (Context A `agy` Triage & Resolver, ~280 LOC)
- [ ] Implement scoped files: `src/adapters/agent_runtime/_agy_cli_chat.py`, `src/adapters/ollama_transport.py`, `src/adapters/agy_triage_transport.py`, `lucidia_tool.py`, `src/adapters/test_agy_triage_transport.py`, `src/application/test_pipelines.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/application/test_pipelines.py`

### S2: Slice 2a (Studio `$0` Profile & Style Defaults, ~180 LOC)
- [ ] Implement scoped files: `lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_model_bench.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/test_remotion_renderer.py`, `src/adapters/test_episode_orchestrator.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_studio_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_episode_orchestrator.py`

### S3: Slice 2b (Media Worker `/health` & `--keyframes auto`, ~240 LOC)
- [ ] Implement scoped files: `lucidia_tool.py`, `src/adapters/media_worker_http_adapter.py`, `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/adapters/test_studio_media_enricher.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py`

### S4: Slice 3 (PR #50 Retention & Kinetic Polish, ~220 LOC)
- [ ] Implement scoped files: `src/adapters/agents/remotion_coder/motion_audit.py`, `src/adapters/agents/remotion_coder/motion_lint.py`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/locale_translator/prompt.md`, `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/FlowDiagram.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/adapters/agents/test_remotion_coder.py`
- [ ] Add paired hermetic tests and keep diff within slice LOC budget
- [ ] Verify command passes: `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/studio/test_remotion_linter.py`

## Acceptance Rubric

- [ ] **R1:** R1 — `AgyJsonTransport` enforces `--json-schema`, `--disable-slash-commands`, ephemeral cwd, IPI fences, `structured_output`-first (non-fallback on invalid structured keys), `_MAX_AGY_PROMPT_BYTES` cap, `rc!=0`/`status!=SUCCESS`/timeout reap/token redaction, `AGY_BIN` `X_OK` fail-closed, `probe_ollama_health` (`UrlPolicyError` on non-loopback, `302`/`500`->`False`), `resolve_triage_backend("auto")` (`agy->ollama->gemini`/fail-closed), `--dry-run-llm` zero-probe, and SQLite row `provider="agy_cli"`, `estimated_usd=0.0` — `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/application/test_pipelines.py`
- [ ] **R2:** R2 — Studio CLI defaults resolve `--profile auto` (`hybrid_agy_v1`/`local_ollama_gpu_v1`), `--style REMOTION_MOTION` (+ `REMOTION_EDITORIAL` alias, invalid fails closed), `--palette editorial_light`, `--keyframes auto|on|off` (healthy loopback 200 enables; unreachable logs 1 INFO & preserves `--enable-sfx`/`--enable-broll`; `hf_inference_v1` never probed; non-loopback raises `UrlPolicyError`; `--keyframes on` unreachable raises `StudioError`; `--enable-keyframes` + `--keyframes off` fails closed; `dry_run=True` zero sockets), and `--enable-broll`/`--enable-sfx`/`--burn-captions` stay OFF — `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/test_studio_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_episode_orchestrator.py`
- [ ] **R3:** R3 — Remotion kit passes strict TypeScript typecheck cleanly with zero errors — `npm --prefix lucidia_remotion_kit run typecheck`
- [ ] **R4:** R4 — Node SSR probe confirms `kitFiles.length === 16`, `REMOTION_KIT_EXPORTS == 16`, zero banned tokens, `FlowDiagram` & `FeatureGrid` frame-0 opaque item `0` + `data-slot-state="ghost"` slots (absent spoiler text, dashed guide connector without pulse), full active late frames, RTL & empty `cueFrames` edge cases — `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`
- [ ] **R5:** R5 — `motion_audit.py` ignores string/comment-spoofed `choreography`, `motion_lint.py` rejects `>= 3`-beat scenes with `distinct_choreographies == 0` (`<= 2`-beat exempt) and passes `>= 1` with valid preset hints; `blueprint_architect` & `locale_translator` prompts + fixture enforce `<= 18`-word / `4.5–6.5s` `9:16` `b1_intro_hook` budget — `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/studio/test_remotion_linter.py`
- [ ] **R6:** R6 — Full offline hermetic test suite (including `lucidia_tool.py <= 350` non-empty lines and `<= 700` logical LOC caps) passes with zero regressions — `.venv/bin/pytest -q`
- [ ] **R7:** R7 — Ruff lint and formatting pass cleanly across the entire repository — `.venv/bin/ruff check .`
- [ ] **R8:** R8 — Strict `mypy --strict` passes with zero errors across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` — `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`
- [ ] **R9:** R9 — Architecture check passes strictly (`<= 6` suppressions, clean `_enriching_renderer_adapter.py` LOC) — `hb arch-check --strict .`
- [ ] **R10:** R10 — Living code wiki matches generated output (`hb wiki --check .`) including desktop->Colab brief handoff — `hb wiki --check .`
