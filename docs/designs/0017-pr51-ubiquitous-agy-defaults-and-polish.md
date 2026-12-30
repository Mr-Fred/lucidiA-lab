---
tier: full
status: active
id: 0017-pr51-ubiquitous-agy-defaults-and-polish
---

# PR #51 — Ubiquitous `agy` (Context A + B), De-Facto `$0.00` Defaults & PR #50 Retention Polish

## Context & Goals

PRs #48–#50 shipped `hybrid_agy_v1`, `editorial_light`, Kinetic Motion v3, and `motion_audit.json`, yet zero-flag CLI runs still defaulted to paid Gemini APIs (`triage --llm-backend gemini`, `studio-draft --profile hybrid_ultra_v1`), `MANIM_TECHNICAL`, and keyframes disabled (`--enable-keyframes`), while live PR #50 9:16 renders surfaced three retention nits: ~10.5s Beat 1 hooks, empty ivory canvas before progressive card/node reveals, and `distinct_choreographies: 0` on 9:16 scenes.

This Tier 3 design closes all three pillars on `feat/pr51-ubiquitous-agy-defaults-and-polish` while preserving every protected invariant:
- `0` diff on `src/studio/static_guard.py`, `src/studio/graph.py`, `src/studio/model_routing.py`, `src/curation/`, `src/studio/remotion_linter.py`, and `lucidia_remotion_kit/src/kit/index.ts`.
- `REMOTION_KIT_EXPORTS == 16`, `ts_files == 16`, zero `Math.sin(`/`Math.cos(`/`blur(`/`feTurbulence`, zero new suppressions (`<= 6` cap).
- `lucidia_tool.py <= 350` non-empty physical lines (`test_pipelines.py:958`), all non-test `.py` modules `<= 700` logical LOC (`test_curation.py:159`, `test_adapters.py:2004`), and `hb arch-check --strict .` exits `0`.

## Architecture & Interfaces

```mermaid
flowchart LR
  CLI["lucidia_tool.py (<=350 LOC)"] --> TriageWire["build_triage_adapter_from_cli + resolve_triage_backend"]
  TriageWire --> AgyTriage["AgyJsonTransport -> call_agy_cli_chat"]
  TriageWire --> OllamaProbe["probe_ollama_health (/api/tags 1s)"]
  CLI --> StudioWire["resolve_studio_profile + resolve_visual_style"]
  StudioWire --> WorkerProbe["probe_media_worker_health (/health 1.5s)"]
  WorkerProbe --> Enricher["build_enriching_renderer_from_cli (studio_media_enricher)"]
  CLI --> Prompts["blueprint_architect + locale_translator (<=18w hook)"]
  CLI --> AuditLint["motion_audit (mask fix) + motion_lint (choreo >= 1)"]
  CLI --> Kit["FlowDiagram + FeatureGrid (shared ghost helpers)"]
```

### Pillar A — Ubiquitous `agy` Backend (Context A Triage + Auto-Detection)
- **`src/adapters/agent_runtime/_agy_cli_chat.py`:**
  - Extend `resolve_agy_bin(explicit_bin=None)` to check `explicit_bin` -> `os.environ.get("AGY_BIN")` -> `shutil.which("agy")` -> `/usr/local/bin/agy`, requiring `os.access(..., os.X_OK)` on file paths and failing closed (`AgyCliUnavailableError`) when an explicit `explicit_bin` or non-empty `AGY_BIN` is missing or non-executable.
  - Add POSIX-safe process-group reaping helper `_reap_process(proc)` (`os.name == "posix"`, `hasattr(os, "killpg")`, `isinstance(proc.pid, int)`, `pgid != os.getpgrp()`, falling back to `proc.kill()` + `await proc.wait()`), passing `start_new_session=True` only on POSIX real subprocesses (`subprocess_exec is None`). Extend `_STDERR_TOKEN_RE` to scrub `(?:api[_-]?key|key)=\S+` query parameters.
