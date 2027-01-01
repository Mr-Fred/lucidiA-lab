# lucidiA-lab — Dependency Policy

On-demand dependency reference derived from [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

- **Detected Runtime (`pyproject.toml` & `lucidia_remotion_kit/package.json`):** `pydantic`, `httpx`, `playwright`, `google-genai`; optional `studio` (`google-adk`), `media` (`av`, `manim`, `faster-whisper`, `piper-tts`), `chatterbox` (`chatterbox-tts`, `safetensors`, `huggingface_hub`); TypeScript (`remotion`, `react`).
- **Detected Dev:** `python 3.12`, `node 20`, `uv`, `pytest`, `ruff`, `mypy`, `harness-builder>=2.0.1` (`hb`).

## Encouraged

### Phase 1 Runtime (Context A — Discovery & Curation)
- **Python 3.12 Standard Library:** `asyncio`, `dataclasses`, `hashlib`, `json`, `logging`, `sqlite3` (WAL mode), `typing.Protocol`, `unicodedata`, `urllib.parse`, `ipaddress`, `urllib.robotparser`, `xml.etree.ElementTree`.
- **`pydantic` (v2):** Strict schema validation with `ConfigDict(extra="forbid")` for LLM JSON outputs and `SynthesisBrief` v1.
- **`httpx`:** Pooled `httpx.AsyncClient` paired with `asyncio.Semaphore(4)`, `HostRateLimiter`, and SSRF/redirect hooks (`src/adapters/http_batch_client.py`).
- **`playwright`:** Tier 3 XHR JSON interception and ARIA/landmark fallback only (route-blocking images/fonts/analytics, `<= 15s` timeout, mandatory `try/finally` close).
- **`google-genai`:** Batched Gemini Flash triage (`5–10` items/RPC) isolated behind `LlmPort`.
- **Lightweight HTML/Markdown extraction (adapters only):** Clean semantic HTML5 / readability parsing isolated in adapters (domain normalizer stays pure).

### Dev, Verification & Harness Tooling
- **`pytest`:** Hermetic unit and pipeline tests (`< 2s`, zero real sockets, stateful in-memory fakes).
- **`ruff`:** Linting (`ruff check .`) and formatting (`ruff format`).
- **`mypy`:** Strict static type checking (`mypy src`).
- **`uv` & `harness-builder` (`hb`):** Dependency management and harness checks (`hb check`, `hb visualize`, `hb sync`, `hb arch-check`, `hb wiki`, `hb verify`, `hb ship-report`, `hb mcp-serve`, `hb install-plugin`, `hb design-lint`, `hb plan`, `hb drift`, `hb doctor`).

### Phase 2 Runtime (Context B — Multi-Lingual Studio)
- **`manim` (Manim CE `v0.20+`):** Clean-room `lucidia_manim_kit` behind `RendererPort`.
- **`ffmpeg`:** Invoked strictly via `subprocess.run(..., shell=False)` for `tpad` overflow safety, H.264/AAC muxing, and `.srt` captions.
- **Google Cloud TTS (`Neural2` / `Chirp 3 HD`):** Multi-lingual audio behind `TtsPort`.
- **`faster-whisper` (local CPU):** Unicode round-trip audio hallucination QA behind `AudioQaPort`.
- *(Optional plug-in)* **Remotion (TypeScript):** Only for UI-heavy web demos behind `RendererPort`.

## Discouraged

- **Synchronous HTTP clients (`requests`, `urllib.request`):** Violate pooled async concurrency (`httpx.AsyncClient` + `asyncio.Semaphore(4)`).
- **Heavy scraping/browser frameworks (`scrapy`, `selenium`):** Unnecessary overhead vs. the 3-tier `httpx` + Playwright stack.
- **Managed infra in v1 (cloud DBs, Postgres/GCS, Redis, vector DBs, Kubernetes, paid scraping proxies):** Violates the locked `USD 0/mo` local-first infra constraint (keep storage/fetching behind Ports for future migration).
- **Over-mocking with `unittest.mock`:** Prefer stateful in-memory fakes in `src/adapters/fakes/fake_ports.py` that assert real call invariants (`batch_fetch_calls`, `db_commit_calls`, `llm_rpc_calls`).

## Banned

- **Unsafe execution / deserialization:** `pickle.load()`, `eval()`, `exec()`, `subprocess(..., shell=True)`.
- **I/O imports inside `src/curation/`:** Zero `httpx`, `requests`, `urllib.request`, `sqlite3`, `playwright`, `subprocess`, `google.genai`, `adapters`, or `ports`.
- **Unlicensed copied code:** Zero snippets or modules copied from external reference repositories (100% clean-room provenance).
- **Brittle CSS-selector scraping & AST/regex localization rewriting:** Forbidden by Sections 1, 3, and 5 of `docs/ARCHITECTURE.md`.
- **Hardcoded secrets / API keys:** Never commit credentials or tokens into source or config files.
