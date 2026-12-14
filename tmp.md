You are working directly in `Mr-Fred/lucidiA-lab` to implement **Phase 2 — PR #6b** (`feat/phase2-adk-graph`) targeting `main` (`6351669`).

### Step 0 — Fresh Branch & Safe Dependency Setup (`google-adk>=2.0,<3.0`)
```bash
git checkout main
git pull --ff-only origin main
git checkout -b feat/phase2-adk-graph
```
- Update `pyproject.toml`:
  1. Widen `google-genai` from `>=1.0,<2.0` to `>=1.0,<4.0` (required by `google-adk>=2.0,<3.0`, which depends on `google-genai>=2.34,<4.0`) and ensure `pydantic>=2.12,<3.0` compatibility.
  2. Add optional extra `studio = ["google-adk>=2.0,<3.0"]` under `[project.optional-dependencies]`, and include `"google-adk>=2.0,<3.0"` in `dev = [...]` so `.github/workflows/ci.yml` (`pip install -e ".[dev]"`) tests real ADK 2.0 graph wiring automatically while keeping `pip install -e .` lightweight for Context A.
- Reinstall `pip install -e ".[dev]"` and verify existing Phase 1 + PR #6a tests still pass (`pytest -q`).
- **Inspect the actual installed `google.adk` 2.x public API first** (e.g., `python -c "import google.adk, inspect; ..."`) before writing `src/studio/graph.py` so every ADK 2.0 import and Graph/Workflow class matches the real installed SDK with zero guessed paths and full `mypy --strict` compliance.

### Non-Negotiable Architecture, Quarantine & Compliance Rules (`P2-G0`, `P2-G1`, `P2-G3`, `P2-G4`)
- **Zero-Touch Firewall:** Do **NOT** modify any file in `src/curation/` or `src/adapters/gemini_triage_adapter.py` / `ollama_transport.py`.
- **Strict ADK 2.0 Quarantine (`P2-G1`):** `google.adk` imports are allowed **EXCLUSIVELY** inside `src/studio/graph.py` — ZERO `google.adk` imports anywhere else in `src/`.
- **Zero Adapter Imports in `src/studio/`:** `src/studio/graph.py` and `src/studio/graph_state.py` must import **ZERO** concrete adapters from `src.adapters.*` (all I/O goes strictly through `src/ports/studio_port.py` Protocols).
- **Zero Hardcoded Model Literals in `src/studio/graph.py`:** Every LLM/TTS/Vision step MUST resolve its endpoint dynamically from `ModelRoutingProfile.resolve(role, attempt=N)` (never hardcode `"gemini-..."`, `"gemma4..."`, `"fr_FR-siwis..."`, etc. in `graph.py`).
- **Compliance (`verify_compliance.py`):** Every non-test `.py` file **`<= 350` logical lines**, **`>= 5%` `#` inline comments**, Google-style docstrings (`Args:`/`Returns:`/`Raises:` on every function, method, nested helper, and `test_*`), explicit `-> None` on `__init__`, lazy `%s` logging, zero bare `except:`, and `asyncio.run(...)` only (zero `@pytest.mark.asyncio`).

---

### Step 1 — Budget Guard Port & Pure ADK-Free Graph State (`src/ports/studio_port.py`, `src/studio/graph_state.py`)

1. **Extend `src/ports/studio_port.py` (pure Protocol only):**
   - Add `@runtime_checkable class StudioBudgetGuardPort(Protocol)` with:
     `def check_can_spend(self, billing_month: str, *, estimated_next_usd: float = 0.0, allow_soft_override: bool = False) -> float: ...`
     (structurally matching `MonthlyBudgetGuard` without importing `src.adapters`!).
   - Export `StudioBudgetGuardPort` in `__all__`.