- **`src/adapters/ollama_transport.py`:**
  - Promote `_validate_loopback_base_url` to `validate_loopback_base_url(base_url: str, *, label: str = "Ollama") -> str` (retaining `_validate_loopback_base_url` alias).
  - Add `async def probe_ollama_health(base_url: str = DEFAULT_OLLAMA_BASE_URL, *, timeout_seconds: float = 1.0, transport: httpx.AsyncBaseTransport | None = None) -> bool`: validates loopback origin first (`UrlPolicyError` propagates fail-closed), validates finite non-bool `timeout_seconds > 0`, issues `GET {origin}/api/tags` (`follow_redirects=False`) via `async with httpx.AsyncClient(...)`, returns `resp.status_code == 200`, and returns `False` on `httpx.HTTPError`/`OSError`/`TimeoutError`.
- **`src/adapters/agy_triage_transport.py` (`<= 180` logical LOC, zero `httpx` import):**
  - Export `DEFAULT_AGY_TRIAGE_MODEL = "gemini-4-carbon-low"`, `TRIAGE_BATCH_JSON_SCHEMA` (strict JSON Schema mirroring `triage_scoring.py`: `additionalProperties: false`, `minItems: 1`, `minLength: 1` on `item_id`/`rationale`, `0..100` integers on 5 axes, string-valued `learner_angles_by_locale`), `AgyJsonTransport`, `resolve_triage_backend`, and `build_triage_adapter_from_cli`.
  - `AgyJsonTransport` satisfies `GeminiJsonTransport.generate_json(model_name, system_instruction, user_prompt) -> RawLlmResponse`. Enforces fail-closed UTF-8 prompt byte cap (`_MAX_AGY_PROMPT_BYTES = 100_000` < Linux `128 KiB` `MAX_ARG_STRLEN`), then delegates directly to `call_agy_cli_chat(endpoint=ModelEndpointSpec(provider="agy_cli", model_name=..., zero_cost_local=True, timeout_seconds=...), messages=(ChatMessage("system", system_instruction), ChatMessage("user", user_prompt)), json_mode=True, json_schema=TRIAGE_BATCH_JSON_SCHEMA, agy_bin=..., subprocess_exec=...)` — inheriting `--disable-slash-commands`, `--json-schema`, isolated `TemporaryDirectory`, `allow_fs_read=False`, `stdin=DEVNULL`, `status != "SUCCESS"` rejection, token scrubbing, POSIX `killpg` reaping, and `structured_output`-first decoding (never falling back to `response` if `structured_output` is populated with invalid keys). Maps `AgyCliUnavailableError` to `LlmError`.
  - Pure `resolve_triage_backend(requested: str, *, agy_available: bool, ollama_reachable: bool, gemini_key_present: bool) -> Literal["agy", "ollama", "gemini"]`: explicit `"agy"`/`"ollama"`/`"gemini"` honor directly or raise actionable `LlmError` if prerequisites are False; `"auto"` resolves `agy -> ollama -> gemini` or raises `LlmError` listing all three options (`agy` binary presence only; unauthenticated `agy` fails closed with `LlmError`).
  - `build_triage_adapter_from_cli(args, repo, billing_month_fn)` moves CLI backend wiring out of `lucidia_tool.py` (keeping `lucidia_tool.py <= 350` physical non-empty lines!). `--dry-run-llm` short-circuits before any probes; `"auto"` probes lazily (`agy` -> `probe_ollama_health` -> `GEMINI_API_KEY`/`GOOGLE_API_KEY`); `"agy"` checks `resolve_agy_bin()` (0 sockets) and wires `zero_cost_local=True, budget_guard=None, provider_name="agy_cli", record_fallback_cost=False`; explicit `"ollama"`/`"gemini"` validate loopback / delegate fail-closed to their transports.
- **`lucidia_tool.py`:** Update `triage --llm-backend` to `choices=("auto", "agy", "ollama", "gemini")`, `default="auto"`, delegate `_triage` to `build_triage_adapter_from_cli`, and document desktop single-writer SQLite -> Colab handoff (`lucidia_tool approve <item_id> --briefs-dir <synced_drive_queue_dir>`) in the module docstring so `hb wiki` surfaces it in `docs/CODE_WIKI.md`.

