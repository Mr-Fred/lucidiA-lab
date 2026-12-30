"""Pure ADK-free Studio HITL, feedback, result, and rescue helpers (`src.studio.graph_hitl`).

Encapsulates repair-feedback normalization/bounding, interrupt specification
assembly, human response validation/application, terminal `StudioGraphResult`
construction, and bounded Stage B/Stage C rescue routing over `StudioRunState`.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal

from pydantic import ValidationError

from src.curation.exceptions import BudgetExceededError
from src.studio import exceptions, locale_pack
from src.studio import graph_state as gs

# Shared prefix distinguishing operator guidance from automated compiler/Gate diagnostics.
HUMAN_GUIDANCE_PREFIX = "Human guidance:"
_LINE_ISSUE_RE = re.compile(r"\[L\d+\]")
_MAX_FEEDBACK_ITEM_CHARS = 400
_MAX_ICON_OR_RENDER_ITEM_CHARS = 800
_MAX_HUMAN_GUIDANCE_CHARS = 1200


# Normalize and truncate a single repair feedback diagnostic by category.
def normalize_feedback_item(raw: str) -> str:
    """Strip whitespace and cap an individual feedback line by category.

    Args:
        raw: Raw diagnostic string or operator guidance entry.

    Returns:
        Trimmed string truncated to its category-specific character limit.
    """
    text = str(raw).strip()
    # Preserve longer context for operator guidance and RenderError/icon diagnostics.
    if text.startswith(HUMAN_GUIDANCE_PREFIX):
        cap = _MAX_HUMAN_GUIDANCE_CHARS
    elif text.startswith("RenderError:") or "Unknown Lucide icon" in text:
        cap = _MAX_ICON_OR_RENDER_ITEM_CHARS
    else:
        cap = _MAX_FEEDBACK_ITEM_CHARS
    if len(text) > cap:
        return f"{text[: cap - 3]}..."
    return text


# Bound Stage C repair_feedback across compile/Gate A/Gate B/rescue retries.
def bound_repair_feedback(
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
    new_clean = [t for raw in new_items if (t := normalize_feedback_item(raw))]
    existing_clean = [t for raw in existing if (t := normalize_feedback_item(raw))]
    # Strip stale line-numbered lint notes only from existing items when new diagnostics arrive.
    if new_clean:
        existing_clean = [
            item
            for item in existing_clean
            if item.startswith(HUMAN_GUIDANCE_PREFIX)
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
        if not item.startswith(HUMAN_GUIDANCE_PREFIX):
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
        if item.startswith(HUMAN_GUIDANCE_PREFIX):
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
def require_state[T](value: T | None, label: str) -> T:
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


def build_interrupt_spec(
    run: gs.StudioRunState, kind: gs.HitlKind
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
        buf = require_state(run.active, "active")
        loc, phase = buf.locale, "scene"
    rnd = run.rescue_rounds.get(loc, 0) + 1
    run.rescue_locale, run.rescue_phase = loc, phase
    # Permit manual visual approval only when a current or saved Gate-A-clean render exists.
    has_cur_clean = phase == "scene" and buf.compile_tries == 0 and buf.render_artifact is not None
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


def apply_hitl_response(run: gs.StudioRunState, kind: gs.HitlKind, raw: Mapping[str, Any]) -> None:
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
        loc = require_state(run.rescue_locale, "rescue_locale")
        run.rescue_rounds[loc] = run.rescue_rounds.get(loc, 0) + 1
    run.pending_interrupt = None


def build_graph_result(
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


def finalize_run_state(run: gs.StudioRunState) -> None:
    """Assemble the terminal `StudioGraphResult` inside `run.result`.

    Args:
        run: Mutable session-persisted `StudioRunState`.
    """
    aborted = any(r.status == "ABORTED_AT_RESCUE" for r in run.locale_results.values())
    st_cls = gs.StudioGraphStatus
    status = run.final_status or (st_cls.ABORTED_AT_RESCUE if aborted else st_cls.COMPLETED)
    run.result = build_graph_result(run, status, None)


async def resolve_rescue_route(
    run: gs.StudioRunState,
    *,
    promote_cb: Callable[[gs.StudioRunState, gs.LocaleBuffer], Awaitable[bool]],
) -> str:
    """Apply human rescue decision and return the next Stage B/C route.

    Args:
        run: Mutable session-persisted `StudioRunState`.
        promote_cb: Async callback promoting and approving a Gate-A-clean scene buffer.

    Returns:
        Route key (`"stage_b"`, `"approve"`, `"retry"`, or `"abort"`).

    Raises:
        StudioError: If rescue state is missing or `"approve"` targets an ineligible rescue.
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

    active = require_state(run.active, "active")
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
        promoted = await promote_cb(run, active)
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
                if not item.strip().startswith(HUMAN_GUIDANCE_PREFIX)
            ]
            new_guidance: tuple[str, ...] = (f"Human guidance: {dec.guidance.strip()}",)
        else:
            cleaned_existing = list(active.repair_feedback)
            new_guidance = ()
        active.repair_feedback = bound_repair_feedback(cleaned_existing, new_guidance)
        return "retry"

    run.locale_results[active.locale] = active.to_result("ABORTED_AT_RESCUE")
    run.active = None
    return "abort"


