"""Lazy Studio CLI composition helpers (`src.adapters.studio_cli_runner`).

Keeps `lucidia_tool.py` lean (`<= 350` logical lines) and isolates Context B
adapter wiring while lazily importing `StudioGraphOrchestrator` and
`SqliteSessionService` so Context A commands remain free of `google-adk`.
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError

from src.adapters.agent_runtime import AgyCliUnavailableError, DefaultStudioChatTransport
from src.adapters.agent_runtime._agy_cli_chat import resolve_agy_bin
from src.adapters.budget_guard import MonthlyBudgetGuard
from src.adapters.chatterbox_tts_adapter import (
    is_chatterbox_runtime_available,
    resolve_tts_provider,
    validate_chatterbox_voice_ref_env,
)
from src.adapters.fakes.fake_studio_ports import (
    FakeArtifactStorePort,
    FakeAudioTranscriptionPort,
    FakeRendererPort,
    FakeSceneCoderPort,
    FakeScriptSynthesisPort,
    FakeTtsPort,
    FakeVisionCriticPort,
)
from src.adapters.ffmpeg_postprod import (
    VALID_MICRO_SFX_KINDS,
    AudioPostProdConfig,
    MicroSfxKind,
    VideoDeliveryConfig,
    synthesize_ambient_bgm_wav,
    synthesize_micro_sfx_wav,
)
from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
from src.adapters.manim_renderer_adapter import ManimRendererAdapter
from src.adapters.remotion_renderer_adapter import (
    RemotionRendererAdapter,
    StyleDispatchRendererAdapter,
    resolve_remotion_gl,
)
from src.adapters.sqlite_repository import SqliteRepository
from src.adapters.studio_audio_adapter import LocalFasterWhisperAdapter, StudioTtsAdapter
from src.adapters.studio_llm_adapter import StudioLlmAdapter
from src.adapters.studio_media_enricher import build_enriching_renderer_from_cli
from src.curation.content_models import ContentArchetype
from src.curation.exceptions import LucidiaError, SchemaValidationError
from src.curation.locale_policy import resolve_target_locales
from src.curation.synthesis_brief import (
    SynthesisBrief,
    compute_brief_sha256,
    verify_brief_integrity,
)
from src.ports.studio_port import ArtifactStorePort, AudioTranscriptionResult
from src.studio.exceptions import AudioQaError, StudioError
from src.studio.graph_state import (
    expected_narration,
    hitl_kind_for_interrupt,
    load_run_state,
)
from src.studio.model_routing import (
    ModelRoutingProfile,
    NodeRole,
    apply_tts_provider_override,
    get_model_routing_profile,
)
from src.studio.models import AlignmentTrack, AspectProfile, VisualStyle, WordTiming

_logger = logging.getLogger(__name__)


# Resolve `--profile auto` to $0.00 `hybrid_agy_v1` when `agy` exists else `local_ollama_gpu_v1`.
def resolve_studio_profile(requested: str | None, *, agy_available: bool | None = None) -> str:
    """Resolve Studio CLI `--profile` default (`auto`) or return explicit profile verbatim.

    Args:
        requested: Raw `--profile` CLI value (`"auto"`, blank, or explicit profile ID).
        agy_available: Optional bool override for hermetic testing (probes `resolve_agy_bin()`
            when `None`).

    Returns:
        Concrete `ModelRoutingProfile` identifier ready for `get_model_routing_profile()`.
    """
    cleaned = str(requested or "").strip()
    if not cleaned or cleaned.lower() == "auto":
        if agy_available is None:
            try:
                resolve_agy_bin()
                agy_ok = True
            except AgyCliUnavailableError:
                agy_ok = False
        else:
            agy_ok = agy_available
        resolved = "hybrid_agy_v1" if agy_ok else "local_ollama_gpu_v1"
        _logger.info("Studio --profile=auto resolved to %s", resolved)
        return resolved
    return cleaned


# Resolve CLI `--style` string (including `REMOTION_EDITORIAL` alias) to `VisualStyle`.
def resolve_visual_style(raw: str | None) -> VisualStyle:
    """Normalize `--style` CLI value into a canonical `VisualStyle` enum member.

    Args:
        raw: Raw `--style` CLI token (`REMOTION_MOTION`, `REMOTION_EDITORIAL`,
            `MANIM_TECHNICAL`, or `CANVAS_THEATER`).

    Returns:
        Matching canonical `VisualStyle` enum member.

    Raises:
        StudioError: If `raw` is blank or not a supported visual style name/alias.
    """
    cleaned = str(raw or "").strip().upper()
    # Accept REMOTION_EDITORIAL as a friendly CLI alias for canonical REMOTION_MOTION.
    if cleaned == "REMOTION_EDITORIAL":
        return VisualStyle.REMOTION_MOTION
    try:
        return VisualStyle[cleaned]
    except KeyError as err:
        valid = ", ".join([*(m.name for m in VisualStyle), "REMOTION_EDITORIAL"])
        raise StudioError(f"Unsupported --style value {raw!r}; expected one of: {valid}.") from err


# Normalize optional CLI `--aspect` flag into an `AspectProfile` override or `None` (`auto`).
def _resolve_aspect_profile(raw: str | None) -> AspectProfile | None:
    """Map CLI `--aspect` flag values to `AspectProfile` or `None` for auto-selection.

    Args:
        raw: Optional CLI flag string (`"auto"`, `"16:9"`, `"9:16"`, or enum name).

    Returns:
        Matching `AspectProfile`, or `None` when `"auto"` or blank.

    Raises:
        StudioError: If `raw` is not a recognized aspect override token.
    """
    cleaned = str(raw or "").strip().upper()
    if not cleaned or cleaned == "AUTO":
        return None
    mapping = {
        "16:9": AspectProfile.LANDSCAPE_16X9,
        "LANDSCAPE_16X9": AspectProfile.LANDSCAPE_16X9,
        "9:16": AspectProfile.PORTRAIT_9X16,
        "PORTRAIT_9X16": AspectProfile.PORTRAIT_9X16,
    }
    if cleaned not in mapping:
        raise StudioError(f"Unsupported --aspect value: {raw!r}")
    return mapping[cleaned]


# Return a deterministic billing-month clock callback when `--billing-month` is set.
def _fixed_month_fn(billing_month: str | None) -> Callable[[], str] | None:
    """Build an optional deterministic billing-month callback from `--billing-month`.

    Args:
        billing_month: Optional `YYYY-MM` CLI override.

    Returns:
        Zero-arg callable returning `billing_month`, or `None`.
    """
    if billing_month is None:
        return None
    fixed = str(billing_month)

    def _get() -> str:
        """Return the fixed CLI billing month override."""
        return fixed

    return _get


# Load and SHA-256-verify a Context A -> Context B SynthesisBrief JSON file.
def _load_verified_brief(brief_path: Path) -> SynthesisBrief:
    """Load a `SynthesisBrief` JSON artifact and verify its canonical SHA-256 hash.

    Args:
        brief_path: Path to the Context A `SynthesisBrief` JSON file.

    Returns:
        Checksum-verified immutable `SynthesisBrief`.

    Raises:
        LucidiaError: If the file cannot be read.
        SchemaValidationError: If JSON schema or SHA-256 verification fails.
    """
    try:
        raw = brief_path.read_text(encoding="utf-8")
    except OSError as err:
        raise LucidiaError(f"Failed reading brief {brief_path}: {err}") from err
    try:
        brief = SynthesisBrief.model_validate_json(raw)
    except ValidationError as err:
        raise SchemaValidationError(f"Invalid SynthesisBrief JSON in {brief_path}: {err}") from err
    # Reject tampered handoff artifacts fail-closed before Studio orchestration runs.
    if not verify_brief_integrity(brief):
        raise SchemaValidationError(f"Brief SHA-256 integrity check failed for {brief_path}.")
    return brief


# Open a local-disk ADK SqliteSessionService while keeping google-adk lazy.
def _open_session_service(session_db: str | Path) -> Any:
    """Instantiate ADK `SqliteSessionService` on local disk (never `/content/drive`).

    Args:
        session_db: Filesystem path to the ADK SQLite session database.

    Returns:
        Configured ADK `SqliteSessionService` instance.

    Raises:
        StudioError: If `session_db` targets `/content/drive` or `google-adk` is absent.
    """
    raw_path = Path(session_db)
    resolved = raw_path.resolve()
    # Reject Google Drive FUSE mounts to protect SQLite durability.
    if raw_path.as_posix().startswith("/content/drive") or resolved.as_posix().startswith(
        "/content/drive"
    ):
        raise StudioError("ADK session DB must live on local disk, never /content/drive.")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    try:
        from google.adk.sessions.sqlite_session_service import SqliteSessionService
    except ImportError as err:
        raise StudioError(
            "Studio commands require `google-adk`; install optional extra `.[studio]`."
        ) from err
    return SqliteSessionService(db_path=str(resolved))


# Open an ADK ArtifactStorePort lazily (local disk, memory://, or gs:// bucket).
def _open_artifact_store(artifacts_dir: str | Path) -> ArtifactStorePort:
    """Instantiate quarantined `AdkArtifactStoreAdapter` without top-level ADK imports.

    Args:
        artifacts_dir: Local directory path, `"memory://"`, or `"gs://<bucket>"`.

    Returns:
        Configured `ArtifactStorePort` instance.

    Raises:
        StudioError: If optional `.[studio]` extra is missing or location is invalid.
    """
    try:
        from src.adapters.agent_runtime.backends.google_adk.artifacts import (
            open_adk_artifact_store,
        )
    except ImportError as err:
        raise StudioError(
            "Studio commands require `google-adk`; install optional extra `.[studio]`."
        ) from err
    return open_adk_artifact_store(artifacts_dir)


# Build pre-aligned fake ASR responses when running Studio CLI in dry-run mode.
def _seed_dry_run_asr(state: Mapping[str, Any] | None) -> FakeAudioTranscriptionPort:
    """Seed `FakeAudioTranscriptionPort` with aligned narration text for `--dry-run-studio`.

    Args:
        state: Optional persisted ADK session state mapping supplying locale packs.

    Returns:
        Pre-seeded `FakeAudioTranscriptionPort` passing Stage B Audio QA cleanly.
    """
    if state is None:
        return FakeAudioTranscriptionPort()
    run = load_run_state(state)
    if run.blueprint is None:
        return FakeAudioTranscriptionPort()
    outcomes: list[AudioTranscriptionResult] = []
    # Match Stage B's exact expected narration order so dry-run Audio QA passes cleanly.
    for loc, pack in run.locale_packs.items():
        expected = expected_narration(run.blueprint, pack)
        tokens = [t for t in expected.split() if t] or ["lucidia"]
        words = tuple(
            WordTiming(word=tok, start=float(i) * 0.5, end=float(i + 1) * 0.5)
            for i, tok in enumerate(tokens)
        )
        track = AlignmentTrack(
            locale=loc, words=words, total_duration_seconds=max(1.0, float(len(words)) * 0.5)
        )
        outcomes.append(AudioTranscriptionResult(locale=loc, transcript=expected, alignment=track))
    return FakeAudioTranscriptionPort(outcomes=outcomes)


# Synthesize default warm stereo ambient bed and beat-transition chime inside audio_dir.
def _build_default_soundscape_config(
    audio_dir: str | Path,
    *,
    volume_db: float = -14.0,
    accent_sfx_kind: MicroSfxKind = "lock_on_ping",
) -> AudioPostProdConfig:
    """Create the default ducked editorial ambient BGM + transition/accent SFX config."""
    if accent_sfx_kind not in VALID_MICRO_SFX_KINDS:
        raise StudioError(f"Unsupported --accent-sfx kind: {accent_sfx_kind!r}")
    audio_root = Path(audio_dir).resolve()
    ambient_wav = audio_root / ".bgm_ambient_v2.wav"
    whoosh_wav = audio_root / ".sfx_camera_whoosh_v1.wav"
    accent_wav = audio_root / f".sfx_{accent_sfx_kind}_v1.wav"
    if not ambient_wav.is_file():
        synthesize_ambient_bgm_wav(ambient_wav, work_dir=audio_root)
    if not whoosh_wav.is_file():
        synthesize_micro_sfx_wav("camera_whoosh", whoosh_wav, work_dir=audio_root)
    if not accent_wav.is_file():
        synthesize_micro_sfx_wav(accent_sfx_kind, accent_wav, work_dir=audio_root)
    return AudioPostProdConfig(
        true_peak_db=-2.8,
        bgm_path=str(ambient_wav),
        bgm_volume_db=volume_db,
        duck_threshold=0.02,
        duck_ratio=4.0,
        transition_sfx_path=str(whoosh_wav),
        accent_sfx_path=str(accent_wav),
    )


# Lazily import ADK 2.16.1 orchestrator and wire dry-run or live Studio adapters.
def _build_studio_orchestrator(
    args: argparse.Namespace,
    repo: SqliteRepository,
    *,
    state: Mapping[str, Any] | None = None,
    audio_dir: str = "data/studio/audio",
    session_service: Any | None = None,
    chat_transport: DefaultStudioChatTransport | None = None,
    artifact_store: ArtifactStorePort | None = None,
    enable_default_soundscape: bool = False,
    skip_final_master: bool = False,
    episode_progress_range: tuple[float, float] | None = None,
    gpu_lock: GpuResourceLock | None = None,
) -> Any:
    """Lazily import `StudioGraphOrchestrator` and wire dry-run or concrete Studio ports.

    Args:
        args: Parsed CLI namespace supplying routing, dry-run, and budget flags.
        repo: Active `SqliteRepository` backing budget ledger reads and writes.
        state: Optional persisted session state used to seed dry-run ASR alignments.
        audio_dir: Default directory for synthesized TTS audio outputs.
        session_service: Optional ADK `BaseSessionService` (e.g., `SqliteSessionService`).
        chat_transport: Optional shared `DefaultStudioChatTransport` for VRAM flushing.
        artifact_store: Optional explicit `ArtifactStorePort` override.
        enable_default_soundscape: When True, synthesize warm ambient BGM + transition chime
            unless `--bgm-path` disables (`none`/`off`) or overrides it.

    Returns:
        Configured `StudioGraphOrchestrator` instance.

    Raises:
        StudioError: If optional `.[studio]` (`google-adk`) extra is not installed.
    """
    # Keep `google.adk` quarantined and fail cleanly if optional `.[studio]` is absent.
    try:
        from src.studio.graph import StudioGraphOrchestrator
    except ImportError as err:
        raise StudioError(
            "Studio commands require `google-adk`; install optional extra `.[studio]`."
        ) from err

    month_fn = _fixed_month_fn(args.billing_month)
    routing = get_model_routing_profile(resolve_studio_profile(args.profile))
    # Return fake ports in dry-run mode so offline smoke runs touch zero APIs.
    if args.dry_run_studio:
        dry_store = artifact_store or FakeArtifactStorePort()
        dry_renderer = build_enriching_renderer_from_cli(
            args,
            FakeRendererPort(),
            dry_run=True,
            artifact_store=dry_store,
        )
        return StudioGraphOrchestrator(
            routing=routing,
            script_port=FakeScriptSynthesisPort(),
            tts_port=FakeTtsPort(),
            transcription_port=_seed_dry_run_asr(state),
            coder_port=FakeSceneCoderPort(),
            renderer_port=dry_renderer,
            vision_port=FakeVisionCriticPort(),
            budget_guard=None,
            billing_month_fn=month_fn,
            allow_soft_override=bool(args.allow_soft_override),
            session_service=session_service,
            artifact_store=dry_store,
        )
    # Resolve TTS provider strictly on live runs so CPU dry-run stays decoupled from CUDA.
    tts_provider = resolve_tts_provider(getattr(args, "tts_provider", None))
    cb_ready = is_chatterbox_runtime_available()
    if tts_provider == "chatterbox" and not cb_ready:
        raise AudioQaError(
            "Explicit --tts-provider chatterbox requested, but chatterbox/CUDA is unavailable."
        )
    routing = apply_tts_provider_override(routing, tts_provider, chatterbox_available=cb_ready)
    if routing.resolve(NodeRole.TTS_NARRATOR_FINAL).provider == "chatterbox":
        validate_chatterbox_voice_ref_env()
    # Wire concrete Phase 2 adapters, active framework backend, and MonthlyBudgetGuard.
    budget_guard = MonthlyBudgetGuard(repo)
    allow_soft = bool(args.allow_soft_override)
    llm_adapter = StudioLlmAdapter(
        chat_transport=chat_transport,
        storage=repo,
        budget_guard=budget_guard,
        billing_month_fn=month_fn,
        allow_soft_override=allow_soft,
        framework_name=getattr(args, "agent_framework", None) or "google_adk",
    )
    preview_flag: Literal["-ql", "-qm"] = (
        "-qm" if getattr(args, "preview_quality", "low") == "medium" else "-ql"
    )
    # Resolve ambient/custom BGM bed with sidechain ducking and explicit none/off opt-out.
    raw_bgm = str(getattr(args, "bgm_path", None) or "").strip()
    raw_vol = getattr(args, "bgm_volume_db", None)
    default_vol = -14.0 if enable_default_soundscape else -22.0
    bgm_vol = float(default_vol if raw_vol is None else raw_vol)
    postprod_cfg: AudioPostProdConfig | None = None
    if raw_bgm.lower() in {"none", "off"}:
        postprod_cfg = None
    elif raw_bgm.lower() == "ambient":
        raw_accent = str(getattr(args, "accent_sfx", None) or "lock_on_ping").strip()
        if raw_accent not in VALID_MICRO_SFX_KINDS:
            raise StudioError(f"Unsupported --accent-sfx value: {raw_accent!r}")
        postprod_cfg = _build_default_soundscape_config(
            audio_dir, volume_db=bgm_vol, accent_sfx_kind=cast(MicroSfxKind, raw_accent)
        )
    elif raw_bgm:
        bgm_file = Path(raw_bgm).resolve()
        if not bgm_file.is_file():
            raise StudioError(f"Configured --bgm-path does not exist: {raw_bgm}")
        postprod_cfg = AudioPostProdConfig(bgm_path=str(bgm_file), bgm_volume_db=bgm_vol)
    elif enable_default_soundscape:
        raw_accent = str(getattr(args, "accent_sfx", None) or "lock_on_ping").strip()
        if raw_accent not in VALID_MICRO_SFX_KINDS:
            raise StudioError(f"Unsupported --accent-sfx value: {raw_accent!r}")
        postprod_cfg = _build_default_soundscape_config(
            audio_dir, volume_db=bgm_vol, accent_sfx_kind=cast(MicroSfxKind, raw_accent)
        )
    raw_palette = str(getattr(args, "palette", None) or "editorial_light").strip().lower()
    palette_mood: Literal["editorial_light", "studio_dark"] = (
        "studio_dark" if raw_palette == "studio_dark" else "editorial_light"
    )
    remotion_gl = resolve_remotion_gl(getattr(args, "remotion_gl", None))
    delivery_cfg = VideoDeliveryConfig(
        burn_captions=bool(getattr(args, "burn_captions", False)),
        encoding_profile=getattr(args, "encoding_profile", "standard") or "standard",
    )
    art_loc = getattr(args, "artifacts_dir", "data/studio/artifacts") or "data/studio/artifacts"
    store = artifact_store or _open_artifact_store(art_loc)
    base_renderer = StyleDispatchRendererAdapter(
        manim=ManimRendererAdapter(
            preview_flag=preview_flag,
            palette=palette_mood,
            postprod_config=postprod_cfg,
            delivery_config=delivery_cfg,
            skip_final_master=skip_final_master,
            episode_progress_range=episode_progress_range,
        ),
        remotion=RemotionRendererAdapter(
            gl_backend=remotion_gl,
            palette=palette_mood,
            postprod_config=postprod_cfg,
            delivery_config=delivery_cfg,
            skip_final_master=skip_final_master,
            episode_progress_range=episode_progress_range,
            gpu_lock=gpu_lock,
        ),
    )
    # Decorate renderer only when Track B CLI flags are explicitly enabled.
    pre_hook = chat_transport.flush_active_ollama_model if chat_transport is not None else None
    renderer = build_enriching_renderer_from_cli(
        args,
        base_renderer,
        dry_run=False,
        artifact_store=store,
        base_postprod_config=postprod_cfg,
        storage=repo,
        budget_guard=budget_guard,
        billing_month_fn=month_fn,
        allow_soft_override=allow_soft,
        palette_mood=palette_mood,
        pre_enrichment_hook=pre_hook,
    )
    return StudioGraphOrchestrator(
        routing=routing,
        script_port=llm_adapter,
        tts_port=StudioTtsAdapter(
            storage=repo,
            billing_month_fn=month_fn,
            default_output_dir=audio_dir,
            gpu_lock=gpu_lock,
        ),
        transcription_port=LocalFasterWhisperAdapter(gpu_lock=gpu_lock),
        coder_port=llm_adapter,
        renderer_port=renderer,
        vision_port=llm_adapter,
        budget_guard=budget_guard,
        billing_month_fn=month_fn,
        allow_soft_override=allow_soft,
        session_service=session_service,
        promote_final=True,
        artifact_store=store,
    )


# Close optional pooled HTTP resources via StudioGraphOrchestrator's public aclose().
async def _close_orchestrator_resources(orch: Any) -> None:
    """Close pooled resources held by `orch` when it exposes a public `aclose()`."""
    if orch is not None and hasattr(orch, "aclose"):
        await orch.aclose()


# Probe `agy --version` once at CLI startup and log non-PII role->model bindings.
def check_agy_cli_preflight(
    profile: ModelRoutingProfile,
    *,
    agy_bin: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any] | None:
    """Verify `agy` CLI availability once for profiles containing `agy_cli` routes.

    Args:
        profile: Active `ModelRoutingProfile` resolved from `--profile`.
        agy_bin: Optional executable override used in hermetic tests.
        run_cmd: Optional synchronous subprocess runner override for tests.

    Returns:
        Preflight summary dict (`available`, `version`, `bindings`), or `None` when
        the profile defines no `agy_cli` routes.
    """
    bindings = {
        role.value: ep.model_name
        for role in NodeRole
        if (ep := profile.routes.get(role)) is not None and ep.provider == "agy_cli"
    }
    if not bindings:
        return None
    # Invoke unmodified `agy --version` (`shell=False`, 5s cap); never print tokens/emails.
    try:
        exe = resolve_agy_bin(agy_bin)
        res = (run_cmd or subprocess.run)(
            [exe, "--version"], capture_output=True, text=True, timeout=5.0, check=False
        )
        raw_out = (res.stdout or res.stderr or "").strip()
        ver = raw_out.splitlines()[0] if (res.returncode == 0 and raw_out) else ""
    except (AgyCliUnavailableError, OSError, subprocess.SubprocessError) as err:
        _logger.warning("agy_cli preflight unavailable (%s); local Ollama fallbacks active.", err)
        return {"available": False, "version": "", "bindings": bindings}
    if not ver:
        _logger.warning(
            "agy_cli --version returned rc=%d; local Ollama fallbacks active.", res.returncode
        )
        return {"available": False, "version": "", "bindings": bindings}
    summary = ", ".join(f"{k}={v}" for k, v in bindings.items())
    _logger.info("agy_cli v%s ready for profile %s (%s)", ver, profile.profile_id, summary)
    return {"available": True, "version": ver, "bindings": bindings}


# Resolve shared cross-process GPU VRAM mutex for live Studio runs (None in dry-run).
def resolve_studio_gpu_lock(
    args: argparse.Namespace, *, recorder: GpuLockRecorder | None = None
) -> GpuResourceLock | None:
    """Return `GpuResourceLock` for live runs, validating explicit paths even in dry-run."""
    raw_path = getattr(args, "gpu_lock_path", None)
    if getattr(args, "dry_run_studio", False):
        if raw_path is not None:
            from src.adapters.gpu_resource_lock import validate_gpu_lock_path

            validate_gpu_lock_path(raw_path)
        return None
    return GpuResourceLock.from_env(lock_path=raw_path, recorder=recorder)


# Construct shared Studio chat transport honoring optional --openai-base-url override.
def _make_chat_transport(
    args: argparse.Namespace, *, gpu_lock: GpuResourceLock | None = None
) -> DefaultStudioChatTransport | None:
    """Return `DefaultStudioChatTransport` for live runs, or `None` in dry-run mode."""
    if args.dry_run_studio:
        return None
    return DefaultStudioChatTransport(
        openai_base_url=getattr(args, "openai_base_url", None),
        gpu_lock=gpu_lock,
    )


# Execute Stage A blueprint, localization, Gate 2 export, and SqliteSessionService pause.
async def run_studio_draft(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Start a Studio workflow session, export Gate 2 sheets, and pause at HITL.

    Args:
        args: Parsed CLI namespace for `studio-draft`.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.
    """
    # Dispatch multi-chapter episode mode while keeping default --mode single unchanged.
    if str(getattr(args, "mode", "single") or "single").strip().lower() == "episode":
        from src.adapters.episode_orchestrator import run_studio_episode

        await run_studio_episode(args, repo)
        return
    # Open ADK SQLite session storage on local disk and launch Stage A draft.
    if not args.dry_run_studio:
        check_agy_cli_preflight(get_model_routing_profile(resolve_studio_profile(args.profile)))
    brief = _load_verified_brief(Path(args.brief_json))
    style = resolve_visual_style(args.style)
    svc = _open_session_service(args.session_db)
    gpu_lock = resolve_studio_gpu_lock(args)
    chat_transport = _make_chat_transport(args, gpu_lock=gpu_lock)
    audio_root = str(Path(args.output_dir).resolve().parent / "audio")
    orch = _build_studio_orchestrator(
        args,
        repo,
        audio_dir=audio_root,
        session_service=svc,
        chat_transport=chat_transport,
        enable_default_soundscape=True,
        gpu_lock=gpu_lock,
    )
    try:
        result = await orch.start(
            brief=brief,
            reviews_dir=Path(args.reviews_dir),
            visual_style=style,
            aspect_profile=_resolve_aspect_profile(getattr(args, "aspect", "auto")),
            draft_audio=bool(args.draft_audio),
            output_dir=args.output_dir,
            billing_month=args.billing_month,
        )
    finally:
        # Flush Stage A Ollama VRAM and close any pooled media worker client.
        await _close_orchestrator_resources(orch)
        if chat_transport is not None:
            try:
                await chat_transport.flush_active_ollama_model()
            except StudioError as err:
                _logger.warning("Ignoring Ollama flush error during Studio cleanup: %s", err)
    pending = result.pending_interrupt
    summary = {
        "status": result.status.value,
        "session_id": result.session_id,
        "interrupt_id": pending.interrupt_id if pending is not None else None,
        "kind": pending.kind if pending is not None else None,
        "review_paths": result.review_paths,
    }
    print(json.dumps(summary, ensure_ascii=False))


