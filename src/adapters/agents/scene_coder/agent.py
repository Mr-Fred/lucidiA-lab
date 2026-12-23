"""Thin execution entrypoint and bounded draft verifier for the Scene Coder slice."""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Sequence
from pathlib import Path

from src.adapters.agent_runtime import AgentBundle, AgentRequest, load_agent_bundle
from src.adapters.agents import AgentRunContext, raise_on_control, run_slice
from src.adapters.agents.scene_coder.schemas import (
    build_scene_coder_prompt,
    cap_repair_feedback,
)
from src.adapters.agents.scene_coder.tools import check_scene_source, extract_python_block
from src.studio import models as sm
from src.studio.exceptions import HumanEscalationError, StaticGuardError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import ModelEndpointSpec

_BUNDLE_DIR = Path(__file__).resolve().parent
# Bounded in-slice draft retries per Stage C compile attempt (`P2-EC-07` bounds macro retries).
_MAX_DRAFTS = 3
# Pattern identifying line-numbered AST/lint diagnostics invalidated by a newer draft.
_LINE_ISSUE_RE = re.compile(r"\[L\d+\]")
_DRAFT_WRAPPER_RE = re.compile(r"^scene_coder produced no verified scene after \d+ drafts:\s*")
_OFFENDING_LINE_SEG_RE = re.compile(r"^L\d+:\s")
_BARE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Markers identifying recoverable skill-resource or premature readiness escalations.
_SKILL_RESOURCE_ESCALATION_RE = re.compile(
    r"resource_not_found|assets/|scripts/|template\.txt|load_skill|skill resource|"
    r"load_scene_workspace|camerastage|beatstage|word_timings|beat_spans|"
    r"resolve_cue_times|will now (?:construct|proceed|implement)|"
    r"reviewed the (?:blueprint|skill)",
    re.IGNORECASE,
)


# Return True when a Try-1 escalation stems from a missing optional skill resource.
def _is_recoverable_skill_escalation(err: HumanEscalationError) -> bool:
    """Detect recoverable missing-skill-resource escalations so retries continue."""
    combined = " ".join((str(err), *err.attempted_fixes))
    return _SKILL_RESOURCE_ESCALATION_RE.search(combined) is not None


# Check whether quotes and brackets in a code snippet buffer are balanced.
def _balanced_delims(text: str) -> bool:
    """Return True when `text` has no unclosed quotes or unmatched `()[]{}` brackets."""
    quote: str | None = None
    depth = 0
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
    return quote is None and depth == 0


# Return True when a `|`-split segment parses as a Python code fragment rather than prose.
def _is_python_code_fragment(text: str) -> bool:
    """Return True when `text` is a bare identifier or valid Python statement/expression."""
    if _BARE_IDENT_RE.fullmatch(text):
        return True
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False
    # Ignore `Label: word` diagnostic headers that happen to parse as valueless `AnnAssign`.
    if (
        len(tree.body) == 1
        and isinstance(tree.body[0], ast.AnnAssign)
        and tree.body[0].value is None
    ):
        return False
    return bool(tree.body)


# Strip retry wrapper prefixes and `Offending lines:` blocks when seeding prior_source retries.
def _sanitize_prior_feedback(feedback: Sequence[str]) -> list[str]:
    """Unwrap `scene_coder` retry wrappers and drop `Offending lines:` blocks cleanly."""
    cleaned: list[str] = []
    for raw in feedback:
        text = str(raw).strip()
        if not text:
            continue
        if _DRAFT_WRAPPER_RE.match(text):
            inner = _DRAFT_WRAPPER_RE.sub("", text, count=1).strip()
            parts = [seg.strip() for seg in inner.split(" | ") if seg.strip()]
            in_offending = False
            offending_buf = ""
            # Track quote/bracket balance, `L<n>:` lookahead, and AST fragments across `|`.
            for idx, part in enumerate(parts):
                if part.startswith("Offending lines:"):
                    in_offending = True
                    offending_buf = part
                    continue
                if in_offending:
                    has_later_line = any(_OFFENDING_LINE_SEG_RE.match(p) for p in parts[idx + 1 :])
                    if _OFFENDING_LINE_SEG_RE.match(part):
                        offending_buf = part
                        continue
                    if (
                        not _balanced_delims(offending_buf)
                        or has_later_line
                        or not _balanced_delims(part)
                        or _is_python_code_fragment(part)
                    ):
                        offending_buf = f"{offending_buf} | {part}"
                        continue
                    in_offending = False
                    offending_buf = ""
                cleaned.append(part)
        elif not text.startswith("Offending lines:"):
            cleaned.append(text)
    return cleaned


