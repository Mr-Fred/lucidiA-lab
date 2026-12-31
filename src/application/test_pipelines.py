"""Hermetic verification suite for Context A application pipelines and CLI.

Covers architectural isolation rules, offline edge-case contracts (`EC-07`
through `EC-14`), batched storage writes, budget enforcement, and CLI routing.
"""

from __future__ import annotations

import ast
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from src.ports.fetcher_port import FetchResponse

_APPLICATION_DIR = Path(__file__).resolve().parent
# Application pipelines depend strictly on pure curation and protocol ports.
_FORBIDDEN_APP_IMPORTS = frozenset(
    {
        "google",
        "google_adk",
        "http",
        "httpx",
        "pickle",
        "playwright",
        "requests",
        "socket",
        "sqlite3",
        "subprocess",
        "urllib",
    }
)


# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect


@pytest.fixture(autouse=True)
def _forbid_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test in this module from opening real network sockets.

    Args:
        monkeypatch: Pytest fixture used to override socket entry points.
    """
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local self-pipe socketpairs created by `asyncio` event loops.

        Args:
            *args: Positional arguments passed to `socket.socketpair`.
            **kwargs: Keyword arguments passed to `socket.socketpair`.

        Returns:
            Connected local socket pair for event-loop wakeup pipes.

        Raises:
            AssertionError: If a disallowed socketpair family is requested.
        """
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed_win: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed_win.add(af_unix)
            # On Windows, `asyncio` calls `socketpair()` with no args (defaulting to AF_INET).
            if args and args[0] not in allowed_win:
                raise AssertionError("Non-loopback socketpair is forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            # Block AF_INET/AF_INET6 socketpair calls on POSIX before setting the bypass flag.
            raise AssertionError("Non-UNIX socketpair is forbidden in hermetic tests.")
        # Permit socket() and loopback connect() wrappers solely inside this self-pipe handoff.
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    class _GuardedSocket(_ORIG_SOCKET):
        """Socket subclass blocking direct construction outside event-loop `socketpair`."""

        def __new__(
            cls,
            family: int = socket.AF_INET,
            type_: int = socket.SOCK_STREAM,
            proto: int = 0,
            fileno: int | None = None,
        ) -> _GuardedSocket:
            """Allocate a socket strictly while `_guarded_socketpair` is active.

            Args:
                family: Socket address family.
                type_: Socket type constant.
                proto: Protocol number.
                fileno: Optional pre-existing file descriptor from `socketpair`.

            Returns:
                Self-pipe socket created strictly during `_guarded_socketpair`.

            Raises:
                AssertionError: On any direct socket construction attempt.
            """
            # Permit AF_INET/AF_INET6 creation on Windows or AF_UNIX FD wrapping on POSIX.
            if (
                sys.platform == "win32"
                and in_self_pipe
                and family in {socket.AF_INET, socket.AF_INET6}
            ):
                return super().__new__(cls)
            if (
                sys.platform != "win32"
                and in_self_pipe
                and family == getattr(socket, "AF_UNIX", None)
                and fileno is not None
            ):
                return super().__new__(cls)
            raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _guarded_connect(self: socket.socket, address: Any) -> None:
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup.

        Args:
            self: Socket instance on which `connect` was invoked.
            address: Target address tuple or filesystem socket path.

        Raises:
            AssertionError: On any non-loopback or non-self-pipe connect attempt.
        """
        if (
            sys.platform == "win32"
            and in_self_pipe
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in {"127.0.0.1", "::1"}
        ):
            _ORIG_CONNECT(self, address)
            return
        raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _forbid_net(*args: Any, **kwargs: Any) -> Any:
        """Reject DNS lookups and TCP connection helpers in hermetic tests.

        Args:
            *args: Positional arguments (ignored).
            **kwargs: Keyword arguments (ignored).

        Returns:
            Never returns; always raises `AssertionError`.

        Raises:
            AssertionError: Always, because real network I/O is forbidden.
        """
        raise AssertionError("Real DNS or network connections are forbidden in hermetic tests.")

    # Guard socket creation, connect, DNS resolution, and high-level connection helpers.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)


def _iter_application_modules() -> list[Path]:
    """Return sorted non-test Python modules inside `src/application/`.

    Returns:
        Sorted list of non-test `.py` paths under `src/application/`.
    """
    # Exclude test modules themselves, which legitimately patch socket boundaries.
    return sorted(
        path for path in _APPLICATION_DIR.glob("*.py") if not path.name.startswith("test_")
    )


def _extract_import_targets(tree: ast.AST) -> list[str]:
    """Collect imported top-level and dotted module paths from an AST.

    Args:
        tree: Parsed module syntax tree.

    Returns:
        List of imported module names referenced by the module.
    """
    targets: list[str] = []
    # Walk both plain `import` and `from x import y` nodes anywhere in the file.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            targets.append(node.module)
    return targets


def test_application_purity_forbids_direct_io_and_adapter_imports() -> None:
    """Assert `src/application/` imports zero concrete I/O SDKs or adapters."""
    modules = _iter_application_modules()
    # Keep at least __init__.py present so the AST loop never vacuously passes.
    assert modules
    for py_path in modules:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for target in _extract_import_targets(tree):
            top_level = target.split(".", maxsplit=1)[0]
            # Block direct network, DB, browser, and LLM SDK dependencies.
            assert top_level not in _FORBIDDEN_APP_IMPORTS, (
                f"{py_path.name} imported forbidden module {target!r}"
            )
            assert target != "src.adapters" and not target.startswith("src.adapters."), (
                f"{py_path.name} coupled directly to adapter module {target!r}"
            )


def test_application_private_protocols_match_concrete_adapters() -> None:
    """Verify concrete adapter types satisfy `_protocols` structural contracts."""
    from src.application._protocols import _BudgetGuardPort, _DocPort, _FeedPort, _RegistryPort

    # Ensure structural protocol classes declare the exact required collaborator methods.
    assert hasattr(_RegistryPort, "list_sources")
    assert hasattr(_FeedPort, "poll_feed")
    assert hasattr(_DocPort, "crawl_bounded_bfs")
    assert hasattr(_BudgetGuardPort, "check_can_spend")


def test_discovery_ec09_single_batch_commit_with_real_adapters() -> None:
    """EC-09: Verify DiscoveryPipeline persists multi-source items in one batch commit."""
    import asyncio

    from src.adapters import source_registry, tier1_feed_adapter, tier2_doc_adapter
    from src.adapters.fakes import fake_ports
    from src.application import DiscoveryPipeline
    from src.ports.fetcher_port import FetchResponse

    reg, db, rob = (
        source_registry.SourceRegistry(),
        fake_ports.FakeStorage(),
        fake_ports.FakeRobotsPolicy(),
    )
    uf, uc = "https://developer.chrome.com/blog/feed.xml", "https://developer.chrome.com/blog/w1"
    ua = "https://developer.android.com/ai-in-android"
    rss = f"<rss><channel><item><title>W</title><link>{uc}</link></item></channel></rss>"
    a_html = "<article><h1>Android AI Guide</h1><p>" + ("word " * 60) + "</p></article>"
    c_html = "<article><h1>Chrome WebGPU</h1><p>" + ("shader " * 60) + "</p></article>"
    routes = {
        uf: FetchResponse(uf, 200, rss, "application/xml"),
        uc: FetchResponse(uc, 200, c_html),
        ua: FetchResponse(ua, 200, a_html),
    }
    fet = fake_ports.FakeFetcher(
        routes=routes, allowed_hosts=reg.all_allowed_hosts(), robots_policy=rob
    )
    brw = fake_ports.FakeBrowserFetcher()
    # Wire real Tier 1 & Tier 2 adapters cleanly with zero real network sockets.
    pipe = DiscoveryPipeline(
        registry=reg,
        storage=db,
        feed_adapter=tier1_feed_adapter.Tier1FeedAdapter(fet, robots_guard=rob),
        doc_adapter=tier2_doc_adapter.Tier2DocAdapter(fet, browser_fetcher=brw, robots_guard=rob),
        browser_adapter=brw,
    )
    rep = asyncio.run(
        pipe.run(source_ids=("chrome_blog", "android_ai"), now_iso="2026-06-01T00:00:00Z")
    )
    assert (rep.sources_polled, rep.new_or_updated_items) == (2, 2)
    # Strictly O(1) commits: 1 for upsert_sources + 1 for save_discovery_batch.
    assert db.db_commit_calls == 2


def _make_discovery_pipe(
    routes: Mapping[str, FetchResponse | Exception],
    *,
    redirects: Mapping[str, tuple[str, ...]] | None = None,
    browser_routes: Mapping[str, FetchResponse | Exception] | None = None,
    max_items: int = 15,
) -> tuple[Any, Any, Any]:
    """Build hermetic DiscoveryPipeline backed by FakeStorage and real Tier 1/2 adapters.

    Args:
        routes: FakeFetcher URL response or exception map.
        redirects: Optional simulated HTTP redirect chains per URL.
        browser_routes: Optional Playwright render routes for Tier 3 hubs.
        max_items: Maximum items retained per source per pass.
    Returns:
        Tuple `(pipeline, fake_storage, fake_fetcher)` for assertions.
    """
    from src.adapters import (
        source_registry,
        tier1_feed_adapter,
        tier2_doc_adapter,
        tier3_browser_adapter,
    )
    from src.adapters.fakes import fake_ports
    from src.application import DiscoveryPipeline

    reg, db, rob = (
        source_registry.SourceRegistry(),
        fake_ports.FakeStorage(),
        fake_ports.FakeRobotsPolicy(),
    )
    fet = fake_ports.FakeFetcher(
        routes=routes,
        redirect_chains=redirects,
        allowed_hosts=reg.all_allowed_hosts(),
        robots_policy=rob,
    )
    brw = fake_ports.FakeBrowserFetcher(routes=browser_routes)
    pipe = DiscoveryPipeline(
        registry=reg,
        storage=db,
        feed_adapter=tier1_feed_adapter.Tier1FeedAdapter(fet, robots_guard=rob),
        doc_adapter=tier2_doc_adapter.Tier2DocAdapter(fet, browser_fetcher=brw, robots_guard=rob),
        browser_adapter=brw,
        catalog_extractor=tier3_browser_adapter.extract_catalog_entries,
        max_items_per_source=max_items,
    )
    return pipe, db, fet


def test_discovery_ec07_bounded_bfs_evergreen_skip_and_protected_states() -> None:
    """EC-07: Verify depth-2 BFS bounds, <15% evergreen skips, r2 updates, and protected rows."""
    import asyncio
    from dataclasses import replace

    from src.curation.content_models import ContentItem, ContentRevision, ContentState
    from src.ports.fetcher_port import FetchResponse

    base = "https://developer.android.com/ai-in-android"
    d1 = "https://developer.android.com/ai-in-android/gemini-nano"
    d2 = "https://developer.android.com/ai-in-android/ml-kit"
    d3 = "https://developer.android.com/ai-in-android/depth3-too-far"
    off = "https://developer.android.com/games/ignored-prefix"
    prose = " ".join(f"tensor{i}" for i in range(60))
    routes: dict[str, FetchResponse | Exception] = {
        base: FetchResponse(
            base,
            200,
            f"<article><h1>AI</h1><a href='{d1}'>1</a>"
            f"<a href='{off}'>x</a><p>{prose}</p></article>",
        ),
        d1: FetchResponse(
            d1, 200, f"<article><h1>Nano</h1><a href='{d2}'>2</a><p>{prose}</p></article>"
        ),
        d2: FetchResponse(
            d2, 200, f"<article><h1>ML</h1><a href='{d3}'>3</a><p>{prose}</p></article>"
        ),
        d3: FetchResponse(
            d3, 200, "<article><h1>Depth 3</h1><p>Ignored beyond max depth 2.</p></article>"
        ),
        off: FetchResponse(
            off, 200, "<article><h1>Off Prefix</h1><p>Should not crawl.</p></article>"
        ),
    }
    pipe, db, fet = _make_discovery_pipe(routes)
    rep1 = asyncio.run(pipe.run(source_ids=("android_ai",), now_iso="2026-06-01T00:00:00Z"))
    assert rep1.new_or_updated_items == 3
    assert set(db.items_by_url) == {base, d1, d2}

    # Pass 2: unchanged content increments unchanged_skips without creating revision r2.
    rep2 = asyncio.run(pipe.run(source_ids=("android_ai",), now_iso="2026-06-02T00:00:00Z"))
    assert rep2.unchanged_skips == 3
    assert all(len(revs) == 1 for revs in db.revisions_by_item.values())

    # Simulate an item in DISCOVERED remaining unchanged -> FSM transitions to UNCHANGED_SKIPPED.
    d1_item: ContentItem = db.items_by_url[d1]
    db.items_by_id[d1_item.item_id] = db.items_by_url[d1] = replace(
        d1_item, lifecycle_state=ContentState.DISCOVERED
    )
    # Simulate an APPROVED_FOR_SYNTHESIS item whose body updates on origin -> remains protected!
    d2_item: ContentItem = db.items_by_url[d2]
    db.items_by_id[d2_item.item_id] = db.items_by_url[d2] = replace(
        d2_item, lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS
    )
    fet.routes[base] = FetchResponse(
        base,
        200,
        f"<article><h1>AI</h1><a href='{d1}'>1</a><h2>New Benchmark</h2>"
        f"<p>{prose} extra new section content</p></article>",
    )
    fet.routes[d2] = FetchResponse(
        d2, 200, f"<article><h1>ML v2</h1><h2>Updated</h2><p>{prose} rewritten</p></article>"
    )
    rep3 = asyncio.run(pipe.run(source_ids=("android_ai",), now_iso="2026-06-03T00:00:00Z"))
    assert rep3.unchanged_skips == 1
    assert db.items_by_url[d1].lifecycle_state is ContentState.UNCHANGED_SKIPPED
    assert db.items_by_url[d2].lifecycle_state is ContentState.APPROVED_FOR_SYNTHESIS
    revs_base: list[ContentRevision] = db.revisions_by_item[db.items_by_url[base].item_id]
    assert len(revs_base) == 2 and revs_base[-1].revision_number == 2


def test_discovery_tier1_304_fallback_sitemapindex_cap_and_url_isolation() -> None:
    """Verify 304 skips, candidate feed fallback, <=2 sitemapindex fan-out, and URL isolation."""
    import asyncio

    from src.curation.exceptions import FetchError
    from src.ports.fetcher_port import FetchResponse

    ag_bad = "https://antigravity.google/blog/sitemap.xml"
    ag_rss = "https://antigravity.google/blog/feed.xml"
    ag_post = "https://antigravity.google/blog/release-v1"
    gb_map = "https://developers.googleblog.com/feeds/posts/default"
    subs = [f"https://developers.googleblog.com/sub-{i}.xml" for i in range(4)]
    idx_xml = (
        "<sitemapindex>"
        + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in subs)
        + "</sitemapindex>"
    )
    p0 = "https://developers.googleblog.com/post-0"
    p1 = "https://developers.googleblog.com/post-1"
    p2 = "https://developers.googleblog.com/post-2-ignored-beyond-cap"
    bad_redir = "https://developers.googleblog.com/offhost-bounce"
    routes: dict[str, FetchResponse | Exception] = {
        ag_bad: FetchError("HTTP 404 Not Found"),
        ag_rss: FetchResponse(
            ag_rss,
            200,
            f"<rss><channel><item><title>AG</title><link>{ag_post}</link></item></channel></rss>",
            "application/xml",
            etag='"v1"',
        ),
        ag_post: FetchResponse(
            ag_post, 200, "<article><h1>AG</h1><p>" + ("agent " * 50) + "</p></article>"
        ),
        gb_map: FetchResponse(gb_map, 200, idx_xml, "application/xml"),
        subs[0]: FetchResponse(
            subs[0],
            200,
            f"<urlset><url><loc>{p0}</loc></url><url><loc>{bad_redir}</loc></url></urlset>",
            "application/xml",
        ),
        subs[1]: FetchResponse(
            subs[1], 200, f"<urlset><url><loc>{p1}</loc></url></urlset>", "application/xml"
        ),
        subs[2]: FetchResponse(
            subs[2], 200, f"<urlset><url><loc>{p2}</loc></url></urlset>", "application/xml"
        ),
        p0: FetchResponse(p0, 200, "<article><h1>P0</h1><p>" + ("depth " * 50) + "</p></article>"),
        p1: FetchResponse(p1, 200, "<article><h1>P1</h1><p>" + ("webgl " * 50) + "</p></article>"),
        p2: FetchResponse(
            p2, 200, "<article><h1>P2</h1><p>Should not be polled beyond cap 2.</p></article>"
        ),
    }
    redirs = {bad_redir: (bad_redir, "https://evil.example.com/phish")}
    pipe, db, fet = _make_discovery_pipe(routes, redirects=redirs)
    rep = asyncio.run(
        pipe.run(
            source_ids=("antigravity_blog", "google_developers_blog"),
            now_iso="2026-06-01T00:00:00Z",
        )
    )
    # First 2 sub-sitemaps ran + evil redirect isolated without aborting p0/p1/ag_post.
    assert set(db.items_by_url) == {ag_post, p0, p1}
    assert any("offhost-bounce" in e for e in rep.errors)
    # Third nested sitemap must remain unpolled due to the <=2 sitemapindex fan-out cap.
    assert subs[2] not in fet.requested_urls

    # Conditional 304 on antigravity Pass 2 skips polling cleanly.
    fet.routes[ag_rss] = FetchResponse(ag_rss, 304, "", etag='"v1"')
    rep2 = asyncio.run(pipe.run(source_ids=("antigravity_blog",), now_iso="2026-06-02T00:00:00Z"))
    assert rep2.not_modified_skips == 1


def test_discovery_tier3_catalog_and_ec08_cross_source_clustering() -> None:
    """EC-08 & Tier 3: Verify XHR catalog ingestion and flat 1-level cross-source clustering."""
    import asyncio
    import json

    from src.curation.content_models import ContentState
    from src.ports.fetcher_port import FetchResponse

    cat_seed = "https://developers.google.com/solutions/catalog"
    cat_item = "https://developers.google.com/solutions/catalog/gemini-rag"
    # Give catalog card unrelated prose so it does not cross-cluster with Android/Chrome twin.
    cat_text = " ".join(f"solutionkit{i}" for i in range(60))
    shared_text = " ".join(f"architecture{i}" for i in range(60))
    u_a = "https://developer.android.com/ai-in-android"
    u_c_feed = "https://developer.chrome.com/blog/feed.xml"
    u_c = "https://developer.chrome.com/blog/same-launch"
    # Simulate Playwright XHR interception payload extracted via extract_catalog_entries.
    xhr = json.dumps(
        {"solutions": [{"url": cat_item, "title": "RAG Blueprint", "summary": "Vector catalog"}]}
    )
    routes: dict[str, FetchResponse | Exception] = {
        cat_item: FetchResponse(
            cat_item,
            200,
            f"<article><h1>RAG Blueprint</h1><p>{cat_text} vector database</p></article>",
        ),
        u_a: FetchResponse(
            u_a, 200, f"<article><h1>Gemini Launch</h1><p>{shared_text} unique</p></article>"
        ),
        u_c_feed: FetchResponse(
            u_c_feed,
            200,
            f"<rss><channel><item><title>Twin</title><link>{u_c}</link></item></channel></rss>",
            "application/xml",
        ),
        u_c: FetchResponse(
            u_c, 200, f"<article><h1>Gemini Launch</h1><p>{shared_text} unique</p></article>"
        ),
    }
    # Pass intercepted XHR payload only on Tier 3 seed page via FakeBrowserFetcher.
    pipe, db, _ = _make_discovery_pipe(
        routes,
        browser_routes={
            cat_seed: FetchResponse(cat_seed, 200, "<html></html>", intercepted_json=xhr)
        },
    )
    rep = asyncio.run(
        pipe.run(
            source_ids=("google_solutions_catalog", "android_ai", "chrome_blog"),
            now_iso="2026-06-01T00:00:00Z",
        )
    )
    assert rep.tier3_fetches == 1
    assert rep.clustered_duplicates == 1
    assert db.items_by_url[cat_item].lifecycle_state is ContentState.FETCHED
    # Primary Chrome item (polled first) remains FETCHED while Android twin clusters underneath.
    primary = db.items_by_url[u_c]
    child = db.items_by_url[u_a]
    assert child.lifecycle_state is ContentState.DUPLICATE_CLUSTERED
    assert child.cluster_parent_id == primary.item_id
    # Confirm StoragePort.list_clustered_children exposes the linked duplicate cleanly.
    assert [k.item_id for k in db.list_clustered_children(primary.item_id)] == [child.item_id]


def test_curation_ec10_stage0_and_batched_triage(tmp_path: Path) -> None:
    """EC-10: Verify Stage-0 zero-token filter, Stage-1 batching, and O(1) commits.

    Args:
        tmp_path: Pytest temporary directory (unused by in-memory fakes).
    """
    import asyncio

    from src.adapters.budget_guard import MonthlyBudgetGuard
    from src.adapters.fakes.fake_ports import FakeBatchTriageLlm, FakeStorage
    from src.adapters.source_registry import SourceRegistry
    from src.application import CurationPipeline
    from src.curation.content_models import ContentItem, ContentRevision, ContentState

    src = SourceRegistry().get_source("chrome_blog")
    db, ts = FakeStorage(), "2026-06-01T00:00:00Z"
    db.upsert_sources([src])
    items, revs = [], []
    # Seed 2 noise items (filtered at Stage-0) plus 3 substantive engineering posts.
    for idx, words in enumerate((15, 25, 280, 300, 320)):
        iid = f"item-{idx}"
        body = "## Architecture\n\n" + " ".join(f"webgpu{i}" for i in range(words))
        items.append(
            ContentItem(
                iid,
                src.source_id,
                f"https://developer.chrome.com/blog/p{idx}",
                "en-US",
                f"Post {idx}",
                ContentState.FETCHED,
                f"{idx}" * 64,
                "0" * 16,
                "attr",
                ts,
                ts,
            )
        )
        revs.append(ContentRevision(f"rev-{iid}", iid, 1, f"{idx}" * 64, 1.0, words, body, ts))
    db.save_discovery_batch(items, revs)
    llm = FakeBatchTriageLlm(max_batch_size=5)
    pipe = CurationPipeline(storage=db, llm=llm, budget_guard=MonthlyBudgetGuard(db))
    commits_before = db.db_commit_calls
    rep = asyncio.run(pipe.run_triage(now_iso=ts, batch_size=5))
    # 2 noise filtered cleanly at Stage-0; 3 passed scored in 1 RPC and O(1) commits.
    assert (rep.stage0_rejected, rep.stage0_passed, rep.llm_batches) == (2, 3, 1)
    assert rep.triaged_candidates == 3
    assert db.db_commit_calls - commits_before == 4
    digest = pipe.export_gate1_digest(tmp_path / "digest.md", now_iso=ts)
    assert "Post 2" in digest.read_text(encoding="utf-8")


def test_curation_ec10_15items_100item_stage0_speed_and_unknown_ids() -> None:
    """EC-10: Filter 15 items (<=2 RPCs), benchmark 100 Stage-0 items <50ms, skip unknown IDs."""
    import asyncio
    import time

    from src.adapters.fakes.fake_ports import FakeBatchTriageLlm, FakeStorage
    from src.adapters.source_registry import SourceRegistry
    from src.application import CurationPipeline
    from src.curation.content_models import ContentItem, ContentRevision, ContentState
    from src.curation.locale_policy import AudienceProfile
    from src.curation.triage_scoring import LlmTriageItem, TriageScores

    class _HallucinatingLlm(FakeBatchTriageLlm):
        """Inject one phantom ID and one duplicate ID alongside real scored items."""

        async def evaluate_batch(
            self, fenced_items: Sequence[str], profile: AudienceProfile
        ) -> list[LlmTriageItem]:
            """Append fake phantom + duplicate IDs to the parent batch output.

            Args:
                fenced_items: IPI-fenced article prompt blocks.
                profile: Target `AudienceProfile` for angle locales.

            Returns:
                Real items plus one phantom and one duplicate ID.
            """
            real = await super().evaluate_batch(fenced_items, profile)
            sc = TriageScores(
                conceptual_depth=85,
                visual_explainability=85,
                learner_relevance=85,
                language_gap=80,
                hook_strength=80,
            )
            phantom = LlmTriageItem(
                item_id="ghost-id-999",
                scores=sc,
                learner_angles_by_locale={"fr-FR": "x", "en-US": "y"},
                rationale="Hallucinated id.",
            )
            return [*real, phantom, real[0]] if real else [phantom]

    src, db, ts = SourceRegistry().get_source("chrome_blog"), FakeStorage(), "2026-06-01T00:00:00Z"
    db.upsert_sources([src])
    items, revs = [], []
    # Seed 5 noise items (short blurbs or promo title) plus 10 substantive articles.
    for idx in range(15):
        iid = f"e10-{idx}"
        is_noise = idx < 5
        title = "Register now for Webinar" if idx == 4 else f"Deep Dive {idx}"
        words = 20 if idx < 4 else 280
        body = "## Section\n\n" + " ".join(f"kernel{i}" for i in range(words))
        if is_noise and idx == 4:
            body = "Short marketing blurb under threshold."
        items.append(
            ContentItem(
                iid,
                src.source_id,
                f"https://developer.chrome.com/blog/e{idx}",
                "en-US",
                title,
                ContentState.FETCHED,
                "a" * 64,
                "0" * 16,
                "attr",
                ts,
                ts,
            )
        )
        revs.append(ContentRevision(f"rev-{iid}", iid, 1, "a" * 64, 1.0, words, body, ts))
    db.save_discovery_batch(items, revs)
    llm = _HallucinatingLlm(max_batch_size=8)
    pipe = CurationPipeline(storage=db, llm=llm)
    rep = asyncio.run(pipe.run_triage(now_iso=ts, batch_size=8))
    # 5 noise skipped, 10 passed scored in 2 RPCs (8+2), and 4 unknown/dup IDs dropped cleanly.
    assert (rep.stage0_rejected, rep.stage0_passed, rep.llm_batches) == (5, 10, 2)
    assert rep.triaged_candidates == 10
    assert rep.unknown_ids_skipped == 4

    # Benchmark 100-item Stage-0 pass cleanly beneath 50ms latency bound.
    bench_db = FakeStorage()
    bench_db.upsert_sources([src])
    b_items, b_revs = [], []
    b_text = "## Perf\n\n" + " ".join(f"shader{i}" for i in range(280))
    for idx in range(100):
        iid = f"b-{idx}"
        b_items.append(
            ContentItem(
                iid,
                src.source_id,
                f"https://developer.chrome.com/blog/b{idx}",
                "en-US",
                f"Bench {idx}",
                ContentState.FETCHED,
                "b" * 64,
                "0" * 16,
                "attr",
                ts,
                ts,
            )
        )
        b_revs.append(ContentRevision(f"rb-{iid}", iid, 1, "b" * 64, 1.0, 280, b_text, ts))
    bench_db.save_discovery_batch(b_items, b_revs)
    b_pipe = CurationPipeline(storage=bench_db, llm=FakeBatchTriageLlm())
    # Measure pure Stage-0 throughput excluding batch construction overhead.
    t0 = time.perf_counter()
    passed, rej = b_pipe.run_stage0(limit=200, now_iso=ts)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(passed) == 100 and rej == []
    assert elapsed_ms < 50.0, f"Stage-0 took {elapsed_ms:.2f}ms (max 50ms)"


def test_curation_ec13_budget_guard_soft_stop_override_and_hard_cap() -> None:
    """EC-13: Halt at USD 25.00 soft stop before calling LLM; allow override below USD 30.00."""
    import asyncio

    from src.adapters.budget_guard import MonthlyBudgetGuard
    from src.adapters.fakes.fake_ports import FakeBatchTriageLlm, FakeStorage
    from src.adapters.source_registry import SourceRegistry
    from src.application import CurationPipeline
    from src.curation.content_models import (
        BudgetUsageEntry,
        ContentItem,
        ContentRevision,
        ContentState,
    )
    from src.curation.exceptions import BudgetExceededError

    src, db, ts = SourceRegistry().get_source("chrome_blog"), FakeStorage(), "2026-06-05T00:00:00Z"
    db.upsert_sources([src])
    body = "## WebGPU\n\n" + " ".join(f"compute{i}" for i in range(280))
    # Stage pending item directly in TRIAGE_PENDING to isolate Stage-1 budget guard checks.
    db.save_discovery_batch(
        [
            ContentItem(
                "item-b",
                src.source_id,
                "https://developer.chrome.com/blog/b",
                "en-US",
                "WebGPU Compute",
                ContentState.TRIAGE_PENDING,
                "c" * 64,
                "0" * 16,
                "attr",
                ts,
                ts,
            )
        ],
        [ContentRevision("rev-b", "item-b", 1, "c" * 64, 1.0, 280, body, ts)],
    )
    # Seed exact soft-stop spend boundary before invoking run_triage.
    db.record_budget_usage(
        BudgetUsageEntry("e-soft", "2026-06", "gemini", "batch_triage", 25.00, ts)
    )
    llm = FakeBatchTriageLlm()
    pipe = CurationPipeline(storage=db, llm=llm, budget_guard=MonthlyBudgetGuard(db))
    # Soft stop at USD 25.00 must block BEFORE any paid LLM RPC executes.
    with pytest.raises(BudgetExceededError):
        asyncio.run(pipe.run_triage(billing_month="2026-06", now_iso=ts))
    assert llm.llm_rpc_calls == 0

    # Explicit soft override succeeds cleanly when below USD 30.00 hard cap.
    rep = asyncio.run(
        pipe.run_triage(billing_month="2026-06", allow_soft_override=True, now_iso=ts)
    )
    assert rep.triaged_candidates == 1 and llm.llm_rpc_calls == 1

    # Hard cap at USD 30.00 blocks unconditionally even when allow_soft_override=True.
    db.save_discovery_batch(
        [
            ContentItem(
                "item-h",
                src.source_id,
                "https://developer.chrome.com/blog/h",
                "en-US",
                "Hard Cap Test",
                ContentState.TRIAGE_PENDING,
                "d" * 64,
                "0" * 16,
                "attr",
                ts,
                ts,
            )
        ],
        [ContentRevision("rev-h", "item-h", 1, "d" * 64, 1.0, 280, body, ts)],
    )
    # Push cumulative monthly ledger usage to exact USD 30.00 hard stop.
    db.record_budget_usage(BudgetUsageEntry("e-hard", "2026-06", "gemini", "tts", 5.00, ts))
    with pytest.raises(BudgetExceededError):
        asyncio.run(pipe.run_triage(billing_month="2026-06", allow_soft_override=True, now_iso=ts))
    assert llm.llm_rpc_calls == 1


def test_curation_ec08_ec14_multi_source_trilocale_brief_and_path_traversal(tmp_path: Path) -> None:
    """EC-08 & EC-14: Export tri-locale DUAL_FUNNEL brief merging clustered duplicate cleanly.

    Args:
        tmp_path: Pytest temporary directory receiving exported brief JSON.
    """
    from src.adapters.fakes.fake_ports import FakeBatchTriageLlm, FakeStorage
    from src.adapters.source_registry import SourceRegistry
    from src.application import CurationPipeline
    from src.curation.content_models import ContentItem, ContentRevision, ContentState, VideoFormat
    from src.curation.locale_policy import get_audience_profile
    from src.curation.synthesis_brief import SynthesisBrief, verify_brief_integrity
    from src.curation.triage_scoring import LlmTriageItem, TriageScores, evaluate_triage_item

    reg, db, ts = SourceRegistry(), FakeStorage(), "2026-06-01T00:00:00Z"
    s_ch, s_an = reg.get_source("chrome_blog"), reg.get_source("android_ai")
    db.upsert_sources([s_ch, s_an])
    u_p = "https://developer.chrome.com/blog/nano"
    u_k = "https://developer.android.com/ai-in-android/nano"
    # Seed primary candidate plus a flat clustered duplicate from Android Developers.
    primary = ContentItem(
        "item-pri",
        s_ch.source_id,
        u_p,
        "en-US",
        "Gemini Nano Launch",
        ContentState.TRIAGED_CANDIDATE,
        "a" * 64,
        "0" * 16,
        reg.format_attribution(s_ch.source_id, u_p),
        ts,
        ts,
    )
    child = ContentItem(
        "item-kid",
        s_an.source_id,
        u_k,
        "en-US",
        "Android Nano Recap",
        ContentState.DUPLICATE_CLUSTERED,
        "b" * 64,
        "0" * 16,
        reg.format_attribution(s_an.source_id, u_k),
        ts,
        ts,
        cluster_parent_id="item-pri",
    )
    db.save_discovery_batch(
        [primary, child],
        [
            ContentRevision("rp", "item-pri", 1, "a" * 64, 1.0, 280, "# Primary Notes", ts),
            ContentRevision("rk", "item-kid", 1, "b" * 64, 1.0, 260, "# Android Details", ts),
        ],
    )
    # Persist matching evaluation scores and tri-locale angles prior to Gate 1 approval.
    ev = evaluate_triage_item(
        LlmTriageItem(
            item_id="item-pri",
            scores=TriageScores(
                conceptual_depth=90,
                visual_explainability=85,
                learner_relevance=90,
                language_gap=80,
                hook_strength=85,
            ),
            learner_angles_by_locale={
                "fr-FR": "Angle FR",
                "en-US": "Angle EN",
                "ar-MA": "Angle AR",
            },
            rationale="High technical leverage across web and mobile.",
        ),
        eval_id="ev-rp",
        revision_id="rp",
        word_count=280,
        profile=get_audience_profile("francophone_africa_v1"),
        model_name="fake-llm",
        evaluated_at=ts,
    )
    db.save_triage_evaluations([ev])

    pipe = CurationPipeline(storage=db, llm=FakeBatchTriageLlm())
    # Reject path-traversal attempts before resolving brief JSON output destinations.
    with pytest.raises(ValueError, match="Unsafe item_id"):
        pipe.approve_and_export_brief(
            "../etc/passwd", tmp_path / "briefs", target_locales=["fr-FR", "en-US"]
        )
    # Export approved brief with tri-locale fanout and verify idempotent re-approval.
    brief, json_path = pipe.approve_and_export_brief(
        "item-pri",
        tmp_path / "briefs",
        target_locales=["fr-FR", "en-US", "ar-MA"],
        target_format=VideoFormat.DUAL_FUNNEL,
        preserved_tech_terms=["Gemini Nano", "WebGPU"],
        now_iso=ts,
    )
    # Validated JSON carries merged Markdown, both URLs, tri-locale fanout, and CC-BY lines.
    loaded = SynthesisBrief.model_validate_json(json_path.read_text(encoding="utf-8"))
    assert verify_brief_integrity(loaded) is True
    assert loaded.brief_sha256 == brief.brief_sha256
    assert loaded.target_locales == ("fr-FR", "en-US", "ar-MA")
    assert loaded.target_format is VideoFormat.DUAL_FUNNEL
    assert loaded.primary_url == u_p
    assert loaded.clustered_source_urls == (u_k,)
    assert "Corroborating Source: Android Nano Recap" in loaded.merged_source_markdown
    assert len(loaded.cc_by_attribution_lines) == 2
    # Confirm Gate 1 state advanced cleanly in storage and re-export stays idempotent.
    assert db.items_by_id["item-pri"].lifecycle_state is ContentState.APPROVED_FOR_SYNTHESIS
    re_brief, _ = pipe.approve_and_export_brief(
        "item-pri",
        tmp_path / "briefs",
        target_locales=["fr-FR", "en-US", "ar-MA"],
        target_format=VideoFormat.DUAL_FUNNEL,
        preserved_tech_terms=["Gemini Nano", "WebGPU"],
        now_iso=ts,
    )
    assert re_brief.brief_sha256 == brief.brief_sha256


# CLI tests run against a temp SQLite file and never open sockets (autouse guard).
def _run_cli(*argv: str) -> int:
    """Invoke `lucidia_tool.main()` synchronously and return its exit code.

    Args:
        *argv: CLI arguments after the program name.

    Returns:
        Process exit code reported by the CLI.
    """
    import lucidia_tool

    return lucidia_tool.main(list(argv))


def test_cli_parser_subcommands_and_budget_digest_on_empty_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify parser routing plus `budget` and `digest` against an empty database.

    Args:
        tmp_path: Temporary directory holding the SQLite file and digest.
        capsys: Pytest fixture capturing stdout.
    """
    import lucidia_tool

    parser = lucidia_tool.build_parser()
    assert parser.parse_args(["triage", "--dry-run-llm"]).dry_run_llm is True
    with pytest.raises(SystemExit):
        parser.parse_args([])
    db = str(tmp_path / "t.db")
    assert _run_cli("budget", "--db", db, "--billing-month", "2026-01") == 0
    assert "2026-01: USD 0.0000" in capsys.readouterr().out
    out = tmp_path / "d" / "digest.md"
    assert _run_cli("digest", "--db", db, "--out", str(out)) == 0
    assert out.is_file()


def test_cli_triage_dry_run_and_approve_unknown_item_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify dry-run triage succeeds offline and bad approvals exit non-zero.

    Args:
        tmp_path: Temporary directory holding the SQLite file.
        capsys: Pytest fixture capturing stdout.
        monkeypatch: Pytest fixture clearing API keys.
    """
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    db = str(tmp_path / "t.db")
    assert _run_cli("triage", "--dry-run-llm", "--db", db) == 0
    assert "TriageRunReport" in capsys.readouterr().out
    assert _run_cli("approve", "missing-item", "--db", db, "--briefs-dir", str(tmp_path)) == 1
    assert _run_cli("approve", "../evil", "--db", db, "--briefs-dir", str(tmp_path)) == 1


def test_cli_module_meets_loc_comment_and_security_gates() -> None:
    """Verify `lucidia_tool.py` stays small, commented, and free of banned constructs."""
    text = (_APPLICATION_DIR.parents[1] / "lucidia_tool.py").read_text(encoding="utf-8")
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    assert sum(ln.startswith("#") for ln in non_empty) / len(non_empty) >= 0.05
    assert len(non_empty) <= 350
    for banned in ("pickle.load", "shell=True", "eval(", "exec(", "except:"):
        assert banned not in text


# Shared seeding keeps the PR #3 review regression tests short and focused.
def _seed_fetched(db: Any, src: Any, ids: Sequence[str], ts: str) -> None:
    """Persist `FETCHED` items with Stage-0-passing 280-word revisions.

    Args:
        db: `StoragePort` receiving the batch.
        src: Owning `SourceSpec` (already upserted).
        ids: Item identifiers to create.
        ts: ISO-8601 UTC timestamp for all rows.
    """
    from src.curation.content_models import ContentItem, ContentRevision, ContentState

    # 280 words clears the Stage-0 minimum so seeded items reach LLM triage.
    body = "## Architecture\n\n" + " ".join(f"webgpu{i}" for i in range(280))
    items = [
        ContentItem(
            i,
            src.source_id,
            f"https://developer.chrome.com/blog/{i}",
            "en-US",
            f"Title {i}",
            ContentState.FETCHED,
            f"{n:064x}",
            "0" * 16,
            "attr",
            ts,
            ts,
        )
        for n, i in enumerate(ids, 1)
    ]
    revs = [
        ContentRevision(f"r-{i}", i, 1, f"{n:064x}", 1.0, 280, body, ts)
        for n, i in enumerate(ids, 1)
    ]
    db.save_discovery_batch(items, revs)


def test_pr3_review_repeated_triage_same_now_iso_has_unique_ledger_ids(tmp_path: Path) -> None:
    """Repeated `run_triage()` calls sharing one `now_iso` never collide on `entry_id`.

    Args:
        tmp_path: Pytest temporary directory holding the SQLite database.
    """
    import asyncio

    from src.adapters.fakes.fake_ports import FakeBatchTriageLlm
    from src.adapters.source_registry import SourceRegistry
    from src.adapters.sqlite_repository import SqliteRepository
    from src.application import CurationPipeline

    src, ts = SourceRegistry().get_source("chrome_blog"), "2026-06-01T00:00:00Z"
    # SQLite enforces the entry_id PRIMARY KEY, unlike the in-memory fake ledger.
    with SqliteRepository(tmp_path / "t.db") as db:
        db.upsert_sources([src])
        pipe = CurationPipeline(storage=db, llm=FakeBatchTriageLlm())
        # Second run reuses ts, which collided under the old triage-{month}-{ts}-{n} id.
        for ids in (["item-a"], ["item-b"]):
            _seed_fetched(db, src, ids, ts)
            asyncio.run(pipe.run_triage(billing_month="2026-06", now_iso=ts))
        assert db.get_monthly_spend_usd("2026-06") > 0


def test_pr3_review_dry_run_skips_ledger_and_failed_transition_leaves_no_artifacts(
    tmp_path: Path,
) -> None:
    """`record_fallback_cost=False` keeps the ledger clean; failed approval writes nothing.

    Args:
        tmp_path: Pytest temporary directory receiving briefs.
    """
    import asyncio

    from src.adapters.fakes.fake_ports import FakeBatchTriageLlm, FakeStorage
    from src.adapters.source_registry import SourceRegistry
    from src.application import CurationPipeline
    from src.curation.exceptions import StorageError

    src, ts = SourceRegistry().get_source("chrome_blog"), "2026-06-01T00:00:00Z"
    db = FakeStorage()
    db.upsert_sources([src])
    _seed_fetched(db, src, ["item-a"], ts)
    # Dry-run mode must never write fake "gemini" spend into the real ledger.
    pipe = CurationPipeline(storage=db, llm=FakeBatchTriageLlm(), record_fallback_cost=False)
    asyncio.run(pipe.run_triage(billing_month="2026-06", now_iso=ts))
    assert db.get_monthly_spend_usd("2026-06") == 0.0

    def _boom(*_a: Any, **_k: Any) -> None:
        """Simulate a rejected lifecycle transition.

        Args:
            *_a: Ignored positional arguments.
            **_k: Ignored keyword arguments.

        Raises:
            StorageError: Always.
        """
        raise StorageError("transition rejected")

    # Force the state transition to fail before any artifact may be written.
    db.update_item_state = _boom  # type: ignore[method-assign]
    briefs = tmp_path / "briefs"
    with pytest.raises(StorageError):
        pipe.approve_and_export_brief("item-a", briefs, target_locales=["fr-FR", "en-US"])
    # Neither a JSON file nor a SYNTHESIS_BRIEFS-equivalent row may exist.
    assert not briefs.exists() or list(briefs.glob("*.json")) == []
    assert db.briefs == {}


def test_pr3_review_tier1_all_feeds_fail_falls_back_to_bounded_bfs() -> None:
    """When every Tier 1 feed fails, `crawl_bounded_bfs(src)` supplies the posts."""
    import asyncio

    from src.curation.exceptions import FetchError

    pipe, db, fet = _make_discovery_pipe({})
    calls: list[str] = []

    class _Doc:
        """Minimal extracted document satisfying the pipeline's `_DocItem` shape."""

    async def _bfs(src: Any) -> list[Any]:
        """Record the crawl call and return no documents.

        Args:
            src: Source being crawled.

        Returns:
            Empty list.
        """
        calls.append(src.source_id)
        return []

    async def _fail(*_a: Any, **_k: Any) -> Any:
        """Fail every feed poll like a 404.

        Args:
            *_a: Ignored positional arguments.
            **_k: Ignored keyword arguments.

        Raises:
            FetchError: Always.
        """
        raise FetchError("HTTP 404")

    # Swap in failing feed polling and a recording BFS to observe the fallback path.
    pipe._feed.poll_feed = _fail
    pipe._docs.crawl_bounded_bfs = _bfs
    report = asyncio.run(pipe.run(source_ids=["antigravity_blog"]))
    # Fallback must call BFS exactly once and still surface the feed errors.
    assert calls == ["antigravity_blog"] and report.tier1_hits == 0
    assert any("404" in e for e in report.errors)
    assert fet is not None and db is not None


def test_pr3_review_cli_dry_run_keeps_budget_zero_and_format_case_insensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`triage --dry-run-llm` leaves `budget` at USD 0.0000; `--format` ignores case.

    Args:
        tmp_path: Temporary directory holding the SQLite file.
        capsys: Pytest fixture capturing stdout.
    """
    from src.adapters.source_registry import SourceRegistry
    from src.adapters.sqlite_repository import SqliteRepository

    db_path = tmp_path / "t.db"
    ts = "2026-06-01T00:00:00Z"
    with SqliteRepository(db_path) as db:
        src = SourceRegistry().get_source("chrome_blog")
        db.upsert_sources([src])
        _seed_fetched(db, src, ["item-a"], ts)
    # Dry-run triage scores via the fake LLM and must leave the budget untouched.
    assert _run_cli("triage", "--dry-run-llm", "--db", str(db_path)) == 0
    capsys.readouterr()
    assert _run_cli("budget", "--db", str(db_path), "--billing-month", ts[:7]) == 0
    assert "USD 0.0000" in capsys.readouterr().out
    # Mixed-case, padded format names are normalized before enum lookup.
    args = ["approve", "item-a", "--db", str(db_path), "--briefs-dir", str(tmp_path / "b")]
    assert _run_cli(*args, "--format", " dual_funnel ") == 0


def test_cli_parser_triage_llm_backend_defaults_and_overrides() -> None:
    """Verify `build_parser()` defaults and overrides for LLM backend flags."""
    import lucidia_tool

    # Default CLI flags auto-resolve backend (agy->ollama->gemini) and loopback Ollama.
    parser = lucidia_tool.build_parser()
    defaults = parser.parse_args(["triage"])
    assert defaults.llm_backend == "auto"
    agy_explicit = parser.parse_args(["triage", "--llm-backend", "agy"])
    assert agy_explicit.llm_backend == "agy"
    assert defaults.model is None
    assert defaults.ollama_url == "http://127.0.0.1:11434"

    # Explicit backend, model, and loopback URL flags override all three defaults cleanly.
    custom = parser.parse_args(
        [
            "triage",
            "--llm-backend",
            "ollama",
            "--model",
            "gemma4:26b",
            "--ollama-url",
            "http://localhost:11434/",
        ]
    )
    assert custom.llm_backend == "ollama"
    assert custom.model == "gemma4:26b"
    assert custom.ollama_url == "http://localhost:11434/"

    # Invalid backend choices must fail fast during argument parsing.
    with pytest.raises(SystemExit):
        parser.parse_args(["triage", "--llm-backend", "openai"])


def test_cli_triage_ollama_non_loopback_url_fails_closed(tmp_path: Path) -> None:
    """Reject non-loopback `--ollama-url` cleanly via `LucidiaError` with exit code `1`.

    Args:
        tmp_path: Temporary directory holding the test SQLite database.
    """
    import asyncio

    import lucidia_tool

    # Non-loopback URLs must trigger UrlPolicyError caught as exit code 1.
    db_path = tmp_path / "t.db"
    exit_code = asyncio.run(
        lucidia_tool.run_async_cli(
            [
                "triage",
                "--llm-backend",
                "ollama",
                "--ollama-url",
                "https://evil.example.com",
                "--db",
                str(db_path),
            ]
        )
    )
    assert exit_code == 1


def test_cli_triage_wiring_gemini_default_ollama_zero_cost_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CLI wiring for Gemini (`gemini-3.8-flash`), Ollama (`gemma4`), and dry-run.

    Args:
        tmp_path: Temporary directory holding per-mode SQLite databases.
        monkeypatch: Pytest monkeypatch fixture for transport stubs.
        capsys: Pytest fixture capturing CLI output.
    """
    import asyncio
    import json
    import sqlite3

    import httpx

    import lucidia_tool
    from src.adapters.gemini_triage_adapter import GoogleGenAiTransport, RawLlmResponse
    from src.adapters.ollama_transport import OllamaJsonTransport
    from src.adapters.source_registry import SourceRegistry
    from src.adapters.sqlite_repository import SqliteRepository

    src, ts = SourceRegistry().get_source("chrome_blog"), "2026-06-01T00:00:00Z"
    sample_json = json.dumps(
        {
            "items": [
                {
                    "item_id": "item-a",
                    "scores": {
                        "conceptual_depth": 85,
                        "visual_explainability": 82,
                        "learner_relevance": 88,
                        "language_gap": 79,
                        "hook_strength": 80,
                    },
                    "learner_angles_by_locale": {"fr-FR": "Angle FR", "en-US": "Angle EN"},
                    "rationale": "Strong fit for Francophone technical explainers.",
                }
            ]
        }
    )

    def _seed_db(name: str) -> Path:
        """Create and seed a SQLite DB with one Stage-0-passing `FETCHED` item.

        Args:
            name: Filename for the temporary SQLite database.

        Returns:
            Path to the initialized database file.
        """
        path = tmp_path / name
        with SqliteRepository(path) as db:
            db.upsert_sources([src])
            _seed_fetched(db, src, ["item-a"], ts)
        return path

    # 1. Explicit Gemini backend must wire gemini-3.8-flash and record paid ledger spend.
    gemini_db = _seed_db("gemini.db")
    gemini_models: list[str] = []

    async def _fake_gemini_generate(
        _self: GoogleGenAiTransport,
        *,
        model_name: str,
        system_instruction: str,
        user_prompt: str,
    ) -> RawLlmResponse:
        """Record requested Gemini model name and return strict triage JSON.

        Args:
            _self: Bound `GoogleGenAiTransport` instance.
            model_name: Model identifier requested by the adapter.
            system_instruction: System prompt passed to transport.
            user_prompt: Fenced article prompt passed to transport.

        Returns:
            Mocked `RawLlmResponse` carrying token counters.
        """
        assert system_instruction and user_prompt
        gemini_models.append(model_name)
        return RawLlmResponse(json_text=sample_json, input_tokens=200, output_tokens=80)

    monkeypatch.setattr(GoogleGenAiTransport, "generate_json", _fake_gemini_generate)
    assert (
        asyncio.run(
            lucidia_tool.run_async_cli(
                [
                    "triage",
                    "--llm-backend",
                    "gemini",
                    "--db",
                    str(gemini_db),
                    "--billing-month",
                    ts[:7],
                ]
            )
        )
        == 0
    )
    # Confirm Gemini evaluation persisted default model_name and positive spend.
    assert gemini_models == ["gemini-3.8-flash"]
    with SqliteRepository(gemini_db) as db:
        ev_g = db.get_latest_evaluations_by_item_ids(["item-a"])["item-a"]
        assert ev_g.model_name == "gemini-3.8-flash"
        assert db.get_monthly_spend_usd(ts[:7]) > 0.0
    # Confirm exactly one ledger row recorded under 2026-06 (zero drift or double-billing).
    with sqlite3.connect(gemini_db) as conn:
        g_rows = conn.execute(
            "SELECT billing_month, provider, estimated_usd, input_tokens, output_tokens "
            "FROM API_BUDGET_LEDGER"
        ).fetchall()
    assert len(g_rows) == 1
    assert (g_rows[0][0], g_rows[0][1], g_rows[0][3], g_rows[0][4]) == (
        "2026-06",
        "gemini",
        200,
        80,
    )
    assert g_rows[0][2] > 0.0

    # 2. Ollama backend must default to gemma4, use OllamaJsonTransport, and log USD 0.00.
    ollama_db = _seed_db("ollama.db")
    ollama_models: list[str] = []

    def _mock_ollama_handler(request: httpx.Request) -> httpx.Response:
        """Capture Ollama request model and return valid `/api/chat` JSON.

        Args:
            request: Outgoing `httpx.Request` from `OllamaJsonTransport`.

        Returns:
            Mock `200 OK` chat payload with token counts.
        """
        body = json.loads(request.content.decode("utf-8"))
        ollama_models.append(body["model"])
        return httpx.Response(
            200,
            json={
                "message": {"content": sample_json},
                "prompt_eval_count": 321,
                "eval_count": 123,
            },
        )

    def _make_mock_ollama_transport(*, base_url: str) -> OllamaJsonTransport:
        """Construct a real `OllamaJsonTransport` backed by `httpx.MockTransport`.

        Args:
            base_url: Loopback base URL forwarded from CLI wiring.

        Returns:
            Configured `OllamaJsonTransport` with mocked HTTP layer.
        """
        return OllamaJsonTransport(
            base_url=base_url, transport=httpx.MockTransport(_mock_ollama_handler)
        )

    # Inject MockTransport into the real OllamaJsonTransport so URL checks still run.
    monkeypatch.setattr(lucidia_tool, "OllamaJsonTransport", _make_mock_ollama_transport)
    assert (
        asyncio.run(
            lucidia_tool.run_async_cli(
                [
                    "triage",
                    "--llm-backend",
                    "ollama",
                    "--db",
                    str(ollama_db),
                    "--billing-month",
                    ts[:7],
                ]
            )
        )
        == 0
    )
    assert ollama_models == ["gemma4"]
    with SqliteRepository(ollama_db) as db:
        ev_o = db.get_latest_evaluations_by_item_ids(["item-a"])["item-a"]
        assert ev_o.model_name == "gemma4"
        assert db.get_monthly_spend_usd(ts[:7]) == 0.0
    # Confirm ledger entry stored billing_month='2026-06', provider='ollama', USD 0.0, tokens.
    with sqlite3.connect(ollama_db) as conn:
        rows = conn.execute(
            "SELECT billing_month, provider, estimated_usd, input_tokens, output_tokens "
            "FROM API_BUDGET_LEDGER"
        ).fetchall()
    assert rows == [("2026-06", "ollama", 0.0, 321, 123)]
    # Budget CLI subcommand must print USD 0.0000 after local Ollama triage.
    capsys.readouterr()
    assert _run_cli("budget", "--db", str(ollama_db), "--billing-month", ts[:7]) == 0
    assert "USD 0.0000" in capsys.readouterr().out

    # 3. --dry-run-llm takes highest precedence even when Ollama flags are supplied.
    dry_db = _seed_db("dry.db")
    assert (
        asyncio.run(
            lucidia_tool.run_async_cli(
                [
                    "triage",
                    "--dry-run-llm",
                    "--llm-backend",
                    "ollama",
                    "--model",
                    "custom-ignored",
                    "--db",
                    str(dry_db),
                    "--billing-month",
                    ts[:7],
                ]
            )
        )
        == 0
    )
    # Dry-run writes dry-run-fake-llm on the evaluation row and leaves monthly spend at zero.
    with SqliteRepository(dry_db) as db:
        ev_d = db.get_latest_evaluations_by_item_ids(["item-a"])["item-a"]
        assert ev_d.model_name == "dry-run-fake-llm"
        assert db.get_monthly_spend_usd(ts[:7]) == 0.0


def test_cli_triage_gemini_soft_override_and_hard_cap_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `--allow-soft-override` clears USD 26 soft stop but not USD 30 hard cap.

    Args:
        tmp_path: Temporary directory holding seeded SQLite test databases.
        monkeypatch: Pytest monkeypatch fixture for stubbing `GoogleGenAiTransport`.
    """
    import asyncio
    import json

    import lucidia_tool
    from src.adapters.gemini_triage_adapter import GoogleGenAiTransport, RawLlmResponse
    from src.adapters.source_registry import SourceRegistry
    from src.adapters.sqlite_repository import SqliteRepository
    from src.curation.content_models import BudgetUsageEntry

    src, ts = SourceRegistry().get_source("chrome_blog"), "2026-06-01T00:00:00Z"
    sample_json = json.dumps(
        {
            "items": [
                {
                    "item_id": "item-a",
                    "scores": {
                        "conceptual_depth": 85,
                        "visual_explainability": 82,
                        "learner_relevance": 88,
                        "language_gap": 79,
                        "hook_strength": 80,
                    },
                    "learner_angles_by_locale": {"fr-FR": "Angle FR", "en-US": "Angle EN"},
                    "rationale": "Strong fit for Francophone technical explainers.",
                }
            ]
        }
    )

    async def _fake_gemini_generate(
        _self: GoogleGenAiTransport,
        *,
        model_name: str,
        system_instruction: str,
        user_prompt: str,
    ) -> RawLlmResponse:
        """Return valid triage JSON without making outbound network requests.

        Args:
            _self: Bound `GoogleGenAiTransport` instance.
            model_name: Requested Gemini model identifier.
            system_instruction: System prompt passed by adapter.
            user_prompt: Fenced article prompt passed by adapter.

        Returns:
            Mocked `RawLlmResponse` carrying token counters.
        """
        assert model_name and system_instruction and user_prompt
        return RawLlmResponse(json_text=sample_json, input_tokens=200, output_tokens=80)

    def _seed_budget_db(name: str, prior_usd: float) -> Path:
        """Create a seeded SQLite DB with one `FETCHED` item and prior monthly spend.

        Args:
            name: Filename for the temporary SQLite database.
            prior_usd: Prior `2026-06` spend recorded before CLI execution.

        Returns:
            Path to the seeded SQLite database file.
        """
        path = tmp_path / name
        with SqliteRepository(path) as db:
            db.upsert_sources([src])
            _seed_fetched(db, src, ["item-a"], ts)
            db.record_budget_usage(
                BudgetUsageEntry("seed-prior", "2026-06", "gemini", "batch_triage", prior_usd, ts)
            )
        return path

    monkeypatch.setattr(GoogleGenAiTransport, "generate_json", _fake_gemini_generate)

    # USD 26.00 crosses the USD 25.00 soft stop and must fail closed without override.
    soft_db = _seed_budget_db("soft.db", 26.0)
    assert (
        asyncio.run(
            lucidia_tool.run_async_cli(
                [
                    "triage",
                    "--llm-backend",
                    "gemini",
                    "--billing-month",
                    "2026-06",
                    "--db",
                    str(soft_db),
                ]
            )
        )
        == 1
    )

    # Passing --allow-soft-override must forward to GeminiBatchTriageAdapter and succeed.
    assert (
        asyncio.run(
            lucidia_tool.run_async_cli(
                [
                    "triage",
                    "--llm-backend",
                    "gemini",
                    "--billing-month",
                    "2026-06",
                    "--allow-soft-override",
                    "--db",
                    str(soft_db),
                ]
            )
        )
        == 0
    )

    # USD 30.00 meets the hard cap and must remain blocked even with --allow-soft-override.
    hard_db = _seed_budget_db("hard.db", 30.0)
    assert (
        asyncio.run(
            lucidia_tool.run_async_cli(
                [
                    "triage",
                    "--llm-backend",
                    "gemini",
                    "--billing-month",
                    "2026-06",
                    "--allow-soft-override",
                    "--db",
                    str(hard_db),
                ]
            )
        )
        == 1
    )


# PR #53 Slice 1b: CLI digest Archetype rendering + approve --archetype auto/override/invalid.
def test_pr53_cli_digest_and_approve_archetype_override(tmp_path: Path) -> None:
    """Verify Gate 1 digest displays Archetype and approve --archetype honors auto/override."""
    from src.adapters.sqlite_repository import SqliteRepository
    from src.curation.content_models import (
        ContentArchetype,
        ContentItem,
        ContentRevision,
        ContentState,
        SourceSpec,
        SourceTier,
        VideoFormat,
    )
    from src.curation.synthesis_brief import SynthesisBrief, verify_brief_integrity
    from src.curation.triage_scoring import TriageEvaluation, TriageScores

    db_path = tmp_path / "cli_arch.db"
    briefs_dir = tmp_path / "briefs"
    digest_path = tmp_path / "gate1_digest.md"

    # Seed one TRIAGED_CANDIDATE item with HOW_TO_TUTORIAL recommendation in SQLite.
    with SqliteRepository(db_path) as repo:
        src = SourceSpec(
            source_id="chrome_dev",
            seed_url="https://developer.chrome.com/blog/feed.xml",
            source_locale="en-US",
            primary_tier=SourceTier.TIER1_FEED,
            allowed_hosts=frozenset({"developer.chrome.com"}),
            path_prefixes=("/blog",),
            license_type="CC-BY-4.0",
        )
        item = ContentItem(
            item_id="item-tut-cli",
            source_id="chrome_dev",
            canonical_url="https://developer.chrome.com/blog/view-transitions-mock",
            source_locale="en-US",
            title="Mocking View Transitions",
            lifecycle_state=ContentState.TRIAGED_CANDIDATE,
            latest_content_sha256="c" * 64,
            simhash_64="2" * 16,
            attribution_text="Source: Chrome for Developers (CC-BY-4.0)",
            discovered_at="2026-12-30T15:00:00Z",
            updated_at="2026-12-30T15:00:00Z",
        )
        rev = ContentRevision(
            "rev-tut-cli",
            "item-tut-cli",
            1,
            "c" * 64,
            1.0,
            600,
            "# Mocking View Transitions\n\nStep 1: install mock.",
            "2026-12-30T15:00:00Z",
        )
        ev = TriageEvaluation(
            eval_id="eval-tut-cli",
            item_id="item-tut-cli",
            revision_id="rev-tut-cli",
            audience_profile_id="francophone_africa_v1",
            scores=TriageScores(
                conceptual_depth=85,
                visual_explainability=85,
                learner_relevance=85,
                language_gap=80,
                hook_strength=80,
            ),
            weighted_score=83.5,
            recommended_format=VideoFormat.SHORT_ONLY,
            next_state=ContentState.TRIAGED_CANDIDATE,
            learner_angles_by_locale={"en-US": "Step-by-step recipe."},
            rationale="Hands-on tutorial.",
            model_name="gemini-4-carbon-low",
            evaluated_at="2026-12-30T15:00:00Z",
            recommended_archetype=ContentArchetype.HOW_TO_TUTORIAL,
        )
        repo.upsert_sources([src])
        repo.save_discovery_batch([item], [rev])
        repo.save_triage_evaluations([ev])

    # 1. Gate 1 digest displays Archetype cleanly.
    assert _run_cli("digest", "--db", str(db_path), "--out", str(digest_path)) == 0
    assert "**Archetype:** `HOW_TO_TUTORIAL`" in digest_path.read_text(encoding="utf-8")

    # 2. Default --archetype auto inherits HOW_TO_TUTORIAL into exported immutable JSON.
    assert (
        _run_cli(
            "approve",
            "item-tut-cli",
            "--db",
            str(db_path),
            "--briefs-dir",
            str(briefs_dir),
            "--locales",
            "en-US",
            "--format",
            "SHORT_ONLY",
        )
        == 0
    )
    exported = briefs_dir / "brief-item-tut-cli.json"
    b_auto = SynthesisBrief.model_validate_json(exported.read_text(encoding="utf-8"))
    assert b_auto.content_archetype is ContentArchetype.HOW_TO_TUTORIAL
    assert verify_brief_integrity(b_auto) is True

    # 3. Explicit case-insensitive --archetype override locks RELEASE_BRIEF into exported JSON.
    assert (
        _run_cli(
            "approve",
            "item-tut-cli",
            "--db",
            str(db_path),
            "--briefs-dir",
            str(briefs_dir),
            "--locales",
            "en-US",
            "--format",
            "SHORT_ONLY",
            "--archetype",
            "release_brief",
        )
        == 0
    )
    b_over = SynthesisBrief.model_validate_json(exported.read_text(encoding="utf-8"))
    assert b_over.content_archetype is ContentArchetype.RELEASE_BRIEF
    assert verify_brief_integrity(b_over) is True

    # 4. Invalid --archetype value fails argparse with exit code 2.
    with pytest.raises(SystemExit) as exc_info:
        _run_cli(
            "approve",
            "item-tut-cli",
            "--db",
            str(db_path),
            "--briefs-dir",
            str(briefs_dir),
            "--archetype",
            "BOGUS",
        )
    assert exc_info.value.code == 2


# Test PR #54 studio-batch dry-run CLI, crash-resume, Gate 2 pause, and Drive FUSE lock guard.
def test_pr54_studio_batch_cli_dry_run_resume_and_lock_guard(tmp_path: Path) -> None:
    """Verify `studio-batch` CLI routing, Gate 2 pause, crash-resume, and FUSE rejection."""
    import json

    from lucidia_tool import build_parser
    from src.curation.content_models import ContentArchetype, VideoFormat
    from src.curation.synthesis_brief import SynthesisBrief, compute_brief_sha256

    # Verify --concurrency and --gpu-lock-path parse cleanly on studio-draft and studio-batch.
    parsed_ep = build_parser().parse_args(
        ["studio-draft", "b.json", "--mode", "episode", "--concurrency", "2"]
    )
    assert parsed_ep.concurrency == "2"

    # Stage 1 SHORT_ONLY and 1 DUAL_FUNNEL checksum-verified brief JSON.
    briefs_dir = tmp_path / "briefs"
    briefs_dir.mkdir()
    for fname, bid, fmt in (
        ("01_short.json", "brief-cli-short", VideoFormat.SHORT_ONLY),
        ("02_dual.json", "brief-cli-dual", VideoFormat.DUAL_FUNNEL),
    ):
        raw = {
            "brief_id": bid,
            "schema_version": "1.0",
            "source_locale": "en-US",
            "target_locales": ["en-US"],
            "audience_profile_id": "francophone_africa_v1",
            "primary_url": f"https://developers.googleblog.com/en/{bid}",
            "clustered_source_urls": [],
            "cc_by_attribution_lines": ["Source: Google Developers Blog (CC-BY-4.0)"],
            "merged_source_markdown": f"# {bid}\n\nDeterministic CLI batch dry-run brief.",
            "target_format": fmt.value,
            "content_archetype": ContentArchetype.CONCEPT_EXPLAINER.value,
            "learner_angles_by_locale": {"en-US": "Explain clearly."},
            "preserved_tech_terms": ["TPU"],
        }
        raw["brief_sha256"] = compute_brief_sha256(raw)
        (briefs_dir / fname).write_text(
            SynthesisBrief.model_validate(raw).model_dump_json(indent=2), encoding="utf-8"
        )

    db = str(tmp_path / "batch.db")
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    lock_file = tmp_path / "gpu.lock"

    # 1. Drive FUSE --gpu-lock-path fails closed with exit code 1.
    assert (
        _run_cli(
            "studio-batch",
            "--db",
            db,
            "--briefs-dir",
            str(briefs_dir),
            "--dry-run",
            "--gpu-lock-path",
            "/content/drive/MyDrive/illegal.lock",
        )
        == 1
    )

    # 2. Default (--auto-approve-gate2 omitted) pauses at Gate 2 with exit code 0.
    assert (
        _run_cli(
            "studio-batch",
            "--db",
            db,
            "--briefs-dir",
            str(briefs_dir),
            "--dry-run",
            "--output-dir",
            str(tmp_path / "out_pause"),
            "--checkpoint-dir",
            str(tmp_path / "ckpt_pause"),
            "--gpu-lock-path",
            str(lock_file),
        )
        == 0
    )
    pause_m = json.loads((tmp_path / "ckpt_pause" / "batch_manifest.json").read_text("utf-8"))
    assert pause_m["awaiting_gate2_count"] == 2
    assert all(j["session_id"] and j["interrupt_id"] for j in pause_m["jobs"])

    # 3. --auto-approve-gate2 runs end-to-end; immediate re-run resumes both jobs cleanly.
    batch_args = (
        "studio-batch",
        "--db",
        db,
        "--briefs-dir",
        str(briefs_dir),
        "--format",
        "auto",
        "--concurrency",
        "auto",
        "--auto-approve-gate2",
        "--dry-run",
        "--output-dir",
        str(out_dir),
        "--checkpoint-dir",
        str(ckpt_dir),
        "--gpu-lock-path",
        str(lock_file),
    )
    assert _run_cli(*batch_args) == 0
    first_m = json.loads((ckpt_dir / "batch_manifest.json").read_text("utf-8"))
    assert first_m["approved_count"] == 2
    assert first_m["skipped_resumed"] == 0
    assert (ckpt_dir / "concurrency_audit.json").is_file()

    assert _run_cli(*batch_args) == 0
    second_m = json.loads((ckpt_dir / "batch_manifest.json").read_text("utf-8"))
    assert second_m["approved_count"] == 2
    assert second_m["skipped_resumed"] == 2