# Validate bounded Stage A locale parallelism (`1..4`, rejecting bool).
def validate_llm_concurrency(value: int) -> int:
    """Validate `max_llm_concurrency` is a non-bool integer in `[1, 4]`."""
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 4):
        raise ValueError(f"max_llm_concurrency must be an integer in [1, 4], got {value!r}.")
    return value


# Execute Stage A localization across locales concurrently with strict error precedence.
async def localize_locales_bounded(
    ordered: tuple[str, ...],
    max_concurrency: int,
    localize_one: Callable[[str], Awaitable[locale_pack.LocalizedScriptPack]],
) -> dict[str, locale_pack.LocalizedScriptPack]:
    """Run `localize_one` across `ordered` locales under a bounded semaphore.

    Cancels sibling tasks on first failure without wrapping in `ExceptionGroup`,
    preserving strict precedence (`BudgetExceededError` > `HumanEscalationError` /
    `ClarificationRequestedError` > other errors) and French-first output ordering.
    """
    if len(ordered) <= 1:
        return {loc: await localize_one(loc) for loc in ordered}
    sem = asyncio.Semaphore(max_concurrency)

    async def _one(loc: str) -> tuple[str, locale_pack.LocalizedScriptPack]:
        async with sem:
            return loc, await localize_one(loc)

    tasks = [asyncio.create_task(_one(loc)) for loc in ordered]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        if any(not tk.cancelled() and tk.exception() is not None for tk in done):
            for p_task in pending:
                p_task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except BaseException:
        for tk in tasks:
            if not tk.done():
                tk.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    errs = [
        r
        for r in results
        if isinstance(r, BaseException) and not isinstance(r, asyncio.CancelledError)
    ]
    if errs:
        for exc in errs:
            if isinstance(exc, BudgetExceededError):
                raise exc
        for exc in errs:
            if isinstance(
                exc, (exceptions.HumanEscalationError, exceptions.ClarificationRequestedError)
            ):
                raise exc
        raise errs[0]
    by_loc = {k: v for item in results if isinstance(item, tuple) for k, v in (item,)}
    return {loc: by_loc[loc] for loc in ordered}


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "HUMAN_GUIDANCE_PREFIX",
    "apply_hitl_response",
    "bound_repair_feedback",
    "build_graph_result",
    "build_interrupt_spec",
    "finalize_run_state",
    "localize_locales_bounded",
    "normalize_feedback_item",
    "require_state",
    "resolve_rescue_route",
    "validate_llm_concurrency",
]