# Strip stale line-numbered lint diagnostics once a newer candidate source replaces prior_source.
def _filter_non_line_feedback(feedback: Sequence[str]) -> list[str]:
    """Keep human, Gate A, and Gate B notes while dropping stale line-specific lint entries."""
    kept: list[str] = []
    for item in feedback:
        text = str(item)
        if (
            text.startswith("scene_coder produced no verified scene")
            or text.startswith("Offending lines:")
            or _LINE_ISSUE_RE.search(text)
        ):
            continue
        kept.append(text)
    return kept


# Cache immutable config.toml + prompt.md + skills/ bundle across coding retries.
@functools.cache
def _bundle() -> AgentBundle:
    """Load and validate the `scene_coder` declarative agent bundle."""
    return load_agent_bundle(_BUNDLE_DIR)


# Execute Scene Coder with harness-side static_guard and scene_linter verification.
async def run_scene_coder(
    *,
    blueprint: sm.SceneBlueprint,
    script_pack: LocalizedScriptPack,
    alignment: sm.AlignmentTrack,
    endpoint: ModelEndpointSpec,
    prior_source: str | None = None,
    repair_feedback: Sequence[str] = (),
    ctx: AgentRunContext,
) -> str:
    """Run `scene_coder` plain-code drafts, verify locally, and return verified Python source.

    Args:
        blueprint: Storyboard blueprint defining beats and visual intent.
        script_pack: Externalized localized strings and typography profile.
        alignment: Monotonic `AlignmentTrack` for `BeatClock` timing cues.
        endpoint: Resolved `ModelEndpointSpec` (initial or Attempt-3 escalated).
        prior_source: Optional previous scene source on repair retries.
        repair_feedback: Optional static-guard, Gate A, or Gate B feedback lines.
        ctx: Shared `AgentRunContext` supplying transport, ledger, and framework backend.

    Returns:
        Static-guard and lint-verified Manim scene Python source string.

    Raises:
        HumanEscalationError: If the agent invokes `escalate_to_human` with no prior source.
        StaticGuardError: If `_MAX_DRAFTS` consecutive drafts fail static verification.
        StudioError: On transport or fail-closed runtime errors.
    """
    # Bounded draft verification loop lives inside this Layer 2 slice, never Layer 3 facade.
    initial_fb = (
        _sanitize_prior_feedback(repair_feedback) if prior_source is not None else repair_feedback
    )
    cur_src, cur_fb = prior_source, cap_repair_feedback(initial_fb)
    allowed_keys = tuple(script_pack.strings)
    for draft_idx in range(_MAX_DRAFTS):
        prompt = build_scene_coder_prompt(
            blueprint,
            script_pack,
            alignment,
            prior_source=cur_src,
            repair_feedback=cur_fb,
        )
        res = await run_slice(_bundle(), AgentRequest(user_prompt=prompt), endpoint, ctx)
        try:
            raise_on_control(res)
        except HumanEscalationError as esc_err:
            # Recover from Try-1 missing-skill-resource escalations instead of aborting.
            if cur_src is None and not _is_recoverable_skill_escalation(esc_err):
                raise
            if cur_src is None:
                directive = (
                    "Do NOT probe missing skill assets or call escalate_to_human; "
                    "emit one complete ```python Scene block using your prompt and SKILL.md."
                )
            else:
                # Block premature escalation during prior_source repairs and force a code draft.
                directive = (
                    "Do NOT call escalate_to_human while repairing prior_source; "
                    "fix the listed issues directly and reply with one complete ```python block."
                )
            cur_fb = cap_repair_feedback([*cur_fb, directive])
            if draft_idx < _MAX_DRAFTS - 1:
                continue
            break
        code = extract_python_block(res.final_text)
        if code is None:
            # Prompt for a clean fenced Python script when only prose was returned.
            base_fb = _filter_non_line_feedback(cur_fb) if cur_src else cur_fb
            cur_fb = cap_repair_feedback(
                [
                    *base_fb,
                    "Reply with exactly ONE complete ```python fenced block containing "
                    "the full Scene source and nothing else.",
                ]
            )
            continue
        chk = check_scene_source(
            code,
            blueprint.visual_style,
            allowed_keys,
            expected_aspect=blueprint.aspect_profile,
        )
        if chk.get("ok"):
            return code
        cur_src = code
        cur_fb = cap_repair_feedback(
            [*_filter_non_line_feedback(cur_fb), *chk["issues"], *chk["fix_hints"]]
        )
    raise StaticGuardError(
        f"scene_coder produced no verified scene after {_MAX_DRAFTS} drafts: "
        f"{' | '.join(str(x) for x in cur_fb[-5:])}",
        candidate_source=cur_src,
    )


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_scene_coder"]
