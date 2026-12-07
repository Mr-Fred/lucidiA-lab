# Lucidia Lab — v1 System Architecture & Phase 1 Engineering Spec

> *"Les concepts complexes, enfin limpides."*
>
> A modular, clean-room, AI-assisted pipeline that transforms dense English-first CS, AI, and STEM developer documentation into clear, rigorous, **multi-lingual** visual explainer videos — launching **Francophone-First** (for Francophone African university students, engineers, and self-taught developers) and architected from Day 1 for single-source multi-locale fan-out (`fr`, `en`, `pt`, `es`, `sw`, `ar` RTL, etc.).

---

## 1. Locked v1 Design Constraints

<!-- mdformat off(reason: wide architectural constraint table) -->
| Dimension | Locked v1 Constraint | Architectural Implication |
| :--- | :--- | :--- |
| **Hosting & Budget** | Local-first MVP (`USD 0/mo` infra, `<= USD 30/mo` hard API cap) | Python CLI (`lucidia_tool.py`) + SQLite WAL + local Manim CE / FFmpeg; all external I/O isolated behind Hexagonal Ports (`StoragePort`, `FetcherPort`, `LlmPort`, `TtsPort`, `AudioQaPort`, `RendererPort`) for drop-in Cloud Run Jobs + Postgres/GCS migration later. |
| **Multi-Lingual Strategy** | **Francophone-First (`fr-FR`), Multi-Lingual by Design** (`target_locales` fan-out) | **Re-render natively per locale — never dub.** Context A is language-agnostic with configurable `AudienceProfile` + `target_locales`. Context B decouples locale-agnostic scene choreography from externalized `locales/<bcp47>.json`, `LocaleFontProfile` (LTR/RTL), and `PhoneticGlossary` — **zero AST/regex source-code rewriting**. |
| **Rendering Stack** | **Clean-Room Manim CE (`v0.20+`) + `lucidia_manim_kit` + FFmpeg** behind `RendererPort` *(Remotion TS optional plug-in for UI-heavy web demos)* | Pure-Python stack matching Context A; native 3Blue1Brown fidelity for CS/AI diagrams, equations (`MathTex`), and syntax-highlighted `Code()`. Audio-first beat clock (`alignment.json` + `spend()`), FFmpeg `tpad` overflow protection, deterministic pixel-edge scan, and independent Vision QA (`<= 2` retries). |
| **Human-in-the-Loop (HITL)** | **2 HITL Gates** (`~3–5 hrs/week` solo bandwidth, `1–2` winners/week) | Automated discovery, change detection, and batch scoring; mandatory human pauses at **Gate 1 (Topic, Format & Target Locales)** and **Gate 2 (Master Script, Translations & Pronunciation Glossary)**. Locales without native visual QA default to draft/unlisted until spot-checked. |
| **Video Formats** | **Dual-Format Funnel** (`60–90s` `9:16` Shorts hook + `5–8 min` `16:9` YouTube deep dive) | Unified `CanvasLayout` profiles (`landscape_16x9` vs. `portrait_9x16` safe zones), synchronized `.srt` + burned-in captions, and mobile data-saver H.264 profiles for limited-bandwidth learners. |
<!-- mdformat on -->

### Monthly Budget Envelope (`<= USD 30/mo` Hard Cap)

<!-- mdformat off(reason: cost breakdown table) -->
| Cost Center | Monthly Volume (4 Deep Dives + 4 Shorts × 2 Locales) | Estimated Cost (USD) | Guardrail |
| :--- | :--- | :--- | :--- |
| **Compute, Storage & Scraping** | Local workstation + SQLite WAL + conditional HTTP + local Playwright + Manim/FFmpeg | `USD 0.00` | Zero managed clusters, vector DBs, or paid scraping proxies in v1. |
| **LLM Batch Triage (Gemini Flash)** | `~200` new/changed items/mo batched `5–10`/RPC (`~25–40` RPCs) | `USD 0.50 – 1.50` | Stage-0 deterministic pre-filter removes `>= 50%` noise before any LLM call. |
| **LLM Storyboards + Locale Packs + Vision QA** | `8` videos × `2` locales (batched JSON translation + `<= 2` Vision QA loops) | `USD 3.00 – 7.50` | Strict Pydantic `extra="forbid"` schemas; bounded repair passes. |
| **Multi-Lingual TTS (`TtsPort`)** | `~70k–100k` chars/mo via Google Cloud TTS `Neural2` / `Chirp 3 HD` | `USD 0.00 – 3.00` | Free tier (`1M` Neural2 chars/mo); Chirp 3 HD `~USD 0.03/1k chars`. |
| **Audio Hallucination QA (`AudioQaPort`)** | Local `faster-whisper` (CPU) Unicode bigram verification | `USD 0.00 – 0.50` | Catches TTS gibberish before stitching (`<= 3` retries). |
| **Total Projected v1 Run Rate** | **16 localized renders / month** | **`USD 3.50 – 12.50/mo`** | SQLite `MonthlyBudgetGuard` halts paid calls at `USD 25.00` soft stop (`USD 30.00` hard cap). |
<!-- mdformat on -->

