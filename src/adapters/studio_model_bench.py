"""Local Ollama model comparison benchmark (`src.adapters.studio_model_bench`).

Measures per-stage success rate, first-call scene lint pass rate, LLM turn
counts, token consumption, and wall-clock latency across local open-weight
Ollama candidates without importing `google.adk` directly.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from src.adapters.agent_runtime import (
    ChatMessage,
    ChatResponse,
    DefaultStudioChatTransport,
    StudioChatTransport,
    ToolDeclaration,
)
from src.adapters.agents import AgentRunContext
from src.adapters.agents.blueprint_architect import run_blueprint_architect
from src.adapters.agents.locale_translator import run_locale_translator
from src.adapters.agents.manim_coder import run_manim_coder
from src.adapters.ollama_transport import DEFAULT_OLLAMA_BASE_URL
from src.adapters.sqlite_repository import SqliteRepository
from src.adapters.studio_cli_runner import (
    _load_verified_brief,
    build_smoke_brief,
    resolve_visual_style,
)
from src.curation.exceptions import BudgetExceededError, LucidiaError
from src.curation.locale_policy import resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief
from src.ports.storage_port import StoragePort
from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec, NodeRole, get_model_routing_profile
from src.studio.models import AlignmentTrack, VisualStyle, WordTiming

type BenchStage = Literal["blueprint", "translate", "scene"]


# Frozen per-stage benchmark observation written to JSONL and summarized.
@dataclass(frozen=True)
class BenchRow:
    """Single stage execution record produced by `run_model_bench()`."""

    model: str
    brief_id: str
    stage: BenchStage
    ok: bool
    error: str
    calls: int
    input_tokens: int
    output_tokens: int
    seconds: float


# Transport wrapper accumulating per-stage call, token, and latency telemetry.
class _MeteredTransport:
    """Transparent `StudioChatTransport` wrapper tracking calls, tokens, and seconds."""

    def __init__(self, inner: StudioChatTransport) -> None:
        """Wrap `inner` transport while exposing mutable per-stage counters."""
        self._inner = inner
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.seconds = 0.0

    def reset_stage(self) -> None:
        """Reset cumulative counters before launching the next stage."""
        self.calls = self.input_tokens = self.output_tokens = 0
        self.seconds = 0.0

    def metrics(self) -> tuple[int, int, int, float]:
        """Return `(calls, input_tokens, output_tokens, rounded_seconds)`."""
        return self.calls, self.input_tokens, self.output_tokens, round(self.seconds, 4)

    async def chat(
        self,
        *,
        endpoint: ModelEndpointSpec,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Delegate completion to `inner` and accumulate stage token/latency counters."""
        t0 = time.perf_counter()
        resp = await self._inner.chat(
            endpoint=endpoint,
            messages=messages,
            tools=tools,
            json_mode=json_mode,
            think=think,
            thinking_token_budget=thinking_token_budget,
        )
        # Accumulate wall latency and exact token usage across turns in this stage.
        self.seconds += time.perf_counter() - t0
        self.calls += 1
        self.input_tokens += resp.input_tokens
        self.output_tokens += resp.output_tokens
        return resp


# Aggregate per-model success, first-call coding, median calls, tokens, and latency.
def bench_summary(rows: Sequence[BenchRow]) -> dict[str, dict[str, Any]]:
    """Compute per-model summary metrics from `BenchRow` records.

    Args:
        rows: Ordered `BenchRow` results from one `run_model_bench()` sweep.

    Returns:
        Dictionary mapping each model identifier to aggregated reliability and
        token/latency metrics.
    """
    by_model: dict[str, list[BenchRow]] = defaultdict(list)
    for row in rows:
        by_model[row.model].append(row)

    out: dict[str, dict[str, Any]] = {}
    for model, m_rows in by_model.items():
        # Index rows by brief_id first so end-to-end completion reflects all 3 stages.
        by_brief: dict[str, dict[BenchStage, BenchRow]] = defaultdict(dict)
        for row in m_rows:
            by_brief[row.brief_id][row.stage] = row

        n_briefs = max(1, len(by_brief))
        e2e_ok = sum(
            1
            for stages in by_brief.values()
            if all(s in stages and stages[s].ok for s in ("blueprint", "translate", "scene"))
        )
        # Aggregate per-stage rates alongside first-call scene coding reliability.
        bp_rows = [r for r in m_rows if r.stage == "blueprint"]
        tr_rows = [r for r in m_rows if r.stage == "translate"]
        sc_rows = [r for r in m_rows if r.stage == "scene"]
        sc_first = sum(1 for r in sc_rows if r.ok and r.calls == 1)
        in_tok = sum(r.input_tokens for r in m_rows)
        out_tok = sum(r.output_tokens for r in m_rows)
        tot_sec = sum(r.seconds for r in m_rows)
        out[model] = {
            "briefs": len(by_brief),
            "e2e_success_rate": round(e2e_ok / n_briefs, 4),
            "blueprint_success_rate": round(sum(r.ok for r in bp_rows) / max(1, len(bp_rows)), 4),
            "translate_success_rate": round(sum(r.ok for r in tr_rows) / max(1, len(tr_rows)), 4),
            "scene_success_rate": round(sum(r.ok for r in sc_rows) / max(1, len(sc_rows)), 4),
            "scene_first_call_rate": round(sc_first / max(1, len(sc_rows)), 4),
            "median_scene_calls": float(statistics.median([r.calls for r in sc_rows]))
            if sc_rows
            else 0.0,
            "total_input_tokens": in_tok,
            "total_output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "mean_seconds_per_brief": round(tot_sec / n_briefs, 4),
        }
    return out


