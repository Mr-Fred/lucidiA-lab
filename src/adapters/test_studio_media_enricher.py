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
from types import SimpleNamespace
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
    class _GuardedSocket(_ORIG_SOCKET):
        """Socket subclass blocking direct construction outside event-loop `socketpair`."""

        def __new__(
            cls,
            family: int = socket.AF_INET,
            type_: int = socket.SOCK_STREAM,
            proto: int = 0,
            fileno: int | None = None,
        ) -> _GuardedSocket:
            """Allocate a socket strictly while `_guarded_socketpair` is active.

            Args:
                family: Socket address family.
                type_: Socket type constant.
                proto: Protocol number.
                fileno: Optional pre-existing file descriptor from `socketpair`.

            Returns:
                Self-pipe socket created strictly during `_guarded_socketpair`.

            Raises:
                AssertionError: On any direct socket construction attempt.
            """
            # Allow socket allocation solely inside `_guarded_socketpair`.
            if (
                sys.platform == "win32"
                and in_self_pipe
                and family in {socket.AF_INET, socket.AF_INET6}
            ):
                return super().__new__(cls)
            if (
                sys.platform != "win32"
                and in_self_pipe
                and family == getattr(socket, "AF_UNIX", None)
                and fileno is not None
            ):
                return super().__new__(cls)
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
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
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
        # Skip stub writes for FFmpeg null-sink outputs (e.g. blackdetect pass).
        if argv[-1] == "-":
            return SubprocessResult(returncode=0, stdout="", stderr="")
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

    # Portrait 9:16 uses slot-matched 896x640 pip_card dims and 576x1024 backdrop dims.
    bp_port = _make_blueprint(aspect=AspectProfile.PORTRAIT_9X16)
    al_empty = _make_alignment(spans=(), total_duration=16.0)
    plan_p = plan_media_enrichment(bp_port, al_empty, cfg)
    assert plan_p.visual_jobs[0].visual_request is not None
    assert (
        plan_p.visual_jobs[0].visual_request.width,
        plan_p.visual_jobs[0].visual_request.height,
    ) == (
        896,
        640,
    )
    assert (plan_p.visual_jobs[0].start_seconds, plan_p.visual_jobs[0].end_seconds) == (0.0, 4.0)

    # Remotion 16:9 uses 1024x576 backdrop and slot-matched 768x768 pip_card dimensions.
    rem_dims_plan = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, aspect=AspectProfile.LANDSCAPE_16X9),
        al,
        MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_broll=False),
    )
    assert rem_dims_plan.visual_jobs[0].visual_request is not None
    assert (
        rem_dims_plan.visual_jobs[0].visual_request.width,
        rem_dims_plan.visual_jobs[0].visual_request.height,
    ) == (1024, 576)
    assert rem_dims_plan.visual_jobs[1].visual_request is not None
    assert (
        rem_dims_plan.visual_jobs[1].visual_request.width,
        rem_dims_plan.visual_jobs[1].visual_request.height,
    ) == (768, 768)

    # Explicit beat.media_cue overrides default archetype selection and sanitizes prompt tokens.
    cue_beats = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="Ignored intent",
            visual_archetype="callout",
            media_cue=BeatMediaCue(
                kind="keyframe",
                prompt='Browser inspector "Agentic Era" 58/42 split card footer',
                mode="cutaway",
                ken_burns=True,
            ),
        ),
    )
    plan_c = plan_media_enrichment(_make_blueprint(beats=cue_beats), al, cfg)
    assert plan_c.visual_jobs[0].mode == "cutaway"
    assert plan_c.visual_jobs[0].ken_burns is True
    assert plan_c.visual_jobs[0].visual_request is not None
    sanitized_p = plan_c.visual_jobs[0].visual_request.prompt
    assert sanitized_p.startswith("Browser inspector.")
    for leaked in ('"Agentic Era"', "58/42", " split", " card", " footer"):
        assert leaked not in sanitized_p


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
        # Expect 4 FFmpeg steps: overlay compositor, loudnorm pass1, SFX mix, final audio mux.
        assert len(runner.commands) == 4
        overlay_cmd = " ".join(runner.commands[0])
        assert "overlay=" in overlay_cmd
        assert "-map 0:a?" in overlay_cmd
        assert runner.commands[1][-3:] == ["-f", "null", "-"]
        assert "amix=inputs=" in " ".join(runner.commands[2])
        assert "-map 0:v:0 -map 1:a:0" in " ".join(runner.commands[3])
        assert "-map 0:s?" in " ".join(runner.commands[3])
        assert "-c:s copy" in " ".join(runner.commands[3])
        assert "-ac 2" in " ".join(runner.commands[3])
        assert "-shortest" not in runner.commands[3]
        assert "-ar 48000" in " ".join(runner.commands[3])
        assert "-movflags +faststart" in " ".join(runner.commands[3])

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
                if "rawvideo" in argv:
                    # Emit 4 frames * 160 * 90 = 57600 bytes of non-black mid-gray luma.
                    Path(argv[argv.index("rawvideo") + 1]).write_bytes(
                        bytes([128]) * (160 * 90 * 4)
                    )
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


# Hermetic TSX scene passing static_guard, remotion_linter, and beatMedia prop checks.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_VALID_REMOTION_TSX = (
    "import React from 'react';\n"
    "import { Sequence, useCurrentFrame } from 'remotion';\n"
    "import { HeroCallout, StageFrame, createBeatClock, createStringLookup, "
    "resolvePalette } from './kit';\n"
    "import type { SceneInputProps } from './kit';\n"
    "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
    "  const frame = useCurrentFrame();\n"
    "  const palette = resolvePalette(props.palette);\n"
    "  const clock = createBeatClock(props.alignment, props.fps);\n"
    "  const t = createStringLookup(props.strings);\n"
    "  const b1 = clock.beatWindow('b1_intro_hook');\n"
    "  return (\n"
    "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
    "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
    "direction={props.direction} fontFamily={props.fontFamily} "
    "progress={clock.progressAtFrame(frame)} attributionFooter={props.attributionFooter} "
    'beatMedia={props.mediaAssets?.["b1_intro_hook"]}>\n'
    "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
    "icon='cpu' title={t('k_title')} />\n"
    "      </StageFrame>\n"
    "    </Sequence>\n"
    "  );\n"
    "};\n"
)