---

## 2. System Architecture & Bounded Contexts

Lucidia Lab separates **Content Discovery & Curation (Context A — Phase 1)** from **Multi-Lingual Pedagogical Synthesis & Manim Rendering (Context B — Phase 2)** via a single versioned, language-neutral handoff contract (`SynthesisBrief` v1):

```mermaid
flowchart TD
    subgraph Sources["6 Seed Sources (HTTPS Allowlist + robots.txt)"]
        S1["developer.chrome.com/blog (RSS)"]
        S2["developers.googleblog.com (Atom/RSS)"]
        S3["developer.chrome.com/new (Changelog Hub)"]
        S4["developer.android.com/ai-in-android (Evergreen Hub)"]
        S5["antigravity.google/blog (Modern SPA/SSG)"]
        S6["developers.google.com/solutions/catalog (JS Catalog)"]
    end

    subgraph ContextA["Context A: Adaptive Scraping & Multi-Lingual Curation (Phase 1 — Python)"]
        Registry["SourceRegistry & Strategy Router"]
        Tier1["Tier 1: Feed / Sitemap Adapter (Pooled httpx + ETag)"]
        Tier2["Tier 2: Static HTML / JSON-LD / Bounded BFS (depth <= 2)"]
        Tier3["Tier 3: Playwright XHR JSON Interception & DOM Fallback"]
        Sanitize["Pure Normalizer: HTML->MD + IPI Strip + SHA-256 / Delta Diff"]
        Prefilter["Stage-0 Deterministic Pre-Filter & SimHash Dedup (< 2ms)"]
        Triage["Stage-1 Batched LLM Triage (5-10 items/RPC, IPI-fenced payload)"]
        SQLite["SQLite WAL Repository + MonthlyBudgetGuard"]
        Gate1["HITL Gate 1: Triage Digest (Approve Format + Target Locales)"]
    end

    Brief["Immutable Handoff Contract: SynthesisBrief v1 (Language-Neutral + target_locales + CC-BY-4.0)"]

    subgraph ContextB["Context B: Multi-Lingual Synthesis & Manim Studio (Phase 2 — Python)"]
        BlueprintGen["Master SceneBlueprint + LocalizedScriptPacks (locales/bcp47.json + PhoneticGlossary)"]
        Gate2["HITL Gate 2: Review Master Beats, Translations & Pronunciation"]
        TTS["Audio-First TtsPort (Per-Locale) + Unicode Whisper AudioQaPort -> alignment.json"]
        ManimKit["RendererPort: lucidia_manim_kit (Manim CE v0.20+ 16:9/9:16 + LocaleFontProfile)"]
        PixelGate["QA Gate A: Deterministic Pixel Edge-Clipping Scanner (shell=False)"]
        Stitch["FFmpeg Audio-Aligned Stitcher (tpad Freeze-Frame Safety + SRT Captions)"]
        VisionGate["QA Gate B: Independent Vision-Model Frame Critic (<= 2 Repair Loops)"]
    end

    Sources --> Registry
    Registry --> Tier1
    Registry --> Tier2
    Registry --> Tier3
    Tier1 -- "Fallback / Full Body" --> Tier2
    Tier2 -- "JS Shell (< 200 chars)" --> Tier3
    Tier1 & Tier2 & Tier3 --> Sanitize
    Sanitize --> SQLite
    SQLite --> Prefilter
    Prefilter --> Triage
    Triage --> SQLite
    SQLite --> Gate1
    Gate1 -- "Approved (1-2/wk)" --> Brief
    Brief --> BlueprintGen
    BlueprintGen --> Gate2
    Gate2 -- "Signed Off" --> TTS
    TTS --> ManimKit
    ManimKit --> PixelGate
    PixelGate -- "Clipped Edge" --> ManimKit
    PixelGate -- "Clear" --> Stitch
    Stitch --> VisionGate
    VisionGate -- "Defect (<= 2x)" --> ManimKit

    style ContextA fill:#1B4332,color:#FFFFFF
    style Gate1 fill:#B84A24,color:#FFFFFF
    style Gate2 fill:#B84A24,color:#FFFFFF
    style Brief fill:#1D3557,color:#FFFFFF
    style PixelGate fill:#1D3557,color:#FFFFFF
    style VisionGate fill:#B84A24,color:#FFFFFF
```

