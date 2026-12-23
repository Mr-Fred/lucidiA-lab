"""Pure ADK-free Studio stage step handlers (`src.studio.graph_steps`).

Executes Stage A (blueprint, localization, Gate 2 review sheet persistence),
Stage B (audio-first TTS + Unicode ASR alignment QA), and Stage C (6-step
bounded repair loop) over JSON-safe `StudioRunState`, delegating HITL/result/
rescue helpers to `graph_hitl` and artifact snapshots to `graph_artifacts`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from src.curation import locale_policy
from src.ports import studio_port
from src.studio import (
    audio_qa,
    exceptions,
    graph_artifacts,
    graph_hitl,
    locale_pack,
    pixel_qa,
    static_guard,
)
from src.studio import graph_state as gs
from src.studio.model_routing import ModelEndpointSpec, ModelRoutingProfile, NodeRole

logger = logging.getLogger(__name__)
# Conservative per-RPC USD preflight estimate checked against StudioBudgetGuardPort.
_ESTIMATED_PAID_CALL_USD = 0.002

# Backward-compatible module-level aliases preserved for external callers and tests.
_bound_repair_feedback = graph_hitl.bound_repair_feedback
_normalize_feedback_item = graph_hitl.normalize_feedback_item
_require = graph_hitl.require_state


# Pure stage step executor operating against injected ports and JSON-safe state.
class StudioStageSteps:
    """Pure step handlers for Studio Stage A, Stage B, Stage C, and HITL state."""

    def __init__(
        self,
        *,
        routing: ModelRoutingProfile,
        script_port: studio_port.ScriptSynthesisPort,
        tts_port: studio_port.TtsPort,
        transcription_port: studio_port.AudioTranscriptionPort,
        coder_port: studio_port.SceneCoderPort,
        renderer_port: studio_port.RendererPort,
        vision_port: studio_port.VisionCriticPort,
        budget_guard: studio_port.StudioBudgetGuardPort | None = None,
        allow_soft_override: bool = False,
        promote_final: bool = False,
        artifact_store: studio_port.ArtifactStorePort | None = None,
    ) -> None:
        """Bind hexagonal ports and budget policy for Studio stage handlers.

        Args:
            routing: Role-to-endpoint `ModelRoutingProfile` with escalation rules.
            script_port: Port synthesizing blueprints and localized script packs.
            tts_port: Port synthesizing draft or final narration audio.
            transcription_port: Local ASR port producing transcripts and alignments.
            coder_port: Port generating and repairing Manim/JS scene code.
            renderer_port: Sandboxed renderer producing media and frame telemetry.
            vision_port: Zero-History Gate B visual critic port.
            budget_guard: Optional monthly USD spend guard checked before paid RPCs.
            allow_soft_override: Permit paid calls above soft stop up to hard cap.
            promote_final: When True, render `-ql` for Gate A/B then promote to `-qh`.
            artifact_store: Optional versioned `ArtifactStorePort` persisting stage outputs.
        """
        # Store injected ports and budget policy; no ADK or transport state is held here.
        self._routing, self._script_port, self._tts_port = routing, script_port, tts_port
        self._transcription_port, self._coder_port = transcription_port, coder_port
        self._renderer_port, self._vision_port = renderer_port, vision_port
        self._budget_guard, self._allow_soft_override = budget_guard, allow_soft_override
        self._promote_final, self._artifact_store = promote_final, artifact_store

    def _ep(self, role: NodeRole, run: gs.StudioRunState, attempt: int = 1) -> ModelEndpointSpec:
        """Resolve role endpoint and enforce `StudioBudgetGuardPort` when non-local.

        Args:
            role: Target `NodeRole` to resolve.
            run: Active `StudioRunState` providing `billing_month`.
            attempt: 1-based execution attempt for escalation routing.

        Returns:
            Resolved `ModelEndpointSpec`.
        """
        ep = self._routing.resolve(role, attempt=attempt)
        # Zero-cost local endpoints (Ollama, Piper, deterministic gates) skip budget checks.
        if not ep.zero_cost_local and self._budget_guard is not None:
            self._budget_guard.check_can_spend(
                run.billing_month,
                estimated_next_usd=_ESTIMATED_PAID_CALL_USD,
                allow_soft_override=self._allow_soft_override,
            )
        return ep

    async def stage_a(self, run: gs.StudioRunState) -> None:
        """Synthesize blueprint, localize French-first packs, and write Gate 2 sheets.

        Args:
            run: Mutable session-persisted `StudioRunState`.
        """
        # Synthesize storyboard blueprint and localized packs, surfacing agent clarifications.
        notes = tuple(run.human_notes)
        ordered = gs.order_locales_french_first(run.brief.target_locales)
        packs: dict[str, locale_pack.LocalizedScriptPack] = {}
        try:
            bp = await self._script_port.synthesize_blueprint(
                run.brief,
                run.visual_style,
                run.aspect_profile,
                self._ep(NodeRole.BLUEPRINT_ARCHITECT, run),
                human_notes=notes,
            )
            for loc in ordered:
                ep = self._ep(NodeRole.LOCALE_TRANSLATOR, run)
                fp = locale_policy.resolve_locale_font_profile(loc)
                packs[loc] = await self._script_port.localize_script(
                    run.brief, bp, fp, ep, human_notes=notes
                )
        except (exceptions.ClarificationRequestedError, exceptions.HumanEscalationError) as err:
            # Surface incomplete Stage A draft so hitl_clarify pauses before Gate 2.
            asks = err.questions if isinstance(err, exceptions.ClarificationRequestedError) else ()
            run.blueprint, run.locale_packs, run.gate2_decision = None, {}, None
            run.unclear_items = list(asks) or [str(err)]
            return
        # Persist Gate 2 review sheets atomically in French-first order once Stage A succeeds.
        paths: dict[str, str] = {}
        notes_md = gs.render_review_notes(run.revision, run.human_notes)
        reviews_dir = Path(run.reviews_dir)
        for loc, pack in packs.items():
            md = locale_pack.render_hitl_gate2_review_markdown(pack, bp) + notes_md
            paths[loc] = str(gs.write_gate2_review_sheet(reviews_dir, run.brief.brief_id, loc, md))
        # Clear stale Gate 2 decision and flag any missing localized beats or keys.
        run.blueprint, run.locale_packs, run.review_paths = bp, packs, paths
        run.gate2_decision = None
        run.unclear_items = [] if run.skip_unclear else gs.find_unclear_items(bp, packs)
        await graph_artifacts.snapshot_stage_a(self._artifact_store, run, bp, packs)

    async def stage_b(self, run: gs.StudioRunState) -> None:
        """Run Stage B audio-first TTS and Unicode Audio QA for pending locales.

        Args:
            run: Mutable session-persisted `StudioRunState`.
        """
        bp = _require(run.blueprint, "blueprint")
        pending = set(run.stage_b_pending)
        by_loc = {buf.locale: buf for buf in run.stage_c_queue}
        role = NodeRole.TTS_NARRATOR_DRAFT if run.draft_audio else NodeRole.TTS_NARRATOR_FINAL
        # Synthesize and align only locales still awaiting Stage B pass in French-first order.
        for loc, pack in run.locale_packs.items():
            # Skip locales already queued cleanly in earlier Stage B attempts.
            if loc not in pending:
                continue
            expected = gs.expected_narration(bp, pack)
            buf, reasons = gs.LocaleBuffer(locale=loc), list[str]()
            # Retry TTS + local ASR alignment up to 3 attempts before routing to rescue.
            for attempt in range(1, 4):
                buf.audio_tries = attempt
                ep = self._ep(role, run)
                try:
                    res = await self._tts_port.synthesize_narration(
                        pack, ep, output_dir=run.output_dir
                    )
                    asr = await self._transcription_port.transcribe_audio(res.audio_path, loc)
                    buf.audio_path, buf.alignment = res.audio_path, asr.alignment
                    metrics = audio_qa.score_transcript_alignment(expected, asr.transcript)
                    if metrics.passed:
                        buf.alignment = audio_qa.project_script_alignment(bp, pack, asr.alignment)
                        await graph_artifacts.snapshot_stage_b(
                            self._artifact_store, run, buf, buf.alignment
                        )
                        by_loc[loc] = buf
                        break
                    reasons.extend(metrics.reasons)
                except exceptions.StudioError as err:
                    # BudgetExceededError is not a StudioError and propagates immediately.
                    logger.warning("Stage B attempt %d failed for %s: %s", attempt, loc, err)
                    reasons.append(str(err))
            else:
                buf.repair_feedback = reasons or ["Stage B Audio QA failed."]
                run.audio_failed[loc] = buf
        # Preserve French-first pack order in Stage C queue even after partial rescue retries.
        run.stage_c_queue = [by_loc[loc] for loc in run.locale_packs if loc in by_loc]
        run.stage_b_pending = []

    async def dispatch(self, run: gs.StudioRunState) -> str:
        """Pop the next Stage C locale and route to master reuse or coding.

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"finalize"`, `"static_guard"`, or `"scene_coder"`).
        """
        # Leave terminal result empty when queued items remain; otherwise finalize.
        if not run.stage_c_queue:
            run.active = None
            return "finalize"
        active = run.stage_c_queue.pop(0)
        # Secondary locales reuse the approved master scene source with zero SceneCoder RPCs.
        active.reused_master_code = run.master_source_code is not None
        active.current_source = run.master_source_code
        active.outcome, active.exhausted = "pending", False
        run.active = active
        return "static_guard" if active.reused_master_code else "scene_coder"

    def record_failure(
        self, run: gs.StudioRunState, errs: Sequence[str], visual: bool = False
    ) -> None:
        """Record a Stage C failure and mark retry exhaustion for `stage_c_router`.

        Args:
            run: Mutable session-persisted `StudioRunState`.
            errs: Diagnostic strings appended to `active.repair_feedback`.
            visual: True when Gate B `visual_tries` bounds the retry instead of compile.
        """
        # Reused master rejections reset to SceneCoder without burning a compile/visual try.
        active = _require(run.active, "active")
        active.repair_feedback = _bound_repair_feedback(active.repair_feedback, errs)
        reused = active.reused_master_code
        active.reused_master_code = False
        active.visual_tries += int(not reused and visual)
        active.compile_tries += int(not reused and not visual)
        active.outcome = "failed"
        tries = active.visual_tries if visual else active.compile_tries
        active.exhausted = (not reused) and tries >= 3
        logger.warning(
            "Stage C %s failed for %s (compile=%d, visual=%d): %s",
            "Gate B" if visual else "compile/Gate A",
            active.locale,
            active.compile_tries,
            active.visual_tries,
            " | ".join(errs),
        )

    async def scene_coder(self, run: gs.StudioRunState) -> str:
        """Invoke `SceneCoderPort` with Attempt-3 escalation (`P2-EC-13`).

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"static_guard"` or `"failed"`).
        """
        bp = _require(run.blueprint, "blueprint")
        # Reused master rejections reset to SceneCoder without burning a compile/visual try.
        active = _require(run.active, "active")
        pack = _require(run.locale_packs.get(active.locale), "locale_pack")
        # Escalate initial scene coding at attempt >= 3 across compile or visual retries.
        tries = min(3, max(active.compile_tries, active.visual_tries) + 1)
        ep = self._ep(NodeRole.SCENE_CODER_INITIAL, run, tries)
        # Clear prior render outputs before generating replacement scene source.
        active.render_artifact, active.render_frames = None, []
        active.render_duration = active.render_raw_duration = None
        try:
            active.current_source = await self._coder_port.generate_scene_code(
                bp,
                pack,
                _require(active.alignment, "alignment"),
                ep,
                prior_source=active.current_source,
                repair_feedback=tuple(active.repair_feedback),
            )
            active.reused_master_code = False
            await graph_artifacts.snapshot_scene_coder(
                self._artifact_store,
                run,
                active,
                source=active.current_source or "",
                attempt=tries,
                status="generated",
            )
            return "static_guard"
        except exceptions.StudioError as err:
            # Capture prior-source presence before candidate_source updates active.current_source.
            had_prior = active.current_source is not None
            # Preserve candidate_source when StaticGuardError/HumanEscalationError carries a draft.
            cand = getattr(err, "candidate_source", None)
            active.current_source = cand or active.current_source
            if cand and str(cand).strip():
                await graph_artifacts.snapshot_scene_coder(
                    self._artifact_store,
                    run,
                    active,
                    source=str(cand),
                    attempt=tries,
                    status="rejected",
                )
            if isinstance(err, exceptions.HumanEscalationError):
                self.record_failure(run, (str(err), *err.attempted_fixes))
                # Only short-circuit to rescue on initial draft (no prior) or Attempt 3+.
                if (not had_prior) or tries >= 3:
                    active.exhausted = True
            else:
                self.record_failure(run, (str(err),))
            return "failed"

    async def static_guard(self, run: gs.StudioRunState) -> str:
        """Run zero-cost AST/regex static guard on candidate scene source.

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"render"` or `"failed"`).
        """
        bp = _require(run.blueprint, "blueprint")
        # Reused master rejections reset to SceneCoder without burning a compile/visual try.
        active = _require(run.active, "active")
        try:
            # Zero-cost AST/regex guard blocks dangerous code before Manim runs.
            static_guard.validate_scene_source(active.current_source or "", bp.visual_style)
            return "render"
        except exceptions.StaticGuardError as err:
            # Static guard failures never reach Renderer or VisionCritic.
            self.record_failure(run, (str(err),))
            return "failed"

    async def render(self, run: gs.StudioRunState) -> str:
        """Execute sandboxed media rendering via `RendererPort`.

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"gate_a"` or `"failed"`).
        """
        bp = _require(run.blueprint, "blueprint")
        # Reused master rejections reset to SceneCoder without burning a compile/visual try.
        active = _require(run.active, "active")
        pack = _require(run.locale_packs.get(active.locale), "locale_pack")
        try:
            rr = await self._renderer_port.render_scene(
                active.current_source or "",
                bp,
                pack,
                _require(active.alignment, "alignment"),
                _require(active.audio_path, "audio_path"),
                output_dir=run.output_dir,
                preview_quality=True if self._promote_final else None,
            )
            active.render_artifact = rr.artifact
            active.render_frames = list(rr.frame_telemetry)
            active.render_duration = rr.scene_duration_seconds
            active.render_raw_duration = rr.raw_duration_seconds
            await graph_artifacts.snapshot_render(
                self._artifact_store, run, active, rr.artifact, promote_final=self._promote_final
            )
            return "gate_a"
        except exceptions.RenderError as err:
            # Render failures route back to SceneCoder or rescue without invoking Vision.
            self.record_failure(run, (str(err),))
            return "failed"

    async def gate_a(self, run: gs.StudioRunState) -> str:
        """Evaluate deterministic Gate A pixel telemetry before Vision RPC.

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"gate_b"` or `"failed"`).
        """
        # Reused master rejections reset to SceneCoder without burning a compile/visual try.
        active = _require(run.active, "active")
        align = _require(active.alignment, "alignment")
        dur = _require(active.render_duration, "render_duration")
        try:
            rep = pixel_qa.evaluate_gate_a(
                tuple(active.render_frames),
                scene_duration_seconds=dur,
                alignment_duration_seconds=align.total_duration_seconds,
                raw_video_duration_seconds=active.render_raw_duration,
            )
            if rep.passed:
                # Snapshot the verified Gate-A-clean render so later failed retries keep it.
                active.last_clean_source = active.current_source
                active.last_clean_artifact = active.render_artifact
                active.last_clean_frames = list(active.render_frames)
                active.last_clean_duration = active.render_duration
                active.last_clean_raw_duration = active.render_raw_duration
                return "gate_b"
            self.record_failure(run, rep.violations)
            return "failed"
        except exceptions.PixelQaError as err:
            # Pixel QA failures count toward compile/render retries rather than Vision retries.
            self.record_failure(run, (str(err),))
            return "failed"

    async def gate_b(self, run: gs.StudioRunState) -> None:
        """Run Zero-History 4-arg Gate B vision critique or low-resource skip.

        Args:
            run: Mutable session-persisted `StudioRunState`.
        """
        bp = _require(run.blueprint, "blueprint")
        # Reused master rejections reset to SceneCoder without burning a compile/visual try.
        active = _require(run.active, "active")
        fp = locale_policy.resolve_locale_font_profile(active.locale)
        # Skip Vision RPC and budget check for low-resource locales lacking QA coverage.
        if not fp.visual_qa_supported:
            active.needs_spot_check = True
        else:
            art = _require(active.render_artifact, "render_artifact")
            ep = self._ep(NodeRole.VISION_CRITIC_GATE_B, run)
            cs = art.contact_sheet_path or ""
            try:
                # Strict 4-arg Zero-History call isolates critic from scene source and history.
                verdict = await self._vision_port.critique_contact_sheet(cs, bp, fp, ep)
            except exceptions.StudioError as err:
                # Vision RPC failures count against Gate B visual_tries up to 3 attempts.
                self.record_failure(run, (str(err),), visual=True)
                return
            if verdict.verdict != "APPROVE":
                # Feed only visual issues and suggested fixes back to SceneCoder.
                self.record_failure(run, [*verdict.issues, *verdict.suggested_fixes], visual=True)
                return
        await self._promote_and_approve(run, active)

    async def _promote_and_approve(self, run: gs.StudioRunState, active: gs.LocaleBuffer) -> bool:
        """Promote `-ql` preview to final `-qh` when enabled and persist `APPROVED` result."""
        bp = _require(run.blueprint, "blueprint")
        if self._promote_final:
            pack = _require(run.locale_packs.get(active.locale), "locale_pack")
            try:
                promoted = await self._renderer_port.render_scene(
                    active.current_source or "",
                    bp,
                    pack,
                    _require(active.alignment, "alignment"),
                    _require(active.audio_path, "audio_path"),
                    output_dir=run.output_dir,
                    preview_quality=False,
                )
            except exceptions.RenderError as err:
                # Preserve an already Gate-A/B-verified -ql artifact if final -qh promotion fails.
                if active.render_artifact is not None:
                    logger.warning(
                        "Stage C -qh promotion failed for %s (%s); "
                        "approving verified -ql artifact.",
                        active.locale,
                        err,
                    )
                    await graph_artifacts.snapshot_promoted(
                        self._artifact_store,
                        run,
                        active,
                        mp4_path=active.render_artifact.final_mp4_path,
                        quality="ql_fallback",
                    )
                else:
                    self.record_failure(run, (str(err),))
                    return False
            else:
                active.render_artifact = promoted.artifact
                active.render_frames = list(promoted.frame_telemetry)
                active.render_duration = promoted.scene_duration_seconds
                active.render_raw_duration = promoted.raw_duration_seconds
                await graph_artifacts.snapshot_promoted(
                    self._artifact_store,
                    run,
                    active,
                    mp4_path=promoted.artifact.final_mp4_path,
                    quality="qh",
                )
        # Persist approved locale outcome and capture first approved scene as master template.
        run.locale_results[active.locale] = active.to_result("APPROVED")
        if run.master_source_code is None:
            run.master_source_code = active.current_source
        active.outcome = "approved"
        return True

    def interrupt_spec(
        self, run: gs.StudioRunState, kind: gs.HitlKind
    ) -> tuple[str, str, dict[str, Any]]:
        """Build deterministic `(interrupt_id, message, payload)` for a HITL node.

        Args:
            run: Mutable session-persisted `StudioRunState`.
            kind: HITL interrupt kind (`"clarification"`, `"gate2"`, or `"rescue"`).

        Returns:
            Tuple of `(interrupt_id, message, json_safe_payload)`.
        """
        return graph_hitl.build_interrupt_spec(run, kind)

    def apply_hitl_response(
        self, run: gs.StudioRunState, kind: gs.HitlKind, raw: Mapping[str, Any]
    ) -> None:
        """Validate and apply a human response returned in `ctx.resume_inputs`.

        Args:
            run: Mutable session-persisted `StudioRunState`.
            kind: HITL interrupt kind (`"clarification"`, `"gate2"`, or `"rescue"`).
            raw: Raw response dictionary supplied by ADK `ctx.resume_inputs`.

        Raises:
            StudioError: If payload validation against `HITL_RESPONSE_MODELS` fails.
        """
        graph_hitl.apply_hitl_response(run, kind, raw)

    def build_result(
        self,
        run: gs.StudioRunState,
        status: gs.StudioGraphStatus,
        pending: gs.PendingHitlInterrupt | None = None,
    ) -> gs.StudioGraphResult:
        """Construct an immutable `StudioGraphResult` preserving French-first locale order.

        Args:
            run: Current `StudioRunState`.
            status: Result `StudioGraphStatus`.
            pending: Optional active `PendingHitlInterrupt` for `AWAITING_*` pauses.

        Returns:
            Validated frozen `StudioGraphResult`.
        """
        return graph_hitl.build_graph_result(run, status, pending)

    async def finalize(self, run: gs.StudioRunState) -> None:
        """Assemble the terminal `StudioGraphResult` inside `run.result`.

        Args:
            run: Mutable session-persisted `StudioRunState`.
        """
        graph_hitl.finalize_run_state(run)

    async def route_rescue(self, run: gs.StudioRunState) -> str:
        """Apply human rescue decision and return the next Stage B/C route.

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"stage_b"`, `"approve"`, `"retry"`, or `"abort"`).
        """
        return await graph_hitl.resolve_rescue_route(run, promote_cb=self._promote_and_approve)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["StudioStageSteps"]