# Hermetic SubprocessRunner simulating Remotion CLI, FFprobe, and FFmpeg stages.
class _FakeRemotionPipelineRunner:
    """Record Remotion/FFmpeg commands and emit stub outputs without real binaries."""

    def __init__(self) -> None:
        """Initialize empty command capture list."""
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
        """Record command argv and materialize minimal Remotion/FFmpeg stub files."""
        del cwd, env, timeout_seconds, input_text
        cmd = list(argv)
        self.commands.append(cmd)
        is_remotion = (
            any("remotion" in Path(a).name.lower() for a in cmd[:3]) and "render" in cmd[1:4]
        )
        if is_remotion:
            # Materialize dummy Remotion MP4 at the target positional output path.
            out_mp4 = Path(cmd[cmd.index("render") + 3])
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            out_mp4.write_bytes(b"fake-remotion-mp4")
            return SubprocessResult(0, "rendered", "")
        exe = Path(cmd[0]).name
        if "ffprobe" in exe:
            # Return fixed 12.0s duration matching the multi-beat test alignment.
            return SubprocessResult(0, "12.0\n", "")
        if "ffmpeg" in exe and "rawvideo" in cmd:
            # Emit stub contact-sheet PNG and non-blank grayscale frames for Gate A.
            sheet_png = next((Path(a) for a in cmd if a.endswith(".png")), None)
            if sheet_png is not None:
                sheet_png.parent.mkdir(parents=True, exist_ok=True)
                sheet_png.write_bytes(_fake_png_bytes(1))
            gray_path = Path(cmd[cmd.index("rawvideo") + 1])
            scale_tok = next(tok for tok in cmd if "scale=" in tok and "format=gray" in tok)
            dims = scale_tok.split("scale=")[1].split(",")[0].split(":")
            w, h = int(dims[0]), int(dims[1])
            gray_path.parent.mkdir(parents=True, exist_ok=True)
            gray_path.write_bytes(bytes([48] * (w * h * 4)))
            return SubprocessResult(0, "", "")
        if "ffmpeg" in exe:
            # Skip stub writes for FFmpeg null-sink outputs (e.g. loudnorm Pass 1).
            if cmd[-1] == "-":
                return SubprocessResult(0, "", "")
            # Write stub WAV or MP4 output for postprod, mux, or overlay commands.
            out_path = Path(cmd[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"fake-ffmpeg-out")
            return SubprocessResult(0, "", "")
        return SubprocessResult(0, "", "")


# 11b. Verify explicit Flux2KleinPipeline resolution, negative_prompt guard, and distilled defaults.
def test_colab_worker_flux2klein_and_negative_prompt_filter() -> None:
    """Confirm `Flux2KleinPipeline` selection, kwarg filtering, and distilled step/CFG defaults."""

    from src.adapters.colab_media_worker_server import (
        _filter_pipe_call_kwargs,
        _resolve_diffusers_pipeline_cls,
    )

    # Verify explicit pipeline resolution avoids AutoPipeline kolors/jit crashes.
    class _FakeDiffusers:
        Flux2KleinPipeline = object()
        ZImagePipeline = object()
        AutoPipelineForText2Image = object()

    assert (
        _resolve_diffusers_pipeline_cls(_FakeDiffusers, "black-forest-labs/FLUX.2-klein-4B")
        is _FakeDiffusers.Flux2KleinPipeline
    )
    assert (
        _resolve_diffusers_pipeline_cls(_FakeDiffusers, "Tongyi-MAI/Z-Image-Turbo")
        is _FakeDiffusers.ZImagePipeline
    )
    assert (
        _resolve_diffusers_pipeline_cls(_FakeDiffusers, "stabilityai/sdxl-turbo")
        is _FakeDiffusers.AutoPipelineForText2Image
    )

    # Drop negative_prompt on pipelines lacking it or **kwargs; keep when **kwargs accepted.
    class _StrictPipe:
        def __call__(self, prompt: str, width: int, height: int) -> Any:
            return (prompt, width, height)

    class _VarKwPipe:
        def __call__(self, prompt: str, **kwargs: Any) -> Any:
            return (prompt, kwargs)

    # Distilled pipelines (e.g. FLUX.2-klein-4B) default to 4 steps / CFG 1.0 when unset.
    class _DistilledPipe:
        config = SimpleNamespace(is_distilled=True)

        def __call__(
            self,
            prompt: str,
            width: int,
            height: int,
            num_inference_steps: int = 50,
            guidance_scale: float = 4.0,
        ) -> Any:
            return (prompt, width, height, num_inference_steps, guidance_scale)

    raw_kw = {"prompt": "hi", "width": 512, "height": 512, "negative_prompt": "bad"}
    assert "negative_prompt" not in _filter_pipe_call_kwargs(_StrictPipe(), raw_kw)
    assert "negative_prompt" in _filter_pipe_call_kwargs(_VarKwPipe(), raw_kw)
    distilled_kw = _filter_pipe_call_kwargs(_DistilledPipe(), raw_kw)
    assert "negative_prompt" not in distilled_kw
    assert distilled_kw["num_inference_steps"] == 4
    assert distilled_kw["guidance_scale"] == 1.0


# 12. Verify planner defaults for REMOTION_MOTION vs MANIM_TECHNICAL and cue overrides.
def test_plan_media_enrichment_remotion_vs_manim_defaults() -> None:
    """Apply backdrop/Ken-Burns defaults for Remotion while preserving cues and Manim."""
    beats = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k_title",),
            visual_intent="Hero intro hook",
            visual_archetype="callout",
        ),
        SceneBeatSpec(
            beat_id="b2_callout_mid",
            string_keys=("k_flow",),
            visual_intent="Mid-video callout emphasis",
            visual_archetype="callout",
        ),
        SceneBeatSpec(
            beat_id="b3_narrative",
            string_keys=("k_sum",),
            visual_intent="Narrative data stream diagram",
            visual_archetype="diagram",
        ),
    )
    al = _make_alignment(
        spans=(
            BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=4.0),
            BeatSpan(beat_id="b2_callout_mid", start_seconds=4.0, end_seconds=8.0),
            BeatSpan(beat_id="b3_narrative", start_seconds=8.0, end_seconds=12.0),
        ),
        total_duration=12.0,
    )
    cfg = MediaEnrichmentConfig(
        enabled=True, enable_keyframes=True, enable_broll=True, max_visual_overlays=3
    )

    # Remotion: Beat 0/callouts -> backdrop (0.38, ken_burns=True), narrative -> pip_card.
    rem_plan = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=beats), al, cfg
    )
    assert [j.beat_id for j in rem_plan.visual_jobs] == [
        "b1_intro_hook",
        "b2_callout_mid",
        "b3_narrative",
    ]
    b0, b1_callout, b2_narr = rem_plan.visual_jobs
    # Both hook (idx=0) and mid-scene callout beats default to 0.92 backdrop under radial scrim.
    assert (b0.mode, b0.opacity, b0.ken_burns) == ("backdrop", 0.92, True)
    assert (b1_callout.mode, b1_callout.opacity, b1_callout.ken_burns) == ("backdrop", 0.92, True)
    # Subsequent eligible narrative beats keep full-opacity pip_card with Ken Burns enabled.
    assert (b2_narr.mode, b2_narr.opacity, b2_narr.ken_burns) == ("pip_card", 1.0, True)

    # With keyframes off and broll on (cap raised explicitly above PR #52 default 1),
    # Remotion Beat 0/callouts fall back to broll backdrop.
    broll_only_cfg = MediaEnrichmentConfig(
        enabled=True,
        enable_keyframes=False,
        enable_broll=True,
        max_visual_overlays=3,
        max_broll_hero=3,
    )
    broll_only_plan = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=beats), al, broll_only_cfg
    )
    assert len(broll_only_plan.visual_jobs) == 3
    for idx_b in (0, 1):
        jb = broll_only_plan.visual_jobs[idx_b]
        assert (jb.kind, jb.mode, jb.opacity, jb.ken_burns) == ("broll", "backdrop", 0.92, True)

    # Explicit beat.media_cue overrides remain preserved on REMOTION_MOTION.
    cue_beats = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k_title",),
            visual_intent="Hook",
            visual_archetype="callout",
            media_cue=BeatMediaCue(
                kind="keyframe",
                prompt="Explicit PiP override",
                mode="pip_card",
                ken_burns=False,
                opacity=0.9,
            ),
        ),
        SceneBeatSpec(
            beat_id="b2_flow",
            string_keys=("k_flow",),
            visual_intent="Flow",
            visual_archetype="diagram",
            media_cue=BeatMediaCue(
                kind="broll",
                prompt="Explicit cutaway",
                mode="cutaway",
                ken_burns=False,
            ),
        ),
    )
    cue_al = _make_alignment(
        spans=(
            BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=5.0),
            BeatSpan(beat_id="b2_flow", start_seconds=5.0, end_seconds=10.0),
        ),
        total_duration=10.0,
    )
    cue_plan = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=cue_beats), cue_al, cfg
    )
    # Explicit Stage A media_cue fields override style-specific defaults cleanly.
    assert (
        cue_plan.visual_jobs[0].mode,
        cue_plan.visual_jobs[0].ken_burns,
        cue_plan.visual_jobs[0].opacity,
    ) == ("pip_card", False, 0.9)
    assert (cue_plan.visual_jobs[1].mode, cue_plan.visual_jobs[1].ken_burns) == ("cutaway", False)

    # Manim defaults stay pip_card, ken_burns=False, opacity=1.0.
    manim_plan = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.MANIM_TECHNICAL, beats=beats), al, cfg
    )
    # Confirm Manim post-render FFmpeg compositing defaults did not drift.
    for job in manim_plan.visual_jobs:
        assert (job.mode, job.ken_burns, job.opacity) == ("pip_card", False, 1.0)


# 13. Verify REMOTION_MOTION fast-fails, safe copy staging, symlink/traversal blocks, collisions.
def test_enriching_renderer_remotion_fast_fail_staging_and_collisions(tmp_path: Path) -> None:
    """Guard against static/slug bypasses, symlinks, traversals, stale files, and collisions."""
    from src.adapters.remotion_renderer_adapter import RemotionRendererAdapter
    from src.ports.media_worker_port import VisualAssetResult

    kit_dir = _REPO_ROOT / "lucidia_remotion_kit"
    narr_wav = tmp_path / "narr.wav"
    narr_wav.write_bytes(_fake_wav_bytes(1, 0.5))
    pack = _make_pack()
    al = _make_alignment()
    cfg = MediaEnrichmentConfig(
        enabled=True, enable_keyframes=True, enable_broll=True, enable_sfx=True
    )

    async def _run() -> None:
        """Exercise pre-prepare_assets fast-fails and remotion_public staging invariants."""
        # 1. StaticGuardError fast-fails BEFORE prepare_assets() runs (0 worker calls).
        vis_guard = FakeVisualAssetPort()
        vid_guard = FakeVideoGeneratorPort()
        sfx_guard = FakeSfxGeneratorPort()
        runner_guard = _FakeRemotionPipelineRunner()
        rem_guard = RemotionRendererAdapter(runner=runner_guard, kit_dir=kit_dir)
        wrapped_guard = EnrichingRendererAdapter(
            inner=rem_guard,
            enricher=StudioMediaEnricher(
                cfg, visual_port=vis_guard, video_port=vid_guard, sfx_port=sfx_guard
            ),
        )
        # Blocked TSX must abort prior to any image/video/SFX worker generation call.
        with pytest.raises(StaticGuardError):
            await wrapped_guard.render_scene(
                "import { Video } from 'remotion';\nfetch('https://evil.example');\n",
                _make_blueprint(style=VisualStyle.REMOTION_MOTION),
                pack,
                al,
                str(narr_wav),
                output_dir=str(tmp_path / "out_guard"),
            )
        assert vis_guard.calls == []
        assert vid_guard.calls == []
        assert sfx_guard.calls == []
        assert runner_guard.commands == []

        # 2. Unsafe blueprint.scene_id fast-fails with RenderError BEFORE prepare_assets().
        # Traversal scene slugs must never reach prepare_assets() or subprocess execution.
        with pytest.raises(RenderError, match="scene_id"):
            await wrapped_guard.render_scene(
                _VALID_REMOTION_TSX,
                _make_blueprint(scene_id="../escape", style=VisualStyle.REMOTION_MOTION),
                pack,
                al,
                str(narr_wav),
                output_dir=str(tmp_path / "out_slug"),
            )
        assert vis_guard.calls == []
        assert vid_guard.calls == []
        assert sfx_guard.calls == []

        # 3. Symlinked cue file and traversal basename are rejected during staging.
        real_png = tmp_path / "real_asset.png"
        real_png.write_bytes(_fake_png_bytes(7))
        sym_png = tmp_path / "sym_asset.png"
        sym_png.symlink_to(real_png)
        # Construct symlinked and traversal-named results to verify staging containment.
        sym_res = VisualAssetResult(
            beat_id="b1_intro_hook",
            image_path=str(sym_png),
            mime_type="image/png",
            width=1024,
            height=576,
            seed=1,
            sha256="a" * 64,
            model_name="fake-img",
        )
        trav_res = VisualAssetResult(
            beat_id="b1_intro_hook",
            image_path="..",
            mime_type="image/png",
            width=1024,
            height=576,
            seed=2,
            sha256="b" * 64,
            model_name="fake-img",
        )
        # Each unsafe asset path must fail with RenderError before launching Remotion.
        for bad_res in (sym_res, trav_res):
            bad_runner = _FakeRemotionPipelineRunner()
            bad_rem = RemotionRendererAdapter(runner=bad_runner, kit_dir=kit_dir)
            bad_wrapped = EnrichingRendererAdapter(
                inner=bad_rem,
                enricher=StudioMediaEnricher(
                    MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
                    visual_port=FakeVisualAssetPort(outcomes=[bad_res]),
                ),
            )
            with pytest.raises(RenderError):
                await bad_wrapped.render_scene(
                    _VALID_REMOTION_TSX,
                    _make_blueprint(style=VisualStyle.REMOTION_MOTION),
                    pack,
                    al,
                    str(narr_wav),
                    output_dir=str(tmp_path / "out_bad_cue"),
                )
            assert bad_runner.commands == []

        # 4. Copy staging cleans stale files and disambiguates basename collisions across cues.
        src_a = tmp_path / "src_a" / "shared.png"
        src_b = tmp_path / "src_b" / "shared.png"
        src_a.parent.mkdir(parents=True, exist_ok=True)
        src_b.parent.mkdir(parents=True, exist_ok=True)
        bytes_a = _fake_png_bytes(10)
        bytes_b = _fake_png_bytes(20)
        src_a.write_bytes(bytes_a)
        src_b.write_bytes(bytes_b)
        # Both beats return different files sharing the identical basename "shared.png".
        res_a = VisualAssetResult(
            beat_id="b1_intro_hook",
            image_path=str(src_a),
            mime_type="image/png",
            width=1024,
            height=576,
            seed=10,
            sha256="c" * 64,
            model_name="fake-img",
        )
        res_b = VisualAssetResult(
            beat_id="b2_flow",
            image_path=str(src_b),
            mime_type="image/png",
            width=1024,
            height=576,
            seed=20,
            sha256="d" * 64,
            model_name="fake-img",
        )
        out_col = tmp_path / "out_col"
        work_col = (out_col / "scene-b3-1" / "fr-FR").resolve()
        # Seed a stale artifact inside remotion_public/media to verify clean reset.
        stale_file = work_col / "remotion_public" / "media" / "stale_old.png"
        stale_file.parent.mkdir(parents=True, exist_ok=True)
        stale_file.write_bytes(b"stale")

        col_runner = _FakeRemotionPipelineRunner()
        col_rem = RemotionRendererAdapter(runner=col_runner, kit_dir=kit_dir)
        col_wrapped = EnrichingRendererAdapter(
            inner=col_rem,
            enricher=StudioMediaEnricher(
                MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_broll=False),
                visual_port=FakeVisualAssetPort(outcomes=[res_a, res_b]),
            ),
        )
        await col_wrapped.render_scene(
            _VALID_REMOTION_TSX,
            _make_blueprint(style=VisualStyle.REMOTION_MOTION),
            pack,
            al,
            str(narr_wav),
            output_dir=str(out_col),
            preview_quality=True,
        )
        # Confirm stale files were removed and colliding basenames staged as unique copies.
        assert not stale_file.exists()
        props = json.loads((work_col / "input_props.json").read_text(encoding="utf-8"))
        media_assets = props["mediaAssets"]
        src1 = media_assets["b1_intro_hook"]["src"]
        src2 = media_assets["b2_flow"]["src"]
        assert src1.startswith("media/") and src2.startswith("media/")
        assert src1 != src2
        staged1 = work_col / "remotion_public" / src1
        staged2 = work_col / "remotion_public" / src2
        # Staged assets must be physical copies (never symlinks) matching original bytes.
        assert staged1.is_file() and not staged1.is_symlink()
        assert staged2.is_file() and not staged2.is_symlink()
        assert staged1.read_bytes() == bytes_a
        assert staged2.read_bytes() == bytes_b

    asyncio.run(_run())


