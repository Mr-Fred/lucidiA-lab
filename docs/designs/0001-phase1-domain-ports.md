---
tier: full
title: "Phase 1 PR #1 — Repo Scaffold, CI & Pure Curation Core"
---
# Phase 1 PR #1 — Repo Scaffold, CI & Pure Curation Core

## Context & Goals

Lucidia Lab transforms dense English-first CS, AI, and STEM developer documentation into clear, rigorous, multi-lingual visual explainer videos starting Francophone-First (`fr-FR`) with single-source multi-locale fan-out.
This Tier 3 design defines **Phase 1 — PR #1**: bootstrapping the Python 3.12 repository scaffold, CI gates, the 100% pure functional core (`src/curation/`), and the Hexagonal Port contracts (`src/ports/`).
Each module inside `src/curation/` uses a descriptive name and co-locates its own value objects alongside pure behavior—eliminating generic `domain/` or `types.py` god modules—while keeping AST contract drift checks (`hb drift`) deterministic before PR #2 adapters and PR #3 pipelines land.

- **Goals:**
  - Establish `pyproject.toml`, `.gitignore`, and `.github/workflows/ci.yml` enforcing `pytest`, `ruff check`, `ruff format --check`, `mypy --strict`, and AST purity + `<= 350` logical-LOC checks.
  - Implement 8 cohesive pure modules under `src/curation/`: `exceptions`, `content_models`, `lifecycle_fsm`, `url_policy`, `locale_policy`, `content_normalizer`, `triage_scoring`, and `synthesis_brief`.
  - Define pure `typing.Protocol` boundaries (`StoragePort`, `FetcherPort`, `BrowserFetcherPort`, `BatchTriageLlmPort`) in `src/ports/` aligned with SQLite WAL tables and conditional HTTP headers.
  - Pass hermetic unit tests with a socket-blocking autouse fixture covering `EC-01`, `EC-03`, `EC-11`, `EC-12`, `EC-15`, `EC-16`, and purity in `< 2s`.