# Build synthetic monotonic AlignmentTrack so manim_coder runs without Piper/Whisper latency.
def _synthetic_alignment(locale: str, narration_texts: Sequence[str]) -> AlignmentTrack:
    """Construct a deterministic `0.5s/word` `AlignmentTrack` from localized narration."""
    words_txt = [tok for line in narration_texts for tok in line.split() if tok.strip()] or ["cue"]
    timings = tuple(
        WordTiming(word=tok, start=idx * 0.5, end=(idx + 1) * 0.5)
        for idx, tok in enumerate(words_txt)
    )
    total_dur = max(1.0, len(timings) * 0.5)
    return AlignmentTrack(locale=locale, words=timings, total_duration_seconds=total_dur)


# Sweep candidate Ollama model tags sequentially across curated SynthesisBrief fixtures.
async def run_model_bench(
    *,
    models: Sequence[str],
    briefs: Sequence[SynthesisBrief],
    profile_id: str = "local_ollama_gpu_v1",
    visual_style: VisualStyle = VisualStyle.MANIM_TECHNICAL,
    locale: str = "en-US",
    transport: StudioChatTransport | None = None,
    storage: StoragePort | None = None,
    billing_month: str = "",
) -> list[BenchRow]:
    """Benchmark multiple local Ollama models across blueprint, translate, and scene stages.

    Args:
        models: Ordered candidate Ollama model tags (e.g. `["gemma4:e4b", "gpt-oss:20b"]`).
        briefs: Validated `SynthesisBrief` inputs evaluated per model.
        profile_id: Local routing profile supplying base Ollama timeouts and URLs.
        visual_style: Target rendering style (`MANIM_TECHNICAL` default).
        locale: Target BCP-47 locale evaluated across localization and coding stages.
        transport: Optional `StudioChatTransport` seam for hermetic tests.
        storage: Optional `StoragePort` receiving `$0.00` ledger rows.
        billing_month: `YYYY-MM` period recorded in ledger entries.

    Returns:
        Ordered list of `BenchRow` observations covering executed stages.

    Raises:
        BudgetExceededError: Propagated untouched if a configured budget guard triggers.
        StudioError: If `profile_id` includes any non-Ollama paid provider endpoint.
    """
    profile = get_model_routing_profile(profile_id)
    base_bp = profile.resolve(NodeRole.BLUEPRINT_ARCHITECT)
    base_tr = profile.resolve(NodeRole.LOCALE_TRANSLATOR)
    base_sc = profile.resolve(NodeRole.SCENE_CODER_INITIAL)
    # Fail closed: studio-bench refuses paid remote profiles so local sweeps cost USD 0.0.
    if any(
        (ep.provider not in {"ollama", "openai_compat"}) or not ep.zero_cost_local
        for ep in (base_bp, base_tr, base_sc)
    ):
        raise StudioError(
            "studio-bench only supports local Ollama or local openai_compat profiles ($0)."
        )

    fp = resolve_locale_font_profile(locale)
    raw_transport = transport if transport is not None else DefaultStudioChatTransport()
    metered = _MeteredTransport(raw_transport)
    ctx = AgentRunContext(transport=metered, storage=storage, billing_month=billing_month)
    rows: list[BenchRow] = []
    # Flush the prior model explicitly between distinct model tags to reclaim VRAM.
    prev_model: str | None = None
    bench_base_url = base_bp.base_url or DEFAULT_OLLAMA_BASE_URL

    # Run models and briefs sequentially so a single local GPU serves without VRAM thrashing.
    for raw_model in models:
        model = raw_model.strip()
        if not model:
            continue
        if base_bp.provider == "ollama" and prev_model is not None and prev_model != model:
            unload_fn = getattr(raw_transport, "unload_ollama_model", None)
            if callable(unload_fn):
                await unload_fn(prev_model, base_url=bench_base_url)
        prev_model = model
        ep_bp = base_bp.model_copy(update={"model_name": model})
        ep_tr = base_tr.model_copy(update={"model_name": model})
        ep_sc = base_sc.model_copy(update={"model_name": model})

        for brief in briefs:
            # Stage 1: Storyboard blueprint synthesis.
            metered.reset_stage()
            bp = None
            try:
                bp = await run_blueprint_architect(
                    brief=brief,
                    visual_style=visual_style,
                    aspect_profile=_bp_aspect(brief),
                    endpoint=ep_bp,
                    ctx=ctx,
                )
                c, in_t, out_t, sec = metered.metrics()
                rows.append(
                    BenchRow(model, brief.brief_id, "blueprint", True, "", c, in_t, out_t, sec)
                )
            except BudgetExceededError:
                raise
            except LucidiaError as err:
                # Record failure and skip downstream stages dependent on missing blueprint.
                c, in_t, out_t, sec = metered.metrics()
                rows.append(
                    BenchRow(
                        model,
                        brief.brief_id,
                        "blueprint",
                        False,
                        str(err)[:300],
                        c,
                        in_t,
                        out_t,
                        sec,
                    )
                )
                continue

            # Stage 2: Native localization with X1000X preservation.
            metered.reset_stage()
            pack = None
            try:
                pack = await run_locale_translator(
                    brief=brief, blueprint=bp, font_profile=fp, endpoint=ep_tr, ctx=ctx
                )
                c, in_t, out_t, sec = metered.metrics()
                rows.append(
                    BenchRow(model, brief.brief_id, "translate", True, "", c, in_t, out_t, sec)
                )
            except BudgetExceededError:
                raise
            except LucidiaError as err:
                # Record localization failure and skip Stage 3 scene coding requiring a pack.
                c, in_t, out_t, sec = metered.metrics()
                rows.append(
                    BenchRow(
                        model,
                        brief.brief_id,
                        "translate",
                        False,
                        str(err)[:300],
                        c,
                        in_t,
                        out_t,
                        sec,
                    )
                )
                continue

            # Stage 3: Plain-code scene generation with local static/lint self-repair.
            metered.reset_stage()
            align = _synthetic_alignment(fp.locale, list(pack.narration_beats.values()))
            try:
                await run_manim_coder(
                    blueprint=bp, script_pack=pack, alignment=align, endpoint=ep_sc, ctx=ctx
                )
                c, in_t, out_t, sec = metered.metrics()
                rows.append(BenchRow(model, brief.brief_id, "scene", True, "", c, in_t, out_t, sec))
            except BudgetExceededError:
                raise
            except LucidiaError as err:
                # Record scene-coding failure observation for this model and brief.
                c, in_t, out_t, sec = metered.metrics()
                rows.append(
                    BenchRow(
                        model, brief.brief_id, "scene", False, str(err)[:300], c, in_t, out_t, sec
                    )
                )
    return rows