2. **Create `src/studio/graph_state.py` (100% pure — ZERO `google.adk` imports!):**
   - Keeps `src/studio/graph.py` comfortably under `350` logical lines.
   - Define strict immutable Pydantic v2 models (`ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)`):
     - `StudioRunStatus(StrEnum)`: `AWAITING_HITL_GATE2`, `COMPLETED`, `HITL_GATE2_RESCUE`.
     - `LocaleSceneResult`: `locale`, `status: Literal["APPROVED", "HITL_GATE2_RESCUE"]`, `artifact: SceneArtifact | None`, `audio_path: str | None`, `alignment: AlignmentTrack | None`, `compile_tries: int`, `visual_tries: int`, `audio_tries: int`, `reused_master_code: bool`, `needs_human_visual_spot_check: bool`, `rescue_reasons: tuple[str, ...] = ()`.
     - `StudioGraphCheckpoint`: `brief_id`, `visual_style: VisualStyle`, `aspect_profile: AspectProfile`, `profile_id: str`, `blueprint: SceneBlueprint`, `locale_packs: dict[str, LocalizedScriptPack]`, `review_paths: dict[str, str]`, `gate2_approved: bool = False`.
     - `StudioRunResult`: `status: StudioRunStatus`, `checkpoint: StudioGraphCheckpoint`, `locale_results: dict[str, LocaleSceneResult]`, `review_paths: dict[str, str]`.
   - Include a pure helper `order_locales_french_first(target_locales: Sequence[str]) -> tuple[str, ...]` that canonicalizes BCP-47 tags via `validate_bcp47_locale`, deduplicates preserving order, and moves `fr-FR` (or the first `fr-*` locale if present) to index `0` (`fr-FR`-first fan-out!).
   - Include a safe atomic file helper `write_gate2_review_sheet(reviews_dir: Path, brief_id: str, locale: str, markdown: str) -> Path` enforcing slug safety + `out_path.resolve().is_relative_to(reviews_dir.resolve())` (blocking path traversal) + `NamedTemporaryFile` + `os.replace`.

Commit Step 1 cleanly.

---

### Step 2 — ADK 2.0 Graph Macro-Orchestrator (`src/studio/graph.py` ONLY)

Implement `StudioGraphOrchestrator` (and ADK 2.0 graph builder `build_studio_workflow(...)`) inside `src/studio/graph.py` using the real installed `google-adk` 2.x graph/workflow API, injecting:
- `routing: ModelRoutingProfile`
- `script_port: ScriptSynthesisPort`
- `tts_port: TtsPort`
- `transcription_port: AudioTranscriptionPort`
- `coder_port: SceneCoderPort`
- `renderer_port: RendererPort`
- `vision_port: VisionCriticPort`
- `budget_guard: StudioBudgetGuardPort | None = None`
- `billing_month_fn: Callable[[], str] | None = None`
- `allow_soft_override: bool = False`

Enforce EVERY invariant below deterministically:
1. **Per-Role Paid Budget Guard (`P2-EC-10`):**
   - Before EVERY non-local call (`not endpoint.zero_cost_local`), if `budget_guard is not None`, invoke `budget_guard.check_can_spend(month, estimated_next_usd=..., allow_soft_override=self._allow_soft_override)` BEFORE invoking the port (`rpc_calls == 0` when blocked with `BudgetExceededError`!).
   - When `endpoint.zero_cost_local` is `True` (e.g., local Ollama `gemma4` or Piper TTS), skip `budget_guard` so paid caps never block `USD 0.00` local inference.
2. **Stage A — Blueprint + Localized Script Packs + HITL Gate 2 Pause/Resume (`P2-EC-11`):**
   - If `checkpoint is None`:
     - Resolve `NodeRole.BLUEPRINT_ARCHITECT` -> budget check -> `script_port.synthesize_blueprint(...)`.
     - For each ordered locale (`order_locales_french_first(brief.target_locales)`): resolve `NodeRole.LOCALE_TRANSLATOR` -> budget check -> `script_port.localize_script(...)`, then write `reviews_dir / f"{brief.brief_id}_{locale}_review.md"` atomically via `render_hitl_gate2_review_markdown`.
     - Build `StudioGraphCheckpoint(..., gate2_approved=gate2_approved)`.
   - If `not gate2_approved` (and `checkpoint.gate2_approved` is `False`):
     - **PAUSE immediately** and return `StudioRunResult(status=StudioRunStatus.AWAITING_HITL_GATE2, checkpoint=checkpoint, locale_results={}, review_paths=...)` with **ZERO** TTS, scene coding, rendering, or Vision RPC calls!
   - On **resume** (`checkpoint` passed with `gate2_approved=True`):
     - Skip blueprint/localization completely (`0` additional `ScriptSynthesisPort` calls!) and proceed directly to Stage B & Stage C!
3. **Stage B — Audio-First TTS + Unicode Audio QA Retry Loop (`<= 3` tries):**
   - For each locale: resolve `NodeRole.TTS_NARRATOR_FINAL` (or `TTS_NARRATOR_DRAFT` if `draft_audio=True`), run `tts_port.synthesize_narration(...)` -> `transcription_port.transcribe_audio(...)` -> `score_transcript_alignment(expected_narration, transcription.transcript)`.
   - Retry up to `3` times if `not metrics.passed`; if still failing after `3` attempts, mark locale `HITL_GATE2_RESCUE` (zero wasted render/vision calls for broken audio).