---

## 3. Context A: 3-Tier Adaptive Scraping Engine (Phase 1)

### Per-Source Strategy Routing Matrix

<!-- mdformat off(reason: wide 6-source scraping matrix) -->
| Seed Source | Primary Tier | Fallback / Escalation | Discovery & Change Detection | License / Attribution | Hard Safety Bounds |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `https://developer.chrome.com/blog` | **Tier 1** (Atom/RSS Feed) | **Tier 2** (Static HTML `<article>`) | Conditional `ETag`/`If-Modified-Since` feed poll; batch body fetch via `Semaphore(4)`. | CC-BY-4.0 / Apache-2.0 | `max_items_per_run <= 30`, host locked to `developer.chrome.com`. |
| `https://developers.googleblog.com` | **Tier 1** (RSS/Atom Feed) | **Tier 2** (Static HTML + Sitemap) | Feed poll; Stage-0 strips marketing/event noise before LLM triage. | Google Developers Blog attribution + canonical URL | `max_items_per_run <= 30`, allowlist feed/blog hosts only. |
| `https://developer.chrome.com/new` | **Tier 2** (Static HTML Changelog Hub) | **Tier 1** (Sitemap diff) | Versioned release cards + semantic `<main>` links; SHA-256 diff per anchor. | CC-BY-4.0 / Apache-2.0 | `max_depth = 1`, `max_pages_per_run <= 25`. |
| `https://developer.android.com/ai-in-android` | **Tier 2** (Bounded BFS Evergreen Hub) | None (never spider outside prefix) | Path-prefix locked BFS (`/ai-in-android`, `/ai/`, `/ml/`); normalized MD hash; new revision ONLY if `delta_ratio >= 0.15` or new H2/H3 heading. | CC-BY-4.0 / Apache-2.0 | **`max_depth <= 2`**, **`max_pages_per_run <= 40`**, strict prefix allowlist. |
| `https://antigravity.google/blog` | **Tier 1** (Sitemap/Feed probe) | **Tier 2** (SSR/hydration JSON) -> **Tier 3** (Playwright) | Probe sitemap/feed first; parse SSR HTML/hydration blob if text `>= 200` chars; auto-escalate to Tier 3 only on JS shell. | Canonical URL + attribution | `max_pages_per_run <= 25`, `page_timeout <= 15s`. |
| `https://developers.google.com/solutions/catalog` | **Tier 3** (Playwright XHR JSON Interception) | **Tier 3** (Semantic ARIA/landmark DOM extraction) | Intercept backing catalog XHR JSON first (`O(1)` structured parse); fallback to `<main>` links; block images/fonts/analytics routes. | CC-BY-4.0 / Apache-2.0 | **`max_pages_per_run <= 20`**, `page_timeout <= 15s`, mandatory `try/finally` browser close. |
<!-- mdformat on -->

### 3-Tier Adaptive Escalation Sequence

```mermaid
sequenceDiagram
    participant App as "DiscoveryPipeline"
    participant Policy as "UrlPolicy & RobotsGuard"
    participant T1 as "Tier 1: Feed/Sitemap"
    participant T2 as "Tier 2: Static HTML + Bounded BFS"
    participant T3 as "Tier 3: Playwright (XHR-First)"
    participant Norm as "Pure Normalizer & IPI Sanitizer"
    participant Repo as "SQLite WAL Repository (Batch O(1))"

    App->>Policy: Validate HTTPS, Allowed Host, Private-IP Deny, robots.txt
    Policy-->>App: Approved (or UrlPolicyError -> skip & audit log)
    App->>T1: Conditional GET (If-None-Match / If-Modified-Since)
    alt 304 Not Modified
        T1-->>App: 0 bytes parsed (skip)
    else New / Updated Entries
        T1-->>App: Candidate URLs + Metadata (incl. source_locale)
        App->>T2: Batch fetch via pooled httpx.AsyncClient + Semaphore(4) + HostRateLimiter
        T2-->>App: Raw HTML / JSON-LD / Hydration payload
        opt Extracted text < 200 chars OR JS-gated source
            App->>T3: Escalate to Playwright (block images/fonts, intercept XHR JSON, <= 15s timeout)
            T3-->>App: Structured JSON or Semantic HTML (browser closed in finally)
        end
        App->>Norm: Strip script/style/comments, NFC MD, SHA-256 & delta_ratio
        Norm-->>App: Sanitized ContentRevision + Cross-Source SimHash
        App->>Repo: Single executemany() transaction upsert (1 commit per run)
    end
```

