# lucidiA-lab Documentation

- [System Architecture & Phase 1 Engineering Spec](ARCHITECTURE.md) — Locked v1 constraints, Context A/B bounded contexts, 3-tier scraping matrix, SQLite WAL schema, repository standards, and `EC-01`–`EC-16` test matrix.
- [Animation Quality Diagnostic Guide](ANIMATION_QUALITY_GUIDE.md) — Beginner-friendly summary of the 9-repo research, `demo-7.mp4` audit, P0–P2 roadmap, open-weight thinking-timeout tips, and Manim vs. Remotion guidance.
- [Phase 2B Publishing-Quality Roadmap (Design 0010)](designs/0010-phase2b-publishing-quality-roadmap.md) — Tier 3 spec covering PR #26–#28 integrity/QA closure, Kokoro-82M + FFmpeg broadcast audio, two-pass `1080p60` promotion, `CameraStage` motion kit, and locked GPU-tier/safety guardrails.
- [Phase 3 Track A — Remotion Motion Graphics Engine (Design 0011)](designs/0011-phase3-remotion-motion-engine.md) — Tier 3 spec for `VisualStyle.REMOTION_MOTION`, hardened JS/TS static guard, pure `remotion_linter.py`, clean-room `lucidia_remotion_kit/`, shared FFmpeg finalizer, and isolated `remotion_coder` slice.
- [Phase 3 Track B — Multi-Modal Visual, Video & SFX Workers (Design 0012)](designs/0012-phase3-multimodal-media-workers.md) — Tier 3 spec for opt-in hexagonal media worker ports (`VisualAssetPort`, `VideoGeneratorPort`, `SfxGeneratorPort`), GPU-tier worker profiles, article-scoped deterministic seeds, and FFmpeg overlay compositing.
- [Design Specifications](designs/README.md)
- [Execution Plans & Scorecards](plans/README.md)
- [Architecture Decision Records](adr/README.md)