# Resume a paused ADK SqliteSessionService workflow session via typed HITL response.
async def run_studio_resume(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Resume a paused ADK Studio workflow session using `--session-id` and `--interrupt-id`.

    Args:
        args: Parsed CLI namespace for `studio-resume`.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.

    Raises:
        StudioError: If required `--decision` is missing or `google-adk` is absent.
    """
    svc = _open_session_service(args.session_db)
    state: dict[str, Any] | None = None
    if args.dry_run_studio:
        try:
            # Load persisted session state so dry-run ASR aligns with localized packs.
            from src.studio.graph import load_session_state
        except ImportError as err:
            raise StudioError(
                "Studio commands require `google-adk`; install optional extra `.[studio]`."
            ) from err
        state = await load_session_state(svc, args.session_id)

    # Map --interrupt-id prefix to strict Gate 2, rescue, or clarification payload.
    kind = hitl_kind_for_interrupt(args.interrupt_id)
    if kind == "gate2":
        if not args.decision:
            raise StudioError("--decision is required when resuming a Gate 2 interrupt.")
        response: dict[str, Any] = {"decision": args.decision, "human_notes": args.notes}
    elif kind == "rescue":
        if not args.decision:
            raise StudioError("--decision is required when resuming a rescue interrupt.")
        response = {"decision": args.decision, "guidance": args.notes}
    else:
        response = {"answer": args.notes, "skip_unclear_items": bool(args.skip_unclear)}

    if not args.dry_run_studio:
        check_agy_cli_preflight(get_model_routing_profile(resolve_studio_profile(args.profile)))
    gpu_lock = resolve_studio_gpu_lock(args)
    chat_transport = _make_chat_transport(args, gpu_lock=gpu_lock)
    audio_root = str(Path(args.session_db).resolve().parent / "audio")
    orch = _build_studio_orchestrator(
        args,
        repo,
        state=state,
        audio_dir=audio_root,
        session_service=svc,
        chat_transport=chat_transport,
        enable_default_soundscape=True,
        gpu_lock=gpu_lock,
    )
    try:
        result = await orch.resume(
            session_id=args.session_id,
            interrupt_id=args.interrupt_id,
            response=response,
        )
    finally:
        # Reclaim VRAM and close pooled media worker client on CLI exit.
        await _close_orchestrator_resources(orch)
        if chat_transport is not None:
            try:
                await chat_transport.flush_active_ollama_model()
            except StudioError as err:
                _logger.warning("Ignoring Ollama flush error during Studio cleanup: %s", err)
    pending = result.pending_interrupt
    rescue_payload = pending.payload if (pending is not None and pending.kind == "rescue") else None
    if rescue_payload is not None:
        # Print Stage C/B rescue diagnostics before the final structured JSON line.
        print(
            f"rescue locale={rescue_payload.get('locale')} "
            f"compile_tries={rescue_payload.get('compile_tries')} "
            f"visual_tries={rescue_payload.get('visual_tries')} "
            f"reasons={list(rescue_payload.get('reasons', []))[-3:]}"
        )
    # Summarize per-locale completion status and final MP4 paths as single-line JSON.
    locales = {
        loc: {
            "status": res.status,
            "final_mp4_path": res.artifact.final_mp4_path if res.artifact is not None else None,
            "artifacts_count": len(res.artifact_refs),
        }
        for loc, res in result.locale_results.items()
    }
    summary = {
        "status": result.status.value,
        "session_id": result.session_id,
        "pending_interrupt": pending.model_dump(mode="json") if pending is not None else None,
        "locales": locales,
        "rescue": rescue_payload,
    }
    print(json.dumps(summary, ensure_ascii=False))


# Build deterministic checksum-verified smoke/bench fallback brief.
def build_smoke_brief(locales: Sequence[str]) -> SynthesisBrief:
    """Construct a checksum-verified synthetic `SynthesisBrief` for smoke or bench runs.

    Args:
        locales: Target BCP-47 locale tags; defaults to `["en-US"]` when empty.

    Returns:
        Frozen checksum-verified `SynthesisBrief`.
    """
    raw_locs = [tok.strip() for tok in locales if tok.strip()]
    canonical_locs = [p.locale for p in resolve_target_locales(raw_locs or ["en-US"])]
    raw_brief: dict[str, Any] = {
        "brief_id": "brief-studio-smoke",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_locales": canonical_locs,
        "audience_profile_id": "francophone_africa_v1",
        "primary_url": "https://developers.googleblog.com/en/smoke",
        "clustered_source_urls": [],
        "cc_by_attribution_lines": ["Source: Google Developers Blog (CC-BY-4.0)"],
        "merged_source_markdown": "# Ollama\n\nOllama serves local inference with KV-Cache.",
        "target_format": "DUAL_FUNNEL",
        "content_archetype": ContentArchetype.CONCEPT_EXPLAINER.value,
        "learner_angles_by_locale": {loc: "Explain Ollama loopback." for loc in canonical_locs},
        "preserved_tech_terms": ["Ollama", "KV-Cache"],
    }
    raw_brief["brief_sha256"] = compute_brief_sha256(raw_brief)
    return SynthesisBrief.model_validate(raw_brief)


# Execute a self-contained Stage A+B+C live verification brief via RequestInput start/resume.
async def run_studio_smoke(args: argparse.Namespace, repo: SqliteRepository) -> None:
    """Run an end-to-end Stage A+B+C verification brief via `start()` and `resume()`.

    Args:
        args: Parsed CLI namespace for `studio-smoke`.
        repo: Active `SqliteRepository` owned by `run_async_cli()`.

    Raises:
        StudioError: If any locale is non-approved or rendered artifacts are missing.
    """
    raw_locs = [tok.strip() for tok in str(args.locales).split(",") if tok.strip()]
    style = resolve_visual_style(args.style)
    # Keep temporary smoke session DB, WAV audio, and Manim MP4s off repo workspace.
    with tempfile.TemporaryDirectory(prefix="lucidia_studio_smoke_") as tmp_str:
        tmp = Path(tmp_str)
        brief = build_smoke_brief(raw_locs)
        audio_dir = str(tmp / "audio")
        svc = _open_session_service(tmp / "adk_sessions.db")
        art_store: ArtifactStorePort = (
            FakeArtifactStorePort()
            if args.dry_run_studio
            else _open_artifact_store(tmp / "artifacts")
        )
        # Share one transport across draft & resume orchestrators so model transitions flush VRAM.
        if not args.dry_run_studio:
            check_agy_cli_preflight(get_model_routing_profile(resolve_studio_profile(args.profile)))
        gpu_lock = resolve_studio_gpu_lock(args)
        chat_transport = _make_chat_transport(args, gpu_lock=gpu_lock)
        draft_orch: Any = None
        resume_orch: Any = None
        try:
            draft_orch = _build_studio_orchestrator(
                args,
                repo,
                audio_dir=audio_dir,
                session_service=svc,
                chat_transport=chat_transport,
                artifact_store=art_store,
                enable_default_soundscape=True,
                gpu_lock=gpu_lock,
            )
            draft = await draft_orch.start(
                brief=brief,
                reviews_dir=tmp / "reviews",
                visual_style=style,
                aspect_profile=_resolve_aspect_profile(getattr(args, "aspect", "auto")),
                output_dir=str(tmp / "renders"),
                billing_month=args.billing_month,
            )
            if draft.status.value != "AWAITING_HITL_GATE2" or draft.pending_interrupt is None:
                raise StudioError(f"studio-smoke unexpected draft status: {draft.status.value}")
            # Seed second orchestrator with persisted locale packs so dry-run ASR passes cleanly.
            from src.studio.graph import load_session_state

            state = await load_session_state(svc, draft.session_id)
            resume_orch = _build_studio_orchestrator(
                args,
                repo,
                state=state,
                audio_dir=audio_dir,
                session_service=svc,
                chat_transport=chat_transport,
                artifact_store=art_store,
                enable_default_soundscape=True,
                gpu_lock=gpu_lock,
            )
            render = await resume_orch.resume(
                session_id=draft.session_id,
                interrupt_id=draft.pending_interrupt.interrupt_id,
                response={"decision": "approve", "human_notes": ""},
            )
        finally:
            await _close_orchestrator_resources(draft_orch)
            await _close_orchestrator_resources(resume_orch)
            if chat_transport is not None:
                await chat_transport.flush_active_ollama_model()
        if render.pending_interrupt is not None and render.pending_interrupt.kind == "rescue":
            p = render.pending_interrupt.payload
            print(
                f"rescue locale={p.get('locale')} compile_tries={p.get('compile_tries')} "
                f"visual_tries={p.get('visual_tries')} reasons={list(p.get('reasons', []))[-3:]}"
            )
            raise StudioError(f"studio-smoke failed ({render.status.value}): {[p.get('locale')]}")
        bad_locs = [loc for loc, res in render.locale_results.items() if res.status != "APPROVED"]
        if render.status.value != "COMPLETED" or bad_locs:
            raise StudioError(f"studio-smoke failed ({render.status.value}): {bad_locs}")
        # Require non-empty MP4 and Gate B contact sheet PNG on live (non-dry-run) checks.
        if not args.dry_run_studio:
            for loc, res in render.locale_results.items():
                a = res.artifact
                ps = (Path(a.final_mp4_path), Path(a.contact_sheet_path)) if a else ()
                if not ps or any(not p.is_file() or p.stat().st_size <= 0 for p in ps):
                    raise StudioError(f"studio-smoke missing rendered artifact for {loc}.")
        print(f"STUDIO_SMOKE_OK {render.status.value} locales={sorted(render.locale_results)}")


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "build_smoke_brief",
    "check_agy_cli_preflight",
    "resolve_studio_profile",
    "resolve_visual_style",
    "run_studio_draft",
    "run_studio_resume",
    "run_studio_smoke",
]
