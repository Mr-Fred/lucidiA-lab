"""Hermetic E2E tests for Phase 3 Track B PR B3 (`studio_media_enricher`).

Covers `BeatMediaCue` validation & blueprint passthrough, deterministic Option 1
planning, master asset caching across retries and locales, `ArtifactStorePort`
persistence (`media/*` + Track C metadata), sandboxed FFmpeg overlay & SFX mux
argv via fake runner, `EnrichingRendererAdapter` fast-fail, ADK dry-run E2E
(`16:9` Manim multi-locale & `9:16` Remotion), CLI flag wiring, and the
loopback-only `colab_media_worker_server` dispatcher.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import lucidia_tool
from src import studio
from src.adapters._media_enrichment_planner import (
    MediaEnrichmentConfig,
    plan_media_enrichment,
)
from src.adapters.agents.blueprint_architect.schemas import (
    BlueprintSubmission,
    materialize_blueprint,
)
from src.adapters.colab_media_worker_server import (
    build_worker_server,
    dispatch_worker_request,
)
from src.adapters.fakes.fake_media_worker_ports import (
    FakeSfxGeneratorPort,
    FakeVideoGeneratorPort,
    FakeVisualAssetPort,
    _fake_mp4_bytes,
    _fake_png_bytes,
    _fake_wav_bytes,
)
from src.adapters.fakes.fake_studio_ports import (
    FakeArtifactStorePort,
    FakeRendererPort,
    FakeSceneCoderPort,
    FakeScriptSynthesisPort,
    FakeTtsPort,
    FakeVisionCriticPort,
)
from src.adapters.manim_renderer_adapter import SubprocessResult
from src.adapters.sqlite_repository import SqliteRepository
from src.adapters.studio_cli_runner import (
    _seed_dry_run_asr,
    build_smoke_brief,
    run_studio_smoke,
)
from src.adapters.studio_media_enricher import (
    EnrichingRendererAdapter,
    StudioMediaEnricher,
)
from src.curation.locale_policy import resolve_locale_font_profile
from src.ports.media_worker_port import DEFAULT_NEGATIVE_PROMPT, derive_media_seed
from src.ports.media_worker_profiles import get_media_worker_profile
from src.studio.exceptions import RenderError, StaticGuardError
from src.studio.graph import StudioGraphOrchestrator, load_session_state
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import get_model_routing_profile
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    BeatMediaCue,
    BeatSpan,
    SceneBeatSpec,
    SceneBlueprint,
    VisualStyle,
    WordTiming,
)

# Capture unpatched socket helpers before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair


# Enforce zero real outbound network sockets across all PR B3 tests.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block network sockets while allowing asyncio event-loop self-pipes.

    Args:
        monkeypatch: Pytest fixture patching stdlib `socket` primitives.
    """
    in_self_pipe = False

    # Preserve exact non-empty socketpair helpers while blocking real outbound I/O.
    # Allow local AF_UNIX (POSIX) or loopback (Windows) self-pipe pairs only.
    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow local AF_UNIX (POSIX) or loopback (Windows) self-pipe pairs only.

        Args:
            *args: Positional args forwarded to `socket.socketpair`.
            **kwargs: Keyword args forwarded to `socket.socketpair`.

        Returns:
            Connected local socket pair.
        """
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed.add(af_unix)
            if args and args[0] not in allowed:
                raise AssertionError("Non-loopback socketpair forbidden.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-AF_UNIX socketpair forbidden.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    # Fail closed on direct socket allocation outside self-pipe creation.
    def _blocked_socket(*args: Any, **kwargs: Any) -> socket.socket:
        """Fail closed on socket creation outside event-loop self-pipe setup.

        Args:
            *args: Positional args forwarded to `socket.socket`.
            **kwargs: Keyword args forwarded to `socket.socket`.

        Returns:
            Local self-pipe socket when authorized.
        """
        family = args[0] if args else kwargs.get("family", socket.AF_INET)
        fileno = args[3] if len(args) > 3 else kwargs.get("fileno")
        if in_self_pipe and (
            (sys.platform == "win32" and family in {socket.AF_INET, socket.AF_INET6})
            or (
                sys.platform != "win32"
                and family == getattr(socket, "AF_UNIX", None)
                and fileno is not None
            )
        ):
            return _ORIG_SOCKET(*args, **kwargs)
        raise AssertionError("Real sockets are forbidden in hermetic tests.")

    # Reject DNS and TCP connection helpers unconditionally during hermetic runs.
    def _blocked_net(*args: Any, **kwargs: Any) -> Any:
        """Reject DNS lookups and TCP connection helpers unconditionally.

        Args:
            *args: Ignored positional args.
            **kwargs: Ignored keyword args.

        Returns:
            Never returns; always raises `AssertionError`.
        """
        raise AssertionError("Real DNS or network connections are forbidden.")

    # Install strict network guards before each test executes.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _blocked_socket)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked_net)
    monkeypatch.setattr(socket, "create_connection", _blocked_net)


# Helper building a clean multi-beat blueprint for planner and enricher tests.
def _make_blueprint(
    *,
    brief_id: str = "brief-b3-1",
    scene_id: str = "scene-b3-1",
    style: VisualStyle = VisualStyle.MANIM_TECHNICAL,
    aspect: AspectProfile = AspectProfile.LANDSCAPE_16X9,
    beats: tuple[SceneBeatSpec, ...] | None = None,
) -> SceneBlueprint:
    """Construct a valid `SceneBlueprint` fixture for Track B tests.

    Args:
        brief_id: Article brief identifier.
        scene_id: Scene identifier.
        style: Target rendering style.
        aspect: Target video aspect ratio profile.
        beats: Optional explicit beat tuple overriding the default 4-beat fixture.

    Returns:
        Frozen validated `SceneBlueprint`.
    """
    # Build an explicit 4-beat storyboard covering callout, diagram, code, and summary.
    default_beats = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k_title",),
            visual_intent="Minimalist GPU memory rack glowing softly on warm paper",
            visual_archetype="callout",
            camera_action="focus_zoom",
        ),
        SceneBeatSpec(
            beat_id="b2_flow",
            string_keys=("k_flow",),
            visual_intent="Abstract data stream flowing through parallel lanes",
            visual_archetype="diagram",
            camera_action="step_reveal",
        ),
        SceneBeatSpec(
            beat_id="b3_code",
            string_keys=("k_code",),
            visual_intent="Show Python config snippet",
            code_snippet="x = 1",
            visual_archetype="code",
            camera_action="dock_and_zoom",
        ),
        SceneBeatSpec(
            beat_id="b4_summary",
            string_keys=("k_sum",),
            visual_intent="Clean architectural horizon symbolizing speed",
            visual_archetype="comparison",
            camera_action="focus_zoom",
        ),
    )
    return SceneBlueprint(
        brief_id=brief_id,
        scene_id=scene_id,
        visual_style=style,
        aspect_profile=aspect,
        beats=beats or default_beats,
        target_duration_seconds=12.0,
    )


# Helper building an alignment track with configurable per-locale beat spans.
def _make_alignment(
    locale: str = "fr-FR",
    *,
    spans: tuple[BeatSpan, ...] | None = None,
    total_duration: float = 12.0,
) -> AlignmentTrack:
    """Construct a monotonic `AlignmentTrack` fixture.

    Args:
        locale: Canonical BCP-47 locale tag.
        spans: Optional explicit `BeatSpan` tuple (empty tests equal-slice fallback).
        total_duration: Total narration duration in seconds.

    Returns:
        Frozen validated `AlignmentTrack`.
    """
    # Default contiguous beat spans emulate Stage B forced-alignment output.
    default_spans = (
        BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=3.0),
        BeatSpan(beat_id="b2_flow", start_seconds=3.0, end_seconds=6.5),
        BeatSpan(beat_id="b3_code", start_seconds=6.5, end_seconds=9.0),
        BeatSpan(beat_id="b4_summary", start_seconds=9.0, end_seconds=12.0),
    )
    return AlignmentTrack(
        locale=locale,
        words=(WordTiming(word="hello", start=0.0, end=0.5),),
        total_duration_seconds=total_duration,
        beat_spans=default_spans if spans is None else spans,
    )


# Helper building a matching minimal `LocalizedScriptPack`.
def _make_pack(locale: str = "fr-FR") -> LocalizedScriptPack:
    """Construct a minimal `LocalizedScriptPack` matching `_make_blueprint`.

    Args:
        locale: Canonical BCP-47 locale tag.

    Returns:
        Frozen validated `LocalizedScriptPack`.
    """
    # Resolve canonical font profile matching the selected BCP-47 locale tag.
    fp = resolve_locale_font_profile(locale)
    return LocalizedScriptPack(
        brief_id="brief-b3-1",
        locale=fp.locale,
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"k_title": "Titre", "k_flow": "Flux", "k_code": "Code", "k_sum": "Bilan"},
        narration_beats={
            "b1_intro_hook": "hello",
            "b2_flow": "hello",
            "b3_code": "hello",
            "b4_summary": "hello",
        },
        phonetic_glossary=(),
        title="Titre",
        description="Description",
        hashtags=("#lucidia",),
        cc_by_attribution_footer="Source: Lucidia (CC-BY-4.0)",
    )


# Fake subprocess runner recording FFmpeg calls and creating requested output files.
class _FakeFfmpegRunner:
    """Records `argv` invocations and writes minimal non-empty output artifacts."""

    def __init__(self) -> None:
        """Initialize empty command log."""
        self.commands: list[list[str]] = []

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Record FFmpeg command and write synthetic output bytes to `argv[-1]`.

        Args:
            argv: Explicit command sequence.
            cwd: Working directory passed by caller.
            env: Scrubbed environment mapping.
            timeout_seconds: Execution timeout bound.
            input_text: Unused optional stdin text.

        Returns:
            Successful `SubprocessResult` with `returncode=0`.
        """
        del cwd, env, timeout_seconds, input_text
        self.commands.append(list(argv))
        out_path = Path(argv[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"fake-media-output")
        return SubprocessResult(returncode=0, stdout="", stderr="")


# 1. Verify BeatMediaCue validation, blueprint schema passthrough, and 43-export lock.
def test_beat_media_cue_validation_schema_and_export_lock() -> None:
    """Enforce strict `BeatMediaCue` guards while keeping `studio.__all__` at 43."""
    # Preserve Phase 2 core export lock inside src/studio/__init__.py.
    assert len(studio.__all__) == 43
    cue = BeatMediaCue(kind="keyframe", prompt="Minimal server rack", mode="backdrop", opacity=0.4)
    beat = SceneBeatSpec(
        beat_id="b1_intro_hook",
        string_keys=("k1",),
        visual_intent="Hook visual",
        media_cue=cue,
    )
    assert beat.media_cue == cue
    # Default media_cue stays None for 100% backward compatibility.
    assert SceneBeatSpec(beat_id="b2", string_keys=("k2",), visual_intent="V").media_cue is None

    # Reject backdrop opacity > 0.5, SFX ken_burns, blank prompt, and extra keys.
    with pytest.raises(ValidationError, match="opacity"):
        BeatMediaCue(kind="keyframe", prompt="x", mode="backdrop", opacity=0.8)
    with pytest.raises(ValidationError, match="ken_burns"):
        BeatMediaCue(kind="sfx", prompt="soft chime", ken_burns=True)
    with pytest.raises(ValidationError, match="blank"):
        BeatMediaCue(kind="keyframe", prompt="   ")
    with pytest.raises(ValidationError):
        BeatMediaCue.model_validate({"kind": "keyframe", "prompt": "ok", "extra": 1})

    # Verify BlueprintSubmission -> materialize_blueprint forwards optional media_cue.
    brief = build_smoke_brief(["en-US"])
    sub = BlueprintSubmission.model_validate(
        {
            "scene_id": "sc_media",
            "target_duration_seconds": 10.0,
            "beats": [
                {
                    "beat_id": "b1_intro_hook",
                    "string_keys": ["intro_title"],
                    "visual_intent": "Intro visual",
                    "visual_archetype": "callout",
                    "camera_action": "focus_zoom",
                    "media_cue": {
                        "kind": "broll",
                        "prompt": "Warm glowing nodes",
                        "mode": "cutaway",
                        "ken_burns": False,
                    },
                }
            ],
        }
    )
    bp = materialize_blueprint(sub, brief, VisualStyle.REMOTION_MOTION, AspectProfile.PORTRAIT_9X16)
    assert bp.beats[0].media_cue is not None
    assert bp.beats[0].media_cue.kind == "broll"
    assert bp.beats[0].media_cue.mode == "cutaway"


# 2. Verify Option 1 deterministic planning, cue overrides, seeds, and fallback slicing.
def test_plan_media_enrichment_rules_seeds_and_fallback() -> None:
    """Validate disabled no-op, explicit cues, moods, aspects, seeds, and caps."""
    bp = _make_blueprint()
    al = _make_alignment()
    # Disabled config returns an empty plan immediately.
    off_plan = plan_media_enrichment(bp, al, MediaEnrichmentConfig(enabled=False))
    assert off_plan.visual_jobs == ()
    assert off_plan.sfx_requests == ()

    # Option 1 picks keyframe for Beat 1 callout and B-roll for Beat 2 diagram, capped at 2.
    cfg = MediaEnrichmentConfig(
        enabled=True,
        enable_keyframes=True,
        enable_broll=True,
        enable_sfx=True,
        max_visual_overlays=2,
        palette_mood="studio_dark",
    )
    plan = plan_media_enrichment(bp, al, cfg)
    assert [j.beat_id for j in plan.visual_jobs] == ["b1_intro_hook", "b2_flow"]
    assert plan.visual_jobs[0].kind == "keyframe"
    assert plan.visual_jobs[1].kind == "broll"
    assert plan.visual_jobs[0].visual_request is not None
    assert "deep slate background" in plan.visual_jobs[0].visual_request.prompt
    assert plan.visual_jobs[0].visual_request.negative_prompt == DEFAULT_NEGATIVE_PROMPT
    assert len(plan.sfx_requests) == 3

    # Same article+scene yields identical seeds across locales; new article yields fresh seed.
    plan_en = plan_media_enrichment(bp, _make_alignment("en-US"), cfg)
    assert plan_en.visual_jobs[0].visual_request is not None
    assert plan_en.visual_jobs[0].visual_request.seed == plan.visual_jobs[0].visual_request.seed
    bp_new = _make_blueprint(brief_id="brief-b3-2")
    plan_new = plan_media_enrichment(bp_new, al, cfg)
    assert plan_new.visual_jobs[0].visual_request is not None
    assert plan_new.visual_jobs[0].visual_request.seed != plan.visual_jobs[0].visual_request.seed

    # Portrait 9:16 swaps dimensions and falls back to equal slices when beat_spans is empty.
    bp_port = _make_blueprint(aspect=AspectProfile.PORTRAIT_9X16)
    al_empty = _make_alignment(spans=(), total_duration=16.0)
    plan_p = plan_media_enrichment(bp_port, al_empty, cfg)
    assert plan_p.visual_jobs[0].visual_request is not None
    assert (
        plan_p.visual_jobs[0].visual_request.width,
        plan_p.visual_jobs[0].visual_request.height,
    ) == (
        576,
        1024,
    )
    assert (plan_p.visual_jobs[0].start_seconds, plan_p.visual_jobs[0].end_seconds) == (0.0, 4.0)

    # Explicit beat.media_cue overrides default archetype selection and prompt text.
    cue_beats = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="Ignored intent",
            visual_archetype="callout",
            media_cue=BeatMediaCue(
                kind="keyframe", prompt="Custom prism art", mode="cutaway", ken_burns=True
            ),
        ),
    )
    plan_c = plan_media_enrichment(_make_blueprint(beats=cue_beats), al, cfg)
    assert plan_c.visual_jobs[0].mode == "cutaway"
    assert plan_c.visual_jobs[0].ken_burns is True
    assert plan_c.visual_jobs[0].visual_request is not None
    assert plan_c.visual_jobs[0].visual_request.prompt.startswith("Custom prism art.")


