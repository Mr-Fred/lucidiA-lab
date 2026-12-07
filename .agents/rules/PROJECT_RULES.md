---
trigger: always_on
---
# lucidiA-lab Project Rules

High-signal invariants distilled from `docs/ARCHITECTURE.md` (not duplicated from global `git_hygiene.md` or `python_style.md`).

- **Primary Stack & Verification:** Python 3.12 (`pytest -q`, `ruff check .`, `mypy src` once `src/` exists). Do not delete or bypass `AGENTS.md`, `.agents/harness.json`, or this file.
- **Hexagonal Purity (`deps = []`):** `src/curation/` MUST remain 100% pure functional core — zero imports of `httpx`, `requests`, `urllib.request`, `sqlite3`, `playwright`, `subprocess`, `google.genai`, `adapters`, or `ports`. Use descriptive, cohesive module names (no generic `domain/` or `types.py` god modules) and isolate all external I/O behind `typing.Protocol` ports in `src/ports/`.
- **Clean-Room & Module Standards:** 100% original clean-room code (never copy from unlicensed repos). Every non-test `.py` file `<= 350` logical lines. Require Google-style docstrings (`Args:`, `Returns:`, `Raises:`), 100% parameter/return annotations, `>= 5%` explanatory `#` comments, lazy `logging` (`%s`/`%d`, zero f-strings in logger calls), and explicit `LucidiaError` chaining (`raise ... from err`, zero bare `except:` or silent `except Exception: pass`).
- **SSRF, Crawling & IPI Defense:** Enforce `https://` allowlist + private/loopback/link-local/metadata (`169.254.169.254`) IP rejection on initial requests AND redirects (`<= 3` hops), `5 MB` body cap, cached `robots.txt`, and `>= 1.0s` per-host rate limit. Zero brittle CSS selectors (order: RSS/Atom/Sitemap -> XHR/JSON-LD -> semantic HTML5 -> readability). Strip `<script>`/`<style>`/`<iframe>`/HTML comments/zero-width chars while preserving Unicode `NFC`; fence untrusted text in `<untrusted_source_content id="..." url="...">`; validate all LLM JSON with Pydantic v2 `ConfigDict(extra="forbid")`.
- **Batch Efficiency & Budget Guard:** Zero sequential HTTP `.get`/`.post` inside loops (use pooled `httpx.AsyncClient` + `asyncio.gather` + `asyncio.Semaphore(4)`). Commit SQLite WAL writes via single-transaction `executemany` (`O(1)` commits/run). Always close Playwright browsers in `try/finally`. Enforce `MonthlyBudgetGuard` (`USD 25` soft stop / `USD 30` hard cap) before paid LLM/TTS calls.
- **Multi-Lingual & HITL Boundaries:** Re-render natively per locale — never dub or AST/regex-rewrite scene code; externalize copy to `locales/<bcp47>.json`, `LocaleFontProfile` (LTR/RTL), and `PhoneticGlossary`. Preserve HITL Gate 1 & Gate 2 pauses and CC-BY-4.0 attribution.
- **Hermetic Testing:** Context A tests must cover `EC-01`–`EC-16` using stateful in-memory fakes (`src/adapters/fakes/fake_ports.py`), completing in `< 2s` with zero real sockets.