### Pillar B — De-Facto `$0.00` Studio Defaults & Non-Blocking Worker Health Probe
- **`lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_model_bench.py`:**
  - Defaults: `studio-draft` / `studio-resume` / `studio-smoke` `--profile` -> `"auto"`; `studio-draft` / `studio-smoke` `--style` -> `"REMOTION_MOTION"` (`studio-bench` stays `local_ollama_gpu_v1` + `MANIM_TECHNICAL`); `--palette` stays `"editorial_light"`; add `--keyframes` (`choices=("auto", "on", "off")`, `default="auto"`) preserving `--enable-keyframes` as deprecated alias for `--keyframes on`; keep `--enable-broll`, `--enable-sfx`, `--burn-captions` `False` and `--bgm-path` `None` (default ducked soundscape ON).
  - Add `resolve_studio_profile(requested: str | None, *, agy_available: bool | None = None) -> str` (`"auto"`/blank -> `"hybrid_agy_v1"` if `agy` binary found else `"local_ollama_gpu_v1"`, explicit names verbatim) and `resolve_visual_style(raw: str | None) -> VisualStyle` (case-insensitive `VisualStyle` lookup plus `"REMOTION_EDITORIAL"` -> `VisualStyle.REMOTION_MOTION`, raising `StudioError` on invalid values) in `studio_cli_runner.py`. Wire across `_build_studio_orchestrator`, `run_studio_draft`, `run_studio_resume`, `run_studio_smoke`, `run_studio_episode`, and `run_studio_bench`.
- **`src/adapters/media_worker_http_adapter.py`, `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`:**
  - Add `probe_media_worker_health(base_url: str, *, timeout_seconds: float = 1.5, transport: httpx.BaseTransport | None = None) -> bool` in `media_worker_http_adapter.py` (re-exported from `_enriching_renderer_adapter.py` and `studio_media_enricher.py`). Unconditionally validates loopback HTTP origin via `validate_loopback_base_url(base_url, label="Media worker")` (`UrlPolicyError` propagates fail-closed!), validates finite non-bool `timeout_seconds > 0`, issues `GET {origin}/health` (`follow_redirects=False`), returns `resp.status_code == 200`, never raises on `httpx.HTTPError`/`OSError`/`TimeoutError`.
  - Move `build_enriching_renderer_from_cli` out of `_enriching_renderer_adapter.py` (dropping it from `639` -> `~560` logical LOC, clearing both `700` gates!) into `studio_media_enricher.py` (re-exported in `_enriching_renderer_adapter.py` for zero breakage), paired with pure `resolve_keyframes_flag(args) -> Literal["auto", "on", "off"]` (missing `keyframes` attr falls back to `"on" if enable_keyframes else "off"`; `--enable-keyframes` + `--keyframes off` raises `StudioError`; `--enable-keyframes` overrides `"auto"` to `"on"`).
  - Resolution in `build_enriching_renderer_from_cli`:
    - `"off"` -> `enable_kf = False`.
    - `"auto"` -> if `dry_run` or `not profile.image_endpoint.zero_cost_local` (never auto-probe/enable paid `hf_inference_v1`): `enable_kf = False`; else probe `probe_media_worker_health(target_url, timeout_seconds=1.5)` (`UrlPolicyError` propagates on non-loopback `--media-worker-url`!), setting `enable_kf = True` on `True` or logging one INFO line (`"Media worker unreachable at %s; --keyframes=auto falling back to procedural visuals."`) and `enable_kf = False`.
    - `"on"` -> `enable_kf = True`; if `not dry_run` and `profile.image_endpoint.zero_cost_local` and not `probe_media_worker_health(target_url, timeout_seconds=1.5)`: raise `StudioError`.
    - Return `inner` unchanged **only** when `not (enable_kf or enable_br or enable_sfx)` so explicit `--enable-sfx` / `--enable-broll` still run if `--keyframes auto` falls back!