### Mandatory Security & Extraction Invariants

1.  **Zero Brittle CSS Selectors**: Priority order is strictly: (a) RSS/Atom/Sitemap XML, (b) XHR JSON / JSON-LD / hydration JSON, (c) Semantic HTML5 landmarks (`<article>`, `<main>`, `<h1>`–`<h3>`), (d) Readability main-content extraction.
2.  **SSRF & Payload DoS Defense (CWE-918)**: `url_policy.py` enforces `https://` only, explicit per-source host allowlist, private/loopback/link-local/metadata (`169.254.169.254`) IP rejection on initial request AND redirect hops (`max_redirects <= 3`), and a `5 MB` body size cap.
3.  **Indirect Prompt Injection (IPI) Isolation (CWE-74 / LLM-01)**: `content_normalizer.py` strips `<script>`, `<style>`, `<iframe>`, HTML comments, and invisible zero-width chars while preserving valid Unicode scripts (`NFC`). Every untrusted article sent to LLMs is fenced inside `<untrusted_source_content id="..." url="...">...</untrusted_source_content>`, and all LLM JSON responses are validated with Pydantic v2 `BaseModel(model_config=ConfigDict(extra="forbid"))`.
4.  **Polite & Legal Crawling**: Cached `robots.txt` check per host, transparent `User-Agent`, per-domain `HostRateLimiter` (`>= 1.0s`), conditional `ETag`/`If-Modified-Since`, and immutable `license_type` + `attribution_text` persistence.
5.  **Banned Insecure Patterns**: Zero `pickle.load()`, zero `subprocess(..., shell=True)`, zero `eval()`/`exec()`, zero hardcoded secrets/API keys, and zero sequential HTTP `.get`/`.post` inside `for`/`while` loops.

---

## 4. Content Lifecycle State Machine & Multi-Lingual Triage

```mermaid
stateDiagram-v2
    [*] --> DISCOVERED
    DISCOVERED --> UNCHANGED_SKIPPED : 304 / identical SHA-256 / delta < 0.15
    DISCOVERED --> FETCH_FAILED_RETRYABLE : Timeout / 5xx (retries < 3)
    FETCH_FAILED_RETRYABLE --> DISCOVERED : Next run backoff retry
    FETCH_FAILED_RETRYABLE --> DEAD_LETTER : retries >= 3 or 404/410
    DISCOVERED --> FETCHED : New or delta >= 0.15

    FETCHED --> DUPLICATE_CLUSTERED : Canonical URL or SimHash >= 0.75
    FETCHED --> PREFILTERED_OUT : Stage-0 noise (< 250w, promo, bugfix)
    FETCHED --> TRIAGE_PENDING : Passes Stage-0 pre-filter

    TRIAGE_PENDING --> REJECTED_LOW_SIGNAL : Batch LLM score < 65
    TRIAGE_PENDING --> TRIAGED_CANDIDATE : Batch LLM score >= 65

    TRIAGED_CANDIDATE --> ARCHIVED_BY_HUMAN : HITL Gate 1: Skip
    TRIAGED_CANDIDATE --> APPROVED_FOR_SYNTHESIS : HITL Gate 1: Approve Format + target_locales

    APPROVED_FOR_SYNTHESIS --> STORYBOARD_DRAFTED : Context B: Master Blueprint + Locale Packs
    STORYBOARD_DRAFTED --> STORYBOARD_APPROVED : HITL Gate 2: Sign-off per Locale
    STORYBOARD_APPROVED --> RENDERED_PREVIEW : Audio-First TTS + Manim + Pixel/Vision QA
    RENDERED_PREVIEW --> PUBLISHED : Manual QA & Multi-Locale Upload
```

