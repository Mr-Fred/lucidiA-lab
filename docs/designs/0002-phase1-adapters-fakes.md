---
tier: full
title: "Phase 1 PR #2 — Imperative Shell Adapters & Stateful Fakes"
---
# Phase 1 PR #2 — Imperative Shell Adapters & Stateful Fakes

## Context & Goals

Lucidia Lab isolates external network, browser, SQLite, and LLM I/O behind the pure Hexagonal Port protocols defined in `src/ports/`.
This Tier 3 design defines **Phase 1 — PR #2**: implementing the imperative shell adapters under `src/adapters/` and stateful in-memory test doubles under `src/adapters/fakes/` while keeping `src/curation/` 100% pure (`deps = []`).
All adapters enforce SSRF allowlists, `robots.txt` rules, conditional HTTP caching, `5 MB` payload bounds, single-transaction SQLite WAL persistence, `MonthlyBudgetGuard` spending limits, and Indirect Prompt Injection (IPI) fencing.

- **Goals:**
  - Add runtime dependencies (`httpx`, `playwright`, `google-genai`, `pydantic`) in `pyproject.toml` and verify strict `mypy` compatibility.
  - Implement `SourceRegistry` for the 6 allowlisted seed sources and stateful in-memory doubles (`FakeStorage`, `FakeRobotsPolicy`, `FakeFetcher`, `FakeBrowserFetcher`, `FakeBatchTriageLlm`) for hermetic testing.
  - Implement `SqliteRepository` (7 WAL tables, `O(1)` `executemany` commits, `MonthlyBudgetGuard`) and `HttpBatchClient` (pooled `httpx.AsyncClient`, `Semaphore(4)`, `HostRateLimiter`, `CachedRobotsGuard`, redirect SSRF checks).
  - Implement `Tier1FeedAdapter`, `Tier2DocAdapter`, `PlaywrightBrowserAdapter` (XHR-first with nested `try/finally` cleanup), and `GeminiBatchTriageAdapter` (strict `extra="forbid"` parsing and `<= 10` items/RPC batching).
  - Verify `EC-02`, `EC-04`, `EC-05`, `EC-06`, and `EC-09` with `0` real sockets in `< 2s`.