### Pillar C — PR #50 Retention & Kinetic Polish
- **C1 (Tighter 9:16 Shorts Opening Hook):** Update `src/adapters/agents/blueprint_architect/prompt.md` (`b1_intro_hook`: `4.5–6.5s`, `<= 18` spoken words across `1–2` short `string_keys` on `9:16` Shorts; `6–9s` on `16:9`) and `src/adapters/agents/locale_translator/prompt.md` (`<= 18` spoken words on `9:16` Shorts `b1_intro_hook`). Add deterministic unit test asserting both prompt budgets and a `9:16` blueprint/pack fixture respecting `<= 18` words (prompt-level guidance, preserving existing `_INTRO_HOOK_MAX_CHARS = 300` schema contract).
- **C2 (Ghost Placeholders on Progressive Reveals):** Add pure `isGhostSlot(idx, activeIdx, opacity)` and `resolveGhostSlotStyle(palette, isDark)` in `lucidia_remotion_kit/src/kit/motionPresets.ts`, plus internal `<GhostCardSkeleton />` in `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx` (`ts_files == 16`, `kit/index.ts` untouched, `REMOTION_KIT_EXPORTS == 16`). In `FlowDiagram.tsx` and `components.tsx` (`FeatureGrid`), unrevealed slots (`isGhost`) omit all spoiler text/icons/`CornerBrackets`, keep matching `minHeight` (zero layout shift), render `data-slot-state="ghost"`, `aria-hidden="true"`, `opacity: 0.22`, `1.5px dashed` border, faint neutral surface fill, and `<GhostCardSkeleton />`. On `FlowDiagram` connectors to ghost nodes, toggle `strokeDasharray="4 4"` on the background guide `<line>` (preserving `strokeDasharray="1"` on animated draw `<path>` and locked `rotate(90deg)` chevrons) with `opacity: 0.2`. Extend `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs` to assert `kitFiles.length === 16`, frame `0` ghost slots + absent spoiler text + dashed guide stroke vs late-frame full active rendering, plus RTL & empty `cueFrames` controls.
- **C3 (Choreography Anti-Monotony + Mask Fix):** Fix `src/adapters/agents/remotion_coder/motion_audit.py:440` to check `mask[body_start + cm.start()]` and filter against `_VALID_MOTION_PROPS[cp]` so string/comment literals (`code={'choreography="packet_pulse_flow"'}`) cannot spoof `distinct_choreographies`. In `motion_lint.py`, require `audit.distinct_choreographies >= 1` on `>= 3`-beat scenes (`<= 2`-beat exempt) naming valid presets (`packet_pulse_flow`, `focus_dimming_spotlight`, `staggered_spring_cascade`, `clip_path_mask_reveal`, `luminous_bracket_lock_on`). Update `remotion_coder/prompt.md` and `references/motion_patterns.md`.

## Alternatives Considered