### Two-Stage Editorial Triage Rubric (Configurable `AudienceProfile`)

-   **Stage 0 (Deterministic, `0` LLM tokens, `< 2ms`)**: Canonicalize URLs (`utm_*`, `?hl=*`, fragments), Unicode `NFC` normalize, detect `source_locale`, deduplicate across sources via 64-bit SimHash / trigram Jaccard (`>= 0.75` -> cluster secondary URLs & attributions into primary item), and filter noise (`< 250` words, pure bugfix tables, event promos).
-   **Stage 1 (Batched Gemini Flash, `5–10` items/RPC)**: Weighted `0–100` score parameterized by `AudienceProfile` (default: `francophone_africa_v1`):
    -   Conceptual Depth & Longevity (`30%`)
    -   Visual Explainability in Manim (`25%`)
    -   Target Learner Accessibility & Relevance (`25%` — on-device/offline AI, zero-paywall web/open APIs, cost-efficient engineering)
    -   Target-Language Resource Gap (`10%`)
    -   Hook Strength & Timeliness (`10%`)
-   **Deterministic Format Mapping (`triage_scoring.py`)**:
    -   `weighted_score >= 78` AND `conceptual_depth >= 75` AND `visual_explainability >= 70` -> **`DUAL_FUNNEL`** (`5–8 min` `16:9` Deep Dive + `60–90s` `9:16` Hook Short).
    -   `weighted_score >= 65` AND (`hook_strength >= 75` OR `word_count < 900`) -> **`SHORT_ONLY`** (`60–90s` `9:16`).
    -   `weighted_score < 65` -> **`REJECTED_LOW_SIGNAL`**.

---

## 5. Context B Blueprint: Multi-Lingual Clean-Room Manim Studio (Phase 2)

1.  **Handoff Contract (`SynthesisBrief` v1)**: Language-neutral JSON carrying `brief_id`, `schema_version`, `source_locale`, `target_locales`, `audience_profile_id`, `primary_url`, `clustered_source_urls`, `cc_by_attribution_lines`, `merged_source_markdown`, `target_format`, `learner_angles_by_locale`, `preserved_tech_terms`, and `brief_sha256`.
2.  **Master `SceneBlueprint` + Externalized `locales/<bcp47>.json`**:
    -   Scene Python code contains **zero hardcoded natural-language literals** — only string keys (`scene1.hook_title`).
    -   Each target locale bundle (`locales/fr-FR.json`, `locales/en-US.json`, `locales/ar-MA.json`, etc.) stores localized strings, narration beats, `LocaleFontProfile` (`DejaVu Sans Mono` / `Noto Sans` / `Noto Sans Arabic` + RTL bidi shaping / `Noto Sans Ethiopic`), `visual_qa_supported` flag, localized metadata/CC-BY footer, and a **`PhoneticGlossary`** (`term -> {display, tts_ssml_or_phonetic}`) so non-English TTS pronounces English CS jargon (*KV-Cache, Fine-tuning, LoRA, WebGPU, Gemini Nano*) naturally.
    -   Technical keywords are protected during batched translation using opaque tokens (`X1000X`).
3.  **Audio-First Beat Clock + `lucidia_manim_kit` (`Manim CE v0.20+`)**:
    -   Generate per-segment TTS FIRST -> verify with Unicode round-trip Whisper QA (`AudioQaPort`: recall `>= 0.55`, precision `>= 0.40`, `< 4` unknown-word run, `<= 3` retries) -> emit `audio/<locale>/alignment.json`.
    -   Shared clean-room `lucidia_manim_kit` provides: `CanvasLayout` (`16:9` vs `9:16` safe zones: `x ∈ [-3.3, +3.3]`, `bottom buff >= 1.2` for Shorts), `BeatClock.spend(beat_id, used)`, `safe_text()` with `scale_to_fit()` + `LocaleFontProfile`, `code_card()` using Manim `Code()` (never `Text()`), `Group`-only containers (never `VGroup` with `Text`), `Create(arrow)` (never unstable `GrowArrow`), progressive `architecture_dag()`, and `dim_and_reveal_tex()`.
