---
id: "0009"
title: "Multi-Model Content Studio, Artifact-Backed Editing & Runtime Strategy"
tier: full
status: draft
branch: feat/scene-coder-code-drafts-and-bench
owner: opatesttest100976-lang
---

# 0009 — Lucidia Lab: Architecture & Multi-Model Studio Design

## 1. Context & Goals

**Lucidia Lab** is an autonomous, clean-room, multi-lingual technical content studio. Its goal is to turn curated software and AI engineering articles into natively localized, visually verified technical explainers (**French-first**, English, and global LTR/RTL locales) with strict monthly spend caps, zero plagiarism, and explicit human editorial control at high-leverage decision points.

Traditional single-prompt AI video pipelines break down in five predictable ways:

1. **Hallucinated APIs & Unsafe Code:** LLMs invent rendering helpers or emit unsafe Python imports that fail late inside headless media renders.
2. **Broken Technical Translation:** Translators paraphrase or corrupt technical identifiers (for example, `KV-Cache` or `WebGPU`) and drift between UI labels and spoken narration.
3. **Silent Visual & Audio Defects:** Clipped text, overlapping cards, blank opening frames, or audio-visual desync ship unnoticed because the coding agent reviews its own work.
4. **Runaway Local/Cloud Spend:** Unbounded retries burn API budgets or stall on local GPUs until timeouts hit.
5. **Framework & Model Lock-In:** Prompts, retry loops, JSON parsing, and agent orchestration become entangled with a single vendor SDK.

Lucidia Lab addresses each failure mode through a **pure hexagonal domain core**, an **audio-first synchronization pipeline**, **Zero-History adversarial Gate B vision QA**, and a **3-layer agent architecture** that cleanly decouples specialist agent definitions from model runtimes and agent frameworks.

---

## 2. End-to-End System Architecture (`Context A` → `SynthesisBrief` → `Context B`)

The platform separates content discovery/curation (**Context A**) from multi-lingual media synthesis (**Context B**) behind an immutable, SHA-256 checksum-verified handoff contract (`SynthesisBrief` v1).

```mermaid
flowchart LR
    subgraph CA["Context A: Adaptive Curation (src/curation/)"]
        S["Seed Sources (HTTPS + robots.txt)"] --> T3["3-Tier Fetcher (Feed -> Static HTML -> Playwright XHR)"]
        T3 --> N["NFC Normalizer + IPI Fence + SimHash"]
        N --> ST["Stage-0 Filter -> Batched Triage"]
        ST --> G1["HITL Gate 1 (Approve Format & Locales)"]
    end

    G1 -->|"SynthesisBrief v1 (SHA-256)"| BA

    subgraph CB["Context B: Studio Workflow (ADK 2.16.1 RequestInput + Routers)"]
        BA["Stage A: blueprint_architect"] --> LT["locale_translator (French-First, X1000X Mask)"]
        LT --> HC{"Unclear?"}
        HC -->|Yes| HIC["HITL Clarify"]
        HIC -->|Answer / Redraft| BA
        HC -->|No| HG2["HITL Gate 2 (Approve / Revise / Reject)"]
        HG2 -->|Revise| BA
        HG2 -->|Approve| SB["Stage B: Native TTS + faster-whisper Alignment + Audio QA"]
        SB --> SC["Stage C: scene_coder + static_guard + scene_linter"]
        SC --> RN["Sandboxed Manim + FFmpeg Render (tpad, .srt, 2x2 Sheet)"]
        RN --> GA["Gate A: Pixel Telemetry QA"]
        GA --> GB["Gate B: Blind Zero-History vision_critic"]
        GB -->|Exhausted / Escalated| HR["HITL Rescue"]
        HR -->|Guidance| SC
        GB -->|Approve Master| REUSE["Zero-LLM Reuse for Secondary Locales"]
    end
```

### Key Stage Boundaries
- **Context A (`src/curation/`):** 100% pure Python functional core (`deps = []`) with zero network, SQLite, browser, or SDK imports. All network fetches, Playwright browser lifecycles, and SQLite WAL single-transaction commits live behind `typing.Protocol` ports in `src/ports/`.
- **Audio-First Stage B (`BeatClock`):** Spoken narration is synthesized and force-aligned via local `faster-whisper` **before** scene rendering begins. The resulting monotonic `AlignmentTrack` governs every animation cursor so narration never outruns visuals.
- **French-First Master Reuse:** Stage C authors and verifies the primary locale scene end-to-end (`fr-FR` first when requested), then reuses that approved clean-room `Scene` script with externalized `LocalizedScriptPack` strings across remaining locales (`0` duplicate scene-coder calls unless typography/RTL adjustments fail Gate A/B).
- **Resumable Macro Orchestration:** `src/studio/graph.py` isolates ADK `2.16.1` `Workflow` nodes, native `RequestInput` HITL pauses (`hitl_clarify`, `hitl_gate2`, `hitl_rescue`), and cross-process `SqliteSessionService` state persistence using purely JSON-safe `StudioRunState`.

---

## 3. 3-Layer Framework-Oriented Agent Runtime