# 3. Verify master asset caching across retries/locales + ArtifactStore persistence.
def test_studio_media_enricher_caches_across_locales_and_persists_media(tmp_path: Path) -> None:
    """Generate assets once, re-time cues per locale, and persist `media/*` metadata.

    Args:
        tmp_path: Pytest temporary directory for generated media assets.
    """

    async def _run() -> None:
        """Exercise `fr-FR`, retry `fr-FR`, and shifted `en-US` spans."""
        bp = _make_blueprint()
        cfg = MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=True, enable_sfx=True
        )
        vis_fake = FakeVisualAssetPort()
        vid_fake = FakeVideoGeneratorPort()
        sfx_fake = FakeSfxGeneratorPort()
        store = FakeArtifactStorePort()
        enricher = StudioMediaEnricher(
            cfg,
            visual_port=vis_fake,
            video_port=vid_fake,
            sfx_port=sfx_fake,
            artifact_store=store,
            session_id="sess-cache",
        )
        al_fr = _make_alignment("fr-FR")
        al_en = _make_alignment(
            "en-US",
            spans=(
                BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=4.0),
                BeatSpan(beat_id="b2_flow", start_seconds=4.0, end_seconds=8.0),
                BeatSpan(beat_id="b3_code", start_seconds=8.0, end_seconds=10.5),
                BeatSpan(beat_id="b4_summary", start_seconds=10.5, end_seconds=14.0),
            ),
            total_duration=14.0,
        )
        media_dir = str(tmp_path / "media")
        r1 = await enricher.prepare_assets(bp, al_fr, output_dir=media_dir)
        # Retry same locale and switch to shifted en-US spans.
        await enricher.prepare_assets(bp, al_fr, output_dir=media_dir)
        r3 = await enricher.prepare_assets(bp, al_en, output_dir=media_dir)

        # Each worker modality was invoked exactly once for its unique beat(s).
        assert len(vis_fake.calls) == 1
        assert len(vid_fake.calls) == 1
        assert len(sfx_fake.calls) == 3
        # Secondary locale cues re-timed cleanly to en-US beat spans.
        assert (r3.overlay_cues[0].start_seconds, r3.overlay_cues[0].end_seconds) == (0.0, 4.0)
        assert r3.sfx_results[1].cue_time_seconds == 4.0
        # ArtifactStore holds versioned media/* blobs with Track C RAG metadata.
        saved = await store.list_artifacts(session_id="sess-cache")
        assert "media/keyframe_b1_intro_hook.png" in saved
        assert "media/broll_b2_flow.mp4" in saved
        assert "media/sfx_b1_intro_hook.wav" in saved
        meta = dict(r1.artifact_refs[0].metadata)
        assert meta["brief_id"] == bp.brief_id
        assert meta["seed"] == str(derive_media_seed(bp.brief_id, bp.scene_id, "b1_intro_hook"))
        assert len(meta["sha256"]) == 64

    asyncio.run(_run())