- **Non-Goals:**
  - No Context A discovery or curation orchestrators or `lucidia_tool.py` CLI (PR #3).
  - No Context B Manim rendering, TTS, or visual QA modules (Phase 2).

## Architecture & Interfaces

Every adapter implements one or more `typing.Protocol` ports in `src/ports/` structurally and depends only on `src/curation/`, `src/ports/`, Python 3.12 stdlib, and its boundary SDK.
Cross-adapter imports are limited to cohesive intra-adapter helpers (`budget_guard.py`, `robots_adapter.py`) so each module remains independently testable and bounded under `<= 350` executable lines.

```mermaid
flowchart LR
  Reg["SourceRegistry (6 Seeds)"] --> T1["Tier1FeedAdapter (RSS/Atom)"]
  Reg --> T2["Tier2DocAdapter (HTML/BFS)"]
  Http["HttpBatchClient (Robots/SSRF)"] --> T1
  Http --> T2
  T2 --> T3["PlaywrightBrowserAdapter (XHR-First)"]
  T1 --> Repo["SqliteRepository (WAL/Budget)"]
  T2 --> Repo
  T3 --> Repo
  Repo --> Llm["GeminiBatchTriageAdapter (IPI-Fenced)"]
  Fakes["Stateful Fakes (fake_ports.py)"] --> Repo
```

### Source Registry & Stateful Fakes (`source_registry.py`, `fakes/fake_ports.py`)

```python
class SourceRegistry:
    def list_sources(self) -> tuple[SourceSpec, ...]: ...
    def get_source(self, source_id: str) -> SourceSpec: ...
    def get_feed_urls(self, source_id: str) -> tuple[str, ...]: ...
    def all_allowed_hosts(self) -> frozenset[str]: ...
    def format_attribution(self, source_id: str, canonical_url: str) -> str: ...


class FakeStorage: ...
class FakeRobotsPolicy: ...
class FakeFetcher: ...
class FakeBrowserFetcher: ...
class FakeBatchTriageLlm: ...
```

### SQLite WAL Repository, Static Schema & Budget Guard (`sqlite_repository.py`, `sqlite_schema.py`, `budget_guard.py`)

```python
class MonthlyBudgetGuard:
    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float: ...


class SqliteRepository:
    def upsert_sources(self, sources: Sequence[SourceSpec]) -> int: ...
    def save_discovery_batch(
        self, items: Sequence[ContentItem], revisions: Sequence[ContentRevision]
    ) -> int: ...
    def save_triage_evaluations(self, evaluations: Sequence[TriageEvaluation]) -> int: ...
    def get_monthly_spend_usd(self, billing_month: str) -> float: ...
    def record_budget_usage(self, entry: BudgetUsageEntry) -> None: ...
```

```python
class SqliteRepository:
    def save_synthesis_brief(self, item_id: str, brief: SynthesisBrief, json_path: str) -> None: ...
    def get_items_by_canonical_urls(self, canonical_urls: Sequence[str]) -> dict[str, ContentItem]: ...
    def list_recent_simhashes(self, *, limit: int = 500) -> list[tuple[str, str]]: ...
    def list_items_by_state(self, state: ContentState, *, limit: int = 100) -> list[ContentItem]: ...
    def update_item_state(self, item_id: str, new_state: ContentState, *, updated_at: str) -> None: ...
    def update_source_poll_metadata(
        self, source_id: str, *, etag: str | None, last_modified: str | None, last_polled_at: str
    ) -> None: ...
    def get_source_poll_metadata(self, source_id: str) -> tuple[str | None, str | None]: ...
    def get_latest_revisions_by_item_ids(self, item_ids: Sequence[str]) -> dict[str, ContentRevision]: ...
    def get_latest_evaluations_by_item_ids(self, item_ids: Sequence[str]) -> dict[str, TriageEvaluation]: ...
    def list_clustered_children(self, parent_item_id: str) -> list[ContentItem]: ...
    def close(self) -> None: ...
```

### Pooled HTTP Batch Client, Rate Limiter & Robots Guard (`http_batch_client.py`, `robots_adapter.py`)

```python
class HostRateLimiter:
    async def acquire(self, host: str, *, crawl_delay_seconds: float | None = None) -> float: ...


class CachedRobotsGuard:
    async def is_allowed(self, url: str, *, user_agent: str = ...) -> bool: ...
    async def get_crawl_delay_seconds(self, host: str, *, user_agent: str = ...) -> float | None: ...


class HttpBatchClient:
    async def fetch_batch(
        self, requests: Sequence[FetchRequest], *, max_bytes: int = 5_242_880
    ) -> list[FetchResponse]: ...
    async def aclose(self) -> None: ...


async def filter_allowed_requests(
    requests: Sequence[FetchRequest], robots_guard: RobotsPolicyPort, *, user_agent: str = ...
) -> list[FetchRequest]: ...
```

### Tier 1 Feed & Sitemap Adapter (`tier1_feed_adapter.py`)

```python
class DiscoveredEntry: ...
class FeedPollResult: ...
def parse_feed_or_sitemap_xml(xml_text: str, source: SourceSpec) -> tuple[DiscoveredEntry, ...]: ...


class Tier1FeedAdapter:
    async def poll_feed(
        self,
        source: SourceSpec,
        feed_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FeedPollResult: ...
```

### Tier 2 Semantic HTML & Tier 3 Playwright Adapters (`tier2_doc_adapter.py`, `tier3_browser_adapter.py`)

```python
class ExtractedDocument: ...
def extract_semantic_document(
    raw_html: str, base_url: str, source: SourceSpec
) -> ExtractedDocument: ...
class Tier2DocAdapter:
    async def fetch_documents(
        self, source: SourceSpec, requests: Sequence[FetchRequest]
    ) -> list[ExtractedDocument]: ...
    async def crawl_bounded_bfs(self, source: SourceSpec) -> list[ExtractedDocument]: ...


class CatalogEntry: ...
def extract_items_from_xhr_json(
    raw_json: str, base_url: str, source: SourceSpec
) -> tuple[CatalogEntry, ...]: ...
def extract_catalog_entries(
    response: FetchResponse, source: SourceSpec
) -> tuple[CatalogEntry, ...]: ...
class PlaywrightBrowserAdapter:
    async def fetch_rendered(self, url: str, *, timeout_seconds: float = 15.0) -> FetchResponse: ...
```

### Batched Gemini & Loopback Ollama Triage Adapters (`gemini_triage_adapter.py`, `ollama_transport.py`)

```python
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_OLLAMA_MODEL = "gemma4"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
class RawLlmResponse: ...
def fence_triage_inputs(items: Sequence[tuple[str, str, str]]) -> tuple[str, ...]: ...
class BudgetGuardProtocol(Protocol):
    def check_can_spend(
        self, billing_month: str, *, estimated_next_usd: float = 0.0, allow_soft_override: bool = False
    ) -> float: ...
class GeminiJsonTransport(Protocol):
    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse: ...
class GoogleGenAiTransport:
    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse: ...
class OllamaJsonTransport:
    async def generate_json(
        self, *, model_name: str, system_instruction: str, user_prompt: str
    ) -> RawLlmResponse: ...
class GeminiBatchTriageAdapter:
    async def evaluate_batch(
        self, fenced_items: Sequence[str], profile: AudienceProfile
    ) -> list[LlmTriageItem]: ...
```

### Key Behavioral Contracts

- **SSRF & Redirect Defense (`http_batch_client.py`, `robots_adapter.py`):** `HttpBatchClient` uses one pooled `httpx.AsyncClient(follow_redirects=False)` with `asyncio.Semaphore(4)`. Each hop resolves DNS and invokes `validate_url(..., require_resolved_ips=True)` before sending any HTTP request (`EC-02`), streams bodies with a hard `5 MB` cap (`EC-04`), and `CachedRobotsGuard` streams `robots.txt` without auto-redirects while dropping disallowed URLs with zero transport calls (`EC-04`).
- **O(1) SQLite WAL Transactions (`sqlite_repository.py`, `sqlite_schema.py`, `budget_guard.py`):** All 7 schema tables (`SOURCES`, `CONTENT_ITEMS`, `CONTENT_REVISIONS`, `TRIAGE_EVALUATIONS`, `HITL_DECISIONS`, `SYNTHESIS_BRIEFS`, `API_BUDGET_LEDGER`) run with `WAL` mode, `foreign_keys=ON`, and single-transaction `executemany` batch commits (`EC-09`). `MonthlyBudgetGuard` halts paid LLM calls at `USD 25.00` soft stop (`USD 30.00` hard cap).
- **Zero Brittle Selectors (`tier1_feed_adapter.py`, `tier2_doc_adapter.py`, `tier3_browser_adapter.py`):** Extraction follows RSS/Atom/Sitemap -> XHR JSON / JSON-LD / `__NEXT_DATA__` -> semantic HTML5 `<article>`/`<main>` -> `<body>` readability fallback. Tier 2 escalates `< 200`-char JS shells to Tier 3 (`EC-05`) and `PlaywrightBrowserAdapter` intercepts XHR JSON while blocking images, fonts, and media (`EC-06`).
- **Fail-Closed LLM Triage (`gemini_triage_adapter.py`, `ollama_transport.py`):** `fence_triage_inputs` wraps articles via `fence_untrusted_content`, rejects unfenced inputs, parses responses with `parse_llm_triage_batch` (`extra="forbid"`), and defaults to `DEFAULT_GEMINI_MODEL` (`gemini-3.8-flash`) with `AutomaticFunctionCallingConfig(disable=True)` in `GoogleGenAiTransport`. `OllamaJsonTransport` satisfies `GeminiJsonTransport`, enforces strict `http://` loopback-only URL validation (`127.0.0.1`, `localhost`, `::1`, no userinfo/path/query/fragment, `DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"`), and runs per-call `httpx.AsyncClient` requests against `/api/chat` (`DEFAULT_OLLAMA_MODEL = "gemma4"`). `GeminiBatchTriageAdapter` supports `provider_name` and `zero_cost_local`: paid Gemini calls check `MonthlyBudgetGuard` before each `<= 10`-item RPC, while `zero_cost_local=True` bypasses paid caps and logs `USD 0.00` (`estimated_usd=0.0`) under `provider_name` with real token counts.

## Alternatives Considered

- **Auto-following redirects inside `httpx.AsyncClient`:** Rejected because `httpx` automatic redirects skip per-hop DNS resolution and `validate_url` allowlist/private-IP verification (`EC-02`), enabling DNS-rebinding or open-redirect SSRF bypasses.
- **Concrete imports between `gemini_triage_adapter.py` and `sqlite_repository.py`:** Rejected in favor of structural `BudgetGuardProtocol` and `GeminiJsonTransport` protocols so adapters stay decoupled and easily testable in isolation.
- **CSS class selectors for catalog and blog extraction:** Rejected because developer portals change styling hashes frequently; XHR JSON interception and semantic HTML5 landmarks provide durable extraction without site-specific selector coupling.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| :--- | :--- | :--- | :--- | ---: |
| Slice 1a: Dependencies, Packages & Registry | Infra & Adapters | `pyproject.toml`, `src/adapters/__init__.py`, `src/adapters/fakes/__init__.py`, `src/adapters/source_registry.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "registry"` | 220 |
| Slice 1b: Stateful In-Memory Fakes | Fakes | `src/adapters/fakes/fake_ports.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "fake"` | 300 |
| Slice 2: SQLite WAL & MonthlyBudgetGuard | Storage | `src/adapters/sqlite_repository.py`, `src/adapters/sqlite_schema.py`, `src/adapters/budget_guard.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "sqlite or budget or ec09"` | 340 |
| Slice 3: Pooled HTTP Batch Client & Robots Guard | Network | `src/adapters/http_batch_client.py`, `src/adapters/robots_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "ec02 or ec04 or ec09"` | 330 |
| Slice 4a: Tier 1 Feed & Sitemap Adapter | Scrapers | `src/adapters/tier1_feed_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "tier1 or feed"` | 250 |
| Slice 4b: Tier 2 Semantic HTML & Bounded BFS | Scrapers | `src/adapters/tier2_doc_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "tier2 or bfs"` | 290 |
| Slice 5a: Tier 3 Playwright XHR-First Adapter | Browser | `src/adapters/tier3_browser_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q src/adapters/test_adapters.py -k "ec05 or ec06"` | 280 |
| Slice 5b: Batched Gemini Triage & Full CI Gate | LLM | `src/adapters/gemini_triage_adapter.py`, `src/adapters/test_adapters.py` | `pytest -q && ruff check . && ruff format --check . && mypy src` | 270 |

## Verification Plan

- Commit slices atomically (`<= 400` physical diff lines per commit) with paired hermetic tests in `src/adapters/test_adapters.py`.
- Enforce the autouse `socket.socket` blocker across all adapter tests, using `httpx.MockTransport`, injected `dns_resolver`, fake Playwright factories, and fake `GeminiJsonTransport`.
- Verify every non-test module under `src/` satisfies `<= 350` logical executable LOC, `>= 5%` `#` comment density, `ruff check .`, `ruff format --check .`, and `mypy --strict src`.
- Verify `hb design-lint docs/designs/0002-phase1-adapters-fakes.md` and `hb drift --mode blocking docs/designs/0002-phase1-adapters-fakes.md src/adapters` pass with `0` errors.

## Risks, Security & Rollback

- **SSRF Redirect & DNS Rebinding (CWE-918):** Every initial and redirect hop (`<= 3`) resolves DNS and runs `validate_url` before opening any transport stream, preventing `169.254.169.254`, `127.0.0.1`, RFC1918, `http://` downgrade, and off-allowlist redirects (`EC-02`).
- **XML Entity Expansion & Payload Exhaustion (CWE-776 / CWE-400):** `parse_feed_or_sitemap_xml` rejects `<!DOCTYPE` and `<!ENTITY` declarations prior to parsing; `HttpBatchClient` rejects `Content-Length > 5 MB` and aborts streamed payloads exceeding `5 MB` (`EC-04`).
- **Browser Resource Leaks & Route Abuse:** `PlaywrightBrowserAdapter` blocks images, fonts, media, and off-allowlist requests, enforces `<= 15s` timeouts, and closes page, context, browser, and Playwright inside nested `try/finally` blocks (`EC-05`).
- **Prompt Injection & Runaway API Spend:** `GeminiBatchTriageAdapter` rejects unfenced inputs (`SchemaValidationError`), checks `MonthlyBudgetGuard` (`USD 25` soft / `USD 30` hard cap) before each RPC, and validates outputs with `extra="forbid"`.
- **Rollback Strategy:** All PR #2 changes are isolated to `feat/phase1-adapters-fakes` with zero modifications to `src/curation/` or `src/ports/`; reverting any slice commit restores prior state cleanly.

## Acceptance Rubric

| ID | Slice | Description | Verification Command |
| :--- | :--- | :--- | :--- |
| AC-1 | Slice 1a/1b | SourceRegistry serves 6 validated seed sources; all 5 stateful fakes satisfy src/ports protocols | `pytest -q src/adapters/test_adapters.py -k "registry or fake"` |
| AC-2 | Slice 2 | SqliteRepository uses WAL + 7 tables + O(1) commit_count==1 (`EC-09`); MonthlyBudgetGuard enforces USD 25/30 caps | `pytest -q src/adapters/test_adapters.py -k "sqlite or budget"` |
| AC-3 | Slice 3 | EC-02 blocks SSRF/downgrade/off-allowlist/>3 redirects before fetch; EC-04 enforces robots.txt + 5 MB cap; EC-09 verifies Semaphore(4) | `pytest -q src/adapters/test_adapters.py -k "ec02 or ec04 or ec09"` |
| AC-4 | Slice 4a/4b/5a | Tier 1 parses RSS/Atom/Sitemap & rejects DTD; Tier 2 runs JSON-LD/HTML5/BFS; EC-05 escalates JS shells & closes browser; EC-06 parses XHR first | `pytest -q src/adapters/test_adapters.py -k "tier1 or tier2 or ec05 or ec06"` |
| AC-5 | Slice 5b | GeminiBatchTriageAdapter rejects unfenced input, enforces budget, batches <=10 items/RPC; full pytest/ruff/mypy/hb checks pass with 0 errors | `pytest -q && ruff check . && ruff format --check . && mypy src && hb drift --mode blocking docs/designs/0002-phase1-adapters-fakes.md src/adapters` |