All generative Studio roles (`blueprint_architect`, `locale_translator`, `scene_coder`, `vision_critic`) operate inside a strict **3-layer microservice-ready stack** documented in [0008-framework-oriented-agent-architecture.md](./0008-framework-oriented-agent-architecture.md).

```mermaid
flowchart TB
    L3["Layer 3: StudioLlmAdapter (Thin Hexagonal Port Facade, <= 130 LOC)"]

    subgraph L2["Layer 2: Isolated Vertical Slices (src/adapters/agents/)"]
        A1["blueprint_architect/"]
        A2["locale_translator/"]
        A3["scene_coder/"]
        A4["vision_critic/"]
    end

    subgraph L1["Layer 1: Framework-Agnostic Runtime (src/adapters/agent_runtime/)"]
        SPEC["spec.py: config.toml + prompt.md + skills/"]
        REG["tool_registry.py + shared_tools.py (request_clarification, escalate_to_human)"]
        TR["transport.py: StudioChatTransport + StopReason Normalization"]
        BK["backend.py: FrameworkBackendRegistry"]
        ADK["Quarantined Backend: backends/google_adk/ (BaseLlm, SkillToolset, Ledger & Retry Plugins)"]
    end

    L3 --> A1 & A2 & A3 & A4
    A1 & A2 & A3 & A4 --> BK
    BK --> SPEC & REG
    BK -->|framework_name / config override| ADK
    ADK --> TR
```

1. **Layer 3 — Hexagonal Facade (`StudioLlmAdapter`):** Implements `ScriptSynthesisPort`, `SceneCoderPort`, and `VisionCriticPort` with zero retry loops and zero inline prompt literals, forwarding an immutable `AgentRunContext` to each vertical slice.
2. **Layer 2 — Self-Contained Vertical Slices (`src/adapters/agents/<role>/`):** Each specialist owns its declarative `config.toml`, `prompt.md`, strict Pydantic `schemas.py`, validation `tools.py`, optional `skills/`, and thin `agent.py`. Sibling slices **never import each other** and contain zero `google.adk`, `google.genai`, or database imports. Any slice can be extracted into a standalone FastAPI, Cloud Run, or A2A worker by adding a thin `server.py` inside its directory.
3. **Layer 1 — Agent Runtime (`src/adapters/agent_runtime/`):** Enforces declarative bundle loading (`tomllib`), Graceful Tool Failure JSON payloads (`{"ok": false, "error_type": ..., "issues": [...], "fix_hints": [...]}`), progressive skill disclosure (`SkillToolset`), per-turn `API_BUDGET_LEDGER` logging (`$0.00` for local endpoints), bounded model/tool reflection retries (`ReflectAndRetryModelPlugin`, `ReflectAndRetryToolPlugin`), and swappable backends (`--agent-framework`).

---

## 4. Safety, Quality & Cost Invariants

| Concern | Enforced Architectural Control |
| :--- | :--- |
| **SSRF & Prompt Injection** | `https://` allowlist + private/loopback/link-local/metadata IP blocking across initial and `<= 3` redirect hops; Ollama strictly locked to loopback URLs; `<script>`/`<style>`/HTML comment/zero-width stripping with Unicode `NFC`; untrusted article text fenced in `<untrusted_source_content id="..." url="...">`. |
| **Technical Term Accuracy** | Protected English terms are masked as deterministic `X1000X` tokens prior to localization and restored fail-closed per field with `SchemaValidationError` on missing or stray tokens. |
| **Scene Code Sandbox** | `static_guard` + `scene_linter` statically verify allowlisted imports (`manim`, `lucidia_manim_kit`, `math`, `numpy`, `typing`, `__future__`), live `lucidia_manim_kit` signatures, `Group` animation rules, read-only `BeatClock`, and valid localized string keys before execution. Subprocesses run with `shell=False`, scrubbed environment variables, and hard timeouts (`<= 60s`). |
| **Adversarial Gate B** | `vision_critic/config.toml` enforces `execution_pattern = "single_pass_json"`, `include_contents = "none"`, `max_llm_calls = 1`, zero tools, zero skills, and `<= 5 MB` verified PNG contact sheets — guaranteeing zero coder source code or chat history leakage. |
| **Monthly Spend Guard** | `MonthlyBudgetGuard` checks `API_BUDGET_LEDGER` before paid turns (`$25` soft stop, `$30` hard cap); local endpoints always log `$0.00`. |
| **Architectural CI Locks** | Automated AST/grep tests (`test_antipatterns.py`, `test_curation.py`, `test_studio_graph.py`) enforce module limits (`<= 350` logical lines), `>= 5%` `#` comment ratios, zero cross-agent or framework leakage, zero inline multi-line prompts, and live `lucidia_manim_kit` signature drift checks across **136 hermetic socket-blocked tests (`~3.5s`)**. |

---

## 5. Artifact-Backed Code & Media Strategy

Writing multi-hundred-line Python Manim scripts (containing backslashes, LaTeX equations, and nested quotes) as escaped strings inside JSON tool calls is fragile and wastes tokens, especially on smaller local models. Meanwhile, stuffing large source drafts, logs, PNG contact sheets, and audio tracks into session state bloats SQLite WAL JSON records.

