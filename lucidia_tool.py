"""Thin Context A composition root wiring adapters into application pipelines.

This is the only module that instantiates concrete adapters; all orchestration
logic lives in `src/application/` behind `src/ports/` protocols.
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
}


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse tree for `discover`, `triage`, `digest`, `approve`, `budget`.

    Returns:
        Configured `ArgumentParser` with one required subcommand.
    """
    p = argparse.ArgumentParser(prog="lucidia_tool", description="Lucidia Lab Context A CLI")
    sub = p.add_subparsers(dest="command", required=True)
    for name, flags in _FLAGS.items():
        sp = sub.add_parser(name)
        sp.add_argument("--db", default=_DEFAULT_DB)
        if name == "approve":
            sp.add_argument("item_id")
        for flag, kwargs in flags:
            sp.add_argument(flag, **kwargs)
    return p


def _csv(raw: str) -> list[str]:
    """Split a comma-separated CLI value into stripped non-empty tokens.

    Args:
        raw: Comma-separated CLI option value.

    Returns:
        List of stripped non-empty string tokens.
    """
    return [t.strip() for t in raw.split(",") if t.strip()]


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
        # Tier 3 renders lazily; browsers launch and close inside each fetch call.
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

    if args.dry_run_llm:
        # Dry-run keeps highest precedence, avoiding paid spend and network calls.
        llm = FakeBatchTriageLlm()
        guard = None
        model = "dry-run-fake-llm"
        record_fallback = False
    elif args.llm_backend == "ollama":
        # Loopback Ollama runs locally at USD 0.00 without paid budget caps.
        model = (args.model or DEFAULT_OLLAMA_MODEL).strip()
        transport = OllamaJsonTransport(base_url=args.ollama_url)
        llm = GeminiBatchTriageAdapter(
            transport=transport,
            storage=repo,
            budget_guard=None,
            model_name=model,
            billing_month_fn=billing_month_fn,
            provider_name="ollama",
            zero_cost_local=True,
        )
        guard = None
        record_fallback = False
    else:
        # Paid Gemini backend enforces MonthlyBudgetGuard soft/hard spend caps.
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
        record_fallback = True
    pipe = CurationPipeline(
        storage=repo,
        llm=llm,
        budget_guard=guard,
        model_name=model,
        record_fallback_cost=record_fallback,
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


async def _dispatch(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Route one parsed subcommand to its handler using the shared repository.

    Args:
        args: Parsed CLI namespace identifying the active subcommand and flags.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.
    """
    # Dispatch read/write subcommands cleanly while keeping repo lifetime in caller.
    if args.command == "discover":
        await _discover(args, repo)
    elif args.command == "triage":
        await _triage(args, repo)
    elif args.command == "budget":
        # Budget is a read-only ledger lookup and never touches the network.
        month = args.billing_month or time.strftime("%Y-%m")
        print(f"{month}: USD {repo.get_monthly_spend_usd(month):.4f}")
    else:
        # Digest/approve never call the LLM, so a fake satisfies the port.
        pipe = CurationPipeline(storage=repo, llm=FakeBatchTriageLlm())
        if args.command == "digest":
            print(pipe.export_gate1_digest(Path(args.out), limit=args.limit))
            return
        # Normalize format casing/whitespace before resolving the strict VideoFormat enum.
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
        # Fail closed with a clear message (e.g. missing GEMINI_API_KEY) and no traceback.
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
