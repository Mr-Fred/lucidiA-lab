"""Thin Context A & Studio composition root wiring adapters into pipelines.

This is the only module that instantiates concrete adapters; Context A orchestration
lives in `src/application/`, and Context B (`src.studio.graph` + `studio_cli_runner`)
is imported lazily inside Studio handlers so Context A stays free of `google-adk`.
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

from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.fakes.fake_ports import FakeBatchTriageLlm
from src.adapters.gemini_triage_adapter import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_OLLAMA_MODEL,
    GeminiBatchTriageAdapter,
)
from src.adapters.http_batch_client import HttpBatchClient
from src.adapters.ollama_transport import DEFAULT_OLLAMA_BASE_URL, OllamaJsonTransport
from src.adapters.robots_adapter import CachedRobotsGuard
from src.adapters.source_registry import SourceRegistry
from src.adapters.sqlite_repository import SqliteRepository
from src.adapters.tier1_feed_adapter import Tier1FeedAdapter
from src.adapters.tier2_doc_adapter import Tier2DocAdapter
from src.adapters.tier3_browser_adapter import PlaywrightBrowserAdapter, extract_catalog_entries
from src.application import CurationPipeline, DiscoveryPipeline
from src.curation.content_models import VideoFormat
from src.curation.exceptions import LucidiaError
from src.ports.llm_port import BatchTriageLlmPort

logger = logging.getLogger("lucidia_tool")
_DEFAULT_DB = "data/lucidia.db"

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
        ("--llm-backend", {"choices": ("gemini", "ollama"), "default": "gemini"}),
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
        ("--locales", {"default": "fr-FR,en-US"}),
        ("--terms", {"default": ""}),
    ],
    "budget": [("--billing-month", {"default": None})],
    "studio-draft": [
        ("--style", {"default": "MANIM_TECHNICAL"}),
        ("--profile", {"default": "hybrid_ultra_v1"}),
        ("--reviews-dir", {"default": "data/reviews"}),
        ("--output-dir", {"default": "data/studio/renders"}),
        ("--session-db", {"default": "data/studio/adk_sessions.db"}),
        ("--artifacts-dir", {"default": "data/studio/artifacts"}),
        ("--draft-audio", {"action": "store_true"}),
        ("--agent-framework", {"default": "google_adk"}),
        # Video delivery overrides (aspect, burned-in captions, mobile bitrate, optional BGM).
        ("--preview-quality", {"choices": ("low", "medium"), "default": "low"}),
        (
            "--aspect",
            {
                "choices": ("auto", "16:9", "9:16", "LANDSCAPE_16X9", "PORTRAIT_9X16"),
                "default": "auto",
            },
        ),
        ("--burn-captions", {"action": "store_true"}),
        ("--encoding-profile", {"choices": ("standard", "data_saver"), "default": "standard"}),
        ("--bgm-path", {"default": None}),
        ("--bgm-volume-db", {"type": float, "default": -22.0}),
        ("--openai-base-url", {"default": None}),
        ("--billing-month", {"default": None}),
        ("--allow-soft-override", {"action": "store_true"}),
        ("--dry-run-studio", {"action": "store_true"}),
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
        ("--profile", {"default": "hybrid_ultra_v1"}),
        ("--agent-framework", {"default": "google_adk"}),
        ("--preview-quality", {"choices": ("low", "medium"), "default": "low"}),
        ("--burn-captions", {"action": "store_true"}),
        ("--encoding-profile", {"choices": ("standard", "data_saver"), "default": "standard"}),
        ("--bgm-path", {"default": None}),
        ("--bgm-volume-db", {"type": float, "default": -22.0}),
        ("--openai-base-url", {"default": None}),
        ("--billing-month", {"default": None}),
        ("--allow-soft-override", {"action": "store_true"}),
        ("--dry-run-studio", {"action": "store_true"}),
    ],
    "studio-smoke": [
        ("--profile", {"default": "local_ollama_gpu_v1"}),
        ("--locales", {"default": "en-US"}),
        ("--style", {"default": "MANIM_TECHNICAL"}),
        ("--agent-framework", {"default": "google_adk"}),
        ("--preview-quality", {"choices": ("low", "medium"), "default": "low"}),
        (
            "--aspect",
            {
                "choices": ("auto", "16:9", "9:16", "LANDSCAPE_16X9", "PORTRAIT_9X16"),
                "default": "auto",
            },
        ),
        ("--burn-captions", {"action": "store_true"}),
        ("--encoding-profile", {"choices": ("standard", "data_saver"), "default": "standard"}),
        ("--bgm-path", {"default": None}),
        ("--bgm-volume-db", {"type": float, "default": -22.0}),
        ("--openai-base-url", {"default": None}),
        ("--artifacts-dir", {"default": "data/studio/artifacts"}),
        ("--billing-month", {"default": None}),
        ("--allow-soft-override", {"action": "store_true"}),
        ("--dry-run-studio", {"action": "store_true"}),
    ],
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


# Execute Stage-0/1 editorial triage across dry-run, Ollama, or Gemini.
async def _triage(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Run Stage-0/1 triage across dry-run, local Ollama, or paid Gemini backends.

    Args:
        args: Parsed CLI namespace containing triage flags and backend options.
        repo: Active `SqliteRepository` backing items, evaluations, and budget ledger.
    """
    llm: BatchTriageLlmPort
    guard: MonthlyBudgetGuard | None
    # Propagate explicit --billing-month into the adapter to prevent wall-clock drift.
    billing_month_fn: Callable[[], str] | None = None
    if args.billing_month is not None:
        fixed_month = str(args.billing_month)

        def _fixed_billing_month() -> str:
            """Return the CLI-supplied `YYYY-MM` billing month override.

            Returns:
                Explicit billing month string from `--billing-month`.
            """
            return fixed_month

        billing_month_fn = _fixed_billing_month

    # Route triage backend by --dry-run-llm, --llm-backend=ollama, or paid Gemini.
    if args.dry_run_llm:
        llm, guard, model, rec_fb = FakeBatchTriageLlm(), None, "dry-run-fake-llm", False
    elif args.llm_backend == "ollama":
        model = (args.model or DEFAULT_OLLAMA_MODEL).strip()
        llm = GeminiBatchTriageAdapter(
            transport=OllamaJsonTransport(base_url=args.ollama_url),
            storage=repo,
            budget_guard=None,
            model_name=model,
            billing_month_fn=billing_month_fn,
            provider_name="ollama",
            zero_cost_local=True,
        )
        guard, rec_fb = None, False
    else:
        model = (args.model or DEFAULT_GEMINI_MODEL).strip()
        guard = MonthlyBudgetGuard(repo)
        llm = GeminiBatchTriageAdapter(
            storage=repo,
            budget_guard=guard,
            model_name=model,
            billing_month_fn=billing_month_fn,
            provider_name="gemini",
            zero_cost_local=False,
            allow_soft_override=bool(args.allow_soft_override),
        )
        rec_fb = True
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
async def _dispatch(args: argparse.Namespace, repo: SqliteRepository) -> None:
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
            return
        brief, path = pipe.approve_and_export_brief(
            args.item_id,
            Path(args.briefs_dir),
            target_locales=_csv(args.locales),
            target_format=VideoFormat[args.format.strip().upper()],
            preserved_tech_terms=_csv(args.terms),
        )
        print(f"{brief.brief_id} -> {path}")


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
            await _dispatch(args, repo)
    except (LucidiaError, ValueError, KeyError) as err:
        # Fail closed with a clear message and no traceback.
        logger.error("lucidia_tool %s failed: %s", args.command, err)
        return 1
    return 0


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