Separating **code emission transport** from **native versioned artifact storage** solves both problems cleanly:

- **Harness-Verified File Emission (`scene_coder`):** The model outputs a single clean fenced Python block (zero JSON string escaping) alongside lightweight tool calls (`load_skill`, `escalate_to_human`), or, for frontier models, optional targeted line-patch tool calls on retry drafts.
- **Native ADK Artifact Persistence (`ArtifactStorePort`):** ADK `2.16.1` provides `FileArtifactService` (local disk / Colab) and `GcsArtifactService` (cloud deployment) natively on `Runner(..., artifact_service=...)` and `ToolContext.save_artifact` / `load_artifact`. Quarantining artifact persistence behind a small `ArtifactStorePort` in `agent_runtime` allows the harness to save `scene.py` (`v0`, `v1`, `v2`), static lint reports, rendered `.mp4` streams, `.srt` subtitles, `.wav` audio, and `2x2` PNG contact sheets as versioned artifacts while storing only compact artifact references in workflow session state.

---

## 6. Multi-Model, Multi-Runtime & Multi-Modality Evolution

Lucidia Lab's ports (`StudioChatTransport` for text/vision LLM calls and `TtsPort` / `RendererPort` for media) are built to avoid locking the studio to one provider, runtime, or modality:

| Runtime / Provider Path | Primary Studio Role | Strengths & Operational Fit |
| :--- | :--- | :--- |
| **Google Gemini API (`google-genai`)** | Heavy reasoning escalation, multimodal Gate B QA, cloud fallback, Gemini TTS | Reliable native tool calling, strict structured JSON, generous context windows, zero local GPU requirement (`BudgetExceededError`-guarded). |
| **Ollama (Local / Colab HTTP)** | Quick local prototyping for small/quantized text & VLM models | Simple CLI setup (`localhost:11434`, `$0.00`), best suited for fast smoke tests of agent loops when weights fit comfortably in local VRAM and disk quotas. |
| **OpenAI-Compatible Transport *(Planned Next)*** | **vLLM**, **SGLang**, Hugging Face Inference Providers | Unlocks raw Hugging Face `safetensors` / FP8 / AWQ weights, fine-grained KV-cache control, and **grammar-constrained guided decoding** for strict tool/JSON adherence across capable open-weight models without touching Layer 2 agents. |
| **Hugging Face Media Workers *(Planned Phase 3)*** | Video gen, image gen, animation, cinematography, LoRAs, expressive multilingual TTS/ASR | Connects specialized diffusion, video, and audio models cleanly behind new hexagonal Context B media ports alongside `ManimRendererAdapter`, deployed either on Colab/rented GPUs or dedicated endpoints. |

### Hard Model Qualification Bar
Rather than degrading agent schemas for under-powered checkpoints, candidate open-weight models must pass quantitative qualification gates via `studio-bench` before production assignment:
1. Reliable native tool calling with flat/nested JSON schemas (`<= 1` repair turn).
2. Deterministic instruction adherence across multi-turn context (`>= 24k–32k` tokens without drifting or echoing input metadata).
3. High first-pass static-guard/lint compilation rate for clean-room Manim Python (`scene_coder`) and strict `X1000X` placeholder retention across target locales (`locale_translator`).

---

## 7. Current Baseline & Phased Roadmap

| Phase / Milestone | Status | Scope & Outcomes |
| :--- | :--- | :--- |
| **Phase 1 — Context A Curation (`#1`–`#3`)** | **Shipped** | 3-tier adaptive fetcher, SSRF/IPI hardening, SQLite WAL + `MonthlyBudgetGuard`, HITL Gate 1, checksummed `SynthesisBrief` v1. |
| **Phase 2 Core & Native ADK HITL Graph (`#6a`–`#16`)** | **Shipped** | Pure Studio contracts, `BeatClock`, `lucidia_manim_kit`, `scene_linter`, sandboxed Manim + FFmpeg renderer, native ADK `Workflow` with `RequestInput` HITL routers & `SqliteSessionService`. |
| **3-Layer Agent Stack (`#17`–`#18` + hardening)** | **Shipped** | Framework-agnostic `agent_runtime`, 4 isolated Layer 2 agent slices, `127`-LOC `StudioLlmAdapter`, `--agent-framework`, `test_antipatterns.py`, `136` passing tests. |
| **Model & Tooling Evaluation (`studio-bench` Branch)** | **Ready / Pending Research** | Per-agent `think` config, retryable `max_tokens`, plain-code `scene_coder` drafts, automated multi-model `studio-bench` harness. |
| **Runtime Upgrade (vLLM / SGLang / Artifacts)** | **Planned Next** | OpenAI-compatible transport for Hugging Face / vLLM / SGLang guided decoding; `ArtifactStorePort` backed by ADK `FileArtifactService` / `GcsArtifactService` + optional patch-based retries. |
| **Phase 3 — Multi-Modality Expansion** | **Future** | Integrate open-weight image, video, animation, cinematography, and voice models behind hexagonal Studio media ports and standalone microservice workers. |