# 14. Verify single-pass Remotion composition, dispatch, BGM preservation, SFX-only, and Manim.
def test_enriching_renderer_remotion_native_single_pass_dispatch_bgm_and_sfx_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover StyleDispatch forwarding, zero overlay FFmpeg calls, BGM, SFX-only, and Manim."""
    from src.adapters import _enriching_renderer_adapter as era_mod
    from src.adapters import studio_media_enricher as sme_mod
    from src.adapters.ffmpeg_postprod import AudioPostProdConfig
    from src.adapters.manim_renderer_adapter import ManimRendererAdapter
    from src.adapters.remotion_renderer_adapter import (
        RemotionRendererAdapter,
        StyleDispatchRendererAdapter,
    )
    from src.ports.studio_port import RenderResult
    from src.studio.models import SceneArtifact

    kit_dir = _REPO_ROOT / "lucidia_remotion_kit"
    narr_wav = tmp_path / "narr.wav"
    narr_wav.write_bytes(_fake_wav_bytes(1, 0.5))
    bgm_wav = tmp_path / "bgm.wav"
    bgm_wav.write_bytes(_fake_wav_bytes(9, 1.0))
    pack = _make_pack()
    al = _make_alignment()

    async def _run() -> None:
        """Run native dispatch, BGM preservation, SFX-only, dry-run, and Manim checks."""
        # 1. Single-pass native composition through StyleDispatchRendererAdapter.remotion.
        overlay_calls: list[str] = []

        async def _forbid_overlay(*args: Any, **kwargs: Any) -> str:
            """Fail test if post-render FFmpeg overlay compositor is invoked for Remotion."""
            del args, kwargs
            overlay_calls.append("compose_media_overlays")
            raise AssertionError("compose_media_overlays must not run for REMOTION_MOTION")

        async def _forbid_sfx_mux(*args: Any, **kwargs: Any) -> str:
            """Fail test if post-render FFmpeg SFX mux is invoked for Remotion."""
            del args, kwargs
            overlay_calls.append("_mix_and_mux_sfx")
            raise AssertionError("_mix_and_mux_sfx must not run for REMOTION_MOTION")

        async def _forbid_refresh(*args: Any, **kwargs: Any) -> Any:
            """Fail test if post-overlay QA refresh is invoked for Remotion."""
            del args, kwargs
            overlay_calls.append("_refresh_enriched_qa")
            raise AssertionError("_refresh_enriched_qa must not run for REMOTION_MOTION")

        # Poison post-render overlay/SFX/QA hooks to prove single-pass native composition.
        monkeypatch.setattr(sme_mod, "compose_media_overlays", _forbid_overlay)
        monkeypatch.setattr(sme_mod, "_mix_and_mux_sfx", _forbid_sfx_mux)
        monkeypatch.setattr(era_mod, "_refresh_enriched_qa", _forbid_refresh)

        dispatch_runner = _FakeRemotionPipelineRunner()
        rem_inner = RemotionRendererAdapter(runner=dispatch_runner, kit_dir=kit_dir)
        dispatcher = StyleDispatchRendererAdapter(manim=ManimRendererAdapter(), remotion=rem_inner)
        wrapped_dispatch = EnrichingRendererAdapter(
            inner=dispatcher,
            enricher=StudioMediaEnricher(
                MediaEnrichmentConfig(
                    enabled=True, enable_keyframes=True, enable_broll=True, enable_sfx=True
                ),
                visual_port=FakeVisualAssetPort(),
                video_port=FakeVideoGeneratorPort(),
                sfx_port=FakeSfxGeneratorPort(),
            ),
        )
        out_disp = tmp_path / "out_disp"
        res_disp = await wrapped_dispatch.render_scene(
            _VALID_REMOTION_TSX,
            _make_blueprint(style=VisualStyle.REMOTION_MOTION),
            pack,
            al,
            str(narr_wav),
            output_dir=str(out_disp),
            preview_quality=True,
        )
        # Confirm zero post-render FFmpeg overlay invocations and updated last_enrichment.
        assert overlay_calls == []
        assert not any("overlay=" in " ".join(cmd) for cmd in dispatch_runner.commands)
        assert wrapped_dispatch.last_enrichment is not None
        assert len(wrapped_dispatch.last_enrichment.overlay_cues) == 2
        assert wrapped_dispatch.last_enrichment.composited_video_path == (
            res_disp.artifact.final_mp4_path
        )
        # Verify relative mediaAssets, --public-dir, and SFX mix forwarded via dispatch.
        work_disp = (out_disp / "scene-b3-1" / "fr-FR").resolve()
        props_disp = json.loads((work_disp / "input_props.json").read_text(encoding="utf-8"))
        assert props_disp["mediaAssets"]["b1_intro_hook"]["src"].startswith("media/")
        assert props_disp["mediaAssets"]["b2_flow"]["src"].startswith("media/")
        assert f"--public-dir={work_disp / 'remotion_public'}" in dispatch_runner.commands[0]
        assert any("amix=inputs=" in " ".join(cmd) for cmd in dispatch_runner.commands)

        # 2. Preserve RemotionRendererAdapter._postprod_config BGM when base=None, enable_sfx=False.
        bgm_runner = _FakeRemotionPipelineRunner()
        rem_bgm = RemotionRendererAdapter(
            runner=bgm_runner,
            kit_dir=kit_dir,
            postprod_config=AudioPostProdConfig(bgm_path=str(bgm_wav)),
        )
        wrapped_bgm = EnrichingRendererAdapter(
            inner=rem_bgm,
            enricher=StudioMediaEnricher(
                MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_sfx=False),
                visual_port=FakeVisualAssetPort(),
            ),
            base_postprod_config=None,
        )
        await wrapped_bgm.render_scene(
            _VALID_REMOTION_TSX,
            _make_blueprint(style=VisualStyle.REMOTION_MOTION),
            pack,
            al,
            str(narr_wav),
            output_dir=str(tmp_path / "out_bgm"),
            preview_quality=True,
        )
        # Adapter's preconfigured BGM path must remain active in FFmpeg post-production.
        assert any(str(bgm_wav) in cmd for cmd in bgm_runner.commands)

        # 3. SFX-only mode: media_assets=None, public_dir=None, postprod_config_override forwarded.
        sfx_runner = _FakeRemotionPipelineRunner()
        rem_sfx = RemotionRendererAdapter(runner=sfx_runner, kit_dir=kit_dir)
        wrapped_sfx = EnrichingRendererAdapter(
            inner=rem_sfx,
            enricher=StudioMediaEnricher(
                MediaEnrichmentConfig(
                    enabled=True, enable_keyframes=False, enable_broll=False, enable_sfx=True
                ),
                sfx_port=FakeSfxGeneratorPort(),
            ),
        )
        out_sfx = tmp_path / "out_sfx"
        await wrapped_sfx.render_scene(
            _VALID_REMOTION_TSX,
            _make_blueprint(style=VisualStyle.REMOTION_MOTION),
            pack,
            al,
            str(narr_wav),
            output_dir=str(out_sfx),
            preview_quality=True,
        )
        # SFX-only run omits mediaAssets and --public-dir while still mixing SFX cues.
        work_sfx = (out_sfx / "scene-b3-1" / "fr-FR").resolve()
        props_sfx = json.loads((work_sfx / "input_props.json").read_text(encoding="utf-8"))
        assert "mediaAssets" not in props_sfx
        assert not any(tok.startswith("--public-dir") for tok in sfx_runner.commands[0])
        assert any("amix=inputs=" in " ".join(cmd) for cmd in sfx_runner.commands)

        # 4. FakeRendererPort dry-run fallback works without polluting data/studio/renders/.
        monkeypatch.chdir(tmp_path)
        dry_wrapped = EnrichingRendererAdapter(
            inner=FakeRendererPort(),
            enricher=StudioMediaEnricher(
                MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_sfx=True),
                visual_port=FakeVisualAssetPort(default_dir=tmp_path / "dry_media"),
                sfx_port=FakeSfxGeneratorPort(default_dir=tmp_path / "dry_media"),
            ),
            skip_compositing_on_dry_run=True,
        )
        dry_res = await dry_wrapped.render_scene(
            _VALID_REMOTION_TSX,
            _make_blueprint(style=VisualStyle.REMOTION_MOTION),
            pack,
            al,
            str(narr_wav),
        )
        # Confirm dry-run returns REMOTION_MOTION result with zero CWD render dir pollution.
        assert dry_res.artifact.visual_style == VisualStyle.REMOTION_MOTION
        assert dry_wrapped.last_enrichment is not None
        assert not (tmp_path / "data" / "studio" / "renders").exists()

    asyncio.run(_run())

    # 5. VisualStyle.MANIM_TECHNICAL still uses post-render FFmpeg compositing unchanged.
    monkeypatch.undo()
    manim_work = tmp_path / "out_manim" / "scene-b3-1" / "fr-FR"
    manim_work.mkdir(parents=True, exist_ok=True)
    base_manim_mp4 = manim_work / "base.mp4"
    base_manim_mp4.write_bytes(b"manim-base-mp4")

    class _ManimFileInner:
        """Fake Manim inner renderer emitting an existing MP4 file."""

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
            """Return synthetic Manim `RenderResult` referencing `base_manim_mp4`."""
            del source_code, alignment, audio_path, output_dir, preview_quality
            art = SceneArtifact(
                scene_id=blueprint.scene_id,
                locale=script_pack.locale,
                visual_style=blueprint.visual_style,
                source_code="ok",
                preview_path=str(base_manim_mp4),
                contact_sheet_path=str(manim_work / "old_sheet.png"),
                final_mp4_path=str(base_manim_mp4),
            )
            return RenderResult(artifact=art, frame_telemetry=(), scene_duration_seconds=12.0)

    manim_runner = _FakeRemotionPipelineRunner()
    manim_wrapped = EnrichingRendererAdapter(
        inner=_ManimFileInner(),
        enricher=StudioMediaEnricher(
            MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
            visual_port=FakeVisualAssetPort(),
            compositor_runner=manim_runner,
        ),
    )
    manim_res = asyncio.run(
        manim_wrapped.render_scene(
            "ok",
            _make_blueprint(style=VisualStyle.MANIM_TECHNICAL),
            pack,
            al,
            str(narr_wav),
            output_dir=str(tmp_path / "out_manim"),
            preview_quality=False,
        )
    )
    # Confirm Manim still executes FFmpeg overlay filtergraph and refreshes QA sheet.
    assert any("overlay=" in " ".join(cmd) for cmd in manim_runner.commands)
    assert manim_res.artifact.contact_sheet_path is not None
    assert manim_res.artifact.contact_sheet_path.endswith("_enriched_sheet.png")


# 15. Regression tests for _stage_remotion_public_media symlink and 3-cue collision edge cases.
def test_stage_remotion_public_media_rejects_internal_symlinks_and_nested_collisions(
    tmp_path: Path,
) -> None:
    """Reject internal/dangling symlinks on staging dirs and prevent 3-cue overwrite collisions.

    Args:
        tmp_path: Pytest temporary directory for isolated staging workspaces.
    """

    from src.adapters._enriching_renderer_adapter import _stage_remotion_public_media
    from src.ports.media_worker_port import MediaOverlayCue

    # 1. Symlink at remotion_public pointing inside work_dir must be rejected before rmtree/copy.
    work_sym = (tmp_path / "work_sym").resolve()
    work_sym.mkdir(parents=True, exist_ok=True)
    internal_target = work_sym / "internal_target"
    internal_target.mkdir()
    (work_sym / "remotion_public").symlink_to(internal_target)

    src_ok = tmp_path / "asset.png"
    src_ok.write_bytes(_fake_png_bytes(11))
    cue_ok = MediaOverlayCue("b1_intro", "keyframe", str(src_ok), 0.0, 2.0)
    with pytest.raises(RenderError, match="symlink"):
        _stage_remotion_public_media(work_sym, (cue_ok,))

    # 2. Disambiguating cue 3 to `a_shared.png` must not overwrite cue 2's `a_shared.png`.
    work_col = (tmp_path / "work_col").resolve()
    work_col.mkdir(parents=True, exist_ok=True)
    f_x = tmp_path / "d1" / "shared.png"
    f_y = tmp_path / "d2" / "a_shared.png"
    f_a = tmp_path / "d3" / "shared.png"
    for path, seed in ((f_x, 1), (f_y, 2), (f_a, 3)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_fake_png_bytes(seed))

    cues = (
        MediaOverlayCue("x", "keyframe", str(f_x), 0.0, 1.0),
        MediaOverlayCue("y", "keyframe", str(f_y), 1.0, 2.0),
        MediaOverlayCue("a", "keyframe", str(f_a), 2.0, 3.0),
    )
    pub_dir, media_assets = _stage_remotion_public_media(work_col, cues)
    assert pub_dir is not None
    staged_srcs = [media_assets[b]["src"] for b in ("x", "y", "a")]
    assert len(set(staged_srcs)) == 3
    assert (pub_dir / media_assets["x"]["src"]).read_bytes() == _fake_png_bytes(1)
    assert (pub_dir / media_assets["y"]["src"]).read_bytes() == _fake_png_bytes(2)
    assert (pub_dir / media_assets["a"]["src"]).read_bytes() == _fake_png_bytes(3)


# 16. Verify sidecar always releases Ollama VRAM and waits for CUDA reclamation on cached runs.
def test_colab_media_worker_waits_for_cuda_vram_and_unloads_ollama_every_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure cached diffusers pipelines still unload Ollama and wait for CUDA VRAM handoff.

    Args:
        monkeypatch: Pytest fixture patching `time.sleep` and `colab_media_worker_server` hooks.
    """
    import importlib
    import time

    from src.adapters import colab_media_worker_server as srv_mod

    # 1. Verify _wait_for_cuda_free_vram polls until free VRAM exceeds threshold without sleeping.
    free_readings = iter([512 * 1024**2, 2 * 1024**3, 12 * 1024**3])
    emptied: list[bool] = []
    sleeps: list[float] = []

    class _FakeCuda:
        """Minimal CUDA stub simulating async llama-server VRAM reclamation."""

        @staticmethod
        def is_available() -> bool:
            """Report CUDA available."""
            return True

        @staticmethod
        def mem_get_info() -> tuple[int, int]:
            """Return rising free VRAM values across polls."""
            return (next(free_readings), 22 * 1024**3)

        @staticmethod
        def empty_cache() -> None:
            """Record CUDA cache flushes during polling."""
            emptied.append(True)

    class _FakeTorch:
        """Minimal torch stub exposing `cuda`."""

        cuda = _FakeCuda()

    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))
    srv_mod._wait_for_cuda_free_vram(_FakeTorch(), min_free_gib=6.0, wait_seconds=5.0)
    assert len(sleeps) == 2
    assert len(emptied) == 2

    # 2. Verify _load_diffusers_generators calls Ollama unload + VRAM wait on EVERY CUDA image.
    unload_calls: list[int] = []
    vram_waits: list[int] = []
    pipe_loads: list[str] = []

    class _FakeImg:
        """Minimal PIL-like image stub writing fake PNG bytes."""

        def save(self, buf: Any, *, format: str) -> None:
            """Write valid PNG header bytes into `buf`."""
            assert format == "PNG"
            buf.write(_fake_png_bytes(5))

    class _FakePipe:
        """Minimal diffusers pipeline stub returning `_FakeImg`."""

        def to(self, _device: str) -> _FakePipe:
            """Return self after simulated CUDA placement."""
            return self

        def __call__(self, **_kwargs: Any) -> Any:
            """Return a dummy result carrying one `_FakeImg`."""
            return type("_Res", (), {"images": [_FakeImg()]})()

    class _FakePipeCls:
        """Fake diffusers pipeline class recording `from_pretrained` calls."""

        @classmethod
        def from_pretrained(cls, model_id: str, **_kwargs: Any) -> _FakePipe:
            """Record pipeline load and return `_FakePipe`."""
            pipe_loads.append(model_id)
            return _FakePipe()

    class _FullFakeCuda(_FakeCuda):
        """Extended CUDA stub adding `is_bf16_supported`."""

        @staticmethod
        def is_bf16_supported() -> bool:
            """Report bf16 support."""
            return True

    class _FakeGen:
        """Minimal `torch.Generator` stub."""

        def __init__(self, *, device: str) -> None:
            """Capture target device."""
            self.device = device

        def manual_seed(self, seed: int) -> int:
            """Return seed value directly."""
            return seed

    fake_torch_mod = type(
        "_TorchMod",
        (),
        {
            "cuda": _FullFakeCuda(),
            "bfloat16": "bf16",
            "float16": "fp16",
            "float32": "fp32",
            "Generator": _FakeGen,
        },
    )
    fake_diffusers_mod = type("_DiffMod", (), {"Flux2KleinPipeline": _FakePipeCls})

    real_import = importlib.import_module

    def _fake_import(name: str) -> Any:
        """Intercept `torch` and `diffusers` imports hermetically."""
        if name == "torch":
            return fake_torch_mod
        if name == "diffusers":
            return fake_diffusers_mod
        return real_import(name)

    monkeypatch.setattr(importlib, "import_module", _fake_import)
    monkeypatch.setattr(srv_mod, "_unload_local_ollama_models", lambda: unload_calls.append(1))
    monkeypatch.setattr(srv_mod, "_wait_for_cuda_free_vram", lambda _t: vram_waits.append(1))

    from src.ports.media_worker_profiles import get_media_worker_profile

    gens = srv_mod._load_diffusers_generators(get_media_worker_profile("local_l4_v2"))
    payload = {"prompt": "clean editorial diagram", "width": 512, "height": 512, "seed": 7}
    # First call loads pipeline; second call reuses cached pipeline — BOTH must hand off VRAM.
    assert gens["image"](payload).startswith(b"\x89PNG")
    assert gens["image"](payload).startswith(b"\x89PNG")
    assert len(pipe_loads) == 1
    assert len(unload_calls) == 2
    assert len(vram_waits) == 2