- **Non-Goals:**
  - No HTTP, SQLite, Playwright, or Gemini API adapters (PR #2).
  - No discovery/curation orchestrators or `lucidia_tool.py` CLI (PR #3).
  - No Context B Manim rendering or TTS modules (Phase 2).

## Architecture & Interfaces

All pure curation modules live under `src/curation/` with `deps = []` (Python 3.12 stdlib plus `pydantic>=2` with `ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)`).
External I/O is inverted behind `typing.Protocol` interfaces in `src/ports/`, depending only on `src/curation/` value objects.
Raw LLM triage outputs (`LlmTriageItem` / `LlmTriageBatchPayload`) are strictly separated from deterministically scored `TriageEvaluation` records so untrusted LLMs cannot spoof weighted scores or format recommendations.

```mermaid
flowchart LR
  URL[url_policy] --> Norm[content_normalizer]
  Locale[locale_policy] --> Score[triage_scoring]
  Norm --> Score
  Score --> FSM[lifecycle_fsm]
  FSM --> Brief[synthesis_brief]
  Models[content_models & exceptions] --> Ports[src/ports Protocols]
```

### Exceptions & Content Models (`src/curation/exceptions.py`, `src/curation/content_models.py`)

```python
class LucidiaError(Exception): ...
class UrlPolicyError(LucidiaError): ...
class PayloadTooLargeError(LucidiaError): ...
class ContentStateError(LucidiaError): ...
class LocaleError(LucidiaError): ...
class BudgetExceededError(LucidiaError): ...
class SchemaValidationError(LucidiaError): ...
class StorageError(LucidiaError): ...
class FetchError(LucidiaError): ...
class LlmError(LucidiaError): ...
```

```python
class ContentState(StrEnum): ...
class VideoFormat(StrEnum): ...
class SourceTier(StrEnum): ...
class SourceSpec: ...
class ContentItem: ...
class ContentRevision: ...
class BudgetUsageEntry: ...
```

### Lifecycle FSM, URL & Locale Policies (`lifecycle_fsm.py`, `url_policy.py`, `locale_policy.py`)

```python
def can_transition(current: ContentState, target: ContentState) -> bool: ...
def validate_transition(current: ContentState, target: ContentState) -> ContentState: ...
def canonicalize_url(raw_url: str) -> str: ...
def validate_url(
    raw_url: str,
    allowed_hosts: AbstractSet[str],
    *,
    allowed_prefixes: tuple[str, ...] = (),
    resolved_ips: tuple[str, ...] = (),
    redirect_hop: int = 0,
    require_resolved_ips: bool = False,
) -> str: ...
```

```python
class AudienceProfile: ...
class LocaleFontProfile: ...
def validate_bcp47_locale(locale: str) -> str: ...
def resolve_locale_font_profile(locale: str) -> LocaleFontProfile: ...
def resolve_target_locales(locales: Sequence[str]) -> tuple[LocaleFontProfile, ...]: ...
def get_audience_profile(profile_id: str) -> AudienceProfile: ...
```

### Normalizer, Triage Scoring & Synthesis Brief (`content_normalizer.py`, `triage_scoring.py`, `synthesis_brief.py`)

```python
class NormalizedDocument: ...
def is_hidden_style(style: str) -> bool: ...
def normalize_unicode_nfc(text: str) -> str: ...
def html_to_clean_markdown(raw_html: str) -> str: ...
def compute_content_sha256(text: str) -> str: ...
def compute_delta_ratio(previous_text: str, current_text: str) -> float: ...
def compute_simhash64(text: str) -> str: ...
def simhash_similarity(hash_a: str, hash_b: str) -> float: ...
def is_near_duplicate(text_a: str, text_b: str, *, threshold: float = 0.75) -> bool: ...
def fence_untrusted_content(item_id: str, url: str, body: str) -> str: ...
def normalize_document(
    raw_html: str, *, previous_markdown: str | None = None, is_markdown: bool = False
) -> NormalizedDocument: ...
```

```python
class Stage0Decision: ...
class TriageScores(BaseModel): ...
class LlmTriageItem(BaseModel): ...
class LlmTriageBatchPayload(BaseModel): ...
class TriageEvaluation: ...  # learner_angles_by_locale is a read-only Mapping
def freeze_locale_map(angles: Mapping[str, str]) -> Mapping[str, str]: ...
def run_stage0_prefilter(title: str, markdown_body: str) -> Stage0Decision: ...
def compute_weighted_score(scores: TriageScores, profile: AudienceProfile) -> float: ...
def map_recommended_format(
    weighted_score: float, scores: TriageScores, word_count: int
) -> tuple[VideoFormat | None, ContentState]: ...
def parse_llm_triage_batch(raw_json: str) -> LlmTriageBatchPayload: ...
def evaluate_triage_item(
    llm_item: LlmTriageItem,
    *,
    eval_id: str,
    revision_id: str,
    word_count: int,
    profile: AudienceProfile,
    model_name: str,
    evaluated_at: str,
) -> TriageEvaluation: ...
```

```python
class SynthesisBrief(BaseModel): ...  # learner_angles_by_locale is a read-only Mapping
def verify_brief_integrity(brief: SynthesisBrief) -> bool: ...
def build_synthesis_brief(
    *,
    brief_id: str,
    primary_item: ContentItem,
    evaluation: TriageEvaluation,
    clustered_items: Sequence[ContentItem],
    target_locales: Sequence[str],
    target_format: VideoFormat,
    merged_source_markdown: str,
    preserved_tech_terms: Sequence[str],
) -> SynthesisBrief: ...
def render_gate1_digest_markdown(
    evaluations: Sequence[TriageEvaluation],
    items_by_id: Mapping[str, ContentItem],
    generated_at: str,
) -> str: ...
```

### Hexagonal Ports (`src/ports/storage_port.py`, `fetcher_port.py`, `llm_port.py`)

```python
class StoragePort(Protocol):
    def upsert_sources(self, sources: Sequence[SourceSpec]) -> int: ...
    def save_discovery_batch(
        self, items: Sequence[ContentItem], revisions: Sequence[ContentRevision]
    ) -> int: ...
    def save_triage_evaluations(self, evaluations: Sequence[TriageEvaluation]) -> int: ...
    def get_monthly_spend_usd(self, billing_month: str) -> float: ...
    def record_budget_usage(self, entry: BudgetUsageEntry) -> None: ...
    def save_synthesis_brief(
        self, item_id: str, brief: SynthesisBrief, json_path: str
    ) -> None: ...
    def get_items_by_canonical_urls(
        self, canonical_urls: Sequence[str]
    ) -> dict[str, ContentItem]: ...
    def list_recent_simhashes(self, *, limit: int = 500) -> list[tuple[str, str]]: ...
    def list_items_by_state(
        self, state: ContentState, *, limit: int = 100
    ) -> list[ContentItem]: ...
    def update_item_state(
        self, item_id: str, new_state: ContentState, *, updated_at: str
    ) -> None: ...
```

```python
class StoragePort(Protocol):
    def get_latest_revisions_by_item_ids(
        self, item_ids: Sequence[str]
    ) -> dict[str, ContentRevision]: ...
    def get_latest_evaluations_by_item_ids(
        self, item_ids: Sequence[str]
    ) -> dict[str, TriageEvaluation]: ...
    def list_clustered_children(self, parent_item_id: str) -> list[ContentItem]: ...
    def update_source_poll_metadata(
        self,
        source_id: str,
        *,
        etag: str | None,
        last_modified: str | None,
        last_polled_at: str,
    ) -> None: ...
    def get_source_poll_metadata(self, source_id: str) -> tuple[str | None, str | None]: ...
```

```python
class FetchRequest: ...
class FetchResponse: ...
class FetcherPort(Protocol):
    async def fetch_batch(
        self, requests: Sequence[FetchRequest], *, max_bytes: int = 5_242_880
    ) -> list[FetchResponse]: ...
class BrowserFetcherPort(Protocol):
    async def fetch_rendered(
        self, url: str, *, timeout_seconds: float = 15.0
    ) -> FetchResponse: ...
class RobotsPolicyPort(Protocol):
    async def is_allowed(self, url: str, *, user_agent: str) -> bool: ...
    async def get_crawl_delay_seconds(
        self, host: str, *, user_agent: str
    ) -> float | None: ...
class BatchTriageLlmPort(Protocol):
    async def evaluate_batch(
        self, fenced_items: Sequence[str], profile: AudienceProfile
    ) -> list[LlmTriageItem]: ...
```

### Key Behavioral Contracts

- **16-State Lifecycle FSM (`lifecycle_fsm.py`):** Includes all 12 Context A + 4 Context B states from `ARCHITECTURE.md` §4, plus `UNCHANGED_SKIPPED -> DISCOVERED` (evergreen re-crawl) and `DISCOVERED -> DEAD_LETTER` (first-attempt 404/410).
- **Format Mapping (`map_recommended_format`):** `weighted >= 78` & `depth >= 75` & `visual >= 70` -> `(DUAL_FUNNEL, TRIAGED_CANDIDATE)`; `weighted >= 65` & (`hook >= 75` or `word_count < 900`) -> `(SHORT_ONLY, TRIAGED_CANDIDATE)`; remaining `weighted >= 65` -> `(None, TRIAGED_CANDIDATE)` for human format choice at Gate 1; `weighted < 65` -> `(None, REJECTED_LOW_SIGNAL)`.
- **Evergreen Delta & Dedup:** `NormalizedDocument` captures H2/H3 `headings` and `has_new_subheadings`; `compute_delta_ratio()` uses `SequenceMatcher(..., autojunk=False)` (`0.0` identical/both-empty, `1.0` empty-to-non-empty); `compute_simhash64()` uses deterministic `blake2b(digest_size=8)` -> 16-char lowercase hex.
- **Locale Safety:** `validate_bcp47_locale()` canonicalizes casing (`fr-fr` -> `fr-FR`), rejects underscores and path traversal (`/`, `\`, `..`), and flags low-resource locales (`sw-KE`, `wo-SN`, `am-ET`) and Arabic (`ar-*`, until a native visual reviewer exists) as `visual_qa_supported = False`; `ar`/`fa`/`ur` use `Noto Sans Arabic` and `he` uses `Noto Sans Hebrew`.
- **Brief Integrity:** `SynthesisBrief` and `TriageEvaluation` hold angle maps as read-only mappings; `build_synthesis_brief()` requires `APPROVED_FOR_SYNTHESIS` and a matching `evaluation.item_id`, and `verify_brief_integrity()` recomputes `brief_sha256`. Gate 1 digest text is flattened and Markdown-escaped.

## Alternatives Considered

- **Generic `src/domain/types.py` catch-all module:** Rejected because generic `domain` and `types` buckets grow into coupled god modules; co-locating models with their cohesive modules under `src/curation/` keeps every file small and single-purpose.
- **Third-party HTML/Markdown libraries inside `src/curation/`:** Rejected to preserve `deps = []` purity and `< 1ms` deterministic execution using stdlib `HTMLParser`, `unicodedata`, and `hashlib`.
- **Reusing `TriageEvaluation` as raw LLM JSON schema:** Rejected after Design Gauntlet because untrusted LLM JSON must never supply deterministically computed `weighted_score` or `recommended_format`.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| :--- | :--- | :--- | :--- | ---: |
| Slice 1a: Scaffold, CI & Purity Gate | Infra | `pyproject.toml`, `.gitignore`, `.github/workflows/ci.yml`, `src/__init__.py`, `src/curation/__init__.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "purity"` | 160 |
| Slice 1b: Exceptions & Content Models | Curation | `src/curation/exceptions.py`, `src/curation/content_models.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "models or purity"` | 210 |
| Slice 2: Lifecycle FSM & URL Policy | Curation | `src/curation/lifecycle_fsm.py`, `src/curation/url_policy.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec01 or ec12"` | 290 |
| Slice 3a: Multi-Lingual Locale Policy | Curation | `src/curation/locale_policy.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec15"` | 240 |
| Slice 3b: Content Normalizer & IPI Fence | Curation | `src/curation/content_normalizer.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec03 or ec16"` | 330 |
| Slice 4a: Triage Scoring & Stage-0 | Curation | `src/curation/triage_scoring.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "ec11 or stage0"` | 290 |
| Slice 4b: Synthesis Brief & Gate 1 Digest | Curation | `src/curation/synthesis_brief.py`, `src/curation/test_curation.py` | `pytest -q src/curation/test_curation.py -k "brief"` | 220 |
| Slice 5: Hexagonal Ports & Full CI Gate | Ports | `src/ports/__init__.py`, `src/ports/storage_port.py`, `src/ports/fetcher_port.py`, `src/ports/llm_port.py`, `src/curation/test_curation.py` | `pytest -q && ruff check . && ruff format --check . && mypy src` | 210 |

## Verification Plan

- Run slice-scoped `pytest` commands after each atomic commit (`<= 400` physical diff lines, paired tests included).
- Enforce an autouse socket-blocking fixture (`monkeypatch` on `socket.socket`) and `< 2s` runtime check in `src/curation/test_curation.py`.
- Enforce AST purity (blocking `httpx`, `requests`, `urllib.request`, `http`, `socket`, `sqlite3`, `os`, `pathlib`, `subprocess`, `pickle`, `playwright`, `google`, `importlib`, `src.ports`, `src.adapters`, and dynamic `__import__`/`eval`/`exec`/`open`) and `<= 350` logical-LOC bounds on non-test modules.
- Run `hb drift --mode blocking docs/designs/0001-phase1-domain-ports.md src` (note: co-located `src/curation/test_curation.py` is walked by `hb drift`, so `--mode blocking` verifies `0` contract errors while manual inspection confirms `0` unspecified public symbols in non-test production files).

## Risks, Security & Rollback

- **SSRF & Redirect Bypass (CWE-918):** `validate_url()` enforces `https://`, rejects userinfo (`@`), backslashes, control chars, non-443 ports, trailing-dot/non-ASCII hostnames, literal IP hostnames, percent-encoded dot-segments (`%2e`/`%2f`/`%5c`), segment-boundary `allowed_prefixes`, and `0 <= redirect_hop <= 3`. For `resolved_ips`, it fails closed on invalid IPs/`%zone_id`, unwraps `ipv4_mapped`/`sixtofour`/`teredo`, rejects NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), and enforces default-deny `not ip.is_global`.
- **Arabic-Safe IPI Neutralization (CWE-74 / LLM-01):** `html_to_clean_markdown()` strips `<script>`, `<style>`, `<iframe>`, `<noscript>`, `<template>`, `<svg>`, `<object>`, `<embed>`, HTML comments, and `hidden`, `display:none`, `visibility:hidden`, `opacity:0`, and `font-size:0` elements (CSS comments are stripped before matching). `<pre>` content is emitted as fenced code blocks with exact indentation preserved. Zero-width stripping removes `\u200b`, `\u00ad`, `\u2060`–`\u2064`, `\ufeff`, `\u202a`–`\u202e`, `\u2066`–`\u2069`, and `\U000e0000`–`\U000e007f` while **preserving** `\u200c`/`\u200d` (ZWNJ/ZWJ) and `\u200e`/`\u200f` (LRM/RLM) for Arabic RTL integrity. `fence_untrusted_content()` escapes `id`/`url` attributes and neutralizes case-insensitive `</?untrusted_source_content...>` tags inside `body`.
- **LLM Schema Tampering:** Every Pydantic model (including nested `TriageScores` with `StrictInt` `0..100`) enforces `ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)` and chains errors into `SchemaValidationError`.
- **Rollback Strategy:** All PR #1 slices are strictly additive on `feat/phase1-domain-ports`; reverting any commit cleanly restores prior state with zero schema side effects.

## Acceptance Rubric

| ID | Slice | Description | Verification Command |
| :--- | :--- | :--- | :--- |
| AC-1 | Slice 1a/1b | AST purity and <=350-LOC gates pass; exceptions and content models enforce strict invariants | `pytest -q src/curation/test_curation.py -k "models or purity"` |
| AC-2 | Slice 2 | EC-01 blocks non-HTTPS, userinfo, non-443, CGNAT/NAT64/private IPs, traversal, >3 hops; EC-12 blocks illegal transitions across 16 states | `pytest -q src/curation/test_curation.py -k "ec01 or ec12"` |
| AC-3 | Slice 3a/3b | EC-03 strips scripts/comments/hidden DOM and neutralizes fence escapes; EC-15 validates BCP-47/RTL/path safety; EC-16 preserves Arabic ZWNJ/ZWJ/LRM/RLM and NFC==NFD SHA-256 | `pytest -q src/curation/test_curation.py -k "ec03 or ec15 or ec16"` |
| AC-4 | Slice 4a/4b | EC-11 maps all score bands including >=65 fallback; Stage-0 drops <250w prose; Pydantic rejects extra keys/bools; SynthesisBrief emits deterministic SHA-256 | `pytest -q src/curation/test_curation.py -k "ec11 or stage0 or brief"` |
| AC-5 | Slice 5 | Full hermetic suite passes <2s with sockets blocked; ruff check/format, mypy --strict, and hb drift blocking pass with 0 errors | `pytest -q && ruff check . && ruff format --check . && mypy src && hb drift --mode blocking docs/designs/0001-phase1-domain-ports.md src` |