# Map target SynthesisBrief video format cleanly to AspectProfile without ADK imports.
def _bp_aspect(brief: SynthesisBrief) -> Any:
    """Resolve `AspectProfile` corresponding to `brief.target_format`.

    Args:
        brief: Verified `SynthesisBrief` specifying `target_format`.

    Returns:
        Matching `AspectProfile` (`PORTRAIT_9X16` or `LANDSCAPE_16X9`).
    """
    from src.curation.content_models import VideoFormat
    from src.studio.models import AspectProfile

    return (
        AspectProfile.PORTRAIT_9X16
        if brief.target_format is VideoFormat.SHORT_ONLY
        else AspectProfile.LANDSCAPE_16X9
    )


# CLI entrypoint loading verified briefs, running benchmark sweep, and writing JSONL report.
async def run_studio_bench(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Run `studio-bench` CLI subcommand across specified local Ollama model tags.

    Args:
        args: Parsed CLI namespace containing `--models`, `--briefs-dir`, `--out`, etc.
        repo: Active `SqliteRepository` passed into agent contexts for ledger tracking.
    """
    models = [m.strip() for m in str(args.models).split(",") if m.strip()]
    if not models:
        raise StudioError("--models must contain at least one Ollama model tag.")
    brief_paths = sorted(Path(args.briefs_dir).glob("*.json"))[: max(1, int(args.limit))]
    # Fall back to deterministic smoke brief when no approved brief JSON files exist locally.
    briefs = [_load_verified_brief(p) for p in brief_paths] or [build_smoke_brief([args.locale])]
    style = resolve_visual_style(args.style)
    # Flush the final benchmarked model from VRAM when the standalone CLI exits.
    chat_transport = DefaultStudioChatTransport(
        openai_base_url=getattr(args, "openai_base_url", None)
    )
    try:
        rows = await run_model_bench(
            models=models,
            briefs=briefs,
            profile_id=str(args.profile),
            visual_style=style,
            locale=str(args.locale),
            transport=chat_transport,
            storage=repo,
            billing_month=args.billing_month or "",
        )
    finally:
        await chat_transport.flush_active_ollama_model()
    # Persist ordered bench rows as JSONL alongside stdout summary table.
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    jsonl = "\n".join(json.dumps(asdict(r), ensure_ascii=False) for r in rows)
    out_path.write_text(f"{jsonl}\n" if jsonl else "", encoding="utf-8")
    print(json.dumps({"rows": len(rows), "summary": bench_summary(rows)}, indent=2))


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = ["BenchRow", "bench_summary", "run_model_bench", "run_studio_bench"]
