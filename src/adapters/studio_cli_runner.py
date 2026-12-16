"""Lazy Studio CLI composition helpers (`src.adapters.studio_cli_runner`).

Keeps `lucidia_tool.py` lean (`<= 350` non-empty lines) and isolates Context B
adapter wiring while lazily importing `src.studio.graph.StudioGraphOrchestrator`
so Context A commands remain free of `google-adk`.
"""

from __future__ import annotations

import argparse
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.fakes.fake_studio_ports import (
    FakeAudioTranscriptionPort,
    FakeRendererPort,
    FakeSceneCoderPort,
    FakeScriptSynthesisPort,
    FakeTtsPort,
    FakeVisionCriticPort,
)
from src.adapters.manim_renderer_adapter import ManimRendererAdapter
from src.adapters.sqlite_repository import SqliteRepository
from src.adapters.studio_audio_adapter import LocalFasterWhisperAdapter, StudioTtsAdapter
from src.adapters.studio_llm_adapter import StudioLlmAdapter
from src.curation.exceptions import LucidiaError, SchemaValidationError
from src.curation.synthesis_brief import SynthesisBrief, verify_brief_integrity
from src.ports.studio_port import AudioTranscriptionResult
from src.studio.exceptions import StudioError
from src.studio.graph_state import StudioGraphCheckpoint
from src.studio.model_routing import get_model_routing_profile
from src.studio.models import AlignmentTrack, VisualStyle, WordTiming


# Return a deterministic billing-month clock callback when `--billing-month` is set.
def _fixed_month_fn(billing_month: str | None) -> Callable[[], str] | None:
    """Build an optional deterministic billing-month callback from `--billing-month`.

    Args:
        billing_month: Optional `YYYY-MM` CLI override.

    Returns:
        Zero-arg callable returning `billing_month`, or `None`.
    """
    if billing_month is None:
        return None
    fixed = str(billing_month)

    def _get() -> str:
        """Return the fixed CLI billing month override.

        Returns:
            Explicit `YYYY-MM` billing period string.
        """
        return fixed

    return _get


# Load and SHA-256-verify a Context A -> Context B SynthesisBrief JSON file.
def _load_verified_brief(brief_path: Path) -> SynthesisBrief:
    """Load a `SynthesisBrief` JSON artifact and verify its canonical SHA-256 hash.

    Args:
        brief_path: Path to the Context A `SynthesisBrief` JSON file.

    Returns:
        Checksum-verified immutable `SynthesisBrief`.

    Raises:
        LucidiaError: If the file cannot be read.
        SchemaValidationError: If JSON schema or SHA-256 verification fails.
    """
    try:
        raw = brief_path.read_text(encoding="utf-8")
    except OSError as err:
        raise LucidiaError(f"Failed reading brief {brief_path}: {err}") from err
    try:
        brief = SynthesisBrief.model_validate_json(raw)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid SynthesisBrief JSON in {brief_path}: {err}") from err
    # Reject tampered handoff artifacts fail-closed before Studio orchestration runs.
    if not verify_brief_integrity(brief):
        raise SchemaValidationError(f"Brief SHA-256 integrity check failed for {brief_path}.")
    return brief


# Write UTF-8 JSON atomically to avoid truncated checkpoints on crash.
def _atomic_write_json(out_path: Path, payload: str) -> None:
    """Atomically write UTF-8 JSON to `out_path` via a closed same-dir temp file.

    Args:
        out_path: Destination JSON file path.
        payload: UTF-8 JSON payload string.

    Raises:
        LucidiaError: If directory creation or atomic replacement fails.
    """
    # Close temporary handle prior to os.replace so Windows never locks the file.
    tmp_name: str | None = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=out_path.parent, prefix=".tmp-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(payload)
            tmp.flush()
        os.replace(tmp_name, out_path)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise LucidiaError(f"Failed writing JSON file {out_path}: {err}") from err


# Build pre-aligned fake ASR responses when running Studio CLI in dry-run mode.
def _seed_dry_run_asr(ckpt: StudioGraphCheckpoint | None) -> FakeAudioTranscriptionPort:
    """Seed `FakeAudioTranscriptionPort` with aligned narration text for `--dry-run-studio`.

    Args:
        ckpt: Optional `StudioGraphCheckpoint` supplying ordered locale packs.

    Returns:
        Pre-seeded `FakeAudioTranscriptionPort` passing Stage B Audio QA cleanly.
    """
    if ckpt is None:
        return FakeAudioTranscriptionPort()
    outcomes: list[AudioTranscriptionResult] = []
    # Match Stage B's exact expected narration order so dry-run Audio QA passes cleanly.
    for loc, pack in ckpt.locale_packs.items():
        nb = pack.narration_beats
        expected = " ".join(nb[b.beat_id] for b in ckpt.blueprint.beats if b.beat_id in nb) or (
            " ".join(nb.values())
        )
        tokens = [t for t in expected.split() if t] or ["lucidia"]
        words = tuple(
            WordTiming(word=tok, start=float(i) * 0.5, end=float(i + 1) * 0.5)
            for i, tok in enumerate(tokens)
        )
        track = AlignmentTrack(
            locale=loc, words=words, total_duration_seconds=max(1.0, float(len(words)) * 0.5)
        )
        outcomes.append(AudioTranscriptionResult(locale=loc, transcript=expected, alignment=track))
    return FakeAudioTranscriptionPort(outcomes=outcomes)