# PR #43 §2.4: Strip UI-chrome trigger phrases and inject explicit anti-chrome cues before FLUX.
def test_pr43_flux_sanitizer_strips_browser_chrome_and_appends_anti_chrome_cues() -> None:
    """Verify browser tab, address/URL bar, toolbar, menu, dashboard & text-label sanitization."""
    from src.adapters._media_enrichment_planner import _compose_prompt, _sanitize_diffusion_prompt

    dirty = (
        "Glowing browser tab with address bar, URL bar, toolbar, menu bar, window title, "
        "dashboard screen, and crisp text labels showing DevTools panel state"
    )
    sanitized = _sanitize_diffusion_prompt(dirty)
    low = sanitized.lower()
    for banned in (
        "browser tab",
        "address bar",
        "url bar",
        "toolbar",
        "menu bar",
        "window title",
        "dashboard screen",
        "text labels",
        "devtools panel",
    ):
        assert banned not in low, f"Chrome trigger {banned!r} leaked into {sanitized!r}"
    assert "optical glass prism" in low

    # Composed prompt appends explicit anti-chrome cues while preserving clean topics.
    cfg = MediaEnrichmentConfig(enabled=True, enable_keyframes=True, palette_mood="editorial_light")
    composed = _compose_prompt(dirty, cfg, AspectProfile.LANDSCAPE_16X9, mode="backdrop")
    for cue in (
        "no browser chrome",
        "no address bars",
        "no tabs",
        "no lettering",
        "no typography",
        "no glyphs",
    ):
        assert cue in composed.lower()

    term_dirty = "A sleek terminal window displaying four syntax-highlighted CLI commands"
    term_san = _sanitize_diffusion_prompt(term_dirty).lower()
    assert "terminal window" not in term_san and "cli commands" not in term_san
    assert "syntax-highlighted" not in term_san and "optical glass prism" in term_san

    clean_hw = "isometric TPU silicon wafer with cobalt optical fibers"
    assert _sanitize_diffusion_prompt(clean_hw) == clean_hw


