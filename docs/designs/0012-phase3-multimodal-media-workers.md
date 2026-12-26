---
id: "0012"
title: "Phase 3 Track B — Multi-Modal Visual, Video & SFX Workers"
tier: full
status: implemented
branch: feat/studio-multimodal-enrichment-pipeline
owner: opatesttest100976-lang
---

# 0012 — Phase 3 Track B: Multi-Modal Visual, Video & SFX Workers

## 1. Context & Goals

Lucidia Lab renders crisp, text-accurate graphics via `manim_coder` (`VisualStyle.MANIM_TECHNICAL`) and `remotion_coder` (`VisualStyle.REMOTION_MOTION`). Code-drawn diagrams cannot produce rich editorial hero artwork, atmospheric animated B-roll, or tactile transition sound effects.

**Track B** adds opt-in multi-modal enrichment behind pure hexagonal ports and FFmpeg compositing:
1. **Air-Gapped Coder Sandboxes:** `manim_coder` and `remotion_coder` never call diffusion workers or embed remote media (`static_guard` remains untouched).
2. **4-Agent-Per-Run Cap Preserved:** `StudioMediaEnricher` is deterministic pure Python coordinating diffusion worker ports and FFmpeg — no 5th LLM agent is introduced.
3. **Engine-Agnostic Compositing:** Because keyframes, muted B-roll clips, and SFX are composited post-render via FFmpeg using existing `BeatSpan` timestamps, **both** Manim and Remotion scenes benefit identically.
4. **Zero Extra Cost on Code Retries & Secondary Locales:** Text-free visual/audio assets are generated once per approved master beat and reused across code repair retries and secondary locales (`fr-FR` → `en-US`, `ar-MA`, etc.).
5. **Track C (Media RAG) Ready:** Every generated asset records a SHA-256 digest and persists into `ArtifactStorePort` under `media/keyframe_<beat>.png`, `media/broll_<beat>.mp4`, and `media/sfx_<beat>.wav`.

---

## 2. Architecture & 3-PR Atomic Plan

```mermaid
flowchart LR
    SA["Stage A: Blueprint + Locale\n(defines beat.visual_intent)"] --> SB["Stage B: TTS + Alignment\n(BeatSpan start/end)"]
    SB --> SC["Stage C: manim_coder OR remotion_coder\n(base MP4, text-accurate)"]
    SC --> ENR["Opt-in StudioMediaEnricher\n(pure Python coordinator, PR B3)"]
    ENR --> WP["Worker Ports (PR B1 / HTTP PR B2)\nVisualAsset / VideoGenerator / SfxGenerator"]
    WP --> ART["ArtifactStorePort\n(media/* + SHA-256)"]
    WP --> COMP["FFmpeg B-Roll Compositor\n+ AudioPostProdConfig.sfx_events (PR B2)"]
    COMP --> QA["Gate A Pixel QA\n+ Gate B Zero-History vision_critic"]
    QA --> OUT["Final 1080p60 MP4"]
```

| PR | Branch | Scope |
| :--- | :--- | :--- |
| **PR B1** | `feat/multimodal-media-worker-ports` | This design spec (`0012`), pure `src/ports/media_worker_profiles.py` & `src/ports/media_worker_port.py` (`VisualAssetPort`, `VideoGeneratorPort`, `SfxGeneratorPort`, frozen validated DTOs, `derive_media_seed`), hermetic fakes (`src/adapters/fakes/fake_media_worker_ports.py`), and purity/contract tests (`src/ports/test_media_worker_port.py`). |
| **PR B2** | `feat/multimodal-http-workers-and-compositor` | SSRF- & `MonthlyBudgetGuard`-guarded HTTP worker adapters (`src/adapters/media_worker_http_adapter.py` with magic-byte validation and `API_BUDGET_LEDGER` logging) + sandboxed `shell=False` FFmpeg overlay compositor (`src/adapters/ffmpeg_broll_compositor.py` for PiP/cutaway/backdrop keyframes & muted B-roll timed to `BeatSpan`, plus SFX wiring into `AudioPostProdConfig.sfx_events`). |
| **PR B3** | `feat/studio-multimodal-enrichment-pipeline` | Opt-in `StudioMediaEnricher` pipeline, optional Stage A `media_cue` art-direction hint on `SceneBeatSpec`, `--media-worker-profile` / `--enable-broll` / `--enable-sfx` CLI flags, Colab L4 worker bootstrap helper, and end-to-end hermetic dry-run tests (`16:9` & `9:16`). |

---

## 3. Contextuality, Freshness & Prompt Strategy

1. **Prompt Derivation (Approved Option 1):**
   - In PR B1/B2, `StudioMediaEnricher` derives clean prompts deterministically from existing `beat.visual_intent`, palette mood (`EDITORIAL_LIGHT` warm paper vs `STUDIO_DARK` deep slate), and target aspect (`16:9` vs `9:16`) — zero changes to `SceneBlueprint`.
   - In PR B3, `blueprint_architect` may optionally attach a structured `media_cue` when B-roll/keyframes are enabled, giving Stage A direct art-direction control with zero extra LLM calls.