# 4. Verify live-style FFmpeg overlay compositing and SFX postprod + mux flow.
def test_enrich_rendered_video_composites_and_muxes_sfx(tmp_path: Path) -> None:
    """Confirm `compose_media_overlays`, `canvas_size`, and SFX mux argv.

    Args:
        tmp_path: Pytest temporary directory holding synthetic input/output media.
    """

    async def _run() -> None:
        """Run `enrich_rendered_video` with a fake subprocess runner."""
        base_mp4 = tmp_path / "base.mp4"
        base_mp4.write_bytes(b"base-mp4")
        narr_wav = tmp_path / "narr.wav"
        narr_wav.write_bytes(_fake_wav_bytes(1, 0.5))
        runner = _FakeFfmpegRunner()
        cfg = MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=True, enable_sfx=True
        )
        enricher = StudioMediaEnricher(
            cfg,
            visual_port=FakeVisualAssetPort(),
            video_port=FakeVideoGeneratorPort(),
            sfx_port=FakeSfxGeneratorPort(),
            compositor_runner=runner,
        )
        res = await enricher.enrich_rendered_video(
            str(base_mp4),
            _make_blueprint(aspect=AspectProfile.PORTRAIT_9X16),
            _make_alignment(),
            work_dir=tmp_path,
            audio_path=str(narr_wav),
            fps=15,
            canvas_size=(540, 960),
            compose_video=True,
        )
        # Confirm compositor output path, SFX postprod merge, and explicit `-map` flags.
        assert res.composited_video_path.endswith("_enriched_sfx.mp4")
        assert len(res.postprod_config.sfx_events) == 3
        # Expect 3 FFmpeg steps: overlay compositor, SFX postprod mix, final audio mux.
        assert len(runner.commands) == 3
        overlay_cmd = " ".join(runner.commands[0])
        assert "overlay=" in overlay_cmd
        assert "-map 0:a?" in overlay_cmd
        assert "amix=inputs=" in " ".join(runner.commands[1])
        assert "-map 0:v:0 -map 1:a:0" in " ".join(runner.commands[2])
        assert "-map 0:s?" in " ".join(runner.commands[2])
        assert "-c:s copy" in " ".join(runner.commands[2])
        assert "-ar 48000" in " ".join(runner.commands[2])
        assert "-movflags +faststart" in " ".join(runner.commands[2])

    asyncio.run(_run())