# PR #46 Slice S2: Native Manim media bypasses FFmpeg PiP while legacy scenes keep fallback.
def test_pr46_native_manim_bypasses_ffmpeg_pip_and_writes_workspace_json(tmp_path: Path) -> None:
    """Native Manim scenes receive staged scene_workspace.json and skip FFmpeg PiP overlays."""
    import json

    from src.adapters._enriching_renderer_adapter import (
        EnrichingRendererAdapter,
        _scene_uses_native_manim_media,
    )
    from src.adapters.manim_renderer_adapter import ManimRendererAdapter, SubprocessResult
    from src.adapters.studio_media_enricher import MediaEnrichmentConfig, StudioMediaEnricher

    assert _scene_uses_native_manim_media("stage.present_with_media(eq, 'b2', mode='split_right')")
    assert _scene_uses_native_manim_media("card = framed_media_card(p, layout)")
    assert not _scene_uses_native_manim_media("stage.present(card, header=s.get('h'))")

    class _FakeManimSubprocess:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            cmd = [str(a) for a in argv]
            self.calls.append(cmd)
            if "manim" in cmd[0]:
                mp4_out = cwd / "media" / "videos" / "scene" / "480p15" / "NativeScene.mp4"
                mp4_out.parent.mkdir(parents=True, exist_ok=True)
                mp4_out.write_bytes(b"FAKE_MP4")
            elif "ffmpeg" in cmd[0] and cmd[-1].endswith((".mp4", ".png", ".wav")):
                out_p = Path(cmd[-1])
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_bytes(b"FAKE_OUT")
            return SubprocessResult(returncode=0, stdout="6.00", stderr="")

    bp = _make_blueprint(style=VisualStyle.MANIM_TECHNICAL)
    pack = _make_pack("en-US")
    track = _make_alignment("en-US")
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF")

    runner = _FakeManimSubprocess()
    inner = ManimRendererAdapter(
        runner=runner,
        episode_progress_range=(0.5, 0.75),
    )
    comp_calls: list[list[str]] = []

    class _TrapCompositorRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            comp_calls.append([str(a) for a in argv])
            return SubprocessResult(returncode=0, stdout="", stderr="")

    enricher = StudioMediaEnricher(
        config=MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
        visual_port=FakeVisualAssetPort(),
        compositor_runner=_TrapCompositorRunner(),
    )
    wrapped = EnrichingRendererAdapter(inner=inner, enricher=enricher)

    native_src = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace, safe_text\n"
        "class NativeScene(MovingCameraScene):\n"
        "    def construct(self):\n"
        "        ly, clk, s, fp = load_scene_workspace()\n"
        "        st = CameraStage(self, layout=ly, font_profile=fp)\n"
        "        hero = safe_text(s.get('hook.title'), layout=ly, font_profile=fp)\n"
        "        st.present_with_media(hero, 'b1_intro', mode='backdrop')\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    res = asyncio.run(
        wrapped.render_scene(
            native_src, bp, pack, track, str(wav), output_dir=str(tmp_path / "renders")
        )
    )
    assert res.artifact.final_mp4_path
    # Zero legacy FFmpeg PiP compositor calls when native ImageMobject framing is used.
    assert comp_calls == []
    ws_json = tmp_path / "renders" / bp.scene_id / "en-US" / "scene_workspace.json"
    assert ws_json.is_file()
    ws_data = json.loads(ws_json.read_text(encoding="utf-8"))
    assert ws_data["episode_progress_range"] == [0.5, 0.75]
    assert ws_data["media_assets"]
    first_asset = next(iter(ws_data["media_assets"].values()))
    assert first_asset["src"].startswith("track_b_media/")
    assert (ws_json.parent / first_asset["src"]).is_file()


# PR #46 security: AST detection, symlink rejection, collision safety, and pre-mkdir guard.
def test_pr46_manim_media_security_symlinks_ast_detection_and_pre_mkdir(tmp_path: Path) -> None:
    """Reject symlinks, traversal scene_id pre-mkdir, and comment-only native media hits."""
    from types import SimpleNamespace

    from src.adapters._enriching_renderer_adapter import (
        EnrichingRendererAdapter,
        _scene_uses_native_manim_media,
        _stage_manim_workspace_media,
    )
    from src.adapters.studio_media_enricher import MediaEnrichmentConfig, StudioMediaEnricher
    from src.ports.media_worker_port import MediaOverlayCue
    from src.studio.exceptions import RenderError

    # 1. AST detection ignores comments and docstrings, detecting only real calls/imports.
    assert (
        _scene_uses_native_manim_media("# TODO: use present_with_media later\nclass S: pass")
        is False
    )
    assert (
        _scene_uses_native_manim_media('class S:\n    """framed_media_card"""\n    pass\n') is False
    )
    assert _scene_uses_native_manim_media("stage.present_with_media(m, 'b1')") is True
    assert _scene_uses_native_manim_media("from lucidia_manim_kit import framed_media_card") is True

    # 2. Symlink source files are rejected before `.resolve()` hides the symlink.
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"SECRET_PNG")
    evil_link = tmp_path / "evil_link.png"
    evil_link.symlink_to(secret)
    ok_a = tmp_path / "a.png"
    ok_b = tmp_path / "b.png"
    ok_a.write_bytes(b"PNG_A")
    ok_b.write_bytes(b"PNG_B")

    ws = tmp_path / "work"
    ws.mkdir()
    cues = (
        MediaOverlayCue(
            beat_id="b_sym",
            asset_path=str(evil_link),
            asset_kind="keyframe",
            start_seconds=0.0,
            end_seconds=2.0,
            mode="pip_card",
        ),
        SimpleNamespace(beat_id="b1/a", asset_path=str(ok_a), mode="pip_card"),
        MediaOverlayCue(
            beat_id="b1_a",
            asset_path=str(ok_b),
            asset_kind="keyframe",
            start_seconds=4.0,
            end_seconds=6.0,
            mode="pip_card",
        ),
    )
    staged = _stage_manim_workspace_media(ws, cues)
    # Symlink skipped; distinct beat IDs with colliding sanitized names map to distinct files.
    assert "b_sym" not in staged
    assert set(staged.keys()) == {"b1/a", "b1_a"}
    assert staged["b1/a"]["src"] != staged["b1_a"]["src"]

    # Symlinked track_b_media target directory raises RenderError fail-closed.
    ws_sym = tmp_path / "work_sym"
    ws_sym.mkdir()
    (ws_sym / "track_b_media").symlink_to(tmp_path)
    with pytest.raises(RenderError, match="must not be a symlink"):
        _stage_manim_workspace_media(ws_sym, cues[1:2])

    # 3. Traversal scene_id fails BEFORE creating any directory on disk.
    render_root = tmp_path / "renders_guard"
    bp_bad = _make_blueprint(style=VisualStyle.MANIM_TECHNICAL).model_copy(
        update={"scene_id": "../escape"}
    )
    pack = _make_pack("en-US")
    track = _make_alignment("en-US")
    wav = tmp_path / "v.wav"
    wav.write_bytes(b"RIFF")
    enricher = StudioMediaEnricher(
        config=MediaEnrichmentConfig(enabled=True, enable_keyframes=True),
        visual_port=FakeVisualAssetPort(),
    )
    wrapped = EnrichingRendererAdapter(inner=FakeRendererPort(), enricher=enricher)
    with pytest.raises(RenderError, match="Unsafe scene_id"):
        asyncio.run(
            wrapped.render_scene(
                "stage.present_with_media(m, 'b1')",
                bp_bad,
                pack,
                track,
                str(wav),
                output_dir=str(render_root),
            )
        )
    assert not (tmp_path / "escape").exists()


