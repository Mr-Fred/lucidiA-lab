"""Thin Context A & Studio composition root wiring adapters into pipelines.

Desktop -> Colab handoff: keep SQLite single-writer on desktop and export immutable
JSON briefs via `lucidia_tool approve <item_id> --briefs-dir <synced_drive_queue_dir>`.
Context B (`src.studio.graph` + `studio_cli_runner`) stays lazily imported (`google-adk`-free).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from src.adapters._batch_manifest import BATCH_CLI_FLAGS
from src.adapters.agy_triage_transport import build_triage_adapter_from_cli
from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.fakes.fake_ports import FakeBatchTriageLlm
from src.adapters.ffmpeg_postprod import VALID_MICRO_SFX_KINDS
from src.adapters.http_batch_client import HttpBatchClient
from src.adapters.ollama_transport import DEFAULT_OLLAMA_BASE_URL, OllamaJsonTransport
from src.adapters.robots_adapter import CachedRobotsGuard
from src.adapters.source_registry import SourceRegistry
from src.adapters.sqlite_repository import SqliteRepository
from src.adapters.tier1_feed_adapter import Tier1FeedAdapter
from src.adapters.tier2_doc_adapter import Tier2DocAdapter
from src.adapters.tier3_browser_adapter import PlaywrightBrowserAdapter, extract_catalog_entries
from src.application import CurationPipeline, DiscoveryPipeline
from src.curation.content_models import ContentArchetype, VideoFormat
from src.curation.exceptions import LucidiaError
from src.ports.llm_port import BatchTriageLlmPort

logger = logging.getLogger("lucidia_tool")
_DEFAULT_DB = "data/lucidia.db"

# Shared Studio delivery, runtime, budget, and Phase 3 Track B enrichment flags.
_ASPECT_CHOICES = ("auto", "16:9", "9:16", "LANDSCAPE_16X9", "PORTRAIT_9X16")
_ASPECT_FLAG: tuple[str, dict[str, Any]] = (
    "--aspect",
    {"choices": _ASPECT_CHOICES, "default": "auto"},
)
_STUDIO_COMMON_FLAGS: list[tuple[str, dict[str, Any]]] = [
    ("--agent-framework", {"default": "google_adk"}),
    ("--preview-quality", {"choices": ("low", "medium"), "default": "low"}),
    ("--burn-captions", {"action": "store_true"}),
    ("--encoding-profile", {"choices": ("standard", "data_saver"), "default": "standard"}),
    ("--bgm-path", {"default": None}),
    ("--bgm-volume-db", {"type": float, "default": None}),
    ("--accent-sfx", {"choices": tuple(sorted(VALID_MICRO_SFX_KINDS)), "default": "lock_on_ping"}),
    (
        "--palette",
        {"choices": ("auto", "editorial_light", "studio_dark"), "default": "editorial_light"},
    ),
    (
        "--remotion-gl",
        {
            "choices": ("auto", "swangle", "angle-egl", "angle", "egl", "swiftshader", "vulkan"),
            "default": "auto",
        },
    ),
    ("--openai-base-url", {"default": None}),
    ("--billing-month", {"default": None}),
    ("--allow-soft-override", {"action": "store_true"}),
    ("--dry-run-studio", {"action": "store_true"}),
    (
        "--media-worker-profile",
        {
            "choices": ("local_t4_v2", "local_l4_v2", "local_a100_v2", "hf_inference_v1"),
            "default": "local_l4_v2",
        },
    ),
    ("--keyframes", {"choices": ("auto", "on", "off"), "default": "auto"}),
    ("--media-rag", {"choices": ("auto", "on", "off"), "default": "auto"}),
    ("--enable-keyframes", {"action": "store_true"}),
    ("--enable-broll", {"action": "store_true"}),
    ("--enable-sfx", {"action": "store_true"}),
    ("--media-worker-url", {"default": None}),
    ("--concurrency", {"choices": ("auto", "1", "2"), "default": "auto"}),
    ("--gpu-lock-path", {"default": None}),
    ("--tts-provider", {"choices": ("auto", "chatterbox", "piper"), "default": None}),
]

# Per-command flags as data: (flag, argparse kwargs); every command also gets --db.
_FLAGS: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "discover": [("--sources", {"default": ""})],
    "triage": [
        ("--billing-month", {"default": None}),
        ("--profile", {"default": "francophone_africa_v1"}),
        ("--batch-size", {"type": int, "default": 8}),
        ("--limit", {"type": int, "default": 100}),
        ("--allow-soft-override", {"action": "store_true"}),
        ("--dry-run-llm", {"action": "store_true"}),
        ("--llm-backend", {"choices": ("auto", "agy", "ollama", "gemini"), "default": "auto"}),
        ("--model", {"default": None}),
        ("--ollama-url", {"default": DEFAULT_OLLAMA_BASE_URL}),
    ],
    "digest": [
        ("--out", {"default": "data/digests/gate1_digest.md"}),
        ("--limit", {"type": int, "default": 50}),
    ],
    "approve": [
        ("--briefs-dir", {"default": "data/briefs"}),
        ("--format", {"default": "DUAL_FUNNEL"}),
        (
            "--archetype",
            {
                "type": lambda s: "auto" if s.strip().lower() == "auto" else s.strip().upper(),
                "choices": ("auto", *(a.value for a in ContentArchetype)),
                "default": "auto",
            },
        ),
        ("--locales", {"default": "fr-FR,en-US"}),
        ("--terms", {"default": ""}),
    ],
    "budget": [("--billing-month", {"default": None})],
    "studio-draft": [
        ("--style", {"default": "REMOTION_MOTION"}),
        ("--profile", {"default": "auto"}),
        ("--reviews-dir", {"default": "data/reviews"}),
        ("--output-dir", {"default": "data/studio/renders"}),
        ("--session-db", {"default": "data/studio/adk_sessions.db"}),
        ("--artifacts-dir", {"default": "data/studio/artifacts"}),
        ("--draft-audio", {"action": "store_true"}),
        ("--mode", {"choices": ("single", "episode"), "default": "single"}),
        ("--target-minutes", {"type": float, "default": 4.0}),
        ("--episode-checkpoint-dir", {"default": None}),
        ("--drive-checkpoint-dir", {"default": None}),
        _ASPECT_FLAG,
        *_STUDIO_COMMON_FLAGS,
    ],
    "studio-resume": [
        ("--session-db", {"default": "data/studio/adk_sessions.db"}),
        ("--artifacts-dir", {"default": "data/studio/artifacts"}),
        ("--session-id", {"required": True}),
        ("--interrupt-id", {"required": True}),
        (
            "--decision",
            {
                "choices": ("approve", "revise", "reject", "retry_with_guidance", "abort"),
                "default": None,
            },
        ),
        ("--notes", {"default": ""}),
        ("--skip-unclear", {"action": "store_true"}),
        ("--profile", {"default": "auto"}),
        *_STUDIO_COMMON_FLAGS,
    ],
    "studio-smoke": [
        ("--profile", {"default": "auto"}),
        ("--locales", {"default": "en-US"}),
        ("--style", {"default": "REMOTION_MOTION"}),
        _ASPECT_FLAG,
        ("--artifacts-dir", {"default": "data/studio/artifacts"}),
        *_STUDIO_COMMON_FLAGS,
    ],
    "studio-batch": [*BATCH_CLI_FLAGS, *_STUDIO_COMMON_FLAGS],
    "studio-bench": [
        ("--models", {"required": True}),
        ("--profile", {"default": "local_ollama_gpu_v1"}),
        ("--briefs-dir", {"default": "data/briefs"}),
        ("--limit", {"type": int, "default": 10}),
        ("--locale", {"default": "en-US"}),
        ("--style", {"default": "MANIM_TECHNICAL"}),
        ("--out", {"default": "data/studio/bench.jsonl"}),
        ("--openai-base-url", {"default": None}),
        ("--billing-month", {"default": None}),
    ],
}
# Canonical positional argument names keyed by CLI subcommand.
_POSITIONALS: dict[str, str] = {
    "approve": "item_id",
    "studio-draft": "brief_json",
}


# Build the top-level argparse subcommand tree for Context A and Studio commands.
def build_parser() -> argparse.ArgumentParser:
    """Build the argparse tree for Context A and Studio CLI subcommands.

    Returns:
        Configured `ArgumentParser` with one required subcommand.
    """
    p = argparse.ArgumentParser(prog="lucidia_tool", description="Lucidia Lab CLI")
    sub = p.add_subparsers(dest="command", required=True)
    # Register --db, optional positional argument, and command-specific flags uniformly.
    for name, flags in _FLAGS.items():
        sp = sub.add_parser(name)
        sp.add_argument("--db", default=_DEFAULT_DB)
        if pos := _POSITIONALS.get(name):
            sp.add_argument(pos)
        for flag, kwargs in flags:
            sp.add_argument(flag, **kwargs)
    return p


# Parse comma-separated CLI flags into clean non-empty string tokens.
def _csv(raw: str) -> list[str]:
    """Split a comma-separated CLI value into stripped non-empty tokens.

    Args:
        raw: Comma-separated CLI option value.

    Returns:
        List of stripped non-empty string tokens.
    """
    return [t.strip() for t in raw.split(",") if t.strip()]


# Execute one Context A discovery run across allowlisted Tier 1-3 adapters.
async def _discover(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Run one discovery pass with HTTP/robots/browser resources scoped to the call.

    Args:
        args: Parsed CLI namespace containing `--sources`.
        repo: Active `SqliteRepository` persisting discovered items and revisions.
    """
    # Registry host allowlist is the single SSRF trust boundary for all tiers.
    reg = SourceRegistry()
    hosts = reg.all_allowed_hosts()
    robots = CachedRobotsGuard(allowed_hosts=hosts)
    # Async context manager guarantees the pooled httpx client is closed on any error.
    async with HttpBatchClient(allowed_hosts=hosts) as http:
        browser = PlaywrightBrowserAdapter(hosts)
        pipe = DiscoveryPipeline(
            registry=reg,
            storage=repo,
            feed_adapter=Tier1FeedAdapter(http, robots_guard=robots),
            doc_adapter=Tier2DocAdapter(http, browser_fetcher=browser, robots_guard=robots),
            browser_adapter=browser,
            catalog_extractor=extract_catalog_entries,
        )
        print(await pipe.run(source_ids=_csv(args.sources) or None))