# Lazily import ADK 2.0 orchestrator and wire dry-run or live Studio adapters.
def _build_studio_orchestrator(
    args: argparse.Namespace, repo: SqliteRepository, *, ckpt: StudioGraphCheckpoint | None = None
) -> Any:
    """Lazily import `StudioGraphOrchestrator` and wire dry-run or concrete Studio ports.

    Args:
        args: Parsed CLI namespace supplying routing, dry-run, and budget flags.
        repo: Active `SqliteRepository` backing budget ledger reads and writes.
        ckpt: Optional `StudioGraphCheckpoint` used to seed dry-run ASR alignments.

    Returns:
        Configured `StudioGraphOrchestrator` instance.
    Raises:
        StudioError: If optional `.[studio]` (`google-adk`) extra is not installed.
    """
    # Keep `google.adk` quarantined and fail cleanly if optional `.[studio]` is absent.
    try:
        from src.studio.graph import StudioGraphOrchestrator
    except ImportError as err:
        raise StudioError(
            "Studio commands require `google-adk`; install optional extra `.[studio]`."
        ) from err

    month_fn = _fixed_month_fn(args.billing_month)
    routing = get_model_routing_profile(args.profile)
    # Return fake ports in dry-run mode so offline smoke runs touch zero APIs.
    if args.dry_run_studio:
        return StudioGraphOrchestrator(
            routing=routing,
            script_port=FakeScriptSynthesisPort(),
            tts_port=FakeTtsPort(),
            transcription_port=_seed_dry_run_asr(ckpt),
            coder_port=FakeSceneCoderPort(),
            renderer_port=FakeRendererPort(),
            vision_port=FakeVisionCriticPort(),
            budget_guard=None,
            billing_month_fn=month_fn,
            allow_soft_override=bool(args.allow_soft_override),
        )
    # Wire concrete Phase 2 adapters and MonthlyBudgetGuard for live Studio execution.
    llm_adapter = StudioLlmAdapter(storage=repo, billing_month_fn=month_fn)
    return StudioGraphOrchestrator(
        routing=routing,
        script_port=llm_adapter,
        tts_port=StudioTtsAdapter(storage=repo, billing_month_fn=month_fn),
        transcription_port=LocalFasterWhisperAdapter(),
        coder_port=llm_adapter,
        renderer_port=ManimRendererAdapter(),
        vision_port=llm_adapter,
        budget_guard=MonthlyBudgetGuard(repo),
        billing_month_fn=month_fn,
        allow_soft_override=bool(args.allow_soft_override),
    )


# Execute Stage A blueprint, localization, Gate 2 export, and checkpoint write.
async def run_studio_draft(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Run Studio Stage A to export Gate 2 Markdown sheets and a resumable checkpoint.

    Args:
        args: Parsed CLI namespace for `studio-draft`.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.
    """
    brief = _load_verified_brief(Path(args.brief_json))
    style = VisualStyle[args.style.strip().upper()]
    orch = _build_studio_orchestrator(args, repo)
    result = await orch.run(
        brief=brief,
        reviews_dir=Path(args.reviews_dir),
        visual_style=style,
        gate2_approved=False,
        billing_month=args.billing_month,
    )
    # Atomically persist Stage A checkpoint JSON before returning HITL Gate 2 paths.
    ckpt_out = Path(args.checkpoint_out)
    _atomic_write_json(ckpt_out, result.checkpoint.model_dump_json(indent=2))
    print(
        f"{result.status.value} checkpoint={ckpt_out} "
        f"reviews={sorted(result.review_paths.values())}"
    )


# Resume an approved checkpoint through Stage B Audio QA and Stage C rendering.
async def run_studio_render(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Resume a Stage A checkpoint through Stage B Audio QA and Stage C rendering.

    Args:
        args: Parsed CLI namespace for `studio-render`.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.

    Raises:
        LucidiaError: If the checkpoint file cannot be read.
        SchemaValidationError: If the checkpoint JSON is invalid.
    """
    brief = _load_verified_brief(Path(args.brief_json))
    ckpt_path = Path(args.checkpoint_json)
    try:
        ckpt_raw = ckpt_path.read_text(encoding="utf-8")
    except OSError as err:
        raise LucidiaError(f"Failed reading checkpoint {ckpt_path}: {err}") from err
    # Validate checkpoint schema strictly before handing off to ADK orchestrator.
    try:
        ckpt = StudioGraphCheckpoint.model_validate_json(ckpt_raw)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid checkpoint JSON in {ckpt_path}: {err}") from err

    orch = _build_studio_orchestrator(args, repo, ckpt=ckpt)
    result = await orch.run(
        brief=brief,
        reviews_dir=Path(args.reviews_dir),
        visual_style=ckpt.visual_style,
        aspect_profile=ckpt.aspect_profile,
        gate2_approved=bool(args.approve_gate2),
        checkpoint=ckpt,
        draft_audio=bool(args.draft_audio),
        output_dir=args.output_dir,
        billing_month=args.billing_month,
    )
    summary = {
        loc: (res.status, res.artifact.final_mp4_path if res.artifact is not None else None)
        for loc, res in result.locale_results.items()
    }
    print(f"{result.status.value} locales={summary}")
    # Print Stage C retry counts and tail rescue reasons for non-approved locales.
    for loc, res in result.locale_results.items():
        if res.status != "APPROVED":
            print(
                f"rescue locale={loc} compile_tries={res.compile_tries} "
                f"visual_tries={res.visual_tries} reasons={list(res.rescue_reasons[-3:])}"
            )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["run_studio_draft", "run_studio_render"]