# PR #47: Verify Bucket B broll_preset_id lookup, anti-chrome sanitization & negative controls.
def test_pr47_broll_preset_lookup_sanitization_and_negative_controls() -> None:
    """Verify Bucket B template interpolation, chrome stripping, and injection/slug guards."""
    from pydantic import ValidationError

    from src.adapters._media_enrichment_planner import (
        MediaEnrichmentConfig,
        _compose_prompt,
        plan_media_enrichment,
    )
    from src.adapters._motion_grammar_catalog import (
        get_broll_preset_templates,
        render_broll_preset_prompt,
    )
    from src.studio.models import BeatMediaCue

    # 1. All 13 Bucket B optical presets load cleanly from motion_grammar_v2.json.
    templates = get_broll_preset_templates()
    assert len(templates) == 13
    assert "dark_glass_caustics" in templates and "macro_silicon_flyover" in templates

    # 2. Planner resolves BeatMediaCue.broll_preset_id and strips browser/URL-bar chrome.
    cfg = MediaEnrichmentConfig(enabled=True, enable_keyframes=True, palette_mood="studio_dark")
    composed = _compose_prompt(
        'browser tab address bar showing "https://api.dev" async mutex race',
        cfg,
        AspectProfile.PORTRAIT_9X16,
        "backdrop",
        broll_preset_id="dark_glass_caustics",
    )
    low = composed.lower()
    assert "obsidian glass" in low and "async mutex race" in low
    body_part = low.split("no browser chrome")[0]
    assert "browser tab" not in body_part and "address bar" not in body_part
    assert "https://api.dev" not in low
    assert "no browser chrome" in low and "no lettering" in low

    # End-to-end plan_media_enrichment uses BeatMediaCue.broll_preset_id cleanly.
    bp = _make_blueprint(style=VisualStyle.REMOTION_MOTION)
    cue = BeatMediaCue(
        kind="keyframe",
        prompt="high-bandwidth silicon cache tiles",
        mode="backdrop",
        opacity=0.5,
        broll_preset_id="macro_silicon_flyover",
    )
    bp_broll = bp.model_copy(
        update={"beats": (bp.beats[0].model_copy(update={"media_cue": cue}), *bp.beats[1:])}
    )
    plan = plan_media_enrichment(bp_broll, _make_alignment("en-US"), cfg)
    assert plan.visual_jobs and plan.visual_jobs[0].visual_request is not None
    assert "85mm macro" in plan.visual_jobs[0].visual_request.prompt.lower()

    # 3. Negative controls: unknown preset falls back safely; format braces never inject/crash.
    assert render_broll_preset_prompt("unknown_preset_xyz", "pipeline") is None
    inj = render_broll_preset_prompt("blueprint_grid_pan", "{0.__class__.__mro__} graph")
    assert inj is not None and "{" not in inj and "}" not in inj and "graph" in inj
    with pytest.raises(ValidationError):
        BeatMediaCue(kind="keyframe", prompt="test", broll_preset_id="../escape")
    with pytest.raises(ValidationError, match="control/whitespace"):
        BeatMediaCue(kind="keyframe", prompt="abstract glass", broll_preset_id="ab\n")


# PR #49 Pillar A: Verify light-first B-roll resolution and CLI --palette auto/default behavior.
def test_pr49_light_first_broll_mapping_and_palette_defaults() -> None:
    """Verify editorial_light maps dark-only B-roll presets while preserving studio_dark."""
    import lucidia_tool
    from src.adapters._media_enrichment_planner import _compose_prompt
    from src.adapters._motion_grammar_catalog import (
        get_broll_preset_templates,
        resolve_palette_broll_preset,
    )

    templates = get_broll_preset_templates()
    # Every studio_dark-only preset maps to a light-compatible preset on editorial_light.
    for pid, entry in templates.items():
        if entry["palette_fit"] == "studio_dark":
            mapped = resolve_palette_broll_preset(pid, "editorial_light")
            assert mapped is not None and templates[mapped]["palette_fit"] in (
                "editorial_light",
                "both",
            )
            assert resolve_palette_broll_preset(pid, "studio_dark") == pid
    assert resolve_palette_broll_preset("unknown_broll_xyz", "editorial_light") is None
    assert resolve_palette_broll_preset(None, "editorial_light") is None

    # Default MediaEnrichmentConfig uses editorial_light and produces bright studio optics.
    light_cfg = MediaEnrichmentConfig(enabled=True, enable_keyframes=True)
    assert light_cfg.palette_mood == "editorial_light"
    composed = _compose_prompt(
        "async view transition state bridge",
        light_cfg,
        AspectProfile.PORTRAIT_9X16,
        "backdrop",
        broll_preset_id="dark_glass_caustics",
    ).lower()
    assert "frosted-glass" in composed and "warm cream" in composed and "obsidian" not in composed

    # CLI parser accepts --palette auto, defaults to editorial_light, and honors studio_dark.
    parser = lucidia_tool.build_parser()
    p_def = parser.parse_args(["studio-draft", "brief.json"])
    p_auto = parser.parse_args(["studio-draft", "brief.json", "--palette", "auto"])
    p_dark = parser.parse_args(["studio-draft", "brief.json", "--palette", "studio_dark"])
    assert p_def.palette == "editorial_light"
    assert p_auto.palette == "auto"
    assert p_dark.palette == "studio_dark"