4. **Stage C — 6-Node `SceneCoderNode` Repair Loop (`compile_tries <= 3`, `visual_tries <= 3`, `P2-EC-07`, `P2-EC-08`, `P2-EC-13`) & `fr-FR`-First Zero-LLM Fan-Out (`P2-EC-09`):**
   - **Primary Locale First (`fr-FR` if present):**
     - Node 1 (`SceneCoderNode`): Resolve `routing.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=min(3, compile_tries + 1))` (and escalate at `attempt=3` on Attempt 3 so `P2-EC-13` Attempt-3 escalation triggers deterministically!). Budget check -> `coder_port.generate_scene_code(...)`.
     - Node 2 (`StaticGuardNode`, `0` tokens): `validate_scene_source(code, blueprint.visual_style)`. On `StaticGuardError`, record feedback and increment `compile_tries` (retry if `< 3`; else `HITL_GATE2_RESCUE` with **`0` Vision RPCs**).
     - Node 3 (`SandboxedRenderNode`): `renderer_port.render_scene(...)`. On `RenderError`, record feedback and increment `compile_tries` (`< 3` retry; else `HITL_GATE2_RESCUE` with **`0` Vision RPCs**).
     - Node 4 (`PixelEdgeQaNode` — Gate A, `0` tokens): `evaluate_gate_a(render.frame_telemetry, scene_duration_seconds=render.scene_duration_seconds, alignment_duration_seconds=alignment.total_duration_seconds)`. On `not report.passed`, record `report.violations` and increment `compile_tries` (`< 3` retry; else `HITL_GATE2_RESCUE` with **`0` Vision RPCs**).
     - Node 5 (`ZeroHistoryVisionCriticNode` — Gate B):
       - If `not font_profile.visual_qa_supported`: skip Vision RPC, set `needs_human_visual_spot_check=True`, and promote artifact cleanly!
       - Otherwise resolve `NodeRole.VISION_CRITIC_GATE_B`, budget check if paid, call `vision_port.critique_contact_sheet(contact_sheet_path, blueprint, font_profile, endpoint)` (STRICT 4-arg Zero-History call — zero coder source/history!).
       - On `APPROVE`: promote to `APPROVED`!
       - On `REVISE`: increment `visual_tries`; if `< 3`, feed `verdict.issues + verdict.suggested_fixes` back to Node 1; if `visual_tries >= 3`, route to `HITL_GATE2_RESCUE`!
   - **Zero-LLM Multi-Locale Fan-Out (`P2-EC-09`):**
     - Once primary locale produces `master_source_code`, for every secondary locale:
       - First attempt renders `master_source_code` directly (`reused_master_code=True`, **`0` `SceneCoderPort` calls!**) -> `StaticGuardNode` -> `RendererPort` -> `Gate A` (+ Gate B if `visual_qa_supported`).
       - **ONLY** if that secondary locale fails Gate A or Gate B (e.g., RTL `ar-MA` margin clip) does it invoke `SceneCoderPort` for a locale-specific override (`reused_master_code=False`, bounded by `compile_tries <= 3`, `visual_tries <= 3`)!
   - Overall `StudioRunResult.status` is `COMPLETED` if all locales are `APPROVED`, else `HITL_GATE2_RESCUE`.

Update `src/studio/__init__.py` exports cleanly. Commit Step 2 cleanly.

---

### Step 3 — Hermetic Graph Tests (`src/studio/test_studio_graph.py`) & Docs Sync