# 5. Verify fast-fail before worker calls when inner RendererPort raises StaticGuardError.
def test_enriching_renderer_fast_fails_on_inner_error() -> None:
    """Ensure invalid scene code never triggers paid or GPU media worker calls."""

    async def _run() -> None:
        """Raise `StaticGuardError` inside inner fake renderer and inspect worker counts."""
        vis_fake = FakeVisualAssetPort()
        enricher = StudioMediaEnricher(
            MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
            visual_port=vis_fake,
        )
        inner = FakeRendererPort(outcomes=[StaticGuardError("Blocked import")])
        wrapped = EnrichingRendererAdapter(
            inner=inner, enricher=enricher, skip_compositing_on_dry_run=True
        )
        with pytest.raises(StaticGuardError, match="Blocked import"):
            await wrapped.render_scene(
                "bad", _make_blueprint(), _make_pack(), _make_alignment(), "/tmp/a.wav"
            )
        assert vis_fake.calls == []

    asyncio.run(_run())


# 6. Verify missing port fails closed with RenderError when modality is enabled.
def test_enricher_missing_port_fails_closed() -> None:
    """Raise explicit `RenderError` when keyframes are enabled without a bound port."""

    async def _run() -> None:
        """Verify missing `VisualAssetPort` raises `RenderError`."""
        enricher = StudioMediaEnricher(MediaEnrichmentConfig(enabled=True, enable_keyframes=True))
        with pytest.raises(RenderError, match="VisualAssetPort"):
            await enricher.prepare_assets(_make_blueprint(), _make_alignment())

    asyncio.run(_run())