# 17. Verify PR #51 loopback worker health probe, --keyframes auto|on|off, and fallback rules.
def test_pr51_probe_media_worker_health_and_keyframes_auto_resolution(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify `/health` probe SSRF/status bounds and `--keyframes auto|on|off` CLI wiring."""
    import argparse
    import logging

    import httpx

    from src.adapters._enriching_renderer_adapter import (
        probe_media_worker_health as reexported_probe,
    )
    from src.adapters.studio_media_enricher import (
        build_enriching_renderer_from_cli,
        probe_media_worker_health,
        resolve_keyframes_flag,
    )
    from src.curation.exceptions import UrlPolicyError
    from src.studio.exceptions import StudioError

    # Confirm spec-referenced re-export from _enriching_renderer_adapter resolves identically.
    assert reexported_probe is probe_media_worker_health

    # 1. Health probe returns True on 200, False on 302/500/ConnectError, raises on SSRF.
    ok_t = httpx.MockTransport(lambda req: httpx.Response(200, json={"status": "ok"}))
    assert probe_media_worker_health("http://127.0.0.1:8090", transport=ok_t) is True
    for code in (302, 404, 500):
        bad_t = httpx.MockTransport(lambda req, st=code: httpx.Response(st))
        assert probe_media_worker_health("http://localhost:8090/", transport=bad_t) is False

    def _boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert (
        probe_media_worker_health("http://127.0.0.1:8090", transport=httpx.MockTransport(_boom))
        is False
    )
    for unsafe in ("https://evil.example.com", "http://169.254.169.254", "http://10.0.0.5:8090"):
        with pytest.raises(UrlPolicyError):
            probe_media_worker_health(unsafe, transport=ok_t)
    with pytest.raises(ValueError, match="timeout_seconds"):
        probe_media_worker_health("http://127.0.0.1:8090", timeout_seconds=0.0)

    # 2. Pure resolve_keyframes_flag handles auto/on/off, legacy alias, and conflict errors.
    parser = lucidia_tool.build_parser()
    assert parser.parse_args(["studio-draft", "b.json"]).keyframes == "auto"
    assert resolve_keyframes_flag(parser.parse_args(["studio-draft", "b.json"])) == "auto"
    assert (
        resolve_keyframes_flag(parser.parse_args(["studio-draft", "b.json", "--keyframes", "on"]))
        == "on"
    )
    assert (
        resolve_keyframes_flag(parser.parse_args(["studio-draft", "b.json", "--keyframes", "off"]))
        == "off"
    )
    assert (
        resolve_keyframes_flag(parser.parse_args(["studio-draft", "b.json", "--enable-keyframes"]))
        == "on"
    )
    assert resolve_keyframes_flag(argparse.Namespace(enable_keyframes=True)) == "on"
    assert resolve_keyframes_flag(argparse.Namespace(enable_keyframes=False)) == "off"
    with pytest.raises(StudioError, match="Cannot combine"):
        resolve_keyframes_flag(
            parser.parse_args(
                ["studio-draft", "b.json", "--enable-keyframes", "--keyframes", "off"]
            )
        )
    with pytest.raises(StudioError, match="Unsupported --keyframes"):
        resolve_keyframes_flag(argparse.Namespace(keyframes="maybe", enable_keyframes=False))

    inner = FakeRendererPort()
    # 3. --keyframes auto skips probing in dry_run=True and returns inner untouched.
    probed: list[str] = []

    def _record_probe(url: str) -> bool:
        probed.append(url)
        return True

    args_auto = parser.parse_args(["studio-draft", "b.json"])
    assert (
        build_enriching_renderer_from_cli(
            args_auto, inner, dry_run=True, health_probe=_record_probe
        )
        is inner
    )
    assert probed == []

    # 4. --keyframes auto in live mode enables keyframes when loopback worker answers 200.
    wrapped = build_enriching_renderer_from_cli(
        args_auto, inner, dry_run=False, health_probe=_record_probe
    )
    assert isinstance(wrapped, EnrichingRendererAdapter)
    assert wrapped._enricher._config.enable_keyframes is True
    assert probed == ["http://127.0.0.1:8090"]

    # 5. Unreachable --keyframes auto logs 1 INFO line and preserves --enable-sfx.
    with caplog.at_level(logging.INFO, logger="src.adapters.studio_media_enricher"):
        res_off = build_enriching_renderer_from_cli(
            args_auto, inner, dry_run=False, health_probe=lambda _u: False
        )
    assert res_off is inner
    info_msgs = [
        r.getMessage()
        for r in caplog.records
        if "falling back to procedural visuals" in r.getMessage()
    ]
    assert len(info_msgs) == 1

    args_auto_sfx = parser.parse_args(["studio-draft", "b.json", "--enable-sfx"])
    wrapped_sfx = build_enriching_renderer_from_cli(
        args_auto_sfx, inner, dry_run=False, health_probe=lambda _u: False
    )
    assert isinstance(wrapped_sfx, EnrichingRendererAdapter)
    assert wrapped_sfx._enricher._config.enable_keyframes is False
    assert wrapped_sfx._enricher._config.enable_sfx is True

    # 6. Paid remote hf_inference_v1 is never probed or auto-enabled under --keyframes auto.
    probed.clear()
    args_hf = parser.parse_args(
        ["studio-draft", "b.json", "--media-worker-profile", "hf_inference_v1"]
    )
    assert (
        build_enriching_renderer_from_cli(args_hf, inner, dry_run=False, health_probe=_record_probe)
        is inner
    )
    assert probed == []

    # 7. Non-loopback --media-worker-url propagates UrlPolicyError fail-closed (never fallback).
    args_ssrf = parser.parse_args(
        ["studio-draft", "b.json", "--media-worker-url", "http://169.254.169.254"]
    )
    with pytest.raises(UrlPolicyError):
        build_enriching_renderer_from_cli(args_ssrf, inner, dry_run=False)

    # 8. --keyframes on fails closed with StudioError when local worker is unreachable.
    args_on = parser.parse_args(["studio-draft", "b.json", "--keyframes", "on"])
    with pytest.raises(StudioError, match="unreachable"):
        build_enriching_renderer_from_cli(
            args_on, inner, dry_run=False, health_probe=lambda _u: False
        )


# 20. Verify PR #52 bounded media_mode guardrails, allowlist downgrades, and broll_hero caps.
def test_pr52_planner_media_mode_guardrails_and_broll_hero_caps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Confirm suppression, precedence, allowlist, cap, flag downgrade, and config validation."""
    import logging

    # 1. Config rejects bool / out-of-range max_broll_hero & media_rag_min_similarity; 0 is valid.
    assert MediaEnrichmentConfig(max_broll_hero=0).max_broll_hero == 0
    for bad_cap in (True, -1, 5):
        with pytest.raises(ValueError, match="max_broll_hero"):
            MediaEnrichmentConfig(max_broll_hero=bad_cap)
    for bad_sim in (True, 0.0, -0.1, 1.01, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="media_rag_min_similarity"):
            MediaEnrichmentConfig(media_rag_min_similarity=bad_sim)

    # 2. media_mode="none" suppresses visual enrichment unconditionally while leaving SFX intact.
    beats_none = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="Hook visual suppressed",
            visual_archetype="callout",
            media_cue=BeatMediaCue(media_mode="none"),
        ),
        SceneBeatSpec(
            beat_id="b2_flow",
            string_keys=("k2",),
            visual_intent="TPU mesh pipeline diagram",
            visual_archetype="diagram",
        ),
    )
    al_two = _make_alignment(
        spans=(
            BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=4.0),
            BeatSpan(beat_id="b2_flow", start_seconds=4.0, end_seconds=8.0),
        ),
        total_duration=8.0,
    )
    plan_none = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=beats_none),
        al_two,
        MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=False, enable_sfx=True
        ),
    )
    assert [j.beat_id for j in plan_none.visual_jobs] == ["b2_flow"]
    assert [s.beat_id for s in plan_none.sfx_requests] == ["b1_intro_hook", "b2_flow"]
    assert "TPU mesh pipeline" in plan_none.visual_jobs[0].concept_text

    # 3. (kind, media_mode) precedence: media_mode="keyframe" wins over kind="broll".
    beats_prec = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="TPU routing",
            visual_archetype="callout",
            media_cue=BeatMediaCue(
                kind="broll",
                prompt="TPU tensor core grid",
                media_mode="keyframe",
                broll_preset_id="isometric_architecture_orbit",
            ),
        ),
    )
    plan_prec = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=beats_prec),
        al_two,
        MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_broll=True),
    )
    assert len(plan_prec.visual_jobs) == 1
    assert plan_prec.visual_jobs[0].kind == "keyframe"
    assert plan_prec.visual_jobs[0].broll_preset_id == "isometric_architecture_orbit"
    assert "TPU tensor core grid" in plan_prec.visual_jobs[0].concept_text

    # 4. Archetype allowlist: broll_hero on code/dag/comparison/equation/cards or code_snippet
    #    downgrades to keyframe with ken_burns=True and emits a WARNING.
    for bad_arch in ("code", "dag", "comparison", "equation", "cards"):
        caplog.clear()
        bad_beat = (
            SceneBeatSpec(
                beat_id="b2_bad",
                string_keys=("k2",),
                visual_intent="Dense beat",
                visual_archetype=bad_arch,
                media_cue=BeatMediaCue(
                    kind="keyframe",
                    prompt="Atmospheric rack corridor",
                    media_mode="broll_hero",
                    ken_burns=False,
                ),
            ),
        )
        with caplog.at_level(logging.WARNING, logger="src.adapters._media_enrichment_planner"):
            plan_bad = plan_media_enrichment(
                _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=bad_beat),
                _make_alignment(
                    spans=(BeatSpan(beat_id="b2_bad", start_seconds=0.0, end_seconds=4.0),),
                    total_duration=4.0,
                ),
                MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_broll=True),
            )
        assert len(plan_bad.visual_jobs) == 1
        assert plan_bad.visual_jobs[0].kind == "keyframe"
        assert plan_bad.visual_jobs[0].ken_burns is True
        assert any("outside allowlist" in r.getMessage() for r in caplog.records)

    # b1_intro_hook with code_snippet also fails allowlist and downgrades to keyframe.
    code_hook = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="Code hook",
            visual_archetype="callout",
            code_snippet="print(1)",
            media_cue=BeatMediaCue(
                kind="keyframe", prompt="Glass prism", media_mode="broll_hero", ken_burns=False
            ),
        ),
    )
    plan_code_hook = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=code_hook),
        al_two,
        MediaEnrichmentConfig(enabled=True, enable_keyframes=True, enable_broll=True),
    )
    assert plan_code_hook.visual_jobs[0].kind == "keyframe"
    assert plan_code_hook.visual_jobs[0].ken_burns is True

    # 5. Per-run max_broll_hero cap (default 1, plus 0 when episode budget is exhausted).
    two_heroes = (
        SceneBeatSpec(
            beat_id="b1_intro_hook",
            string_keys=("k1",),
            visual_intent="Data center hall",
            visual_archetype="callout",
            media_cue=BeatMediaCue(
                kind="keyframe",
                prompt="Sunlit data center optics",
                mode="backdrop",
                opacity=0.5,
                media_mode="broll_hero",
            ),
        ),
        SceneBeatSpec(
            beat_id="b2_flow",
            string_keys=("k2",),
            visual_intent="Fluid stream diagram",
            visual_archetype="diagram",
            media_cue=BeatMediaCue(
                kind="keyframe",
                prompt="Laminar fluid glass tubes",
                mode="pip_card",
                media_mode="broll_hero",
            ),
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.adapters._media_enrichment_planner"):
        plan_cap1 = plan_media_enrichment(
            _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=two_heroes),
            al_two,
            MediaEnrichmentConfig(
                enabled=True, enable_keyframes=True, enable_broll=True, max_visual_overlays=2
            ),
        )
    assert [j.kind for j in plan_cap1.visual_jobs] == ["broll", "keyframe"]
    assert plan_cap1.visual_jobs[1].ken_burns is True
    assert any("max_broll_hero=1 cap reached" in r.getMessage() for r in caplog.records)

    # max_broll_hero=0 downgrades even Beat 1 broll_hero cleanly to Ken Burns keyframe.
    plan_cap0 = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=two_heroes),
        al_two,
        MediaEnrichmentConfig(
            enabled=True,
            enable_keyframes=True,
            enable_broll=True,
            max_visual_overlays=2,
            max_broll_hero=0,
        ),
    )
    assert [j.kind for j in plan_cap0.visual_jobs] == ["keyframe", "keyframe"]
    assert all(j.ken_burns is True for j in plan_cap0.visual_jobs)

    # 6. Flag precedence: enable_broll=False downgrades broll_hero to keyframe with ken_burns=True.
    plan_flag_off = plan_media_enrichment(
        _make_blueprint(style=VisualStyle.REMOTION_MOTION, beats=two_heroes),
        al_two,
        MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=False, max_visual_overlays=2
        ),
    )
    assert [j.kind for j in plan_flag_off.visual_jobs] == ["keyframe", "keyframe"]
    assert all(j.ken_burns is True for j in plan_flag_off.visual_jobs)
    assert plan_flag_off.visual_jobs[0].mode == "backdrop"
    assert plan_flag_off.visual_jobs[0].opacity == 0.92


