"""Context A adaptive 3-tier discovery pipeline (`EC-07`, `EC-08`, `EC-09`)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from src.application._protocols import (
    _CatItem,
    _DocItem,
    _DocPort,
    _FeedPort,
    _RegistryPort,
)
from src.curation.content_models import (
    ContentItem,
    ContentRevision,
    ContentState,
    SourceSpec,
    SourceTier,
)
from src.curation.content_normalizer import (
    html_to_clean_markdown,
    is_near_duplicate,
    normalize_document,
    simhash_similarity,
)
from src.curation.exceptions import LucidiaError
from src.curation.lifecycle_fsm import validate_transition
from src.ports.fetcher_port import BrowserFetcherPort, FetchRequest, FetchResponse
from src.ports.storage_port import StoragePort

logger = logging.getLogger(__name__)
_CS = ContentState
# Lock reviewed, rejected, duplicated, Context B, and Gate 1-pending candidates (stale scores).
_EDITABLE = frozenset({_CS.DISCOVERED, _CS.UNCHANGED_SKIPPED, _CS.FETCHED, _CS.TRIAGE_PENDING})
# Active primary states supply canonical parents for EC-08 cross-source deduplication.
_PRIM_STATES = (
    _CS.FETCHED,
    _CS.TRIAGE_PENDING,
    _CS.TRIAGED_CANDIDATE,
    _CS.APPROVED_FOR_SYNTHESIS,
)


@dataclass(frozen=True, slots=True)
class DiscoveryRunReport:
    """Immutable execution summary produced by `DiscoveryPipeline.run()`."""

    sources_polled: int
    tier1_hits: int
    tier2_fetches: int
    tier3_fetches: int
    not_modified_skips: int
    unchanged_skips: int
    clustered_duplicates: int
    new_or_updated_items: int
    errors: tuple[str, ...]


class DiscoveryPipeline:
    """Plain `asyncio` orchestrator driving 3-tier source discovery and clustering."""

    def __init__(
        self,
        *,
        registry: _RegistryPort,
        storage: StoragePort,
        feed_adapter: _FeedPort,
        doc_adapter: _DocPort,
        browser_adapter: BrowserFetcherPort,
        catalog_extractor: Callable[[FetchResponse, SourceSpec], Sequence[_CatItem]] | None = None,
        max_items_per_source: int = 15,
    ) -> None:
        """Bind ports cleanly without opening network or DB clients.

        Args:
            registry: Structural seed source registry.
            storage: `StoragePort` backing O(1) WAL discovery commits.
            feed_adapter: Tier 1 conditional RSS/Atom/Sitemap poller.
            doc_adapter: Tier 2 HTML extractor and bounded BFS crawler.
            browser_adapter: Tier 3 Playwright renderer (`EC-05`, `EC-06`).
            catalog_extractor: Optional Tier 3 XHR/DOM catalog extractor.
            max_items_per_source: Hard item cap per source on each run.
        """
        # Keep external clients injected structurally so tests stay 100% socket-free.
        self._reg, self._db, self._extractor = registry, storage, catalog_extractor
        self._feed, self._docs, self._browser = feed_adapter, doc_adapter, browser_adapter
        self._cap = max(1, max_items_per_source)

    async def _fetch_docs(
        self, src: SourceSpec, reqs: Sequence[FetchRequest], errs: list[str]
    ) -> list[_DocItem]:
        """Fetch docs in batch, isolating individual URL failures if batch fails.

        Args:
            src: Owning `SourceSpec` defining allowlists.
            reqs: Conditional fetch requests.
            errs: Mutable error list recording per-URL failures.
        Returns:
            Successfully extracted documents.
        """
        if not reqs:
            return []
        try:
            return list(await self._docs.fetch_documents(src, reqs))
        except LucidiaError as err:
            # Isolate cross-domain redirects or 404s so valid sibling URLs ingest.
            logger.warning("Batch fetch failed for %s (%s); isolating per URL", src.source_id, err)
            # Retry each URL concurrently; exceptions are collected, never raised.
            outs = await asyncio.gather(
                *(self._docs.fetch_documents(src, [req]) for req in reqs), return_exceptions=True
            )
            kept: list[_DocItem] = []
            for req, out in zip(reqs, outs, strict=True):
                if isinstance(out, LucidiaError):
                    errs.append(f"{src.source_id}:{req.url}: {out}")
                elif isinstance(out, BaseException):
                    raise LucidiaError(f"Unexpected fetch failure for {req.url}") from out
                else:
                    kept.extend(out)
            return kept

    async def _poll_tier1(
        self, src: SourceSpec, ts: str, errs: list[str]
    ) -> tuple[bool, bool, list[_DocItem]]:
        """Poll candidate feeds with `304` checks and `<= 2` sub-sitemap fan-out.

        Args:
            src: Tier 1 `SourceSpec`.
            ts: Run ISO-8601 UTC timestamp string.
            errs: Mutable error collector.
        Returns:
            Tuple `(feed_hit, not_modified_skip, extracted_docs)`.
        """
        etag, lm = self._db.get_source_poll_metadata(src.source_id)
        cap, urls, ok = min(src.max_items_per_run, self._cap), list[str](), False
        # Try candidate feeds sequentially (e.g., 404 sitemap.xml before rss.xml).
        for f_url in self._reg.get_feed_urls(src.source_id):
            try:
                res = await self._feed.poll_feed(src, f_url, etag=etag, last_modified=lm)
            except LucidiaError as err:
                errs.append(f"{src.source_id}:{f_url}: {err}")
                continue
            ok = True
            if res.etag is not None or res.last_modified is not None:
                et, n_lm = res.etag or etag, res.last_modified or lm
                self._db.update_source_poll_metadata(
                    src.source_id, etag=et, last_modified=n_lm, last_polled_at=ts
                )
            if res.not_modified:
                return False, True, []
            subs = [e.url for e in res.entries if _is_xml(e.url)]
            urls.extend(e.url for e in res.entries if e.url not in subs)
            # Limit sitemapindex expansion to <= 2 nested sitemaps per poll cycle.
            for sub in subs[:2]:
                try:
                    sr = await self._feed.poll_feed(src, sub)
                    urls.extend(e.url for e in sr.entries if not _is_xml(e.url))
                except LucidiaError as sub_err:
                    errs.append(f"{src.source_id}:{sub}: {sub_err}")
            break
        if not ok:
            # Every feed failed: discover posts by bounded BFS from the hub page instead.
            try:
                return False, False, list(await self._docs.crawl_bounded_bfs(src))[:cap]
            except LucidiaError as err:
                errs.append(f"{src.source_id}:{src.seed_url}: {err}")
                return False, False, []
        reqs = [FetchRequest(u) for u in list(dict.fromkeys(urls))[:cap]]
        return True, False, await self._fetch_docs(src, reqs, errs)

    async def run(
        self, *, source_ids: Sequence[str] | None = None, now_iso: str | None = None
    ) -> DiscoveryRunReport:
        """Execute one adaptive 3-tier discovery pass and commit in a single WAL batch (`EC-09`).

        Args:
            source_ids: Optional subset of seed source IDs to poll.
            now_iso: Optional ISO-8601 UTC timestamp override for tests.
        Returns:
            Frozen `DiscoveryRunReport` summarizing fetches, skips, clusters, and errors.
        Raises:
            ValueError: If `source_ids` references an unknown seed source ID.
            StorageError: If batch persistence fails.
        """
        ts = now_iso or datetime.now(UTC).isoformat().replace("+00:00", "Z")
        all_src = list(self._reg.list_sources())
        if source_ids is not None:
            # Fail fast on typos in caller-provided source IDs before touching DB state.
            if unk := sorted(set(source_ids) - {s.source_id for s in all_src}):
                raise ValueError(f"Unknown source_ids requested: {unk}")
            selected = [s for s in all_src if s.source_id in set(source_ids)]
        else:
            selected = all_src
        if not selected:
            return DiscoveryRunReport(0, 0, 0, 0, 0, 0, 0, 0, ())
        # Seed source rows upfront so item foreign keys resolve cleanly.
        self._db.upsert_sources(selected)
        t1 = t2 = t3 = nm = 0
        errs: list[str] = []
        cands: dict[str, tuple[SourceSpec, str, str, str]] = {}

        for src in selected:
            try:
                if src.primary_tier is SourceTier.TIER1_FEED:
                    hit, skip, docs = await self._poll_tier1(src, ts, errs)
                    t1, nm = t1 + int(hit), nm + int(skip)
                elif src.primary_tier is SourceTier.TIER2_HTML:
                    # Enforce depth <= 2 BFS and path prefix allowlists via Tier2DocAdapter.
                    docs = list(await self._docs.crawl_bounded_bfs(src))[: self._cap]
                else:
                    # Render Tier 3 SPA hub, extract catalog cards, then enrich details.
                    t3 += 1
                    rnd = await self._browser.fetch_rendered(src.seed_url)
                    cap = min(src.max_items_per_run, self._cap)
                    cats = list(self._extractor(rnd, src))[:cap] if self._extractor else []
                    # Fetch full article Markdown for each allowlisted catalog entry URL.
                    docs = await self._fetch_docs(src, [FetchRequest(c.url) for c in cats], errs)
                    by_u = {d.canonical_url: d for d in docs if d.markdown_body.strip()}
                    for c in cats:
                        if c.url not in by_u and c.summary.strip():
                            # Keep catalog summary when detail URL fails or only XHR is mocked.
                            cands[c.url] = (
                                src,
                                c.title,
                                f"# {c.title}\n\n{c.summary}",
                                c.source_locale,
                            )
                    if not cats and (md := html_to_clean_markdown(rnd.body)):
                        cands[rnd.url] = (src, src.source_id, md, src.source_locale)
                t2 += len(docs)
                for d in docs:
                    if not d.not_modified and d.markdown_body.strip():
                        cands[d.canonical_url] = (src, d.title, d.markdown_body, d.source_locale)
            except LucidiaError as err:
                # Isolate source errors so healthy sibling sources finish cleanly.
                errs.append(f"{src.source_id}: {err}")

        unchanged, dups, changed = self._persist_candidates(cands, ts)
        return DiscoveryRunReport(
            len(selected), t1, t2, t3, nm, unchanged, dups, changed, tuple(errs)
        )

    def _persist_candidates(
        self, cands: dict[str, tuple[SourceSpec, str, str, str]], ts: str
    ) -> tuple[int, int, int]:
        """Diff existing revisions, cluster cross-source duplicates (`EC-08`), and commit (`EC-09`).

        Args:
            cands: Mapping from canonical URL to `(source, title, markdown, locale)`.
            ts: Run ISO-8601 UTC timestamp string.
        Returns:
            Tuple `(unchanged_skips, clustered_duplicates, new_or_updated_items)`.
        """
        if not cands:
            return 0, 0, 0
        ex_map = self._db.get_items_by_canonical_urls(list(cands.keys()))
        ex_revs = self._db.get_latest_revisions_by_item_ids([x.item_id for x in ex_map.values()])
        # Preload active primary items + Markdown for cross-source EC-08 dedup.
        p_rows = [
            i
            for s in _PRIM_STATES
            for i in self._db.list_items_by_state(s, limit=200)
            if i.cluster_parent_id is None
        ]
        p_revs = self._db.get_latest_revisions_by_item_ids([x.item_id for x in p_rows])
        primaries = [
            (
                x.item_id,
                x.source_id,
                x.simhash_64,
                p_revs[x.item_id].markdown_body if x.item_id in p_revs else None,
            )
            for x in p_rows
        ]
        items, revs = list[ContentItem](), list[ContentRevision]()
        unchanged = dups = changed = 0

        for url, (src, title, md, loc) in cands.items():
            ex = ex_map.get(url)
            if ex is not None and ex.lifecycle_state not in _EDITABLE:
                continue
            prev = ex_revs.get(ex.item_id) if ex is not None else None
            # Preserve pre-normalized Markdown generics via is_markdown=True.
            norm = normalize_document(
                md, previous_markdown=prev.markdown_body if prev else None, is_markdown=True
            )
            if (
                ex is not None
                and prev is not None
                and (
                    norm.content_sha256 == prev.content_sha256
                    or (norm.delta_ratio < 0.15 and not norm.has_new_subheadings)
                )
            ):
                # Evergreen skip when SHA matches or <15% diff adds zero H2/H3 headings.
                unchanged += 1
                if ex.lifecycle_state is _CS.DISCOVERED:
                    nxt = validate_transition(_CS.DISCOVERED, _CS.UNCHANGED_SKIPPED)
                    items.append(replace(ex, lifecycle_state=nxt, updated_at=ts))
                continue

            iid = (
                ex.item_id
                if ex is not None
                else f"item-{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}"
            )
            r_num = prev.revision_number + 1 if prev is not None else 1
            parent_id = ex.cluster_parent_id if ex is not None else None
            st = (
                ex.lifecycle_state
                if ex is not None
                else validate_transition(_CS.DISCOVERED, _CS.FETCHED)
            )
            if ex is None:
                # Cluster cross-source near-duplicates 1 level deep beneath primary items.
                parent_id = _find_parent(
                    src.source_id, norm.simhash_64, norm.markdown_body, primaries
                )
                if parent_id is not None:
                    st, dups = validate_transition(st, _CS.DUPLICATE_CLUSTERED), dups + 1
                else:
                    primaries.append((iid, src.source_id, norm.simhash_64, norm.markdown_body))
            elif st is _CS.UNCHANGED_SKIPPED:
                st = validate_transition(
                    validate_transition(_CS.UNCHANGED_SKIPPED, _CS.DISCOVERED), _CS.FETCHED
                )
            elif st is _CS.DISCOVERED:
                st = validate_transition(_CS.DISCOVERED, _CS.FETCHED)

            attr, disc = (
                self._reg.format_attribution(src.source_id, url),
                (ex.discovered_at if ex else ts),
            )
            sha, sh, words, body = (
                norm.content_sha256,
                norm.simhash_64,
                norm.word_count,
                norm.markdown_body,
            )
            items.append(
                ContentItem(
                    iid, src.source_id, url, loc, title, st, sha, sh, attr, disc, ts, parent_id
                )
            )
            revs.append(
                ContentRevision(
                    f"rev-{iid}-r{r_num}", iid, r_num, sha, norm.delta_ratio, words, body, ts
                )
            )
            changed += 1

        # Single atomic WAL commit outside source loop enforces O(1) commits (EC-09).
        if items or revs:
            self._db.save_discovery_batch(items, revs)
        return unchanged, dups, changed


def _is_xml(url: str) -> bool:
    """Return whether URL path targets an `.xml` sitemap.

    Args:
        url: Candidate HTTPS URL discovered in a feed or sitemap.
    Returns:
        `True` if URL path ends with `.xml`.
    """
    return url.split("?", 1)[0].split("#", 1)[0].lower().endswith(".xml")


def _find_parent(
    source_id: str, sh: str, md: str, primaries: Sequence[tuple[str, str, str, str | None]]
) -> str | None:
    """Return cross-source primary `item_id` when near-duplicate similarity reaches `0.75`.

    Args:
        source_id: Candidate item source identifier.
        sh: Candidate 64-bit hex SimHash.
        md: Candidate normalized Markdown body.
        primaries: Existing primary tuples `(item_id, source_id, simhash_64, markdown)`.
    Returns:
        Matching canonical primary `item_id`, or `None` if distinct.
    """
    # Check full Jaccard+SimHash when Markdown body is available, else SimHash distance.
    for p_id, p_src, p_sh, p_md in primaries:
        if p_src != source_id and (
            (p_md is not None and is_near_duplicate(md, p_md, threshold=0.75))
            or (p_md is None and simhash_similarity(sh, p_sh) >= 0.75)
        ):
            return p_id
    return None