# 7. Verify full ADK StudioGraphOrchestrator dry-run E2E (16:9 Manim & 9:16 Remotion).
@pytest.mark.parametrize(
    ("style", "aspect", "locales"),
    [
        (VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9, ["fr-FR", "en-US"]),
        (VisualStyle.REMOTION_MOTION, AspectProfile.PORTRAIT_9X16, ["en-US"]),
    ],
)
def test_adk_orchestrator_dry_run_with_enrichment(
    style: VisualStyle, aspect: AspectProfile, locales: list[str], tmp_path: Path
) -> None:
    """Run Stage A -> Gate 2 -> Stage B -> Stage C with Track B enrichment enabled.

    Args:
        style: Target visual rendering style.
        aspect: Target video aspect ratio profile.
        locales: Target BCP-47 locale list.
        tmp_path: Pytest temporary directory for Gate 2 review sheets and outputs.
    """

    async def _run() -> None:
        """Execute ADK `start()` and `resume()` verifying `media/*` artifacts."""
        brief = build_smoke_brief(locales)
        store = FakeArtifactStorePort()
        vis_fake = FakeVisualAssetPort()
        sfx_fake = FakeSfxGeneratorPort()
        enricher = StudioMediaEnricher(
            MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_sfx=True),
            visual_port=vis_fake,
            sfx_port=sfx_fake,
            artifact_store=store,
            session_id="e2e-enrich",
        )
        renderer = EnrichingRendererAdapter(
            inner=FakeRendererPort(), enricher=enricher, skip_compositing_on_dry_run=True
        )
        from google.adk.sessions import InMemorySessionService

        # Share one in-memory ADK session service across draft and resume passes.
        svc = InMemorySessionService()
        draft_orch = StudioGraphOrchestrator(
            routing=get_model_routing_profile("local_l4_v2"),
            script_port=FakeScriptSynthesisPort(),
            tts_port=FakeTtsPort(),
            transcription_port=_seed_dry_run_asr(None),
            coder_port=FakeSceneCoderPort(),
            renderer_port=renderer,
            vision_port=FakeVisionCriticPort(),
            session_service=svc,
            artifact_store=store,
        )
        draft = await draft_orch.start(
            brief=brief,
            reviews_dir=tmp_path / "reviews",
            visual_style=style,
            aspect_profile=aspect,
            output_dir=str(tmp_path / "out"),
        )
        assert draft.pending_interrupt is not None
        # Seed ASR alignments from persisted Stage A packs before resuming Stage B/C.
        state = await load_session_state(svc, draft.session_id)
        resume_orch = StudioGraphOrchestrator(
            routing=get_model_routing_profile("local_l4_v2"),
            script_port=FakeScriptSynthesisPort(),
            tts_port=FakeTtsPort(),
            transcription_port=_seed_dry_run_asr(state),
            coder_port=FakeSceneCoderPort(),
            renderer_port=renderer,
            vision_port=FakeVisionCriticPort(),
            session_service=svc,
            artifact_store=store,
        )
        final = await resume_orch.resume(
            session_id=draft.session_id,
            interrupt_id=draft.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": ""},
        )
        # Confirm both Stage A/B/C completion and persisted Track B media artifacts.
        assert final.status.value == "COMPLETED"
        assert len(final.locale_results) == len(locales)
        assert len(vis_fake.calls) >= 1
        assert len(sfx_fake.calls) >= 1
        saved = await store.list_artifacts(session_id="e2e-enrich")
        assert any(name.startswith("media/keyframe_") for name in saved)
        assert any(name.startswith("media/sfx_") for name in saved)

    asyncio.run(_run())


