"""ADK 2.16.1 native HITL workflow orchestrator (`src.studio.graph`).

Quarantines all `google.adk` primitives (`Workflow`, `Edge`, `Node`, `Runner`,
`RequestInput`, `InMemorySessionService`, `BaseSessionService`) inside a single
module while orchestrating Stage A (with clarification + Gate 2 `RequestInput`
routers), Stage B audio QA, and Stage C bounded repair + HITL rescue loops.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from google.adk.agents import Context
from google.adk.events import Event, RequestInput
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, InMemorySessionService
from google.adk.workflow import START, Edge, Node, Workflow
from pydantic import ValidationError

from src.curation import content_models, synthesis_brief
from src.ports import studio_port
from src.studio import exceptions, models
from src.studio import graph_state as gs
from src.studio.graph_steps import StudioStageSteps
from src.studio.model_routing import ModelRoutingProfile

logger = logging.getLogger(__name__)
_APP_NAME = "lucidia_studio"
_USER_ID = "studio"
# Compact JSON-safe status lookup for emitted ADK RequestInput pauses.
_STATUS_BY_KIND: dict[gs.HitlKind, gs.StudioGraphStatus] = {
    "clarification": gs.StudioGraphStatus.AWAITING_HITL_CLARIFICATION,
    "gate2": gs.StudioGraphStatus.AWAITING_HITL_GATE2,
    "rescue": gs.StudioGraphStatus.AWAITING_HITL_RESCUE,
}


# Declarative ADK Node executing a pure step or router handler over JSON-safe ctx.state.
class _StepNode(Node):
    """ADK `Node` loading `StudioRunState`, running a handler, and committing deltas."""

    handler: Callable[[gs.StudioRunState], Awaitable[str | None]]
    emit_result: bool = False

    async def run_node_impl(self, *, ctx: Context, node_input: Any) -> AsyncGenerator[Any, None]:
        """Execute bound handler over `ctx.state`, emit route, and optionally yield result.

        Args:
            ctx: ADK node execution `Context`.
            node_input: Unused workflow trigger payload.

        Yields:
            Serialized `StudioGraphResult` when `emit_result` is True, else `None`.
        """
        del node_input
        # Load persisted JSON state, run handler, commit changed keys, and set route.
        raw = ctx.state.to_dict()
        run = gs.load_run_state(raw)
        route = await self.handler(run)
        if delta := gs.run_state_delta(raw, run):
            ctx.state.update(delta)
        if route:
            ctx.route = route
        yield run.result.model_dump(mode="json") if (self.emit_result and run.result) else None


# Resumable ADK Node yielding native RequestInput when no resume response is present.
class _HitlNode(Node):
    """ADK `Node` with `rerun_on_resume=True` implementing native `RequestInput` pauses."""

    kind: gs.HitlKind
    steps: Any

    async def run_node_impl(self, *, ctx: Context, node_input: Any) -> AsyncGenerator[Any, None]:
        """Yield `RequestInput` on initial entry or validate resume input on wakeup.

        Args:
            ctx: ADK node execution `Context` carrying `resume_inputs`.
            node_input: Unused workflow trigger payload.

        Yields:
            `RequestInput` when awaiting human input, else `None` after state update.
        """
        del node_input
        # Resolve deterministic interrupt_id so reruns match incoming resume_inputs.
        raw = ctx.state.to_dict()
        run = gs.load_run_state(raw)
        iid, msg, payload = self.steps.interrupt_spec(run, self.kind)
        got = ctx.resume_inputs.get(iid)
        if got is None:
            # Persist pending interrupt descriptor into session state before yielding pause.
            run.pending_interrupt = gs.PendingHitlInterrupt(
                kind=self.kind,
                interrupt_id=iid,
                session_id=run.session_id,
                message=msg,
                payload=payload,
            )
            if delta := gs.run_state_delta(raw, run):
                ctx.state.update(delta)
            yield RequestInput(
                interrupt_id=iid,
                message=msg,
                payload=payload,
                response_schema=gs.HITL_RESPONSE_MODELS[self.kind],
            )
            return
        # Persist validated human response and clear pending interrupt marker.
        self.steps.apply_hitl_response(run, self.kind, got)
        if delta := gs.run_state_delta(raw, run):
            ctx.state.update(delta)
        yield None


# Explicit lightweight router functions setting outgoing ADK edge routes.
async def _stage_a_router(run: gs.StudioRunState) -> str:
    """Route Stage A output to clarification HITL when unclear items exist, else Gate 2."""
    return "clarify" if run.unclear_items else "gate2"


async def _clarify_router(run: gs.StudioRunState) -> str:
    """Route skipped clarifications to Gate 2 when complete, else force redraft."""
    # Skipping without a complete draft must redraft under a fresh revision (new interrupt ids).
    if run.skip_unclear and (run.blueprint is None or not run.locale_packs):
        run.revision += 1
        return "redraft"
    return "gate2" if run.skip_unclear else "redraft"


# Gate 2 router: approve -> Stage B, revise -> Stage A, reject -> finalize.
async def _gate2_router(run: gs.StudioRunState) -> str:
    """Route Gate 2 human decision to Stage B, Stage A revision, or terminal rejection."""
    dec = run.gate2_decision
    if dec is None:
        raise exceptions.StudioError("Missing Gate 2 decision in session state.")
    run.gate2_decision = None
    if dec.decision == "approve":
        run.stage_b_pending = list(run.locale_packs.keys())
        return "approve"
    if dec.decision == "revise":
        # Record reviewer notes and bump revision so Stage A emits a fresh interrupt_id.
        if dec.human_notes.strip():
            run.human_notes.append(f"Gate 2 r{run.revision}: {dec.human_notes.strip()}")
        run.revision += 1
        return "revise"
    run.final_status = gs.StudioGraphStatus.REJECTED_AT_GATE2
    return "reject"


# Stage B router: route any audio QA exhaustion to rescue, else Stage C dispatch.
async def _stage_b_router(run: gs.StudioRunState) -> str:
    """Route Stage B to HITL rescue if any audio failed, else Stage C dispatch."""
    return "rescue" if run.audio_failed else "stage_c"


# Stage C router: route approved locale onward, exhausted locale to rescue, else retry.
async def _stage_c_router(run: gs.StudioRunState) -> str:
    """Route Stage C outcome to next locale, HITL rescue, or SceneCoder retry."""
    active = run.active
    if active is None:
        raise exceptions.StudioError("Missing active locale buffer in Stage C router.")
    if active.outcome == "approved":
        run.active = None
        return "next_locale"
    return "rescue" if active.exhausted else "retry"


# Construct and wire the declarative ADK 2.16.1 Workflow with explicit routers and HITL nodes.
def build_studio_workflow(orchestrator: StudioGraphOrchestrator) -> Workflow:
    """Build the native ADK `Workflow` wiring Stage A, HITL routers, Stage B, and Stage C.

    Args:
        orchestrator: `StudioGraphOrchestrator` providing pure `StudioStageSteps`.

    Returns:
        Validated ADK `Workflow` named `"lucidia_studio_workflow"`.
    """
    st = orchestrator._steps

    def _s(name: str, fn: Callable[[gs.StudioRunState], Awaitable[str | None]]) -> _StepNode:
        """Create a regular or router `_StepNode`."""
        return _StepNode(name=name, handler=fn)

    async def _wrap(
        fn: Callable[[gs.StudioRunState], Awaitable[None]], run: gs.StudioRunState
    ) -> str | None:
        """Adapt a route-less step coroutine into `_StepNode`'s handler signature."""
        await fn(run)
        return None

    # Instantiate all stage, router, HITL, and terminal workflow nodes.
    n_a = _s("stage_a", lambda r: _wrap(st.stage_a, r))
    n_ar = _s("stage_a_router", _stage_a_router)
    n_hc = _HitlNode(name="hitl_clarify", kind="clarification", steps=st, rerun_on_resume=True)
    n_cr = _s("clarify_router", _clarify_router)
    n_hg = _HitlNode(name="hitl_gate2", kind="gate2", steps=st, rerun_on_resume=True)
    n_gr = _s("gate2_router", _gate2_router)
    n_b = _s("stage_b", lambda r: _wrap(st.stage_b, r))
    n_br = _s("stage_b_router", _stage_b_router)
    n_d = _s("dispatch", st.dispatch)
    n_c = _s("scene_coder", st.scene_coder)
    n_g = _s("static_guard", st.static_guard)
    n_r = _s("render", st.render)
    n_qa = _s("gate_a", st.gate_a)
    n_vc = _s("gate_b", lambda r: _wrap(st.gate_b, r))
    n_scr = _s("stage_c_router", _stage_c_router)
    n_hr = _HitlNode(name="hitl_rescue", kind="rescue", steps=st, rerun_on_resume=True)
    n_rr = _s("rescue_router", st.route_rescue)
    n_fin = _StepNode(name="finalize", handler=lambda r: _wrap(st.finalize, r), emit_result=True)

    # Declarative routed edges covering Stage A loops, Stage B/C rescue, and Gate B.
    routed: tuple[tuple[Node, tuple[tuple[Node, str], ...]], ...] = (
        (n_ar, ((n_hc, "clarify"), (n_hg, "gate2"))),
        (n_cr, ((n_a, "redraft"), (n_hg, "gate2"))),
        (n_gr, ((n_b, "approve"), (n_a, "revise"), (n_fin, "reject"))),
        (n_br, ((n_d, "stage_c"), (n_hr, "rescue"))),
        (n_d, ((n_c, "scene_coder"), (n_g, "static_guard"), (n_fin, "finalize"))),
        (n_c, ((n_g, "static_guard"), (n_scr, "failed"))),
        (n_g, ((n_r, "render"), (n_scr, "failed"))),
        (n_r, ((n_qa, "gate_a"), (n_scr, "failed"))),
        (n_qa, ((n_vc, "gate_b"), (n_scr, "failed"))),
        (n_scr, ((n_c, "retry"), (n_hr, "rescue"), (n_d, "next_locale"))),
        (n_rr, ((n_c, "retry"), (n_d, "approve"), (n_d, "abort"), (n_b, "stage_b"))),
    )
    # Unconditional forward edges into routers.
    direct: tuple[tuple[Node, Node], ...] = (
        (n_a, n_ar),
        (n_hc, n_cr),
        (n_hg, n_gr),
        (n_b, n_br),
        (n_vc, n_scr),
        (n_hr, n_rr),
    )
    routed_edges = [Edge(from_node=s, to_node=d, route=r) for s, ds in routed for d, r in ds]
    return Workflow(
        name="lucidia_studio_workflow",
        edges=[
            Edge(from_node=START, to_node=n_a),
            *(Edge(from_node=src, to_node=dst) for src, dst in direct),
            *routed_edges,
        ],
    )