# 21. Verify Track C Media RAG cross-run hits, palette isolation, single flush, & 3 paths.
def test_pr52_enricher_media_rag_cross_run_isolation_and_audit_paths(tmp_path: Path) -> None:
    """Confirm cross-run RAG hits, dark isolation, single flush, CLI flag, and all 3 audit paths."""
    import json

    from src.adapters.media_rag_store import (
        MEDIA_RAG_CATALOG_FILENAME,
        MEDIA_RAG_SESSION_ID,
        MediaRagAuditReceipt,
    )
    from src.adapters.remotion_renderer_adapter import RemotionRendererAdapter

    async def _run() -> None:
        store = FakeArtifactStorePort()
        al = _make_alignment(
            spans=(
                BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=5.0),
                BeatSpan(beat_id="b2_flow", start_seconds=5.0, end_seconds=10.0),
            ),
            total_duration=10.0,
        )
        beats_light = (
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("k1",),
                visual_intent="Ironwood TPU optical interconnect mesh",
                visual_archetype="callout",
            ),
            SceneBeatSpec(
                beat_id="b2_flow",
                string_keys=("k2",),
                visual_intent="SGLang TorchTPU disaggregated prefill decode",
                visual_archetype="diagram",
            ),
        )
        bp1 = _make_blueprint(
            brief_id="brief-ep1",
            scene_id="ch01_scene",
            style=VisualStyle.REMOTION_MOTION,
            beats=beats_light,
        )
        cfg_light = MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=False, palette_mood="editorial_light"
        )

        # Run 1 (cold editorial_light): 2 misses, 2 worker calls, 1 SINGLE catalog flush!
        w1 = tmp_path / "run1"
        w1.mkdir()
        vis1 = FakeVisualAssetPort()
        enr1 = StudioMediaEnricher(cfg_light, visual_port=vis1, artifact_store=store)
        r1 = await enr1.prepare_assets(bp1, al, output_dir=str(w1 / "media"), audit_work_dir=w1)
        assert len(vis1.calls) == 2
        assert r1.media_rag_hits == 0 and r1.media_rag_misses == 2
        assert r1.media_rag_audit is not None and r1.media_rag_audit.indexed_new == 2
        audit1 = MediaRagAuditReceipt.model_validate_json(
            (w1 / "media_rag_audit.json").read_text(encoding="utf-8")
        )
        assert audit1.enabled is True and audit1.hits == 0 and audit1.misses == 2
        # Verify single batched catalog write (version 1) despite 2 newly indexed beats.
        cat_versions = store._blobs[(MEDIA_RAG_SESSION_ID, MEDIA_RAG_CATALOG_FILENAME)]
        assert len(cat_versions) == 1

        # Run 2 (warm editorial_light on fresh enricher sharing store): 2 RAG hits, 0 worker calls!
        w2 = tmp_path / "run2"
        w2.mkdir()
        vis2 = FakeVisualAssetPort()
        bp2 = _make_blueprint(
            brief_id="brief-short2",
            scene_id="short_scene",
            style=VisualStyle.REMOTION_MOTION,
            beats=beats_light,
        )
        enr2 = StudioMediaEnricher(cfg_light, visual_port=vis2, artifact_store=store)
        r2 = await enr2.prepare_assets(bp2, al, output_dir=str(w2 / "media"), audit_work_dir=w2)
        assert len(vis2.calls) == 0
        assert r2.media_rag_hits == 2 and r2.media_rag_misses == 0
        assert (w2 / "rag_hit_b1_intro_hook.png").is_file()
        assert (w2 / "rag_hit_b2_flow.png").is_file()
        # Single batched catalog flush increments reuse_count once per prepare_assets (version 2).
        assert len(store._blobs[(MEDIA_RAG_SESSION_ID, MEDIA_RAG_CATALOG_FILENAME)]) == 2
        cat_doc = json.loads(
            store._blobs[(MEDIA_RAG_SESSION_ID, MEDIA_RAG_CATALOG_FILENAME)][-1][0].decode("utf-8")
        )
        assert all(ent["reuse_count"] == 1 for ent in cat_doc["entries"])

        # Run 3 (studio_dark on same store): hard palette isolation -> 0 hits, >=2 filtered.
        w3 = tmp_path / "run3_dark"
        w3.mkdir()
        vis3 = FakeVisualAssetPort()
        cfg_dark = MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=False, palette_mood="studio_dark"
        )
        enr3 = StudioMediaEnricher(cfg_dark, visual_port=vis3, artifact_store=store)
        r3 = await enr3.prepare_assets(bp2, al, output_dir=str(w3 / "media"), audit_work_dir=w3)
        assert len(vis3.calls) == 2
        assert r3.media_rag_hits == 0 and r3.media_rag_misses == 2
        assert r3.media_rag_audit is not None and r3.media_rag_audit.cross_palette_filtered >= 2

        # Run 4 (--media-rag off): bypasses RAG reads/writes and emits enabled=False receipt.
        w4 = tmp_path / "run4_off"
        w4.mkdir()
        vis4 = FakeVisualAssetPort()
        cfg_off = MediaEnrichmentConfig(
            enabled=True,
            enable_keyframes=True,
            enable_broll=False,
            palette_mood="editorial_light",
            enable_media_rag=False,
        )
        enr4 = StudioMediaEnricher(cfg_off, visual_port=vis4, artifact_store=store)
        r4 = await enr4.prepare_assets(bp2, al, output_dir=str(w4 / "media"), audit_work_dir=w4)
        assert len(vis4.calls) == 2
        assert r4.media_rag_audit is not None and r4.media_rag_audit.enabled is False
        assert all(b.status == "skipped" for b in r4.media_rag_audit.beats)

        # Verify all 3 render paths write work_dir/media_rag_audit.json:
        # (a) enrich_rendered_video with compose_video=False
        w_ff = tmp_path / "path_ffmpeg"
        w_ff.mkdir()
        enr_ff = StudioMediaEnricher(
            cfg_light, visual_port=FakeVisualAssetPort(), artifact_store=store
        )
        await enr_ff.enrich_rendered_video(
            str(w_ff / "base.mp4"), bp2, al, work_dir=w_ff, compose_video=False
        )
        assert (w_ff / "media_rag_audit.json").is_file()

        # (b) native Remotion path (_render_remotion_enriched)
        narr = tmp_path / "narr.wav"
        narr.write_bytes(_fake_wav_bytes(3, 0.5))
        rem_out = tmp_path / "path_remotion"
        rem_inner = RemotionRendererAdapter(
            runner=_FakeRemotionPipelineRunner(), kit_dir=_REPO_ROOT / "lucidia_remotion_kit"
        )
        rem_wrap = EnrichingRendererAdapter(
            inner=rem_inner,
            enricher=StudioMediaEnricher(
                cfg_light, visual_port=FakeVisualAssetPort(), artifact_store=store
            ),
        )
        await rem_wrap.render_scene(
            _VALID_REMOTION_TSX, bp2, _make_pack(), al, str(narr), output_dir=str(rem_out)
        )
        assert (rem_out / bp2.scene_id / "fr-FR" / "media_rag_audit.json").is_file()

        # (c) native Manim path (_render_manim_enriched)
        man_out = tmp_path / "path_manim"
        bp_man = _make_blueprint(
            brief_id="brief-man",
            scene_id="man_scene",
            style=VisualStyle.MANIM_TECHNICAL,
            beats=beats_light,
        )
        man_src = (
            "from lucidia_manim_kit import BeatStage, framed_media_card\n"
            "class Demo(BeatStage):\n"
            "    def construct(self):\n"
            "        framed_media_card('x.png')\n"
        )
        man_wrap = EnrichingRendererAdapter(
            inner=FakeRendererPort(),
            enricher=StudioMediaEnricher(
                cfg_light, visual_port=FakeVisualAssetPort(), artifact_store=store
            ),
        )
        await man_wrap.render_scene(
            man_src, bp_man, _make_pack(), al, str(narr), output_dir=str(man_out)
        )
        assert (man_out / bp_man.scene_id / "fr-FR" / "media_rag_audit.json").is_file()

    asyncio.run(_run())

    # CLI flag wiring: auto default, --media-rag=on requires store, --media-rag=off skips.
    import lucidia_tool
    from src.adapters.studio_media_enricher import build_enriching_renderer_from_cli
    from src.studio.exceptions import StudioError

    parser = lucidia_tool.build_parser()
    inner = FakeRendererPort()
    a_def = parser.parse_args(["studio-draft", "b.json", "--keyframes", "on"])
    assert a_def.media_rag == "auto"
    w_on = build_enriching_renderer_from_cli(
        a_def, inner, dry_run=True, artifact_store=FakeArtifactStorePort()
    )
    assert isinstance(w_on, EnrichingRendererAdapter)
    assert w_on._enricher._config.enable_media_rag is True
    assert w_on._enricher._config.max_broll_hero == 1

    a_off = parser.parse_args(["studio-draft", "b.json", "--keyframes", "on", "--media-rag", "off"])
    w_off = build_enriching_renderer_from_cli(
        a_off, inner, dry_run=True, artifact_store=FakeArtifactStorePort()
    )
    assert isinstance(w_off, EnrichingRendererAdapter)
    assert w_off._enricher._config.enable_media_rag is False

    a_req = parser.parse_args(["studio-draft", "b.json", "--keyframes", "on", "--media-rag", "on"])
    with pytest.raises(StudioError, match="media-rag=on"):
        build_enriching_renderer_from_cli(a_req, inner, dry_run=True, artifact_store=None)


# 22. Ratchet A: Retries and -qh promotion renders preserve initial MediaRagAuditReceipt.
def test_pr52_media_rag_audit_preserved_across_retries_and_qh_promotion(tmp_path: Path) -> None:
    """Confirm in-memory cache hits on compile retry / -qh promotion do not zero RAG receipts."""
    from src.adapters.media_rag_store import MediaRagAuditReceipt

    async def _run() -> None:
        store = FakeArtifactStorePort()
        al = _make_alignment(
            spans=(BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=5.0),),
            total_duration=5.0,
        )
        beats = (
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("k1",),
                visual_intent="Ironwood TPU optical interconnect mesh",
                visual_archetype="callout",
            ),
        )
        cfg = MediaEnrichmentConfig(
            enabled=True, enable_keyframes=True, enable_broll=False, palette_mood="editorial_light"
        )
        # Seed catalog with Ch 1.
        w1 = tmp_path / "ch1"
        w1.mkdir()
        bp1 = _make_blueprint(
            brief_id="ep-ch1", scene_id="s1", style=VisualStyle.REMOTION_MOTION, beats=beats
        )
        enr1 = StudioMediaEnricher(cfg, visual_port=FakeVisualAssetPort(), artifact_store=store)
        await enr1.prepare_assets(bp1, al, output_dir=str(w1 / "media"), audit_work_dir=w1)
        # Simulate compile retry + -qh promotion on the same enricher instance.
        r1_promo = await enr1.prepare_assets(
            bp1, al, output_dir=str(w1 / "media"), audit_work_dir=w1
        )
        assert r1_promo.media_rag_misses == 1 and r1_promo.media_rag_hits == 0
        rec1 = MediaRagAuditReceipt.model_validate_json(
            (w1 / "media_rag_audit.json").read_text(encoding="utf-8")
        )
        assert rec1.misses == 1 and rec1.indexed_new == 1 and rec1.beats[0].status == "miss"

        # Ch 2 hits RAG on attempt 1, then retries / promotes to -qh in-memory -> hits stay 1!
        w2 = tmp_path / "ch2"
        w2.mkdir()
        bp2 = _make_blueprint(
            brief_id="ep-ch2", scene_id="s2", style=VisualStyle.REMOTION_MOTION, beats=beats
        )
        vis2 = FakeVisualAssetPort()
        enr2 = StudioMediaEnricher(cfg, visual_port=vis2, artifact_store=store)
        await enr2.prepare_assets(bp2, al, output_dir=str(w2 / "media"), audit_work_dir=w2)
        r2_promo = await enr2.prepare_assets(
            bp2, al, output_dir=str(w2 / "media"), audit_work_dir=w2
        )
        assert len(vis2.calls) == 0
        assert r2_promo.media_rag_hits == 1 and r2_promo.media_rag_misses == 0
        rec2 = MediaRagAuditReceipt.model_validate_json(
            (w2 / "media_rag_audit.json").read_text(encoding="utf-8")
        )
        assert rec2.hits == 1 and rec2.beats[0].status == "hit"

    asyncio.run(_run())