1. **Duplicating `agy` subprocess/tempdir/decoding inside `agy_triage_transport.py`:** Rejected — delegating through `call_agy_cli_chat()` halves LOC (`~110` logical LOC) and guarantees identical IPI, schema, token redaction, and POSIX process-group reaping across Context A and Context B.
2. **Keeping `build_enriching_renderer_from_cli` inside `_enriching_renderer_adapter.py`:** Rejected — `_enriching_renderer_adapter.py` is already at `639/700` logical LOC (`740` in `hb arch-check`); moving CLI wiring into `studio_media_enricher.py` eliminates a circular lazy import and brings `_enriching_renderer_adapter.py` under `700` on both checkers.
3. **Adding `REMOTION_EDITORIAL` to `VisualStyle` StrEnum:** Rejected — defaulting CLI `--style` to `REMOTION_MOTION` while accepting `REMOTION_EDITORIAL` as an alias in `resolve_visual_style()` avoids schema churn across 30+ tests.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Slice 1 | Context A `agy` Triage & Resolver | `src/adapters/agent_runtime/_agy_cli_chat.py`, `src/adapters/ollama_transport.py`, `src/adapters/agy_triage_transport.py`, `lucidia_tool.py`, `src/adapters/test_agy_triage_transport.py`, `src/application/test_pipelines.py` | `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/application/test_pipelines.py` | 280 |
| Slice 2a | Studio `$0` Profile & Style Defaults | `lucidia_tool.py`, `src/adapters/studio_cli_runner.py`, `src/adapters/episode_orchestrator.py`, `src/adapters/studio_model_bench.py`, `src/adapters/test_studio_adapters.py`, `src/adapters/test_remotion_renderer.py`, `src/adapters/test_episode_orchestrator.py` | `.venv/bin/pytest -q src/adapters/test_studio_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_episode_orchestrator.py` | 180 |
| Slice 2b | Media Worker `/health` & `--keyframes auto` | `lucidia_tool.py`, `src/adapters/media_worker_http_adapter.py`, `src/adapters/studio_media_enricher.py`, `src/adapters/_enriching_renderer_adapter.py`, `src/adapters/test_studio_media_enricher.py` | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py` | 240 |
| Slice 3 | PR #50 Retention & Kinetic Polish | `src/adapters/agents/remotion_coder/motion_audit.py`, `src/adapters/agents/remotion_coder/motion_lint.py`, `src/adapters/agents/remotion_coder/prompt.md`, `src/adapters/agents/remotion_coder/skills/remotion-scene-coder/references/motion_patterns.md`, `src/adapters/agents/blueprint_architect/prompt.md`, `src/adapters/agents/locale_translator/prompt.md`, `lucidia_remotion_kit/src/kit/motionPresets.ts`, `lucidia_remotion_kit/src/kit/AmbientBackdrop.tsx`, `lucidia_remotion_kit/src/kit/FlowDiagram.tsx`, `lucidia_remotion_kit/src/kit/components.tsx`, `lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `src/adapters/agents/test_remotion_coder.py` | `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/studio/test_remotion_linter.py` | 220 |

## Verification Plan

