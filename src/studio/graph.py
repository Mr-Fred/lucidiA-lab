"""ADK 2.0 Workflow graph macro-orchestrator for Phase 2 Studio (`src.studio.graph`).

Quarantines all `google.adk` graph/runner primitives inside a single module
while orchestrating Stage A (blueprint, localization, HITL Gate 2), Stage B
(audio-first TTS and Unicode QA), and Stage C (6-node bounded repair loop).
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from google.adk.agents import Context
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import START, Edge, Node, Workflow

from src.curation import content_models, locale_policy, synthesis_brief
from src.ports import studio_port
from src.studio import audio_qa, exceptions, locale_pack, models, pixel_qa, static_guard
from src.studio import graph_state as gs
from src.studio.model_routing import ModelEndpointSpec, ModelRoutingProfile, NodeRole

logger = logging.getLogger(__name__)
# Conservative per-RPC USD preflight estimate checked against StudioBudgetGuardPort.
_ESTIMATED_PAID_CALL_USD = 0.002


# Fail-closed unwrapper replacing repetitive None guards across workflow steps.
def _require[T](value: T | None, label: str) -> T:
    """Return `value` when non-None, otherwise raise `StudioError`.

    Args:
        value: Optional value required by a workflow step.
        label: Human-readable field label for diagnostics.

    Returns:
        Non-None value of type `T`.

    Raises:
        StudioError: If `value` is `None`.
    """
    if value is None:
        raise exceptions.StudioError(f"Graph run state is missing {label}.")
    return value


# Mutable per-locale buffer carried across Stage B Audio QA and Stage C repair loop.
@dataclass
class _ActiveLocaleState:
    """Mutable working state for a single locale across Stage B and Stage C."""

    pack: locale_pack.LocalizedScriptPack
    audio_path: str | None = None
    alignment: models.AlignmentTrack | None = None
    current_source: str | None = None
    repair_feedback: list[str] = field(default_factory=list)
    reused_master_code: bool = False
    needs_spot_check: bool = False
    compile_tries: int = 0
    visual_tries: int = 0
    audio_tries: int = 0
    render_result: studio_port.RenderResult | None = None

    def to_result(self, status: Literal["APPROVED", "HITL_GATE2_RESCUE"]) -> gs.LocaleSceneResult:
        """Freeze this buffer into an immutable `LocaleSceneResult`.

        Args:
            status: Final outcome status (`APPROVED` or `HITL_GATE2_RESCUE`).

        Returns:
            Validated frozen `LocaleSceneResult` for `self.pack.locale`.
        """
        return gs.LocaleSceneResult(
            locale=self.pack.locale,
            status=status,
            artifact=self.render_result.artifact if self.render_result is not None else None,
            audio_path=self.audio_path,
            alignment=self.alignment,
            compile_tries=self.compile_tries,
            visual_tries=self.visual_tries,
            audio_tries=self.audio_tries,
            reused_master_code=self.reused_master_code,
            needs_human_visual_spot_check=self.needs_spot_check,
            rescue_reasons=() if status == "APPROVED" else tuple(self.repair_feedback),
        )


# Shared per-run mutable state passed by reference across cloned ADK workflow nodes.
@dataclass
class _GraphRunState:
    """Mutable execution context shared across ADK nodes for one macro-run."""

    brief: synthesis_brief.SynthesisBrief | None = None
    reviews_dir: Path | None = None
    visual_style: models.VisualStyle = models.VisualStyle.MANIM_TECHNICAL
    aspect_profile: models.AspectProfile = models.AspectProfile.LANDSCAPE_16X9
    gate2_approved: bool = False
    checkpoint: gs.StudioGraphCheckpoint | None = None
    draft_audio: bool = False
    output_dir: str | None = None
    billing_month: str = ""
    stage_c_queue: deque[_ActiveLocaleState] = field(default_factory=deque)
    locale_results: dict[str, gs.LocaleSceneResult] = field(default_factory=dict)
    master_source_code: str | None = None
    active: _ActiveLocaleState | None = None
    final_result: gs.StudioRunResult | None = None


type _StepFn = Callable[[Context, _GraphRunState], Awaitable[Any]]


# Declarative ADK `Node` binding a workflow step handler and shared run state.
class _StudioStepNode(Node):
    """ADK `Node` executing a bound orchestrator step against shared `_GraphRunState`."""

    step_fn: _StepFn
    state: _GraphRunState
    emit_output: bool = False

    async def run_node_impl(self, *, ctx: Context, node_input: Any) -> AsyncGenerator[Any, None]:
        """Execute the bound step handler and yield terminal output when configured.

        Args:
            ctx: ADK node execution `Context`.
            node_input: Unused workflow trigger payload.

        Yields:
            `StudioRunResult` when `emit_output` is True, otherwise `None`.
        """
        del node_input
        # Always await step execution; only FinalizeNode yields non-None terminal output.
        res = await self.step_fn(ctx, self.state)
        yield res if self.emit_output else None


# ADK 2.0 macro-orchestrator driving Stage A, Stage B, and Stage C via Workflow & Runner.
class StudioGraphOrchestrator:
    """ADK 2.0 Workflow orchestrator coordinating Studio Stages A, B, and C."""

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
        billing_month_fn: Callable[[], str] | None = None,
        allow_soft_override: bool = False,
    ) -> None:
        """Initialize the ADK 2.0 Studio orchestrator with hexagonal ports.

        Args:
            routing: Role-to-endpoint `ModelRoutingProfile` with escalation rules.
            script_port: Port synthesizing blueprints and localized script packs.
            tts_port: Port synthesizing draft or final narration audio.
            transcription_port: Local ASR port producing transcripts and alignments.
            coder_port: Port generating and repairing Manim/JS scene code.
            renderer_port: Sandboxed renderer producing media and frame telemetry.
            vision_port: Zero-History Gate B visual critic port.
            budget_guard: Optional monthly USD spend guard checked before paid RPCs.
            billing_month_fn: Optional callable returning `YYYY-MM` billing period.
            allow_soft_override: Permit paid calls above soft stop up to hard cap.
        """
        # Store injected ports and budget/billing configuration on the orchestrator instance.
        self._routing, self._script_port, self._tts_port = routing, script_port, tts_port
        self._transcription_port, self._coder_port = transcription_port, coder_port
        self._renderer_port, self._vision_port = renderer_port, vision_port
        self._budget_guard, self._allow_soft_override = budget_guard, allow_soft_override
        self._billing_month_fn = billing_month_fn or (lambda: datetime.now(UTC).strftime("%Y-%m"))

    async def run(
        self,
        *,
        brief: synthesis_brief.SynthesisBrief,
        reviews_dir: Path,
        visual_style: models.VisualStyle = models.VisualStyle.MANIM_TECHNICAL,
        aspect_profile: models.AspectProfile | None = None,
        gate2_approved: bool = False,
        checkpoint: gs.StudioGraphCheckpoint | None = None,
        draft_audio: bool = False,
        output_dir: str | None = None,
        billing_month: str | None = None,
    ) -> gs.StudioRunResult:
        """Execute the Studio ADK 2.0 workflow for a curated `SynthesisBrief`.

        Args:
            brief: Immutable Context A -> Context B `SynthesisBrief` v1 handoff.
            reviews_dir: Directory where Gate 2 Markdown review sheets are written.
            visual_style: Clean-room visual rendering engine for the scene.
            aspect_profile: Optional override (`16:9` or `9:16`); defaults from brief format.
            gate2_approved: Whether human HITL Gate 2 sign-off is granted.
            checkpoint: Optional Stage A checkpoint used to resume past Gate 2.
            draft_audio: When True, use `TTS_NARRATOR_DRAFT` instead of final TTS.
            output_dir: Optional directory prefix forwarded to TTS and Renderer ports.
            billing_month: Optional `YYYY-MM` billing period overriding `billing_month_fn`.

        Returns:
            Immutable `StudioRunResult` summarizing Gate 2 pause, completion, or rescue.

        Raises:
            StudioError: If a resume checkpoint mismatches `brief` or workflow emits no result.
            BudgetExceededError: If a paid edge exceeds the configured budget guard cap.
            ValueError: If `brief.brief_id` fails traversal-safe slug validation.
        """
        # Derive default aspect ratio from brief target format when no override is supplied.
        ap_cls = models.AspectProfile
        is_short = brief.target_format == content_models.VideoFormat.SHORT_ONLY
        aspect = aspect_profile or (ap_cls.PORTRAIT_9X16 if is_short else ap_cls.LANDSCAPE_16X9)
        s = _GraphRunState()
        s.brief, s.reviews_dir, s.visual_style = brief, reviews_dir, visual_style
        s.aspect_profile, s.gate2_approved, s.checkpoint = aspect, gate2_approved, checkpoint
        s.draft_audio, s.output_dir = draft_audio, output_dir
        s.billing_month = billing_month or self._billing_month_fn()
        emitted: gs.StudioRunResult | None = None
        sid = f"studio_{brief.brief_id}_{uuid4().hex[:8]}"
        # Close Runner deterministically so exceptions like BudgetExceededError propagate cleanly.
        async with Runner(
            node=build_studio_workflow(self, s),
            app_name="lucidia_studio",
            session_service=InMemorySessionService(),
            auto_create_session=True,
        ) as runner:
            async for event in runner.run_async(user_id="studio_system", session_id=sid):
                if isinstance(event.output, gs.StudioRunResult):
                    emitted = event.output
        if (result := emitted or s.final_result) is None:
            raise exceptions.StudioError("Studio workflow completed without emitting a result.")
        return result

    def _ep(self, role: NodeRole, s: _GraphRunState, attempt: int = 1) -> ModelEndpointSpec:
        """Resolve role endpoint and enforce `StudioBudgetGuardPort` when non-local (`P2-EC-10`).

        Args:
            role: Target `NodeRole` to resolve.
            s: Shared mutable run state supplying `billing_month`.
            attempt: 1-based execution attempt for escalation routing.

        Returns:
            Resolved `ModelEndpointSpec`.
        """
        ep = self._routing.resolve(role, attempt=attempt)
        # Zero-cost local endpoints (Ollama, Piper, deterministic gates) bypass budget checks.
        if not ep.zero_cost_local and self._budget_guard is not None:
            self._budget_guard.check_can_spend(
                s.billing_month,
                estimated_next_usd=_ESTIMATED_PAID_CALL_USD,
                allow_soft_override=self._allow_soft_override,
            )
        return ep

    async def _exec_stage_a(self, ctx: Context, s: _GraphRunState) -> None:
        """Run Stage A blueprint synthesis, localization, and Gate 2 export/resume (`P2-EC-11`).

        Args:
            ctx: ADK node `Context` used to set the outgoing route.
            s: Shared mutable run state.

        Raises:
            StudioError: If `brief`/`reviews_dir` is unset or resume checkpoint mismatches.
        """
        brief, reviews_dir = _require(s.brief, "brief"), _require(s.reviews_dir, "reviews")
        sp, ckpt = self._script_port, s.checkpoint
        if ckpt is not None:
            # Fail closed if caller tries to resume with another brief's checkpoint.
            if ckpt.brief_id != brief.brief_id:
                raise exceptions.StudioError(f"Checkpoint {ckpt.brief_id!r} != {brief.brief_id!r}.")
            if s.gate2_approved and not ckpt.gate2_approved:
                ckpt = ckpt.model_copy(update={"gate2_approved": True})
        else:
            bp_ep = self._ep(NodeRole.BLUEPRINT_ARCHITECT, s)
            bp = await sp.synthesize_blueprint(brief, s.visual_style, s.aspect_profile, bp_ep)
            ordered = gs.order_locales_french_first(brief.target_locales)
            packs, paths = dict[str, locale_pack.LocalizedScriptPack](), dict[str, str]()
            res_font = locale_policy.resolve_locale_font_profile
            # Localize and atomically persist Gate 2 review sheets in French-first order.
            for loc in ordered:
                ep = self._ep(NodeRole.LOCALE_TRANSLATOR, s)
                packs[loc] = p = await sp.localize_script(brief, bp, res_font(loc), ep)
                md = locale_pack.render_hitl_gate2_review_markdown(p, bp)
                paths[loc] = str(gs.write_gate2_review_sheet(reviews_dir, brief.brief_id, loc, md))
            ckpt = gs.StudioGraphCheckpoint(
                brief_id=brief.brief_id,
                visual_style=s.visual_style,
                aspect_profile=s.aspect_profile,
                profile_id=self._routing.profile_id,
                blueprint=bp,
                locale_packs=packs,
                review_paths=paths,
                gate2_approved=s.gate2_approved,
            )
        s.checkpoint = ckpt
        # Pause cleanly before any TTS, coding, rendering, or Vision calls when unapproved.
        ctx.route = "approved" if ckpt.gate2_approved else "awaiting_gate2"

    async def _exec_stage_b(self, ctx: Context, s: _GraphRunState) -> None:
        """Run Stage B audio-first TTS synthesis and Unicode Audio QA per locale.

        Args:
            ctx: ADK node `Context` used to route to Stage C or finalize.
            s: Shared mutable run state.
        """
        ckpt = _require(s.checkpoint, "checkpoint")
        role = NodeRole.TTS_NARRATOR_DRAFT if s.draft_audio else NodeRole.TTS_NARRATOR_FINAL
        score, out = audio_qa.score_transcript_alignment, s.output_dir
        for loc, pack in ckpt.locale_packs.items():
            nb = pack.narration_beats
            expected = " ".join(nb[b.beat_id] for b in ckpt.blueprint.beats if b.beat_id in nb)
            expected = expected or " ".join(nb.values())
            buf, reasons = _ActiveLocaleState(pack), list[str]()
            # Retry TTS + local ASR alignment up to 3 attempts per locale before rescue.
            for attempt in range(1, 4):
                buf.audio_tries = attempt
                ep = self._ep(role, s)
                try:
                    res = await self._tts_port.synthesize_narration(pack, ep, output_dir=out)
                    asr = await self._transcription_port.transcribe_audio(res.audio_path, loc)
                    buf.audio_path, buf.alignment = res.audio_path, asr.alignment
                    metrics = score(expected, asr.transcript)
                    if metrics.passed:
                        s.stage_c_queue.append(buf)
                        break
                    reasons.extend(metrics.reasons)
                except exceptions.StudioError as err:
                    # BudgetExceededError is not a StudioError subclass and propagates immediately.
                    logger.warning("Stage B attempt %d failed for %s: %s", attempt, loc, err)
                    reasons.append(str(err))
            else:
                # Exhausted all 3 Stage B attempts; mark rescue with zero Stage C calls.
                buf.repair_feedback = reasons or ["Stage B Audio QA failed."]
                s.locale_results[loc] = buf.to_result("HITL_GATE2_RESCUE")
        ctx.route = "stage_c" if s.stage_c_queue else "finalize"

    async def _exec_dispatch(self, ctx: Context, s: _GraphRunState) -> None:
        """Select the next Stage C locale and route to master reuse or coding (`P2-EC-09`).

        Args:
            ctx: ADK node `Context` used to emit the routing decision.
            s: Shared mutable run state.
        """
        if not s.stage_c_queue:
            s.active, ctx.route = None, "finalize"
            return
        # Secondary locales reuse the approved master scene source with zero SceneCoder RPCs.
        s.active = a = s.stage_c_queue.popleft()
        a.reused_master_code = s.master_source_code is not None
        a.current_source = s.master_source_code
        ctx.route = "static_guard" if a.reused_master_code else "scene_coder"

    def _fail(self, ctx: Context, s: _GraphRunState, errs: Sequence[str], v: bool = False) -> None:
        """Record a Stage C failure and route to override, bounded retry, or rescue.

        Args:
            ctx: ADK node `Context` receiving the outgoing route.
            s: Shared mutable run state.
            errs: Failure diagnostics appended to `repair_feedback`.
            v: True when Gate B `visual_tries` bounds the retry instead of compile.
        """
        a = _require(s.active, "active")
        a.repair_feedback.extend(errs)
        reused = a.reused_master_code
        a.reused_master_code = False
        a.visual_tries += int(not reused and v)
        a.compile_tries += int(not reused and not v)
        logger.warning(
            "Stage C %s failed for %s (compile=%d, visual=%d): %s",
            "Gate B" if v else "compile/Gate A",
            a.pack.locale,
            a.compile_tries,
            a.visual_tries,
            " | ".join(errs),
        )
        # Master-template rejection or retries < 3 route back to SceneCoder.
        done = not reused and (a.visual_tries if v else a.compile_tries) >= 3
        ctx.route = "next_locale" if done else "retry_coder"
        if done:
            s.locale_results[a.pack.locale] = a.to_result("HITL_GATE2_RESCUE")

    async def _exec_scene_coder(self, ctx: Context, s: _GraphRunState) -> None:
        """Invoke `SceneCoderPort` with Attempt-3 escalation (`P2-EC-13`) and retry cap.

        Args:
            ctx: ADK node `Context` receiving the outgoing route.
            s: Shared mutable run state.
        """
        ckpt, a = _require(s.checkpoint, "checkpoint"), _require(s.active, "active")
        # Escalate initial scene coding at attempt >= 3 across compile or visual retries.
        tries = min(3, max(a.compile_tries, a.visual_tries) + 1)
        ep = self._ep(NodeRole.SCENE_CODER_INITIAL, s, tries)
        a.render_result = None
        try:
            a.current_source = await self._coder_port.generate_scene_code(
                ckpt.blueprint,
                a.pack,
                _require(a.alignment, "alignment"),
                ep,
                prior_source=a.current_source,
                repair_feedback=tuple(a.repair_feedback),
            )
            a.reused_master_code, ctx.route = False, "static_guard"
        except exceptions.StudioError as err:
            # BudgetExceededError is never caught and propagates out of the workflow.
            self._fail(ctx, s, (str(err),))

    async def _exec_static_guard(self, ctx: Context, s: _GraphRunState) -> None:
        """Run zero-cost AST/regex static guard on candidate scene source (`P2-EC-07`).

        Args:
            ctx: ADK node `Context` receiving the outgoing route.
            s: Shared mutable run state.
        """
        ckpt, a = _require(s.checkpoint, "checkpoint"), _require(s.active, "active")
        try:
            static_guard.validate_scene_source(a.current_source or "", ckpt.blueprint.visual_style)
            ctx.route = "render"
        except exceptions.StaticGuardError as err:
            # Static failures route back to SceneCoder or rescue without invoking Renderer/Vision.
            self._fail(ctx, s, (str(err),))

    async def _exec_sandboxed_render(self, ctx: Context, s: _GraphRunState) -> None:
        """Execute sandboxed media rendering via `RendererPort` (`P2-EC-07`).

        Args:
            ctx: ADK node `Context` receiving the outgoing route.
            s: Shared mutable run state.
        """
        ckpt, a = _require(s.checkpoint, "checkpoint"), _require(s.active, "active")
        align, ap = _require(a.alignment, "alignment"), _require(a.audio_path, "audio_path")
        try:
            a.render_result = await self._renderer_port.render_scene(
                a.current_source or "",
                ckpt.blueprint,
                a.pack,
                align,
                ap,
                output_dir=s.output_dir,
            )
            ctx.route = "gate_a"
        except exceptions.RenderError as err:
            # Render failures route back to SceneCoder or rescue without invoking Vision.
            self._fail(ctx, s, (str(err),))

    async def _exec_pixel_edge_qa(self, ctx: Context, s: _GraphRunState) -> None:
        """Evaluate deterministic Gate A pixel telemetry before Vision RPC (`P2-EC-07`).

        Args:
            ctx: ADK node `Context` receiving the outgoing route.
            s: Shared mutable run state.
        """
        a = _require(s.active, "active")
        align, rr = _require(a.alignment, "alignment"), _require(a.render_result, "render_result")
        try:
            r = pixel_qa.evaluate_gate_a(
                rr.frame_telemetry,
                scene_duration_seconds=rr.scene_duration_seconds,
                alignment_duration_seconds=align.total_duration_seconds,
            )
            if r.passed:
                ctx.route = "gate_b"
            else:
                # Gate A violations never reach Vision RPC; secondary locales trigger overrides.
                self._fail(ctx, s, r.violations)
        except exceptions.PixelQaError as err:
            # Pixel QA failures count toward compile/render retries rather than Vision retries.
            self._fail(ctx, s, (str(err),))

    async def _exec_vision_critic(self, ctx: Context, s: _GraphRunState) -> None:
        """Run Zero-History 4-arg Gate B vision critique or low-resource skip (`P2-EC-08`).

        Args:
            ctx: ADK node `Context` receiving the outgoing route.
            s: Shared mutable run state.
        """
        ckpt, a = _require(s.checkpoint, "checkpoint"), _require(s.active, "active")
        fp = locale_policy.resolve_locale_font_profile(a.pack.locale)
        # Skip Vision RPC and budget check for low-resource locales lacking QA coverage.
        if not fp.visual_qa_supported:
            a.needs_spot_check = True
        else:
            rr = _require(a.render_result, "render_result")
            ep = self._ep(NodeRole.VISION_CRITIC_GATE_B, s)
            cs = rr.artifact.contact_sheet_path or ""
            try:
                # Strict 4-argument Zero-History call isolates critic from scene code and errors.
                v = await self._vision_port.critique_contact_sheet(cs, ckpt.blueprint, fp, ep)
            except exceptions.StudioError as err:
                # Vision RPC failures count against Gate B visual_tries up to 3 attempts.
                self._fail(ctx, s, (str(err),), True)
                return
            if v.verdict != "APPROVE":
                # Feed only visual issues/fixes back into SceneCoder retry loop.
                self._fail(ctx, s, [*v.issues, *v.suggested_fixes], True)
                return
        # Persist approved locale outcome and capture first approved scene as master template.
        s.locale_results[a.pack.locale] = a.to_result("APPROVED")
        if s.master_source_code is None:
            s.master_source_code = a.current_source
        ctx.route = "next_locale"

    async def _exec_finalize(self, ctx: Context, s: _GraphRunState) -> gs.StudioRunResult:
        """Assemble the terminal immutable `StudioRunResult` across all ordered locales.

        Args:
            ctx: ADK node `Context` (unused by terminal aggregation).
            s: Shared mutable run state.

        Returns:
            Validated `StudioRunResult` for Gate 2 pause, completion, or rescue.
        """
        del ctx
        ckpt = _require(s.checkpoint, "checkpoint")
        ok = ckpt.gate2_approved and all(r.status == "APPROVED" for r in s.locale_results.values())
        done_status = gs.StudioRunStatus.COMPLETED if ok else gs.StudioRunStatus.HITL_GATE2_RESCUE
        status = done_status if ckpt.gate2_approved else gs.StudioRunStatus.AWAITING_HITL_GATE2
        s.final_result = res = gs.StudioRunResult(
            status=status,
            checkpoint=ckpt,
            locale_results=dict(s.locale_results) if ckpt.gate2_approved else {},
            review_paths=dict(ckpt.review_paths),
        )
        return res


# Construct and wire the declarative ADK 2.0 Workflow graph topology.
def build_studio_workflow(
    orchestrator: StudioGraphOrchestrator, runtime_state: _GraphRunState | None = None
) -> Workflow:
    """Build the ADK 2.0 `Workflow` wiring Stage A, Stage B, and Stage C nodes.

    Args:
        orchestrator: `StudioGraphOrchestrator` providing port dependencies and logic.
        runtime_state: Optional mutable per-run state; defaults to an empty state so
            tests can inspect graph topology directly.

    Returns:
        Validated ADK 2.0 `Workflow` with 9 identifier-named nodes and conditional edges.
    """
    s = runtime_state if runtime_state is not None else _GraphRunState()

    def _mk(name: str, fn: _StepFn, emit: bool = False) -> _StudioStepNode:
        """Instantiate a `_StudioStepNode` bound to `s` and `fn`.

        Args:
            name: Python-identifier ADK node name.
            fn: Async step coroutine executed by the node.
            emit: Whether to emit the step return value as terminal node output.

        Returns:
            Configured `_StudioStepNode` instance.
        """
        return _StudioStepNode(name=name, step_fn=fn, state=s, emit_output=emit)

    # Build all 9 ADK nodes with Python-identifier names; only finalize emits terminal output.
    n_a = _mk("stage_a_blueprint_localization", orchestrator._exec_stage_a)
    n_b = _mk("stage_b_audio_qa", orchestrator._exec_stage_b)
    n_d = _mk("stage_c_locale_dispatch", orchestrator._exec_dispatch)
    n_c = _mk("scene_coder", orchestrator._exec_scene_coder)
    n_g = _mk("static_guard", orchestrator._exec_static_guard)
    n_r = _mk("sandboxed_render", orchestrator._exec_sandboxed_render)
    n_qa = _mk("pixel_edge_qa", orchestrator._exec_pixel_edge_qa)
    n_vc = _mk("zero_history_vision_critic", orchestrator._exec_vision_critic)
    n_fin = _mk("finalize_studio_run", orchestrator._exec_finalize, emit=True)

    # Wire conditional edges; every cycle includes routed edges and only n_fin is terminal.
    transitions: tuple[tuple[_StudioStepNode, tuple[tuple[_StudioStepNode, str], ...]], ...] = (
        (n_a, ((n_fin, "awaiting_gate2"), (n_b, "approved"))),
        (n_b, ((n_d, "stage_c"), (n_fin, "finalize"))),
        (n_d, ((n_g, "static_guard"), (n_c, "scene_coder"), (n_fin, "finalize"))),
        (n_c, ((n_g, "static_guard"), (n_c, "retry_coder"), (n_d, "next_locale"))),
        (n_g, ((n_r, "render"), (n_c, "retry_coder"), (n_d, "next_locale"))),
        (n_r, ((n_qa, "gate_a"), (n_c, "retry_coder"), (n_d, "next_locale"))),
        (n_qa, ((n_vc, "gate_b"), (n_c, "retry_coder"), (n_d, "next_locale"))),
        (n_vc, ((n_c, "retry_coder"), (n_d, "next_locale"))),
    )
    return Workflow(
        name="lucidia_studio_workflow",
        edges=[
            Edge(from_node=START, to_node=n_a),
            *(Edge(from_node=x, to_node=y, route=r) for x, ys in transitions for y, r in ys),
        ],
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["StudioGraphOrchestrator", "build_studio_workflow"]
