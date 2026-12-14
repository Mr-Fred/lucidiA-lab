---
id: "0004"
title: "Phase 2 PR #6a: Pure Studio Core, Routing & Ports"
tier: full
status: draft
branch: feat/phase2-studio-core
owner: mr-fred
---

# 0004 — Phase 2 PR #6a: Pure Studio Core, Routing & Ports

## Context & Goals

Phase 1 locked Context A curation, hexagonal ports, adapters, and pipelines (`src/curation/`, `src/ports/`, `src/adapters/`, `src/application/`, `lucidia_tool.py`) culminating in immutable `SynthesisBrief` v1 handoffs. Phase 2 PR #6a establishes Context B's **Plane 1 (Pure Studio Core)** under `src/studio/` and **Plane 2 (Studio Ports & Stateful Fakes)** under `src/ports/studio_port.py` and `src/adapters/fakes/fake_studio_ports.py` before any ADK 2.0 orchestration graph (`src/studio/graph.py`) or concrete media adapters land in PR #6b+.

Goals for PR #6a:
- Implement 7 pure Studio modules (`exceptions.py`, `models.py`, `model_routing.py`, `locale_pack.py`, `static_guard.py`, `audio_qa.py`, `pixel_qa.py`) plus `__init__.py` using ONLY Python 3.12 stdlib, `pydantic>=2.7,<3.0`, and pure `src.curation.*` imports.
- Define 6 `@runtime_checkable` async `Protocol` interfaces and 3 transport DTOs in `src/ports/studio_port.py`, enforcing type-level Zero-History isolation on `VisionCriticPort.critique_contact_sheet`.
- Implement 6 stateful in-memory fakes with call-history logs and scripted failure/retry queues in `src/adapters/fakes/fake_studio_ports.py`.
- Cover `P2-EC-01`–`P2-EC-06`, `P2-EC-13`, AST purity, and Protocol compliance in `src/studio/test_studio_core.py`, and sync `docs/ARCHITECTURE.md` §5 and `.agents/PROJECT_STRUCTURE.md`.