# Load persisted session state dictionary for external callers (e.g., CLI dry-run seeding).
async def load_session_state(
    session_service: BaseSessionService, session_id: str, *, user_id: str = _USER_ID
) -> dict[str, Any]:
    """Read raw ADK session state dictionary for `session_id` or raise `StudioError`.

    Args:
        session_service: Active ADK `BaseSessionService`.
        session_id: Target Studio workflow session identifier.
        user_id: ADK user identifier owning the session.

    Returns:
        Copy of the persisted JSON-safe session state dictionary.

    Raises:
        StudioError: If no session exists for `(app_name, user_id, session_id)`.
    """
    session = await session_service.get_session(
        app_name=_APP_NAME, user_id=user_id, session_id=session_id
    )
    if session is None:
        raise exceptions.StudioError(f"Unknown Studio session: {session_id!r}")
    return dict(session.state)


# ADK 2.16.1 orchestrator owning Runner/SessionService lifetime and start/resume API.
class StudioGraphOrchestrator:
    """Native ADK `RequestInput` and `SessionService` orchestrator for Studio."""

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
        session_service: BaseSessionService | None = None,
        promote_final: bool = False,
        artifact_store: studio_port.ArtifactStorePort | None = None,
    ) -> None:
        """Initialize the Studio orchestrator with ports and an ADK session service.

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
            session_service: Optional ADK `BaseSessionService` (defaults to in-memory).
            promote_final: When True, render `-ql` for Gate A/B then promote to `-qh`.
            artifact_store: Optional versioned `ArtifactStorePort` persisting stage outputs.
        """
        # Default to in-memory sessions for hermetic tests; CLI injects SqliteSessionService.
        self._routing = routing
        self._billing_month_fn = billing_month_fn or (lambda: datetime.now(UTC).strftime("%Y-%m"))
        self._sessions: BaseSessionService = session_service or InMemorySessionService()
        self._artifact_store = artifact_store
        self._renderer_port = renderer_port
        self._steps = StudioStageSteps(
            routing=routing,
            script_port=script_port,
            tts_port=tts_port,
            transcription_port=transcription_port,
            coder_port=coder_port,
            renderer_port=renderer_port,
            vision_port=vision_port,
            budget_guard=budget_guard,
            allow_soft_override=allow_soft_override,
            promote_final=promote_final,
            artifact_store=artifact_store,
        )

    async def aclose(self) -> None:
        """Close optional pooled resources owned by the configured renderer port.

        Delegates cleanup cleanly via `aclose()` when the bound `RendererPort`
        exposes an async teardown hook (e.g., `EnrichingRendererAdapter`).
        """
        if hasattr(self._renderer_port, "aclose"):
            await self._renderer_port.aclose()

    async def start(
        self,
        *,
        brief: synthesis_brief.SynthesisBrief,
        reviews_dir: Path,
        visual_style: models.VisualStyle = models.VisualStyle.MANIM_TECHNICAL,
        aspect_profile: models.AspectProfile | None = None,
        draft_audio: bool = False,
        output_dir: str | None = None,
        billing_month: str | None = None,
        session_id: str | None = None,
    ) -> gs.StudioGraphResult:
        """Start a new native ADK Studio workflow session and run until HITL pause or exit.

        Args:
            brief: Immutable Context A -> Context B `SynthesisBrief` v1 handoff.
            reviews_dir: Directory where Gate 2 Markdown review sheets are written.
            visual_style: Clean-room visual rendering engine for the scene.
            aspect_profile: Optional override (`16:9` or `9:16`); defaults from brief format.
            draft_audio: When True, use `TTS_NARRATOR_DRAFT` instead of final TTS.
            output_dir: Optional directory prefix forwarded to TTS and Renderer ports.
            billing_month: Optional `YYYY-MM` billing period overriding `billing_month_fn`.
            session_id: Optional explicit session ID (must not already exist).

        Returns:
            Frozen `StudioGraphResult` for HITL pause or terminal outcome.

        Raises:
            StudioError: If `session_id` already exists or workflow exits without result.
            BudgetExceededError: If a paid edge exceeds the configured budget guard cap.
        """
        # Derive aspect ratio from brief format when no explicit override is supplied.
        ap_cls = models.AspectProfile
        is_short = brief.target_format == content_models.VideoFormat.SHORT_ONLY
        aspect = aspect_profile or (ap_cls.PORTRAIT_9X16 if is_short else ap_cls.LANDSCAPE_16X9)
        sid = session_id or f"studio_{brief.brief_id}_{uuid4().hex[:8]}"
        # Fail closed if caller tries to reuse an existing session_id on start().
        if await self._sessions.get_session(app_name=_APP_NAME, user_id=_USER_ID, session_id=sid):
            raise exceptions.StudioError(f"Studio session {sid!r} already exists.")
        initial = gs.StudioRunState(
            session_id=sid,
            brief=brief,
            reviews_dir=str(reviews_dir),
            visual_style=visual_style,
            aspect_profile=aspect,
            profile_id=self._routing.profile_id,
            draft_audio=draft_audio,
            output_dir=output_dir,
            billing_month=billing_month or self._billing_month_fn(),
        )
        # Seed JSON-safe state in ADK session storage before running the workflow.
        await self._sessions.create_session(
            app_name=_APP_NAME,
            user_id=_USER_ID,
            session_id=sid,
            state=initial.model_dump(mode="json"),
        )
        return await self._drive(sid, _USER_ID, None)

    async def resume(
        self,
        *,
        session_id: str,
        interrupt_id: str,
        response: Mapping[str, Any],
        user_id: str = _USER_ID,
    ) -> gs.StudioGraphResult:
        """Resume a paused ADK workflow session with a typed HITL response payload.

        Args:
            session_id: Persisted ADK session identifier.
            interrupt_id: Expected active `RequestInput` `interrupt_id`.
            response: Human response dictionary matching the active interrupt schema.
            user_id: ADK user identifier owning the session.

        Returns:
            Frozen `StudioGraphResult` for the next HITL pause or terminal outcome.

        Raises:
            StudioError: If session is missing, already finished, interrupt mismatches, or
                response fails Pydantic validation.
            BudgetExceededError: If a resumed paid edge exceeds the configured budget cap.
        """
        # Fail closed on missing, completed, unpaused, or mismatched sessions before ADK runs.
        session = await self._sessions.get_session(
            app_name=_APP_NAME, user_id=user_id, session_id=session_id
        )
        if session is None:
            raise exceptions.StudioError(f"Unknown Studio session: {session_id!r}")
        run = gs.load_run_state(session.state)
        if run.result is not None:
            raise exceptions.StudioError(
                f"Studio session {session_id!r} is already finished ({run.result.status.value})."
            )
        pending = run.pending_interrupt
        if pending is None:
            raise exceptions.StudioError(
                f"Studio session {session_id!r} has no pending HITL interrupt."
            )
        if pending.interrupt_id != interrupt_id:
            raise exceptions.StudioError(
                f"Interrupt ID mismatch: expected {pending.interrupt_id!r}, got {interrupt_id!r}."
            )
        # Validate human payload against the strict Pydantic response model.
        model_cls = gs.HITL_RESPONSE_MODELS[pending.kind]
        try:
            validated = model_cls.model_validate(dict(response))
        except ValidationError as err:
            raise exceptions.StudioError(f"Invalid {pending.kind} response: {err}") from err
        # Build native ADK FunctionResponse Content without importing `google.genai` directly.
        part = {
            "function_response": {
                "id": interrupt_id,
                "name": "adk_request_input",
                "response": validated.model_dump(mode="json"),
            }
        }
        msg = Event.model_validate(
            {"author": "user", "content": {"role": "user", "parts": [part]}}
        ).content
        return await self._drive(session_id, user_id, msg)

    async def _drive(self, sid: str, user_id: str, message: Any | None) -> gs.StudioGraphResult:
        """Execute `Runner.run_async` and convert ADK interrupt or result into `StudioGraphResult`.

        Args:
            sid: Active ADK session identifier.
            user_id: ADK user identifier owning the session.
            message: Optional `FunctionResponse` resume Content (`None` on initial start).

        Returns:
            Frozen `StudioGraphResult` parsed from ADK events and persisted session state.

        Raises:
            StudioError: If session disappears, interrupt metadata mismatches, or no result exits.
        """
        # Stream ADK events and capture any native adk_request_input function call.
        interrupt_fc: Any | None = None
        adk_art = getattr(self._artifact_store, "adk_service", None)
        async with Runner(
            node=build_studio_workflow(self),
            app_name=_APP_NAME,
            session_service=self._sessions,
            artifact_service=adk_art,
        ) as runner:
            kwargs: dict[str, Any] = {"user_id": user_id, "session_id": sid}
            if message is not None:
                kwargs["new_message"] = message
            async for event in runner.run_async(**kwargs):
                if event.content:
                    for fc in event.get_function_calls():
                        if fc.name == "adk_request_input":
                            interrupt_fc = fc
        # Reload persisted state to assemble the frozen StudioGraphResult.
        session = await self._sessions.get_session(
            app_name=_APP_NAME, user_id=user_id, session_id=sid
        )
        if session is None:
            raise exceptions.StudioError(f"Session {sid!r} not found after runner exit.")
        run = gs.load_run_state(session.state)
        if interrupt_fc is not None:
            # Cross-check ADK's emitted interrupt_id against persisted session state.
            iid = getattr(interrupt_fc, "id", None)
            if not isinstance(iid, str) or not iid:
                raise exceptions.StudioError("ADK emitted adk_request_input without interrupt_id.")
            kind = gs.hitl_kind_for_interrupt(iid)
            if run.pending_interrupt is None or run.pending_interrupt.interrupt_id != iid:
                raise exceptions.StudioError(
                    f"Session pending_interrupt mismatch for ADK interrupt {iid!r}."
                )
            args = dict(getattr(interrupt_fc, "args", None) or {})
            msg = str(args.get("message") or run.pending_interrupt.message)
            payload = dict(args.get("payload") or run.pending_interrupt.payload)
            pending = gs.PendingHitlInterrupt(
                kind=kind, interrupt_id=iid, session_id=sid, message=msg, payload=payload
            )
            return self._steps.build_result(run, _STATUS_BY_KIND[kind], pending)
        if run.result is None:
            raise exceptions.StudioError("Studio workflow completed without emitting a result.")
        return run.result


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["StudioGraphOrchestrator", "build_studio_workflow", "load_session_state"]