4.  **Dual Visual QA + FFmpeg Stitcher (`shell=False`)**:
    -   **QA Gate A**: Deterministic RGB edge-margin pixel scanner (`10%` L/R + `7%` T/B for `9:16`; `7%` all edges for `16:9`).
    -   **QA Gate B**: Independent Vision-Model critic sampling frames every `2.5s`/`5s` (`<= 2` repair loops, separate context from author).
    -   **Stitcher**: FFmpeg `tpad=stop_mode=clone` extends any clip whose localized audio overflows duration (zero truncated speech), muxes H.264/AAC (1080p + data-saver bitrate option), and writes synchronized `.srt` captions.

---

## 6. SQLite WAL Schema (`sqlite_repository.py`)

```mermaid
erDiagram
    SOURCES ||--o{ CONTENT_ITEMS : "owns"
    CONTENT_ITEMS ||--o{ CONTENT_REVISIONS : "tracks versions"
    CONTENT_REVISIONS ||--o{ TRIAGE_EVALUATIONS : "scored per audience"
    TRIAGE_EVALUATIONS ||--o| HITL_DECISIONS : "reviewed at Gate 1"
    HITL_DECISIONS ||--o| SYNTHESIS_BRIEFS : "produces"

    SOURCES {
        text source_id PK
        text seed_url
        text source_locale
        text primary_tier
        text allowed_hosts_json
        text path_prefixes_json
        text etag
        text last_modified
        text license_type
        text last_polled_at
    }

    CONTENT_ITEMS {
        text item_id PK
        text source_id FK
        text canonical_url UK
        text source_locale
        text title
        text lifecycle_state
        text latest_content_sha256
        text simhash_64
        text cluster_parent_id
        int retry_count
        text attribution_text
        text discovered_at
        text updated_at
    }

    CONTENT_REVISIONS {
        text revision_id PK
        text item_id FK
        int revision_number
        text content_sha256
        real delta_ratio
        int word_count
        text markdown_body
        text retrieved_at
    }

    TRIAGE_EVALUATIONS {
        text eval_id PK
        text revision_id FK
        text audience_profile_id
        real weighted_score
        int depth_score
        int visual_score
        int learner_relevance_score
        int language_gap_score
        int hook_score
        text recommended_format
        text learner_angles_json
        text rationale_json
        text model_name
        text evaluated_at
    }

    HITL_DECISIONS {
        text decision_id PK
        text eval_id FK
        text gate_name
        text decision
        text chosen_format
        text target_locales_json
        text human_notes
        text decided_at
    }

    SYNTHESIS_BRIEFS {
        text brief_id PK
        text item_id FK
        text schema_version
        text target_locales_json
        text brief_json_path
        text brief_sha256
        text created_at
    }

    API_BUDGET_LEDGER {
        text entry_id PK
        text billing_month
        text provider
        text operation
        int input_tokens
        int output_tokens
        int tts_chars
        real estimated_usd
        text recorded_at
    }
```

---

## 7. Repository Layout & Hexagonal Engineering Standards

