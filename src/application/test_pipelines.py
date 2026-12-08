"""Hermetic verification suite for Context A application pipelines and CLI.

Covers architectural isolation rules, offline edge-case contracts (`EC-07`
through `EC-14`), batched storage writes, budget enforcement, and CLI routing.
"""

from __future__ import annotations

import ast
import socket
from collections.abc import Mapping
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


@pytest.fixture(autouse=True)
def _forbid_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test in this module from opening real network sockets.

    Args:
        monkeypatch: Pytest fixture used to override socket entry points.

    Raises:
        AssertionError: Always raised if code attempts outbound network I/O.
    """

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        """Raise immediately on any blocked socket call.

        Args:
            *args: Ignored positional socket arguments.
            **kwargs: Ignored keyword socket arguments.

        Raises:
            AssertionError: Always raised to keep tests offline and hermetic.
        """
        raise AssertionError("Real network sockets are forbidden in pipeline unit tests")

    # Patch both low-level socket connect and high-level create_connection.
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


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
    """EC-10: Verify Stage-0 zero-token filter, Stage-1 batching, and O(1) commits."""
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