1. **Create `src/studio/test_studio_graph.py` (`asyncio.run(...)` only, `< 2s`, `0` real sockets, full Google-style docstrings):**
   - **`test_adk_quarantine_and_zero_hardcoded_models`**: AST-scan ALL `.py` files under `src/` asserting `google.adk` is imported **ONLY** in `src/studio/graph.py` (`P2-G1`), zero `src.adapters` imports exist in `src/studio/`, and zero hardcoded model names (`gemini-`, `gemma4`, `fr_FR-siwis`) appear as literals in `src/studio/graph.py`.
   - **`test_p2_ec07_bounded_compile_ast_gate_a_retry_cap_zero_vision`**: Script 3 consecutive static-guard/render/Gate A failures -> assert `coder_port.call_count == 3`, `vision_port.call_count == 0`, status == `HITL_GATE2_RESCUE`.
   - **`test_p2_ec08_zero_history_gate_b_isolation_and_visual_retry_cap`**: Script 3 consecutive `REVISE` verdicts -> assert `vision_port.call_count == 3`, inspect every `VisionCriticCall` to confirm ONLY `(contact_sheet_path, blueprint, font_profile, endpoint)` exist (zero source code/coder history), and assert final status == `HITL_GATE2_RESCUE`.
   - **`test_p2_ec09_french_first_zero_llm_fanout_and_rtl_override`**: Run brief with `target_locales=["en-US", "fr-FR", "pt-BR", "ar-MA"]`:
     - Verify `fr-FR` runs FIRST!
     - Verify `en-US` and `pt-BR` reuse `fr-FR`'s approved code with **`0` additional `SceneCoderPort` calls** (`reused_master_code is True`).
     - Script a Gate A border-clip failure ONLY on `ar-MA` -> verify `SceneCoderPort` is invoked ONLY for `ar-MA` (total `coder_port.call_count == 2`: 1 for `fr-FR` + 1 override for `ar-MA`), and `ar-MA` (`visual_qa_supported == False`) sets `needs_human_visual_spot_check is True` with `0` Vision RPCs!
   - **`test_p2_ec10_budget_guard_blocks_paid_edges_but_allows_zero_cost_local`**:
     - Seed `MonthlyBudgetGuard` at `USD 25.00` (soft stop): under `cloud_gemini_v1`, assert `BudgetExceededError` raises BEFORE `ScriptSynthesisPort` / `SceneCoderPort` / `VisionCriticPort` (`rpc_calls == 0`).
     - Under `local_ollama_gpu_v1` (all `zero_cost_local=True`), assert the exact same `USD 25.00`-exceeded guard does **NOT** block local execution!
   - **`test_p2_ec11_hitl_gate2_pause_export_and_resume`**:
     - Run with `gate2_approved=False`: assert status == `AWAITING_HITL_GATE2`, review Markdown files exist on disk under `tmp_path / "reviews"`, and `tts_port.call_count == 0`, `coder_port.call_count == 0`, `renderer_port.call_count == 0`, `vision_port.call_count == 0`.
     - Resume passing `checkpoint=res.checkpoint, gate2_approved=True`: assert `script_port.call_count` did NOT increase (`0` duplicate synthesis calls!) and all locales finish `COMPLETED`.
     - Also assert path-traversal `brief_id` (`"../escape"`) raises `ValueError` fail-closed.
   - **`test_p2_ec13_hybrid_profile_attempt3_escalation_and_cross_family_critic`**:
     - Run under `hybrid_ultra_v1` scripting 2 Gate A failures then pass on Attempt 3: assert `coder_port.calls[0].endpoint.model_name == "gemma4:26b"`, `coder_port.calls[1].endpoint.model_name == "gemma4:26b"`, **`coder_port.calls[2].endpoint.model_name == "gemini-3.8-flash"`** (Attempt-3 escalation!), and `vision_port.calls[0].endpoint.model_name == "gemini-3.8-flash"` (cross-family critic!).

2. **Docs Sync:**
   - Create `docs/designs/0005-phase2-adk-graph.md` documenting `StudioGraphOrchestrator`, ADK 2.0 quarantine, checkpoint/resume, and `P2-EC-07`–`P2-EC-11`.
   - Update `docs/ARCHITECTURE.md` §5.4 (`P2-EC-07`–`P2-EC-11` now implemented) and harmonize the 3-Plane numbering in `.agents/PROJECT_STRUCTURE.md` (Plane 1 = Context A plain Python + pure core, Plane 2 = ADK 2.0 Graph `src/studio/graph.py`, Plane 3 = Optional AGY SDK plug-in).

---

### Step 4 — Verify ALL 4 Quality Gates, Push Directly & Open PR #7
Run every check and confirm exit `0`:
```bash
git status --short
pytest -q
ruff check .
ruff format --check .
mypy src lucidia_tool.py
```
Commit Step 3, push `feat/phase2-adk-graph` directly to `origin` (`Mr-Fred/lucidiA-lab`), open PR #7 into `main` (GitHub Actions CI will run automatically), and report the PR URL, installed `google-adk` version, `git diff --stat origin/main..HEAD`, and total `pytest` count.