```text
lucidiA-lab/
├── LICENSE
├── README.md
├── .gitignore
├── .github/workflows/ci.yml               # pytest/unittest + ruff + mypy + domain purity check
├── docs/ARCHITECTURE.md                   # This blueprint
├── pyproject.toml
├── lucidia_tool.py                        # Thin CLI (discover, triage, digest, approve, export-brief, budget)
├── data/                                  # Git-ignored runtime artifacts (lucidia.db, digests/, briefs/, reviews/, locales/)
└── src/
    ├── __init__.py
    ├── domain/                            # 100% PURE Functional Core (deps = [] — ZERO I/O, DB, HTTP, Playwright, or adapters)
    │   ├── __init__.py
    │   ├── types.py                       # Frozen dataclasses & Pydantic v2 BaseModel(extra="forbid")
    │   ├── exceptions.py                  # LucidiaError hierarchy
    │   ├── state_machine.py               # Pure lifecycle FSM validator
    │   ├── url_policy.py                  # Pure HTTPS allowlist, canonical URL normalizer, private-IP & prefix guards
    │   ├── locale_policy.py               # Pure BCP-47 validator, AudienceProfile registry, LTR/RTL & font profile resolver
    │   ├── content_normalizer.py          # Pure HTML->MD sanitizer (NFC), IPI fence, SHA-256, delta_ratio & SimHash dedup
    │   ├── triage_scoring.py              # Pure Stage-0 pre-filter, 5-axis rubric & format mapper
    │   ├── brief_renderer.py              # Pure SynthesisBrief v1 JSON & HITL Gate 1 Markdown digest renderer
    │   └── test_domain.py                 # Co-located hermetic domain unit tests
    ├── ports/                             # Pure typing.Protocol Hexagonal Boundaries
    │   ├── __init__.py
    │   ├── storage_port.py
    │   ├── fetcher_port.py
    │   └── llm_port.py
    ├── adapters/                          # Imperative Shell (All Network, Browser, SQLite & LLM I/O)
    │   ├── __init__.py
    │   ├── source_registry.py
    │   ├── http_batch_client.py           # Pooled httpx.AsyncClient + asyncio.Semaphore(4) + HostRateLimiter + SSRF hook
    │   ├── tier1_feed_adapter.py
    │   ├── tier2_doc_adapter.py
    │   ├── tier3_browser_adapter.py       # Playwright XHR interception + media blocking + try/finally cleanup
    │   ├── sqlite_repository.py           # SQLite WAL + O(1) executemany batch commits + MonthlyBudgetGuard
    │   ├── gemini_triage_adapter.py       # Batched Gemini Flash (5-10 items/RPC) + IPI fence
    │   └── fakes/
    │       ├── __init__.py
    │       └── fake_ports.py              # Stateful in-memory fakes recording batch_fetch_calls, db_commit_calls, llm_rpc_calls
    ├── application/                       # Use-case orchestrators injecting Ports
    │   ├── __init__.py
    │   ├── discovery_pipeline.py
    │   ├── curation_pipeline.py
    │   └── test_pipelines.py              # Full hermetic suite (< 2s, 0 real sockets)
    └── studio/                            # [Phase 2] Clean-room lucidia_manim_kit + QA gates
```

### Mandatory Code Quality Standards

-   **Clean-Room Provenance**: 100% original code; zero files/snippets copied from unlicensed reference repositories.
-   **Modularity**: Every non-test `.py` module `<= 350` logical executable code lines (excluding docstrings, `#` comments, and blank lines).
-   **Documentation & Style**: Google-style docstrings (`Args:`, `Returns:`, `Raises:`) on every module/class/function, 100% parameter + return type annotations, `>= 5%` explanatory `#` inline comments, structured `logging` with lazy `%s`/`%d` formatting (zero f-strings in logger calls), and explicit custom exceptions (`raise ... from err`, zero bare `except:` or silent `except Exception: pass`).
-   **Pure Domain (`deps = []`)**: `src/domain/` imports zero `httpx`, `requests`, `urllib.request`, `sqlite3`, `playwright`, `subprocess`, `google.genai`, `adapters`, or `ports`.
-   **Batch & Network Efficiency**: Zero sequential HTTP `.get`/`.post` inside `for`/`while` loops; use pooled `httpx.AsyncClient` + `asyncio.gather` + `asyncio.Semaphore(4)` + single-transaction SQLite `executemany`.

---

## 8. Phase 1 Atomic PR Plan & 16 Mandatory Edge-Case Tests

Split Phase 1 into **3 atomic PRs (`<= 400` logical lines diff target per PR)**:

-   **PR #1 — Repo Scaffold, CI & Pure Hexagonal Domain (`src/domain/` + `src/ports/`)**: Covers `EC-01`, `EC-03`, `EC-11`, `EC-12`, `EC-15`, `EC-16`.
-   **PR #2 — Imperative Shell Adapters & Stateful Fakes (`src/adapters/`)**: Covers `EC-02`, `EC-04`, `EC-05`, `EC-06`, `EC-09`.
-   **PR #3 — Application Pipelines, CLI & Live 6-Source Dry-Run Proof (`src/application/` + `lucidia_tool.py`)**: Covers `EC-07`, `EC-08`, `EC-10`, `EC-13`, `EC-14` + anonymized live 6-source dry-run output & multi-locale `SynthesisBrief` JSON sample.

### Mandatory Hermetic Edge-Case Matrix (`EC-01` – `EC-16`)

