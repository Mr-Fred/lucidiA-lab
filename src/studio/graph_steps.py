"""Pure ADK-free Studio stage step handlers (`src.studio.graph_steps`).

Executes Stage A (blueprint, localization, Gate 2 review sheet persistence),
Stage B (audio-first TTS + Unicode ASR alignment QA), Stage C (6-step bounded
repair loop), and HITL interrupt specification/application over JSON-safe
`StudioRunState` with zero `google.adk` or `src.adapters` dependencies.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from src.curation import locale_policy
from src.ports import studio_port
from src.studio import audio_qa, exceptions, locale_pack, pixel_qa, static_guard
from src.studio import graph_state as gs
from src.studio.model_routing import ModelEndpointSpec, ModelRoutingProfile, NodeRole

logger = logging.getLogger(__name__)
# Conservative per-RPC USD preflight estimate checked against StudioBudgetGuardPort.
_ESTIMATED_PAID_CALL_USD = 0.002
_LINE_ISSUE_RE = re.compile(r"\[L\d+\]")
_MAX_FEEDBACK_ITEM_CHARS = 400
_MAX_ICON_OR_RENDER_ITEM_CHARS = 800
_MAX_HUMAN_GUIDANCE_CHARS = 1200
_HUMAN_GUIDANCE_PREFIX = "Human guidance:"
# Match adapter-side 250 MiB ceiling before reading local files into memory.
_MAX_ARTIFACT_FILE_BYTES = 250 * 1024 * 1024


# Normalize and truncate a single repair feedback diagnostic by category.
def _normalize_feedback_item(raw: str) -> str:
    """Strip whitespace and cap an individual feedback line by category."""
    text = str(raw).strip()
    if text.startswith(_HUMAN_GUIDANCE_PREFIX):
        cap = _MAX_HUMAN_GUIDANCE_CHARS
    elif text.startswith("RenderError:") or "Unknown Lucide icon" in text:
        cap = _MAX_ICON_OR_RENDER_ITEM_CHARS
    else:
        cap = _MAX_FEEDBACK_ITEM_CHARS
    if len(text) > cap:
        return f"{text[: cap - 3]}..."
    return text


# Bound Stage C repair_feedback across compile/Gate A/Gate B/rescue retries.
def _bound_repair_feedback(
    existing: Sequence[str],
    new_items: Sequence[str],
    *,
    max_items: int = 10,
    max_chars: int = 3200,
) -> list[str]:
    """Return bounded, deduplicated repair feedback keeping latest and human guidance.

    Args:
        existing: Previously accumulated feedback lines on `LocaleBuffer`.
        new_items: Newly emitted failure diagnostics or human guidance lines.
        max_items: Maximum number of feedback items retained.
        max_chars: Maximum total character budget across all retained items.

    Returns:
        Chronologically ordered bounded feedback list.
    """
    if max_items <= 0 or max_chars <= 0:
        return []
    new_clean = [t for raw in new_items if (t := _normalize_feedback_item(raw))]
    existing_clean = [t for raw in existing if (t := _normalize_feedback_item(raw))]
    # Strip stale line-numbered lint notes only from existing items when new diagnostics arrive.
    if new_clean:
        existing_clean = [
            item
            for item in existing_clean
            if item.startswith(_HUMAN_GUIDANCE_PREFIX)
            or not (item.startswith("Offending lines:") or _LINE_ISSUE_RE.search(item))
        ]
    # Deduplicate normalized entries while keeping the latest occurrence of each string.
    seen: set[str] = set()
    deduped_rev: list[str] = []
    for item in reversed([*existing_clean, *new_clean]):
        if item not in seen:
            seen.add(item)
            deduped_rev.append(item)
    deduped = list(reversed(deduped_rev))

    selected_by_idx: dict[int, str] = {}
    used_chars = 0
    # Retain ONLY the latest Human guidance entry so stale rounds never conflict.
    for idx in range(len(deduped) - 1, -1, -1):
        item = deduped[idx]
        if not item.startswith(_HUMAN_GUIDANCE_PREFIX):
            continue
        fitted = item[:max_chars] if len(item) > max_chars else item
        selected_by_idx[idx] = fitted
        used_chars += len(fitted)
        break
    # Fill remaining capacity from newest to oldest non-guidance diagnostic entries.
    for idx in range(len(deduped) - 1, -1, -1):
        if idx in selected_by_idx:
            continue
        item = deduped[idx]
        if item.startswith(_HUMAN_GUIDANCE_PREFIX):
            continue
        if len(selected_by_idx) >= max_items:
            break
        if used_chars + len(item) > max_chars:
            if not selected_by_idx and used_chars == 0:
                selected_by_idx[idx] = item[:max_chars]
            break
        selected_by_idx[idx] = item
        used_chars += len(item)
    return [selected_by_idx[idx] for idx in sorted(selected_by_idx)]


# Fail-closed unwrapper replacing repetitive None guards across stage steps.
def _require[T](value: T | None, label: str) -> T:
    """Return `value` when non-None, otherwise raise `StudioError`.

    Args:
        value: Optional value required by a stage handler.
        label: Human-readable field label for diagnostics.

    Returns:
        Non-None value of type `T`.

    Raises:
        StudioError: If `value` is `None`.
    """
    if value is None:
        raise exceptions.StudioError(f"Graph run state is missing {label}.")
    return value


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

    async def _save_artifact_bytes(
        self,
        run: gs.StudioRunState,
        refs: list[gs.ArtifactVersionRef],
        *,
        filename: str,
        data: bytes,
        mime_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        """Persist raw bytes via `artifact_store` and record a compact ref if enabled."""
        if self._artifact_store is None:
            return
        ref = await self._artifact_store.save_bytes(
            session_id=run.session_id,
            filename=filename,
            data=data,
            mime_type=mime_type,
            metadata=metadata,
        )
        refs.append(
            gs.ArtifactVersionRef(
                filename=ref.filename,
                version=ref.version,
                mime_type=ref.mime_type,
                size_bytes=ref.size_bytes,
                sha256=ref.sha256,
                metadata=dict(ref.metadata),
            )
        )

    async def _save_artifact_file(
        self,
        run: gs.StudioRunState,
        refs: list[gs.ArtifactVersionRef],
        *,
        filename: str,
        raw_path: str | None,
        mime_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        """Snapshot an existing local file into `artifact_store`; skip absent fake paths."""
        if self._artifact_store is None or not (raw_path or "").strip():
            return
        path = Path(raw_path or "")
        if not path.is_file():
            return
        try:
            size = path.stat().st_size
            # Skip oversized blobs gracefully rather than exhausting worker RAM.
            if size > _MAX_ARTIFACT_FILE_BYTES:
                logger.warning("Skipping artifact %s (%d bytes > limit).", filename, size)
                return
            data = path.read_bytes()
        except OSError as err:
            raise exceptions.StudioError(f"Failed reading artifact file {path}: {err}") from err
        await self._save_artifact_bytes(
            run, refs, filename=filename, data=data, mime_type=mime_type, metadata=metadata
        )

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
        # Version-save Stage A JSON outputs when an ArtifactStorePort is attached.
        meta_a = {"stage": "stage_a", "revision": str(run.revision)}
        await self._save_artifact_bytes(
            run,
            run.stage_a_artifacts,
            filename="blueprint.json",
            data=bp.model_dump_json(indent=2).encode("utf-8"),
            mime_type="application/json",
            metadata=meta_a,
        )
        for loc, pack in packs.items():
            await self._save_artifact_bytes(
                run,
                run.stage_a_artifacts,
                filename=f"{loc}/locale_pack.json",
                data=pack.model_dump_json(indent=2).encode("utf-8"),
                mime_type="application/json",
                metadata=meta_a,
            )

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
                        meta_b = {"stage": "stage_b", "attempt": str(buf.audio_tries)}
                        await self._save_artifact_bytes(
                            run,
                            buf.artifact_refs,
                            filename=f"{loc}/alignment.json",
                            data=buf.alignment.model_dump_json(indent=2).encode("utf-8"),
                            mime_type="application/json",
                            metadata=meta_b,
                        )
                        await self._save_artifact_file(
                            run,
                            buf.artifact_refs,
                            filename=f"{loc}/narration.wav",
                            raw_path=buf.audio_path,
                            mime_type="audio/wav",
                            metadata=meta_b,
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
            await self._save_artifact_bytes(
                run,
                active.artifact_refs,
                filename=f"{active.locale}/scene.py",
                data=(active.current_source or "").encode("utf-8"),
                mime_type="text/x-python",
                metadata={"stage": "scene_coder", "attempt": str(tries), "status": "generated"},
            )
            return "static_guard"
        except exceptions.StudioError as err:
            # Capture prior-source presence before candidate_source updates active.current_source.
            had_prior = active.current_source is not None
            # Preserve candidate_source when StaticGuardError/HumanEscalationError carries a draft.
            cand = getattr(err, "candidate_source", None)
            active.current_source = cand or active.current_source
            if cand and str(cand).strip():
                await self._save_artifact_bytes(
                    run,
                    active.artifact_refs,
                    filename=f"{active.locale}/scene.py",
                    data=str(cand).encode("utf-8"),
                    mime_type="text/x-python",
                    metadata={"stage": "scene_coder", "attempt": str(tries), "status": "rejected"},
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
            # Snapshot rendered preview/sheet/subtitles when real files exist on disk.
            mp4_path = rr.artifact.final_mp4_path or ""
            srt_path = str(Path(mp4_path).parent / "captions.srt") if mp4_path else None
            mp4_key = (
                f"{active.locale}/preview.mp4"
                if self._promote_final
                else f"{active.locale}/final.mp4"
            )
            meta_r = {"stage": "render"}
            await self._save_artifact_file(
                run,
                active.artifact_refs,
                filename=f"{active.locale}/contact_sheet.png",
                raw_path=rr.artifact.contact_sheet_path,
                mime_type="image/png",
                metadata=meta_r,
            )
            await self._save_artifact_file(
                run,
                active.artifact_refs,
                filename=f"{active.locale}/captions.srt",
                raw_path=srt_path,
                mime_type="application/x-subrip",
                metadata=meta_r,
            )
            await self._save_artifact_file(
                run,
                active.artifact_refs,
                filename=mp4_key,
                raw_path=rr.artifact.final_mp4_path,
                mime_type="video/mp4",
                metadata=meta_r,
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
                    await self._save_artifact_file(
                        run,
                        active.artifact_refs,
                        filename=f"{active.locale}/final.mp4",
                        raw_path=active.render_artifact.final_mp4_path,
                        mime_type="video/mp4",
                        metadata={"stage": "promote_final", "quality": "ql_fallback"},
                    )
                else:
                    self.record_failure(run, (str(err),))
                    return False
            else:
                active.render_artifact = promoted.artifact
                active.render_frames = list(promoted.frame_telemetry)
                active.render_duration = promoted.scene_duration_seconds
                active.render_raw_duration = promoted.raw_duration_seconds
                meta_p = {"stage": "promote_final", "quality": "qh"}
                p_mp4 = promoted.artifact.final_mp4_path or ""
                p_srt = str(Path(p_mp4).parent / "captions.srt") if p_mp4 else None
                await self._save_artifact_file(
                    run,
                    active.artifact_refs,
                    filename=f"{active.locale}/final.mp4",
                    raw_path=promoted.artifact.final_mp4_path,
                    mime_type="video/mp4",
                    metadata=meta_p,
                )
                await self._save_artifact_file(
                    run,
                    active.artifact_refs,
                    filename=f"{active.locale}/captions.srt",
                    raw_path=p_srt,
                    mime_type="application/x-subrip",
                    metadata=meta_p,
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
        bid, rev, paths = run.brief.brief_id, run.revision, dict(run.review_paths)
        if kind == "clarification":
            return (
                f"clarify:{bid}:r{rev}",
                f"Stage A found {len(run.unclear_items)} unclear item(s) for {bid}.",
                {"unclear_items": list(run.unclear_items), "review_paths": paths, "revision": rev},
            )
        if kind == "gate2":
            return (
                f"gate2:{bid}:r{rev}",
                f"Review Gate 2 sheets for {bid} (revision r{rev}).",
                {"review_paths": paths, "revision": rev, "human_notes": list(run.human_notes)},
            )
        # Deterministic rescue target selection across Stage B audio vs Stage C scene failures.
        phase: Literal["audio", "scene"]
        if run.audio_failed:
            loc = next((k for k in run.locale_packs if k in run.audio_failed), None)
            loc = loc or next(iter(run.audio_failed))
            buf, phase = run.audio_failed[loc], "audio"
        else:
            buf = _require(run.active, "active")
            loc, phase = buf.locale, "scene"
        rnd = run.rescue_rounds.get(loc, 0) + 1
        run.rescue_locale, run.rescue_phase = loc, phase
        has_cur_clean = (
            phase == "scene" and buf.compile_tries == 0 and buf.render_artifact is not None
        )
        has_saved_clean = (
            phase == "scene"
            and buf.last_clean_artifact is not None
            and bool((buf.last_clean_source or "").strip())
        )
        can_approve = has_cur_clean or has_saved_clean
        choices = "retry_with_guidance, approve, or abort" if can_approve else "retry or abort"
        payload: dict[str, Any] = {
            "locale": loc,
            "phase": phase,
            "compile_tries": buf.compile_tries,
            "visual_tries": buf.visual_tries,
            "audio_tries": buf.audio_tries,
            "reasons": list(buf.repair_feedback[-5:]),
        }
        if can_approve:
            payload["can_approve_visual"] = True
        return (
            f"rescue:{bid}:{loc}:r{rnd}",
            f"Bounded retries exhausted for {loc} ({phase}); {choices}.",
            payload,
        )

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
        # ADK fills omitted optional schema fields with None; strip None before strict validation.
        cleaned = {k: v for k, v in raw.items() if v is not None}
        model_cls = gs.HITL_RESPONSE_MODELS[kind]
        try:
            resp = model_cls.model_validate(cleaned)
        except ValidationError as err:
            raise exceptions.StudioError(f"Invalid {kind} response payload: {err}") from err
        if isinstance(resp, gs.ClarificationResponse):
            if resp.skip_unclear_items:
                run.skip_unclear = True
            else:
                if resp.answer.strip():
                    run.human_notes.append(f"Clarification r{run.revision}: {resp.answer.strip()}")
                run.revision += 1
            run.unclear_items = []
        elif isinstance(resp, gs.Gate2Decision):
            run.gate2_decision = resp
        elif isinstance(resp, gs.RescueDecision):
            run.rescue_decision = resp
            loc = _require(run.rescue_locale, "rescue_locale")
            run.rescue_rounds[loc] = run.rescue_rounds.get(loc, 0) + 1
        run.pending_interrupt = None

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
        # Preserve French-first pack insertion order across completed locale results.
        ordered = {
            loc: run.locale_results[loc] for loc in run.locale_packs if loc in run.locale_results
        }
        for loc, res in run.locale_results.items():
            ordered.setdefault(loc, res)
        return gs.StudioGraphResult(
            status=status,
            session_id=run.session_id,
            brief_id=run.brief.brief_id,
            review_paths=dict(run.review_paths),
            locale_results=ordered,
            pending_interrupt=pending,
            revision=run.revision,
            stage_a_artifacts=tuple(run.stage_a_artifacts),
        )

    async def finalize(self, run: gs.StudioRunState) -> None:
        """Assemble the terminal `StudioGraphResult` inside `run.result`.

        Args:
            run: Mutable session-persisted `StudioRunState`.
        """
        aborted = any(r.status == "ABORTED_AT_RESCUE" for r in run.locale_results.values())
        st_cls = gs.StudioGraphStatus
        status = run.final_status or (st_cls.ABORTED_AT_RESCUE if aborted else st_cls.COMPLETED)
        run.result = self.build_result(run, status, None)

    async def route_rescue(self, run: gs.StudioRunState) -> str:
        """Apply human rescue decision and return the next Stage B/C route.

        Args:
            run: Mutable session-persisted `StudioRunState`.

        Returns:
            Route key (`"stage_b"`, `"retry"`, or `"abort"`).
        """
        dec, phase, loc = run.rescue_decision, run.rescue_phase, run.rescue_locale
        if dec is None or phase is None or loc is None:
            raise exceptions.StudioError("Missing rescue decision state.")
        run.rescue_decision = run.rescue_locale = run.rescue_phase = None
        if phase == "audio":
            if dec.decision == "approve":
                raise exceptions.StudioError(
                    "Rescue decision 'approve' is only allowed on visual-only Stage C "
                    "rescues with compile_tries == 0 and a Gate-A-clean render artifact."
                )
            # Pop audio buffer and either re-queue locale into Stage B or abort it.
            buf = run.audio_failed.pop(loc, None)
            if buf is None:
                raise exceptions.StudioError(f"Missing audio rescue buffer for {loc}.")
            if dec.decision == "retry_with_guidance":
                if dec.guidance.strip():
                    run.human_notes.append(f"Audio guidance ({loc}): {dec.guidance.strip()}")
                run.stage_b_pending.append(loc)
            else:
                run.locale_results[loc] = buf.to_result("ABORTED_AT_RESCUE")
            return "stage_b"
        active = _require(run.active, "active")
        if dec.decision == "approve":
            # Only allow manual approval when a current or preserved Gate-A-clean render exists.
            cur_clean = (
                phase == "scene"
                and active.compile_tries == 0
                and active.render_artifact is not None
                and bool((active.current_source or "").strip())
            )
            saved_clean = (
                phase == "scene"
                and active.last_clean_artifact is not None
                and bool((active.last_clean_source or "").strip())
            )
            if not (cur_clean or saved_clean):
                raise exceptions.StudioError(
                    "Rescue decision 'approve' is only allowed on visual-only Stage C "
                    "rescues with compile_tries == 0 and a Gate-A-clean render artifact."
                )
            if not cur_clean:
                # Restore last Gate-A-clean render before promoting straight to -qh 1080p60.
                active.current_source = active.last_clean_source
                active.render_artifact = active.last_clean_artifact
                active.render_frames = list(active.last_clean_frames)
                active.render_duration = active.last_clean_duration
                active.render_raw_duration = active.last_clean_raw_duration
            if dec.guidance.strip():
                run.human_notes.append(
                    f"Rescue visual approve ({active.locale}): {dec.guidance.strip()}"
                )
            active.compile_tries = 0
            active.exhausted, active.outcome = False, "pending"
            promoted = await self._promote_and_approve(run, active)
            if promoted:
                run.active = None
                return "approve"
            return "retry"
        if dec.decision == "retry_with_guidance":
            # Reset bounded Stage C retry counters for guided human retry (0 Stage A/B calls).
            active.compile_tries = active.visual_tries = 0
            active.exhausted, active.outcome, active.reused_master_code = False, "pending", False
            if dec.guidance.strip():
                # Strip stale Human guidance entries so newer operator instructions win cleanly.
                cleaned_existing = [
                    item
                    for item in active.repair_feedback
                    if not item.strip().startswith(_HUMAN_GUIDANCE_PREFIX)
                ]
                new_guidance: tuple[str, ...] = (f"Human guidance: {dec.guidance.strip()}",)
            else:
                cleaned_existing = list(active.repair_feedback)
                new_guidance = ()
            active.repair_feedback = _bound_repair_feedback(cleaned_existing, new_guidance)
            return "retry"
        run.locale_results[active.locale] = active.to_result("ABORTED_AT_RESCUE")
        run.active = None
        return "abort"


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["StudioStageSteps"]