- **Offline Automated Gates:** `.venv/bin/pytest -q`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py`, `npm --prefix lucidia_remotion_kit run typecheck`, `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs`, `hb arch-check --strict .`, `hb wiki --check .`, `hb verify docs/plans/scorecard.json`, `hb check .`, `hb doctor .`, plus zero-diff check on all 6 protected paths.
- **Live Colab T4 E2E Verification (`$0.00` marginal cost):**
  - **Check 1 (Context A Triage):** Run `lucidia_tool.py triage --limit 4` with zero `--llm-backend` flag; verify `agy_cli` (`gemini-4-carbon-low`), `$0.00` ledger cost, and valid persisted evaluations.
  - **Check 2 (Context B Zero-Flag Short):** Install `diffusers` and start `colab_media_worker_server` on T4 (`local_t4_v2`), run `lucidia_tool.py studio-draft <brief.json> --aspect 9:16` with zero `--profile`/`--style`/`--palette`/`--enable-keyframes` flags; verify `hybrid_agy_v1`, `REMOTION_MOTION`, `editorial_light`, `--keyframes auto` active, `b1_intro_hook <= 7.0s`, `motion_audit.json` (`distinct_camera_moves >= 2`, `distinct_atmospheres >= 2`, `distinct_choreographies >= 1`, `v2_preset_coverage_pct == 100.0`), ghost slots, single CaptionBar, `0` black/silence, `-14 LUFS`.
  - **Check 3 (Offline Fallback):** Stop worker (or closed loopback port) with `--keyframes auto`; verify clean procedural fallback with zero crash.

## Risks, Security & Rollback

- **IPI & Subprocess Safety:** `AgyJsonTransport` delegates through `call_agy_cli_chat` enforcing `--disable-slash-commands`, `--json-schema`, `<untrusted_source_content>` fences, `allow_fs_read=False`, ephemeral `TemporaryDirectory`, `_MAX_AGY_PROMPT_BYTES = 100_000` cap, token/key redaction, and POSIX-safe `killpg` reaping.
- **SSRF & Paid-API Guard:** Both `probe_ollama_health` and `probe_media_worker_health` share `validate_loopback_base_url` with `UrlPolicyError` propagating fail-closed (`follow_redirects=False`, `<= 1.5s`); `--keyframes auto` never probes or enables paid `hf_inference_v1`.
- **Hermetic Tests & LOC Caps:** Hermetic Studio wiring tests (`_block_real_sockets`) pass explicit `--keyframes off` or stub `probe_media_worker_health` so zero real sockets occur; `lucidia_tool.py <= 350` physical non-empty lines and `_enriching_renderer_adapter.py <= 700` logical LOC.
- **Rollback:** Four atomic commits (`S1`, `S2a`, `S2b`, `S3`), each `<= 400` LOC, zero DB schema changes.

## Acceptance Rubric

| ID | Criterion | Verification Command |
| --- | --- | --- |
| R1 | `AgyJsonTransport` enforces `--json-schema`, `--disable-slash-commands`, ephemeral cwd, IPI fences, `structured_output`-first (non-fallback on invalid structured keys), `_MAX_AGY_PROMPT_BYTES` cap, `rc!=0`/`status!=SUCCESS`/timeout reap/token redaction, `AGY_BIN` `X_OK` fail-closed, `probe_ollama_health` (`UrlPolicyError` on non-loopback, `302`/`500`->`False`), `resolve_triage_backend("auto")` (`agy->ollama->gemini`/fail-closed), `--dry-run-llm` zero-probe, and SQLite row `provider="agy_cli"`, `estimated_usd=0.0` | `.venv/bin/pytest -q src/adapters/test_agy_triage_transport.py src/application/test_pipelines.py` |
| R2 | Studio CLI defaults resolve `--profile auto` (`hybrid_agy_v1`/`local_ollama_gpu_v1`), `--style REMOTION_MOTION` (+ `REMOTION_EDITORIAL` alias, invalid fails closed), `--palette editorial_light`, `--keyframes auto/on/off` (healthy loopback 200 enables; unreachable logs 1 INFO & preserves `--enable-sfx`/`--enable-broll`; `hf_inference_v1` never probed; non-loopback raises `UrlPolicyError`; `--keyframes on` unreachable raises `StudioError`; `--enable-keyframes` + `--keyframes off` fails closed; `dry_run=True` zero sockets), and `--enable-broll`/`--enable-sfx`/`--burn-captions` stay OFF | `.venv/bin/pytest -q src/adapters/test_studio_media_enricher.py src/adapters/test_studio_adapters.py src/adapters/test_remotion_renderer.py src/adapters/test_episode_orchestrator.py` |
| R3 | Remotion kit passes strict TypeScript typecheck cleanly with zero errors | `npm --prefix lucidia_remotion_kit run typecheck` |
| R4 | Node SSR probe confirms `kitFiles.length === 16`, `REMOTION_KIT_EXPORTS == 16`, zero banned tokens, `FlowDiagram` & `FeatureGrid` frame-0 opaque item `0` + `data-slot-state="ghost"` slots (absent spoiler text, dashed guide connector without pulse), full active late frames, RTL & empty `cueFrames` edge cases | `node lucidia_remotion_kit/scripts/verify_pr49_kit.mjs` |
| R5 | `motion_audit.py` ignores string/comment-spoofed `choreography`, `motion_lint.py` rejects `>= 3`-beat scenes with `distinct_choreographies == 0` (`<= 2`-beat exempt) and passes `>= 1` with valid preset hints; `blueprint_architect` & `locale_translator` prompts + fixture enforce `<= 18`-word / `4.5–6.5s` `9:16` `b1_intro_hook` budget | `.venv/bin/pytest -q src/adapters/agents/test_remotion_coder.py src/studio/test_remotion_linter.py` |
| R6 | Full offline hermetic test suite (including `lucidia_tool.py <= 350` non-empty lines and `<= 700` logical LOC caps) passes with zero regressions | `.venv/bin/pytest -q` |
| R7 | Ruff lint and formatting pass cleanly across the entire repository | `.venv/bin/ruff check .` |
| R8 | Strict `mypy --strict` passes with zero errors across `src`, `lucidia_manim_kit`, and `lucidia_tool.py` | `.venv/bin/mypy --strict src lucidia_manim_kit lucidia_tool.py` |
| R9 | Architecture check passes strictly (`<= 6` suppressions, clean `_enriching_renderer_adapter.py` LOC) | `hb arch-check --strict .` |
| R10 | Living code wiki matches generated output (`hb wiki --check .`) including desktop->Colab brief handoff | `hb wiki --check .` |