Non-Goals:
- Zero modifications to `src/curation/` or `pyproject.toml`.
- No `src/studio/graph.py` (Plane 3 ADK 2.0 workflow is deferred to PR #6b).
- No concrete `manim`, `ffmpeg`, `faster-whisper`, `google-adk`, `google-genai`, `playwright`, or `httpx` Studio adapters.

## Architecture & Interfaces

```mermaid
flowchart LR
    BRIEF["SynthesisBrief v1"] --> LP["locale_pack.py & model_routing.py"]
    LP --> CORE["models.py / static_guard.py / audio_qa.py / pixel_qa.py"]
    CORE --> PORTS["src/ports/studio_port.py (6 Protocols)"]
    PORTS --> FAKES["src/adapters/fakes/fake_studio_ports.py (6 Fakes)"]
```

### Exceptions & Core Models (`src/studio/exceptions.py`, `src/studio/models.py`)

```python
class StudioError(LucidiaError): ...
class StaticGuardError(StudioError): ...
class AudioQaError(StudioError): ...
class PixelQaError(StudioError): ...
class ModelRoutingError(StudioError): ...
class RenderError(StudioError): ...

class VisualStyle(StrEnum): ...       # MANIM_TECHNICAL | CANVAS_THEATER | REMOTION_MOTION
class AspectProfile(StrEnum): ...     # LANDSCAPE_16X9 | PORTRAIT_9X16
class WordTiming(BaseModel): ...
class AlignmentTrack(BaseModel):
    def at_word(self, word: str, occurrence: int = 1) -> float: ...
class SceneBeatSpec(BaseModel): ...
class SceneBlueprint(BaseModel): ...
class VisualCritiqueVerdict(BaseModel): ...
class SceneArtifact(BaseModel): ...
```

### Model Routing & Locale Packs (`src/studio/model_routing.py`, `src/studio/locale_pack.py`)

```python
class NodeRole(StrEnum): ...
class ModelTier(StrEnum): ...
class ModelEndpointSpec(BaseModel): ...
class ModelRoutingProfile(BaseModel):
    def resolve(self, role: NodeRole, *, attempt: int = 1) -> ModelEndpointSpec: ...
def get_model_routing_profile(
    profile_id: str, *, overrides: Mapping[NodeRole, ModelEndpointSpec] | None = None
) -> ModelRoutingProfile: ...

class PhoneticEntry(BaseModel): ...
class LocalizedScriptPack(BaseModel): ...
def mask_preserved_terms(text: str, terms: Sequence[str]) -> tuple[str, dict[str, str]]: ...
def restore_preserved_terms(translated_text: str, token_map: Mapping[str, str]) -> str: ...
def render_hitl_gate2_review_markdown(
    pack: LocalizedScriptPack, blueprint: SceneBlueprint
) -> str: ...
```

### Static Guards, Audio QA & Pixel QA (`static_guard.py`, `audio_qa.py`, `pixel_qa.py`)

```python
def validate_manim_source(source: str) -> None: ...
def validate_js_scene_source(source: str) -> None: ...
def validate_scene_source(source: str, style: VisualStyle) -> None: ...

class AudioQaMetrics(BaseModel): ...
def tokenize_unicode_words(text: str) -> tuple[str, ...]: ...
def score_transcript_alignment(
    expected_text: str,
    transcribed_text: str,
    *,
    min_recall: float = 0.55,
    min_precision: float = 0.40,
    max_unknown_run: int = 3,
) -> AudioQaMetrics: ...

class BoundingBox(BaseModel):
    def iou(self, other: BoundingBox) -> float: ...
    def clips_margin(self, safe_margin: float) -> bool: ...
class FrameTelemetry(BaseModel): ...
class GateAReport(BaseModel): ...
def evaluate_gate_a(
    frames: Sequence[FrameTelemetry],
    *,
    scene_duration_seconds: float,
    alignment_duration_seconds: float,
    safe_margin: float = 0.04,
    max_duration_drift: float = 0.35,
    max_overlap_iou: float = 0.15,
) -> GateAReport: ...
```

### Studio Ports & Stateful Fakes (`src/ports/studio_port.py`, `src/adapters/fakes/fake_studio_ports.py`)

```python
@dataclass(frozen=True)
class TtsSynthesisResult:
    audio_path: str
    alignment: AlignmentTrack

@dataclass(frozen=True)
class AudioTranscriptionResult:
    locale: str
    transcript: str
    alignment: AlignmentTrack

@dataclass(frozen=True)
class RenderResult:
    artifact: SceneArtifact
    frame_telemetry: tuple[FrameTelemetry, ...]
    scene_duration_seconds: float

@runtime_checkable
class ScriptSynthesisPort(Protocol):
    async def synthesize_blueprint(
        self,
        brief: SynthesisBrief,
        visual_style: VisualStyle,
        aspect_profile: AspectProfile,
        endpoint: ModelEndpointSpec,
    ) -> SceneBlueprint: ...
    async def localize_script(
        self,
        brief: SynthesisBrief,
        blueprint: SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
    ) -> LocalizedScriptPack: ...

@runtime_checkable
class TtsPort(Protocol):
    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult: ...

@runtime_checkable
class AudioTranscriptionPort(Protocol):
    async def transcribe_audio(
        self, audio_path: str, locale: str
    ) -> AudioTranscriptionResult: ...

@runtime_checkable
class SceneCoderPort(Protocol):
    async def generate_scene_code(
        self,
        blueprint: SceneBlueprint,
        script_pack: LocalizedScriptPack,
        alignment: AlignmentTrack,
        endpoint: ModelEndpointSpec,
        *,
        prior_source: str | None = None,
        repair_feedback: Sequence[str] = (),
    ) -> str: ...

@runtime_checkable
class RendererPort(Protocol):
    async def render_scene(
        self,
        source_code: str,
        blueprint: SceneBlueprint,
        script_pack: LocalizedScriptPack,
        alignment: AlignmentTrack,
        audio_path: str,
        *,
        output_dir: str | None = None,
    ) -> RenderResult: ...

@runtime_checkable
class VisionCriticPort(Protocol):
    async def critique_contact_sheet(
        self,
        contact_sheet_path: str,
        blueprint: SceneBlueprint,
        font_profile: LocaleFontProfile,
        endpoint: ModelEndpointSpec,
    ) -> VisualCritiqueVerdict: ...
```

Stateful fakes (`FakeScriptSynthesisPort`, `FakeTtsPort`, `FakeAudioTranscriptionPort`, `FakeSceneCoderPort`, `FakeRendererPort`, `FakeVisionCriticPort`) and frozen call records (`ScriptSynthesisCall`, `TtsCall`, `AudioTranscriptionCall`, `SceneCoderCall`, `RendererCall`, `VisionCriticCall`) provide deterministic defaults, call telemetry, and FIFO outcome/exception queues.

Key invariants:
- All Studio Pydantic models enforce `ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)` and `StrictFloat`.
- `ModelRoutingProfile.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3)` escalates to `SCENE_CODER_ESCALATION`; `hybrid_ultra_v1` routes Gate B (`gemini/gemini-3.8-flash`) cross-family from initial scene coding (`ollama/gemma4:26b`).
- `mask_preserved_terms` protects compound terms longest-first with `X1000X`+ placeholders; `restore_preserved_terms` fails closed (`SchemaValidationError`) on missing or stray tokens.
- `validate_manim_source` and `validate_js_scene_source` enforce strict import/API sandboxing (`StaticGuardError`).
- `tokenize_unicode_words` preserves NFC `L`/`M`/`N` characters across French diacritics, Arabic, and Ethiopic scripts; `evaluate_gate_a` checks clipping, blank/frozen frames, bbox IoU, and duration drift.
- `VisionCriticPort.critique_contact_sheet` strictly accepts 4 parameters, enforcing Zero-History critic isolation.

## Alternatives Considered

- **Duplicating BCP-47/font policy in `src/studio/`:** Rejected to prevent locale drift; `locale_pack.py` and `models.py` directly reuse `src.curation.locale_policy` and `normalize_unicode_nfc`.
- **Adding ADK 2.0 `graph.py` inside PR #6a:** Rejected to keep domain contracts, routing, and Protocol ports independently verifiable before orchestration wiring in PR #6b.
- **Using `PIL`/`cv2` inside `pixel_qa.py`:** Rejected to keep Plane 1 `deps = []` pure; Gate A evaluates normalized `FrameTelemetry` produced by `RendererPort`.
- **Passing repair history to `VisionCriticPort`:** Rejected to prevent author confirmation bias during Gate B inspection.

## PR Sizing Matrix

| Slice | Layer | Files / Scope | Verification Command | Est. LOC |
| --- | --- | --- | --- | --- |
| Step 1: Pure Studio Core | Studio Core | `src/studio/__init__.py`, `exceptions.py`, `models.py`, `model_routing.py`, `locale_pack.py`, `static_guard.py`, `audio_qa.py`, `pixel_qa.py` | `mypy src/studio` | ~1,300 |
| Step 2: Ports & Fakes | Ports & Fakes | `src/ports/studio_port.py`, `src/adapters/fakes/fake_studio_ports.py` | `mypy src/ports/studio_port.py src/adapters/fakes/fake_studio_ports.py` | ~550 |
| Step 3: Docs & Tests | Docs & Tests | `docs/ARCHITECTURE.md`, `docs/designs/0004-phase2-studio-core.md`, `.agents/PROJECT_STRUCTURE.md`, `src/studio/test_studio_core.py` | `pytest -q && ruff check . && mypy src lucidia_tool.py` | ~750 |

## Verification Plan

- **Hermetic Suite (`0` sockets, `asyncio.run` only):** `pytest -q` executing `P2-EC-01`–`P2-EC-06`, `P2-EC-13`, AST purity across `src/studio/` & `src/ports/studio_port.py`, Protocol compliance, Zero-History signature assertions, and scripted fake queues.
- **Static & Type Gates:** `ruff check .`, `ruff format --check .`, and `mypy src lucidia_tool.py` (`strict = true`).
- **Compliance & Firewall:** CI grep (`pickle\.load`, `shell=True`, `\beval\(`, `\bexec\(`), `<= 350` logical LOC per non-test module, `>= 5%` `#` comment density, Google docstrings, `wc -w docs/designs/0004-phase2-studio-core.md <= 1800`, empty diff on `src/curation/` and `pyproject.toml`, and absent `src/studio/graph.py`.

## Risks, Security & Rollback

- **AST Sandbox Escapes (`P2-EC-01`):** `ast.walk` blocks relative imports, NumPy file-I/O/FFI submodules, forbidden builtins, `ast.MatchClass` keyword attribute extraction, and dunder frame gadgets.
- **JS/CSS Injection (`P2-EC-02`):** Anchored regexes reject Node I/O, `process.env`, browser network APIs, dynamic evaluation/`import(`, and external `<script>`/`@import` URLs without embedding banned CI strings in non-test Python code.
- **Placeholder Tampering (`P2-EC-03`):** `restore_preserved_terms` fails closed on missing, corrupted, or hallucinated `X\d{4,}X` tokens.
- **Rollback:** All changes live on `feat/phase2-studio-core`; reverting the PR leaves `src/curation/`, `pyproject.toml`, and Phase 1 pipelines untouched.

## Acceptance Rubric

| ID | Scope | Description | Verification Command |
| --- | --- | --- | --- |
| `P2-EC-01` | Manim Guard | Allowlist imports + reject dangerous calls/dunders/NumPy I/O | `pytest -q -k p2_ec01` |
| `P2-EC-02` | JS Guard | Reject Node/network/dynamic eval/external URLs + dispatch | `pytest -q -k p2_ec02` |
| `P2-EC-03` | Locale Pack | `X1000X` masking, fail-closed restore, typography, Gate 2 Markdown | `pytest -q -k p2_ec03` |
| `P2-EC-04` | Audio QA | Unicode NFC `L`/`M`/`N` tokenizer (French/Arabic/Ethiopic) & thresholds | `pytest -q -k p2_ec04` |
| `P2-EC-05` | Models | Monotonic `AlignmentTrack.at_word()` & strict Pydantic validation | `pytest -q -k p2_ec05` |
| `P2-EC-06` | Pixel QA | Gate A checks + `VisualCritiqueVerdict` strict bounds | `pytest -q -k p2_ec06` |
| `P2-EC-13` | Routing | 3 presets, Attempt-3 escalation, cross-family hybrid Gate B | `pytest -q -k p2_ec13` |
| `P2-G1` | Purity & Ports | AST purity (`0` SDK/I/O), no `graph.py`, 6 fake Protocols, 4-arg critic | `pytest -q src/studio/test_studio_core.py` |
| `CI` | Repo Gates | Full `pytest`, `ruff check`, `ruff format --check`, `mypy --strict`, CI grep | `pytest -q && ruff check . && mypy src lucidia_tool.py` |
