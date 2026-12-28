# lucidiA-lab — Product Brief

On-demand product context grounded in [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

## Mission
Clean-room, multi-lingual, AI-assisted technical explainer pipeline that curates evergreen CS/AI engineering sources, triages them for specific learner cohorts, and synthesizes native per-locale animated explainers (never dubbed) with human-in-the-loop quality gates.

## Core Surfaces & Non-Goals
- **Context A (Discovery & Curation):** Allowlisted 3-tier adaptive discovery (RSS/Sitemap -> static HTML/JSON-LD -> Playwright XHR/ARIA), IPI-fenced normalization, SQLite WAL storage, and `MonthlyBudgetGuard`-capped triage emitting immutable `SynthesisBrief` v1 handoffs.
- **Context B (Multi-Lingual Clean-Room Studio):** ADK 2.0 graph macro-orchestrator with HITL Gates 1/2, isolated vertical agent slices (`blueprint_architect`, `locale_translator`, `manim_coder`, `remotion_coder`, Zero-History `vision_critic`), native Manim CE (`lucidia_manim_kit/`) & Remotion (`lucidia_remotion_kit/`) rendering, multi-modal media enrichment, and EBU R128 FFmpeg mastering.
- **Non-Goals:** No dubbing or regex/AST copy rewriting across locales, no unlicensed code copying, no managed cloud DB/cluster infra in v1 (`USD 0/mo` local/Colab-first runtime, `USD 30` hard monthly API cap).