# 8. Verify CLI flag parsing and `run_studio_smoke` with Track B dry-run flags.
def test_cli_media_enrichment_flags_and_smoke(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Confirm parser flags exist on Studio commands and dry-run smoke completes.

    Args:
        tmp_path: Pytest temporary directory for the smoke SQLite DB.
        capsys: Pytest stdout/stderr capture fixture.
    """
    parser = lucidia_tool.build_parser()
    for cmd in ("studio-draft", "studio-resume", "studio-smoke"):
        extra = (
            ["brief.json"]
            if cmd == "studio-draft"
            else ["--session-id", "s1", "--interrupt-id", "i1"]
            if cmd == "studio-resume"
            else []
        )
        ns = parser.parse_args(
            [
                cmd,
                *extra,
                "--media-worker-profile",
                "local_t4_v2",
                "--enable-keyframes",
                "--enable-broll",
                "--enable-sfx",
                "--media-worker-url",
                "http://127.0.0.1:8090",
            ]
        )
        assert ns.media_worker_profile == "local_t4_v2"
        assert ns.enable_keyframes is True
        assert ns.enable_broll is True
        assert ns.enable_sfx is True

    # Run full dry-run CLI smoke path verifying zero errors with all flags active.
    smoke_args = parser.parse_args(
        [
            "studio-smoke",
            "--dry-run-studio",
            "--aspect",
            "9:16",
            "--enable-keyframes",
            "--enable-broll",
            "--enable-sfx",
        ]
    )
    with SqliteRepository(str(tmp_path / "cli.db")) as repo:
        asyncio.run(run_studio_smoke(smoke_args, repo))
    out = capsys.readouterr().out
    assert "STUDIO_SMOKE_OK COMPLETED" in out


# 9. Verify `colab_media_worker_server` loopback enforcement and pure dispatch routes.
def test_colab_media_worker_server_loopback_and_dispatch() -> None:
    """Reject wildcard binds and verify `/health`, `/generate/*`, `400`, `404`, `413`."""
    # Never allow exposing local GPU sidecar outside loopback or on invalid ports.
    with pytest.raises(ValueError, match="loopback"):
        build_worker_server(host="0.0.0.0", generators={})
    with pytest.raises(ValueError, match="port"):
        build_worker_server(port=-1, generators={})

    profile = get_media_worker_profile("local_l4_v2")
    gens = {
        "image": lambda p: _fake_png_bytes(int(p.get("seed", 1))),
        "video": lambda p: _fake_mp4_bytes(int(p.get("seed", 2))),
        "sfx": lambda p: _fake_wav_bytes(int(p.get("seed", 3)), float(p["duration_seconds"])),
    }

    st, ct, body = dispatch_worker_request("GET", "/health", b"", profile=profile, generators=gens)
    assert (st, ct) == (200, "application/json")
    health = json.loads(body)
    assert health["profile_id"] == "local_l4_v2"
    assert health["loaded_modalities"] == ["image", "sfx", "video"]

    # Valid image, video, and SFX requests return proper MIME types and magic bytes.
    st_i, ct_i, b_i = dispatch_worker_request(
        "POST",
        "/generate/image",
        json.dumps({"prompt": "desk", "width": 512, "height": 512, "seed": 7}).encode(),
        profile=profile,
        generators=gens,
    )
    assert (st_i, ct_i) == (200, "image/png") and b_i.startswith(b"\x89PNG\r\n\x1a\n")

    st_v, ct_v, b_v = dispatch_worker_request(
        "POST",
        "/generate/video",
        json.dumps(
            {"prompt": "clouds", "width": 512, "height": 512, "duration_seconds": 2.0, "seed": 9}
        ).encode(),
        profile=profile,
        generators=gens,
    )
    assert (st_v, ct_v) == (200, "video/mp4") and b_v[4:8] == b"ftyp"

    st_s, ct_s, b_s = dispatch_worker_request(
        "POST",
        "/generate/sfx",
        json.dumps({"prompt": "whoosh", "duration_seconds": 1.0, "seed": 5}).encode(),
        profile=profile,
        generators=gens,
    )
    assert (st_s, ct_s) == (200, "audio/wav") and b_s[:4] == b"RIFF"

    # Verify error guards: 404 unknown, 405 wrong verb, 400 bad JSON/dims, 413 oversized.
    assert dispatch_worker_request("GET", "/nope", b"", profile=profile, generators=gens)[0] == 404
    assert (
        dispatch_worker_request("GET", "/generate/image", b"", profile=profile, generators=gens)[0]
        == 405
    )
    assert (
        dispatch_worker_request(
            "POST", "/generate/image", b"{bad", profile=profile, generators=gens
        )[0]
        == 400
    )
    assert (
        dispatch_worker_request(
            "POST",
            "/generate/image",
            json.dumps({"prompt": "x", "width": 513, "height": 512}).encode(),
            profile=profile,
            generators=gens,
        )[0]
        == 400
    )
    assert (
        dispatch_worker_request(
            "POST",
            "/generate/sfx",
            json.dumps({"prompt": "whoosh", "duration_seconds": 99.0}).encode(),
            profile=profile,
            generators=gens,
        )[0]
        == 400
    )
    assert (
        dispatch_worker_request(
            "POST", "/generate/image", b"a" * 70_000, profile=profile, generators=gens
        )[0]
        == 413
    )


# 10. Verify Turbo diffusers kwargs and EnrichingRendererAdapter preview_quality=None/-qm.
def test_turbo_kwargs_and_enricher_preview_resolution() -> None:
    """Confirm Turbo models default to 9 steps / CFG 0.0 and None/-qm resolve accurately."""
    from src.adapters.colab_media_worker_server import _build_image_generation_kwargs

    turbo_kw = _build_image_generation_kwargs(
        "Tongyi-MAI/Z-Image-Turbo",
        {
            "prompt": "clean editorial diagram",
            "negative_prompt": "text",
            "width": 1024,
            "height": 576,
        },
        "gen",
    )
    assert turbo_kw["num_inference_steps"] == 9
    assert turbo_kw["guidance_scale"] == 0.0
    assert "negative_prompt" not in turbo_kw

    std_kw = _build_image_generation_kwargs(
        "black-forest-labs/FLUX.2-klein-4B",
        {"prompt": "clean diagram", "negative_prompt": "text", "width": 1024, "height": 576},
        "gen",
    )
    assert "num_inference_steps" not in std_kw
    assert std_kw["negative_prompt"] == "text"

    captured: list[tuple[int, tuple[int, int] | None]] = []

    class _SpyEnricher:
        """Minimal enricher spy capturing `(fps, canvas_size)` passed by the decorator."""

        config = MediaEnrichmentConfig(enabled=True, enable_keyframes=True)

        async def aclose(self) -> None:
            """No-op shutdown hook matching `StudioMediaEnricher`."""
            return None

        async def enrich_rendered_video(
            self,
            base_video_path: str,
            blueprint: Any,
            alignment: Any,
            *,
            work_dir: Path,
            audio_path: str | None = None,
            base_postprod_config: Any = None,
            fps: int = 60,
            canvas_size: tuple[int, int] | None = None,
            compose_video: bool = True,
        ) -> Any:
            """Record resolved fps/canvas_size and return unmodified base MP4 path.

            Args:
                base_video_path: Input rendered MP4 path.
                blueprint: Ignored storyboard blueprint.
                alignment: Ignored alignment track.
                work_dir: Ignored workspace directory.
                audio_path: Ignored narration WAV path.
                base_postprod_config: Ignored audio postprod config.
                fps: Captured target frame rate.
                canvas_size: Captured preview canvas dimensions.
                compose_video: Ignored compositing toggle.

            Returns:
                Lightweight stub carrying `composited_video_path`.
            """
            del blueprint, alignment, work_dir, audio_path, base_postprod_config, compose_video
            captured.append((fps, canvas_size))
            return type("R", (), {"composited_video_path": base_video_path})()

    class _PreviewInner(FakeRendererPort):
        """Fake renderer exposing `-qm` preview flags like `ManimRendererAdapter`."""

        _preview_quality = True
        _preview_flag = "-qm"

    async def _run() -> None:
        """Invoke `render_scene` with `preview_quality=None` to verify fallback resolution."""
        wrapped = EnrichingRendererAdapter(
            inner=_PreviewInner(),
            enricher=_SpyEnricher(),
            skip_compositing_on_dry_run=True,
        )
        # Expect Manim -qm preview dimensions (1280x720) at 30fps when None is passed.
        await wrapped.render_scene(
            "ok",
            _make_blueprint(),
            _make_pack(),
            _make_alignment(),
            "/tmp/a.wav",
            preview_quality=None,
        )

    # Confirm Turbo kwargs and None/-qm preview resolution match runtime expectations.
    asyncio.run(_run())
    assert captured == [(30, (1280, 720))]


# 11. Verify soft subtitle preservation, two-pass cue priority, session isolation, and guards.
def test_audit_hardening_cues_sessions_mux_guards_and_aclose(tmp_path: Path) -> None:
    """Cover PR #39 Zero-Trust audit fixes across planner, enricher, QA, sidecar, and graph.

    Args:
        tmp_path: Pytest temporary directory for synthetic media and telemetry files.
    """
    import re

    from src.adapters.ffmpeg_postprod import AudioPostProdConfig
    from src.adapters.studio_media_enricher import _mix_and_mux_sfx
    from src.ports.studio_port import RenderResult
    from src.studio.models import SceneArtifact

    # Two-pass planner reserves late explicit Beat 4 visual & SFX cues before Beat 2/3 defaults.
    beats = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="Hook",
            visual_archetype="callout",
        ),
        SceneBeatSpec(
            beat_id="b2_flow",
            string_keys=("k2",),
            visual_intent="Flow",
            visual_archetype="diagram",
        ),
        SceneBeatSpec(
            beat_id="b3_cards",
            string_keys=("k3",),
            visual_intent="Cards",
            visual_archetype="cards",
        ),
        SceneBeatSpec(
            beat_id="b4_late_cue",
            string_keys=("k4",),
            visual_intent="Late",
            visual_archetype="diagram",
            media_cue=BeatMediaCue(kind="keyframe", prompt="Explicit late keyframe"),
        ),
        SceneBeatSpec(
            beat_id="b5_late_sfx",
            string_keys=("k5",),
            visual_intent="Outro",
            visual_archetype="diagram",
            media_cue=BeatMediaCue(kind="sfx", prompt="Explicit late chime"),
        ),
    )
    al5 = _make_alignment(
        spans=(
            BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=2.0),
            BeatSpan(beat_id="b2_flow", start_seconds=2.0, end_seconds=4.0),
            BeatSpan(beat_id="b3_cards", start_seconds=4.0, end_seconds=6.0),
            BeatSpan(beat_id="b4_late_cue", start_seconds=6.0, end_seconds=8.0),
            BeatSpan(beat_id="b5_late_sfx", start_seconds=8.0, end_seconds=10.0),
        ),
        total_duration=10.0,
    )
    cfg = MediaEnrichmentConfig(
        enabled=True, enable_keyframes=True, enable_sfx=True, max_visual_overlays=2
    )
    plan = plan_media_enrichment(_make_blueprint(beats=beats), al5, cfg)
    # Explicit Beat 4 stays ordered after Beat 1 backfill.
    assert [j.beat_id for j in plan.visual_jobs] == ["b1_intro_hook", "b4_late_cue"]
    # Explicit Beat 5 SFX is reserved before Beat 3 default whoosh.
    assert [r.beat_id for r in plan.sfx_requests] == ["b1_intro_hook", "b2_flow", "b5_late_sfx"]

    # Sidecar validates optional seed, num_inference_steps, and guidance_scale fail-closed.
    profile = get_media_worker_profile("local_l4_v2")
    gens = {"image": lambda p: _fake_png_bytes(int(p.get("seed", 1)))}
    for bad_extra in (
        {"seed": -1},
        {"seed": True},
        {"num_inference_steps": 99},
        {"guidance_scale": 25.0},
        {"guidance_scale": -0.5},
    ):
        body = json.dumps({"prompt": "ok", "width": 512, "height": 512, **bad_extra}).encode()
        assert (
            dispatch_worker_request(
                "POST", "/generate/image", body, profile=profile, generators=gens
            )[0]
            == 400
        )

    # _mix_and_mux_sfx rejects blank, leading '-', protocol URLs, and self-collision paths.
    async def _run_audit_async() -> None:
        """Exercise async guards, scene session isolation, QA refresh, and aclose."""
        runner = _FakeFfmpegRunner()
        for bad_vid, bad_aud in (
            ("   ", "/tmp/a.wav"),
            ("-evil.mp4", "/tmp/a.wav"),
            ("https://example.com/v.mp4", "/tmp/a.wav"),
            (str(tmp_path / "base.mp4"), "ftp://example.com/a.wav"),
        ):
            with pytest.raises(RenderError):
                await _mix_and_mux_sfx(
                    video_path=bad_vid,
                    audio_path=bad_aud,
                    work_dir=tmp_path,
                    postprod_config=AudioPostProdConfig(),
                    runner=runner,
                    ffmpeg_bin="ffmpeg",
                )

        # Sanitizer normalizes unsafe chars into AdkArtifactStoreAdapter-safe session IDs.
        from src.adapters.studio_media_enricher import _derive_scene_session_id

        sanitized = _derive_scene_session_id("///brief:a", "scene/1")
        assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", sanitized)
        assert ".." not in _derive_scene_session_id("a..b", "c..d")

        # Default session_id isolates distinct scenes using AdkArtifactStoreAdapter-safe IDs.
        store = FakeArtifactStorePort()
        enricher = StudioMediaEnricher(
            MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
            visual_port=FakeVisualAssetPort(),
            artifact_store=store,
        )
        bp_a = _make_blueprint(brief_id="brief-a", scene_id="scene-1")
        bp_b = _make_blueprint(brief_id="brief-b", scene_id="scene-2")
        ra = await enricher.prepare_assets(bp_a, _make_alignment(), output_dir=str(tmp_path / "m"))
        rb = await enricher.prepare_assets(bp_b, _make_alignment(), output_dir=str(tmp_path / "m"))
        sid_a, sid_b = ra.artifact_refs[0].session_id, rb.artifact_refs[0].session_id
        assert sid_a != sid_b
        assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", sid_a)
        assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", sid_b)

        # EnrichingRendererAdapter refreshes contact_sheet_path and frame_telemetry post-overlay.
        base_mp4 = tmp_path / "scene-b3-1" / "fr-FR" / "base.mp4"
        base_mp4.parent.mkdir(parents=True, exist_ok=True)
        base_mp4.write_bytes(b"base-mp4")
        narr_wav = tmp_path / "narr.wav"
        narr_wav.write_bytes(_fake_wav_bytes(1, 0.5))

        class _SheetRunner(_FakeFfmpegRunner):
            """Extends fake FFmpeg runner to emit raw 160x90 grayscale telemetry bytes."""

            async def run(
                self,
                argv: Sequence[str],
                *,
                cwd: Path,
                env: Mapping[str, str],
                timeout_seconds: float,
                input_text: str | None = None,
            ) -> SubprocessResult:
                """Write fake PNG sheet and 160x90 gray bytes when invoked for contact sheet."""
                res = await super().run(
                    argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds, input_text=input_text
                )
                if argv[-1].endswith("telemetry.gray"):
                    # Emit 4 frames * 160 * 90 = 57600 bytes of non-black mid-gray luma.
                    Path(argv[-1]).write_bytes(bytes([128]) * (160 * 90 * 4))
                    sheet_arg = next(tok for tok in argv if tok.endswith("_enriched_sheet.png"))
                    Path(sheet_arg).write_bytes(_fake_png_bytes(42))
                return res

        class _FileInner:
            """Fake inner renderer returning an existing base MP4 path."""

            async def render_scene(
                self,
                source_code: str,
                blueprint: SceneBlueprint,
                script_pack: LocalizedScriptPack,
                alignment: AlignmentTrack,
                audio_path: str,
                *,
                output_dir: str | None = None,
                preview_quality: bool | None = None,
            ) -> RenderResult:
                """Return synthetic `RenderResult` referencing `base_mp4`."""
                del source_code, alignment, audio_path, output_dir, preview_quality
                art = SceneArtifact(
                    scene_id=blueprint.scene_id,
                    locale=script_pack.locale,
                    visual_style=blueprint.visual_style,
                    source_code="ok",
                    preview_path=str(base_mp4),
                    contact_sheet_path=str(base_mp4.parent / "old_sheet.png"),
                    final_mp4_path=str(base_mp4),
                )
                return RenderResult(artifact=art, frame_telemetry=(), scene_duration_seconds=12.0)

        sheet_runner = _SheetRunner()
        qa_enricher = StudioMediaEnricher(
            MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
            visual_port=FakeVisualAssetPort(),
            compositor_runner=sheet_runner,
        )
        wrapped = EnrichingRendererAdapter(inner=_FileInner(), enricher=qa_enricher)
        enriched_res = await wrapped.render_scene(
            "ok",
            _make_blueprint(),
            _make_pack(),
            _make_alignment(),
            str(narr_wav),
            output_dir=str(tmp_path),
            preview_quality=False,
        )
        assert enriched_res.artifact.contact_sheet_path is not None
        assert enriched_res.artifact.contact_sheet_path.endswith("_enriched_sheet.png")
        assert len(enriched_res.frame_telemetry) >= 1
        assert len(sheet_runner.commands) == 2

        # Public StudioGraphOrchestrator.aclose() delegates cleanly to renderer.aclose().
        closed: list[bool] = []

        class _ClosableRenderer(FakeRendererPort):
            """Fake renderer recording async `aclose()` invocations."""

            async def aclose(self) -> None:
                """Mark renderer closed."""
                closed.append(True)

        orch = StudioGraphOrchestrator(
            routing=get_model_routing_profile("local_l4_v2"),
            script_port=FakeScriptSynthesisPort(),
            tts_port=FakeTtsPort(),
            transcription_port=_seed_dry_run_asr(None),
            coder_port=FakeSceneCoderPort(),
            renderer_port=_ClosableRenderer(),
            vision_port=FakeVisionCriticPort(),
        )
        await orch.aclose()
        assert closed == [True]

    asyncio.run(_run_audit_async())