<!-- mdformat off(reason: wide 16 edge-case test matrix) -->
| ID | Scenario Under Test | Deterministic Expected Outcome |
| :--- | :--- | :--- |
| **EC-01** | **SSRF Protocol & Private IP Rejection** | `url_policy.validate_url()` raises `UrlPolicyError` for `http://`, `file://`, `169.254.169.254`, `127.0.0.1`, RFC1918 IPs, and non-allowlisted hosts. |
| **EC-02** | **SSRF Redirect Escape Guard** | Redirect to an off-allowlist host (or `> 3` hops) raises `UrlPolicyError` before fetching the target body. |
| **EC-03** | **Indirect Prompt Injection (IPI) Neutralization** | HTML containing `<script>` and hidden prompt-injection comments is stripped, fenced in `<untrusted_source_content>`, and extra LLM JSON keys rejected by Pydantic `extra="forbid"`. |
| **EC-04** | **`robots.txt` Disallow & `5 MB` Body Cap** | Disallowed URL skipped with `fetch_calls == 0`; response `> 5 MB` raises `PayloadTooLargeError`. |
| **EC-05** | **Tier 1 -> Tier 2 -> Tier 3 Adaptive Escalation** | `< 200`-char JS shell from Tier 2 auto-escalates to Tier 3 (`FakeBrowserFetcher`), guaranteeing browser `closed == True` even on exceptions. |
| **EC-06** | **Tier 3 XHR JSON Interception Before DOM Fallback** | `solutions/catalog` extracts structured items directly from intercepted XHR JSON without brittle CSS selectors. |
| **EC-07** | **Evergreen Hub Bounded BFS & `delta_ratio` Threshold** | `developer.android.com/ai-in-android` blocks off-prefix links and caps at `max_depth == 2` / `max_pages == 40`; `delta_ratio = 0.04` -> `UNCHANGED_SKIPPED` (`0` LLM calls); `delta_ratio = 0.28` -> `revision_number = 2` -> `TRIAGE_PENDING`. |
| **EC-08** | **Cross-Source Deduplication & Multi-Source Merge** | Duplicate launch across `googleblog` and `android` (`SimHash/Jaccard >= 0.75`) clusters secondary item as `DUPLICATE_CLUSTERED` and merges URLs + CC-BY attributions into one `SynthesisBrief`. |
| **EC-09** | **Batch Network & `O(1)` SQLite Transaction Invariant** | Ingesting `12` URLs runs under `Semaphore(4)` with `fake_repo.db_commit_calls == 1` (single `executemany` commit) and zero sequential N+1 HTTP calls. |
| **EC-10** | **Batch LLM Triage Efficiency & Stage-0 Pre-Filter** | `15` items (`5` short noise `< 250` words + `10` substantive) -> Stage-0 drops `5` with `0` LLM tokens; Stage-1 triages `10` in `<= 2` batched LLM RPCs (`batch_size = 5–10`). |
| **EC-11** | **5-Axis Audience Rubric & Deterministic Format Mapping** | `(score=84, depth=82, visual=78)` -> `DUAL_FUNNEL`; `(score=70, hook=80)` -> `SHORT_ONLY`; `(score=58)` -> `REJECTED_LOW_SIGNAL`. |
| **EC-12** | **Illegal State Machine Transition Prevention** | Attempting `DISCOVERED -> APPROVED_FOR_SYNTHESIS` or `REJECTED_LOW_SIGNAL -> STORYBOARD_DRAFTED` raises `ContentStateError`. |
| **EC-13** | **Monthly Cost Cap Circuit Breaker (`MonthlyBudgetGuard`)** | When current `YYYY-MM` spend reaches `USD 25.00`, `curation_pipeline` raises `BudgetExceededError` BEFORE calling `BatchTriageLlmPort` (`llm_rpc_calls == 0`). |
| **EC-14** | **Immutable `SynthesisBrief` v1 & Attribution Contract** | Gate 1 approval emits schema-valid JSON containing `cc_by_attribution_lines`, `preserved_tech_terms`, and deterministic `brief_sha256`. |
| **EC-15** | **Multi-Lingual Locale Validation, LTR/RTL & Fan-Out** | `locale_policy.py` validates BCP-47 locales (`fr-FR`, `en-US`, `pt-BR`, `sw-KE`, `ar-MA`), resolves `RTL` + `Noto Sans Arabic` for `ar-*`, flags low-resource locales `visual_qa_supported == False`, rejects invalid codes with `LocaleError`, and fans out `target_locales`. |
| **EC-16** | **Unicode Normalization (`NFC`) Across Non-ASCII Scripts** | Zero-width invisible chars (`\u200b`, `\ufeff`) stripped without corrupting French diacritics (`é, è, ê, ç, œ, « »`), Arabic, Swahili, or Portuguese; `NFC` and `NFD` inputs produce identical SHA-256 hashes. |
<!-- mdformat on -->