# Execute Stage-0/1 editorial triage across dry-run, agy, Ollama, or Gemini.
async def _triage(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Run Stage-0/1 triage across dry-run, agy, local Ollama, or paid Gemini backends.

    Args:
        args: Parsed CLI namespace containing triage flags and backend options.
        repo: Active `SqliteRepository` backing items, evaluations, and budget ledger.
    """
    llm: BatchTriageLlmPort
    # Propagate explicit --billing-month into the adapter to prevent wall-clock drift.
    billing_month_fn: Callable[[], str] | None = None
    if args.billing_month is not None:
        fixed_month = str(args.billing_month)

        def _fixed_billing_month() -> str:
            """Return the CLI-supplied `YYYY-MM` billing month override."""
            return fixed_month

        billing_month_fn = _fixed_billing_month

    # Short-circuit --dry-run-llm before probing any backend; else resolve auto/explicit.
    if args.dry_run_llm:
        llm, guard, model, rec_fb = FakeBatchTriageLlm(), None, "dry-run-fake-llm", False
    else:
        llm, guard, model, rec_fb = await build_triage_adapter_from_cli(
            args,
            repo,
            billing_month_fn=billing_month_fn,
            budget_guard_factory=MonthlyBudgetGuard,
            ollama_transport_cls=OllamaJsonTransport,
        )
    pipe = CurationPipeline(
        storage=repo, llm=llm, budget_guard=guard, model_name=model, record_fallback_cost=rec_fb
    )
    print(
        await pipe.run_triage(
            profile_id=args.profile,
            billing_month=args.billing_month,
            allow_soft_override=args.allow_soft_override,
            batch_size=args.batch_size,
            limit=args.limit,
        )
    )


# Dispatch parsed CLI subcommand using the caller-owned SQLite repository.
async def _dispatch(args: argparse.Namespace, repo: SqliteRepository) -> int:
    """Route one parsed subcommand to its handler using the shared repository.

    Args:
        args: Parsed CLI namespace identifying the active subcommand and flags.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.
    """
    # Dispatch Context A and lazy Studio subcommands cleanly while keeping repo in caller.
    if args.command == "discover":
        await _discover(args, repo)
    elif args.command == "triage":
        await _triage(args, repo)
    elif args.command in {"studio-draft", "studio-resume", "studio-smoke"}:
        # Import Studio CLI runner lazily so Context A stays free of Studio/ADK deps.
        from src.adapters.studio_cli_runner import (
            run_studio_draft,
            run_studio_resume,
            run_studio_smoke,
        )

        if args.command == "studio-draft":
            await run_studio_draft(args, repo)
        elif args.command == "studio-resume":
            await run_studio_resume(args, repo)
        else:
            await run_studio_smoke(args, repo)
    elif args.command == "studio-batch":
        # Import batch runner lazily so Context A stays free of Studio/ADK deps.
        from src.adapters.batch_runner import run_studio_batch

        return await run_studio_batch(args, repo)
    elif args.command == "studio-bench":
        # Import bench harness lazily so Context A commands load zero Studio/agent deps.
        from src.adapters.studio_model_bench import run_studio_bench

        await run_studio_bench(args, repo)
    elif args.command == "budget":
        month = args.billing_month or time.strftime("%Y-%m")
        print(f"{month}: USD {repo.get_monthly_spend_usd(month):.4f}")
    else:
        pipe = CurationPipeline(storage=repo, llm=FakeBatchTriageLlm())
        if args.command == "digest":
            print(pipe.export_gate1_digest(Path(args.out), limit=args.limit))
            return 0
        brief, path = pipe.approve_and_export_brief(
            args.item_id,
            Path(args.briefs_dir),
            target_locales=_csv(args.locales),
            target_format=VideoFormat[args.format.strip().upper()],
            content_archetype=(
                None if args.archetype == "auto" else ContentArchetype(args.archetype)
            ),
            preserved_tech_terms=_csv(args.terms),
        )
        print(f"{brief.brief_id} -> {path}")
    return 0


async def run_async_cli(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, own the SQLite lifetime, and dispatch one subcommand.

    Args:
        argv: Optional argument vector (defaults to `sys.argv[1:]`).

    Returns:
        Process exit code (`0` success, `1` on a `LucidiaError`, `2` on usage errors).
    """
    args = build_parser().parse_args(argv)
    # Ensure the DB directory exists before SQLite opens the WAL file.
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    try:
        with SqliteRepository(args.db) as repo:
            return await _dispatch(args, repo)
    except (LucidiaError, ValueError, KeyError) as err:
        # Fail closed with a clear message and no traceback.
        logger.error("lucidia_tool %s failed: %s", args.command, err)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Synchronous entry point wrapping `run_async_cli` in `asyncio.run`.

    Args:
        argv: Optional argument vector override.

    Returns:
        Process exit code.
    """
    # Lazy %-style logging only; secrets are never formatted into messages.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(run_async_cli(argv))


if __name__ == "__main__":
    sys.exit(main())