2. **Text-Free Visuals (`DEFAULT_NEGATIVE_PROMPT`):**
   - All visual/video requests append negative constraints (`text, letters, typography, watermark, logo, UI labels, caption, blurry, lowres`) so crisp localized text stays strictly owned by `manim_coder` / `remotion_coder`.
3. **Article-Scoped Deterministic Seeds (`derive_media_seed`):**
   - Seeds are derived from `SHA-256(f"{brief_id}|{scene_id}|{beat_id}|{variant}")` clamped to 31-bit non-negative integers.
   - Re-rendering the same video or switching locales reproduces identical imagery, while every new article yields fresh compositions.
4. **Track C Freshness Metadata Hooks:**
   - Every persisted asset carries its `sha256`, `model_name`, `seed`, and `beat_id`, allowing Track C (Media RAG) to reuse neutral SFX/icons freely while enforcing cooldowns on hero illustrations and B-roll.

---

## 4. GPU-Tier Worker Profiles & Security/Budget Invariants

| Profile ID | Max VRAM | Image Worker | Video B-Roll Worker | SFX Worker | Cost / Endpoint |
| :--- | :---: | :--- | :--- | :--- | :--- |
| `local_t4_v2` | 16 GB | `Tongyi-MAI/Z-Image-Turbo` | `Wan-AI/Wan2.2-TI2V-5B-Diffusers` | `hkchengrex/MMAudio-small-16k` | `$0.00` (`http://127.0.0.1:8090`) |
| `local_l4_v2` | 24 GB | `black-forest-labs/FLUX.2-klein-4B` | `Wan-AI/Wan2.2-TI2V-5B-Diffusers` | `hkchengrex/MMAudio-medium-44k` | `$0.00` (`http://127.0.0.1:8090`) |
| `local_a100_v2` | 40 GB | `black-forest-labs/FLUX.2-klein-4B` | `Lightricks/LTX-2.5` | `hkchengrex/MMAudio-large-44k` | `$0.00` (`http://127.0.0.1:8090`) |
| `hf_inference_v1` | 0 GB local | `black-forest-labs/FLUX.2-klein-4B` | `Wan-AI/Wan2.2-TI2V-5B-Diffusers` | `hkchengrex/MMAudio-medium-44k` | Paid (`https://router.huggingface.co/hf-inference/models`) |

### Enforced Guardrails
- **Hexagonal Purity:** `src/ports/media_worker_profiles.py` and `src/ports/media_worker_port.py` import only Python stdlib, `src.studio.models`, and `src.studio.exceptions` — zero `torch`, `diffusers`, `httpx`, or adapter imports.
- **SSRF & Download Caps (PR B2):** Allow only loopback HTTP (`127.0.0.1`/`::1`) or public `https://`, reject private/link-local/metadata (`169.254.169.254`) IPs across redirects (`<= 3` hops), enforce `50 MB` default response cap, and validate binary magic bytes (PNG/JPEG/WebP, MP4 `ftyp`, WAV `RIFF`/`WAVE`).
- **Budget Guard (PR B2):** Non-local calls (`zero_cost_local=False`) must pass `MonthlyBudgetGuard` (`$25` soft stop / `$30` hard cap) and record spend rows in `API_BUDGET_LEDGER`; local workers log `$0.00`.
- **Subprocess Containment (PR B2):** FFmpeg compositing runs with `shell=False`, scrubbed environment, `work_dir` containment, and `<= 60s` timeout.

### Model Weights Licensing
- **Apache 2.0:** `Tongyi-MAI/Z-Image-Turbo`, `black-forest-labs/FLUX.2-klein-4B`, and `Wan-AI/Wan2.2-TI2V-5B-Diffusers` are Apache 2.0 licensed.
- **Commercial Verification Required:** Confirm upstream model-weights licenses for `Lightricks/LTX-2.5` and `hkchengrex/MMAudio-*` prior to any commercial shipping.

---

## 5. Colab L4 Sidecar Quickstart

Start the loopback-only worker sidecar on the GPU runtime (`127.0.0.1:8090`, never bound to `0.0.0.0`):

```bash
python -m src.adapters.colab_media_worker_server --profile local_l4_v2 --port 8090
```

Then run an enriched Studio smoke check with opt-in flags (all default off so existing runs stay unchanged). The built-in diffusers sidecar loads image keyframes; B-roll video and SFX sidecar generators are pluggable or can be served via `--media-worker-profile hf_inference_v1`:

```bash
python lucidia_tool.py studio-smoke \
  --style REMOTION_MOTION \
  --profile local_l4_v2 \
  --enable-keyframes \
  --media-worker-profile local_l4_v2
```
