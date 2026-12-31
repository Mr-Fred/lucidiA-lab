"""Co-located hermetic tests for concrete Phase 2 Studio adapters (`src/adapters/`).

Enforces zero real network sockets via a Windows-compatible `socketpair` guard,
exercises `P2-EC-12` scrubbed `shell=False` / `<= 60s` subprocess sandboxing
for Manim, FFprobe, FFmpeg (`tpad`, `.srt`, `tile=2x2`), and Piper TTS, verifies
Gemini AFC/redaction + Ollama loopback multimodal Vision + `X1000X` restoration,
and validates phonetic glossary TTS + local Whisper ASR alignment.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
import logging
import socket
import sys
import types
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.adapters.fakes.fake_ports import FakeStorage
from src.adapters.manim_renderer_adapter import (
    SAFE_SUBPROCESS_ENV_KEYS,
    DefaultSubprocessRunner,
    ManimRendererAdapter,
    SubprocessResult,
    build_scrubbed_env,
)
from src.adapters.studio_audio_adapter import (
    LocalFasterWhisperAdapter,
    PiperTtsAdapter,
    StudioTtsAdapter,
    apply_phonetic_glossary,
)
from src.adapters.studio_json_transport import DefaultStudioJsonTransport
from src.adapters.studio_llm_adapter import StudioLlmAdapter
from src.curation.content_models import ContentItem, ContentState, VideoFormat
from src.curation.exceptions import SchemaValidationError, UrlPolicyError
from src.curation.locale_policy import resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief, build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.ports.studio_port import (
    AudioTranscriptionPort,
    RendererPort,
    SceneCoderPort,
    ScriptSynthesisPort,
    TtsPort,
    TtsSynthesisResult,
    VisionCriticPort,
)
from src.studio.exceptions import AudioQaError, RenderError, StaticGuardError, StudioError
from src.studio.locale_pack import LocalizedScriptPack, PhoneticEntry
from src.studio.model_routing import (
    ModelEndpointSpec,
    ModelTier,
    NodeRole,
    get_model_routing_profile,
)
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneBeatSpec,
    SceneBlueprint,
    VisualStyle,
    WordTiming,
)
from src.studio.pixel_qa import evaluate_gate_a

# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

_CLEAN_MANIM_CODE = (
    "from __future__ import annotations\n"
    "from manim import Scene, Text\n\n"
    "class KvCacheScene(Scene):\n"
    "    def construct(self) -> None:\n"
    "        self.add(Text('KV-Cache'))\n"
)


# Guard real network sockets while permitting asyncio event-loop self-pipes.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real network sockets while allowing `asyncio` event-loop self-pipes.

    Args:
        monkeypatch: Pytest monkeypatch fixture used to patch `socket` helpers.
    """
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local self-pipe socketpairs created by `asyncio` event loops.

        Args:
            *args: Positional arguments forwarded to `socket.socketpair`.
            **kwargs: Keyword arguments forwarded to `socket.socketpair`.

        Returns:
            Connected local socket pair for event-loop self-pipes.

        Raises:
            AssertionError: If a disallowed socketpair family is requested.
        """
        # Permit self-pipe socketpairs only on local loopback or UNIX domain families.
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed_win: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed_win.add(af_unix)
            if args and args[0] not in allowed_win:
                raise AssertionError("Non-loopback socketpair is forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-UNIX socketpair is forbidden in hermetic tests.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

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
            raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _guarded_connect(self: socket.socket, address: Any) -> None:
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup.

        Args:
            self: Socket instance on which `connect` was invoked.
            address: Target address tuple or filesystem socket path.

        Raises:
            AssertionError: On any non-loopback or non-self-pipe connect attempt.
        """
        # Allow loopback self-pipe connects on Windows; block all external targets.
        if (
            sys.platform == "win32"
            and in_self_pipe
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in {"127.0.0.1", "::1"}
        ):
            _ORIG_CONNECT(self, address)
            return
        raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _forbid_net(*args: Any, **kwargs: Any) -> Any:
        """Reject DNS lookups and TCP connection helpers in hermetic tests.

        Args:
            *args: Positional arguments (ignored).
            **kwargs: Keyword arguments (ignored).

        Returns:
            Never returns; always raises `AssertionError`.

        Raises:
            AssertionError: Always, because real network I/O is forbidden.
        """
        raise AssertionError("Real DNS or network connections are forbidden in hermetic tests.")

    # Patch socket constructors, connect, DNS lookup, and TCP helpers.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)
    # Keep --keyframes=auto offline/hermetic across Studio CLI wiring tests.
    from src.adapters import studio_media_enricher as _sme

    monkeypatch.setattr(_sme, "probe_media_worker_health", lambda *_a, **_kw: False)


# Build checksum-verified SynthesisBrief test fixture targeting fr-FR and en-US.
def _make_brief() -> SynthesisBrief:
    """Create a deterministic checksum-verified `SynthesisBrief` fixture.

    Returns:
        Frozen `SynthesisBrief` targeting `fr-FR` and `en-US`.
    """
    item = ContentItem(
        item_id="item-adp-01",
        source_id="chrome_blog",
        canonical_url="https://developer.chrome.com/blog/kv-cache",
        source_locale="en-US",
        title="KV-Cache Architecture",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="b" * 64,
        simhash_64="0" * 16,
        attribution_text="chrome_blog (CC-BY-4.0) — https://developer.chrome.com/blog/kv-cache",
        discovered_at="2026-12-14T00:00:00Z",
        updated_at="2026-12-14T00:00:00Z",
    )
    ev = TriageEvaluation(
        eval_id="eval-adp-01",
        item_id="item-adp-01",
        revision_id="rev-adp-01",
        audience_profile_id="francophone_africa_v1",
        scores=TriageScores(
            conceptual_depth=88,
            visual_explainability=90,
            learner_relevance=86,
            language_gap=82,
            hook_strength=84,
        ),
        weighted_score=87.0,
        recommended_format=VideoFormat.DUAL_FUNNEL,
        next_state=ContentState.APPROVED_FOR_SYNTHESIS,
        learner_angles_by_locale={"fr-FR": "Comprendre KV-Cache", "en-US": "KV-Cache Guide"},
        rationale="High visual clarity.",
        model_name="gemini-3.8-flash",
        evaluated_at="2026-12-14T00:00:00Z",
    )
    return build_synthesis_brief(
        brief_id="brief-adp-01",
        primary_item=item,
        evaluation=ev,
        clustered_items=(),
        target_locales=("fr-FR", "en-US"),
        target_format=VideoFormat.DUAL_FUNNEL,
        merged_source_markdown="# KV-Cache\n\nKV-Cache speeds up WebGPU inference.",
        preserved_tech_terms=("KV-Cache", "WebGPU"),
    )


# Build language-neutral SceneBlueprint fixture with one beat.
def _make_blueprint() -> SceneBlueprint:
    """Create a deterministic `SceneBlueprint` fixture for adapter tests.

    Returns:
        Frozen `SceneBlueprint` with one beat.
    """
    return SceneBlueprint(
        brief_id="brief-adp-01",
        scene_id="brief-adp-01-scene-1",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="beat-1",
                string_keys=("hook.title",),
                visual_intent="Explain KV-Cache and WebGPU memory flow",
            ),
        ),
        target_duration_seconds=6.0,
    )


# Build policy-aligned LocalizedScriptPack fixture carrying phonetic glossary hints.
def _make_pack(locale: str = "fr-FR") -> LocalizedScriptPack:
    """Create a policy-valid `LocalizedScriptPack` with phonetic hints.

    Args:
        locale: Target BCP-47 locale tag.

    Returns:
        Validated `LocalizedScriptPack`.
    """
    fp = resolve_locale_font_profile(locale)
    return LocalizedScriptPack(
        brief_id="brief-adp-01",
        locale=fp.locale,
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"hook.title": "Accélérer KV-Cache sur WebGPU"},
        narration_beats={"beat-1": "Le KV-Cache accélère WebGPU."},
        phonetic_glossary=(
            PhoneticEntry(term="KV-Cache", display="KV-Cache", tts_hint="ké vi cache"),
            PhoneticEntry(term="WebGPU", display="WebGPU", tts_hint="web jé pé u"),
        ),
        title="KV-Cache",
        description="Guide technique",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="chrome_blog (CC-BY-4.0)",
    )


# Generate minimal RIFF PCM16 WAV bytes in memory for TTS duration checks.
def _make_wav_bytes(duration_seconds: float = 1.5, sample_rate: int = 8000) -> bytes:
    """Create a valid minimal RIFF PCM16 WAV byte stream for hermetic audio tests.

    Args:
        duration_seconds: Target WAV duration in seconds.
        sample_rate: Audio sampling rate in Hz.

    Returns:
        Valid RIFF WAV bytes.
    """
    nframes = int(duration_seconds * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * nframes)
    return buf.getvalue()


# Generate minimal valid PNG header bytes under the 5 MB Vision cap.
def _make_png_bytes() -> bytes:
    """Create a minimal valid PNG header byte payload under 5 MB.

    Returns:
        Valid PNG header + dummy chunk bytes.
    """
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


# P2-EC-12: Sandboxed Manim & Piper subprocesses (scrubbed env, shell=False, <= 60s, tpad, 2x2).
def test_p2_ec12_sandboxed_manim_and_piper_scrubbed_env_shell_false_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify scrubbed env, `shell=False`, `<= 60s` timeout, AST gate, `tpad`, and `tile=2x2`.

    Args:
        tmp_path: Pytest temporary workspace directory.
        monkeypatch: Pytest monkeypatch fixture injecting secret env vars.
    """
    # Inject host secrets and verify ZERO secrets ever leak into child subprocess env.
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSecret123")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaGoogleSecret456")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret789")
    scrubbed = build_scrubbed_env()
    assert set(scrubbed.keys()) <= SAFE_SUBPROCESS_ENV_KEYS
    for secret_key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN"):
        assert secret_key not in scrubbed

    # Verify DefaultSubprocessRunner source enforces shell=False and rejects timeout > 60s.
    runner_tree = ast.parse(
        Path("src/adapters/manim_renderer_adapter.py").read_text(encoding="utf-8")
    )
    for node in ast.walk(runner_tree):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False
    # Reject timeout > 60s and unscrubbed env keys before any spawn.
    with pytest.raises(RenderError):
        asyncio.run(
            DefaultSubprocessRunner().run(
                ["echo", "hi"], cwd=tmp_path, env=scrubbed, timeout_seconds=61.0
            )
        )
    with pytest.raises(RenderError):
        asyncio.run(
            DefaultSubprocessRunner().run(
                ["echo", "hi"],
                cwd=tmp_path,
                env={"GEMINI_API_KEY": "AIzaSecret123"},
                timeout_seconds=10.0,
            )
        )

    # Record every spawned subprocess invocation for post-run assertions.
    recorded: list[tuple[list[str], Path, dict[str, str], float, str | None]] = []

    class _FakeRunner:
        """Fake SubprocessRunner capturing all spawned commands and emitting stub artifacts."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            """Record scrubbed subprocess args and create expected mock output files.

            Args:
                argv: Command argument list.
                cwd: Process working directory.
                env: Child environment dictionary.
                timeout_seconds: Process timeout limit.
                input_text: Optional stdin text.

            Returns:
                Zero-exit `SubprocessResult`.
            """
            # Simulate ffprobe duration output and Piper WAV artifact creation.
            cmd = list(argv)
            recorded.append((cmd, cwd, dict(env), timeout_seconds, input_text))
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "3.50\n", "")
            if cmd[0] == "piper":
                out_idx = cmd.index("--output_file") + 1
                Path(cmd[out_idx]).write_bytes(_make_wav_bytes(2.0))
            return SubprocessResult(0, "", "")

    # Instantiate renderer with fake runner and prepare 6.0s narration audio.
    fake_runner = _FakeRunner()
    renderer = ManimRendererAdapter(
        runner=fake_runner, default_output_dir=str(tmp_path / "renders"), timeout_seconds=45.0
    )
    assert isinstance(renderer, RendererPort)
    bp = _make_blueprint()
    pack = _make_pack("fr-FR")
    alignment = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="Bonjour", start=0.0, end=6.0),),
        total_duration_seconds=6.0,
    )
    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(_make_wav_bytes(6.0))

    # Malicious source fails StaticGuardError BEFORE writing files or spawning subprocesses.
    with pytest.raises(StaticGuardError):
        asyncio.run(
            renderer.render_scene(
                "import os\nos.system('id')", bp, pack, alignment, str(audio_file)
            )
        )
    assert recorded == []

    # Verify Manim, ffprobe, ffmpeg mux (tpad + .srt), and 2x2 contact sheet commands.
    result = asyncio.run(
        renderer.render_scene(_CLEAN_MANIM_CODE, bp, pack, alignment, str(audio_file))
    )
    assert len(recorded) == 4
    # Confirm exact command sequence and ffmpeg filter flags.
    assert [entry[0][0] for entry in recorded] == ["manim", "ffprobe", "ffmpeg", "ffmpeg"]
    mux_argv, sheet_argv = recorded[2][0], recorded[3][0]
    assert any("tpad=stop_mode=clone:stop_duration=2.500000" in arg for arg in mux_argv)
    assert "-c:s" in mux_argv and "mov_text" in mux_argv
    assert mux_argv[mux_argv.index("-ar") + 1] == "48000"
    assert any(
        "scale=640:360,tile=2x2:padding=8:margin=8:color=0x334155" in arg for arg in sheet_argv
    )
    assert result.scene_duration_seconds == 6.0
    assert result.artifact.contact_sheet_path is not None

    # Piper TTS runs via scrubbed shell=False subprocess and applies phonetic glossary.
    piper = PiperTtsAdapter(
        runner=fake_runner, default_output_dir=str(tmp_path / "audio"), timeout_seconds=30.0
    )
    assert isinstance(piper, TtsPort)
    piper_ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.TTS_NARRATOR_DRAFT)
    tts_res = asyncio.run(piper.synthesize_narration(pack, piper_ep))
    assert len(recorded) == 5
    assert recorded[-1][0][0] == "piper"
    assert "ké vi cache" in (recorded[-1][4] or "")
    assert Path(tts_res.audio_path).is_file()

    # Every single spawned command across Manim, FFprobe, FFmpeg, and Piper had scrubbed env.
    for cmd, _, env, timeout, _ in recorded:
        assert isinstance(cmd, list) and len(cmd) > 0
        assert 0.0 < timeout <= 60.0
        assert set(env.keys()) <= SAFE_SUBPROCESS_ENV_KEYS
        assert "GEMINI_API_KEY" not in env
        assert "GOOGLE_API_KEY" not in env
        assert "OPENAI_API_KEY" not in env
        assert "GITHUB_TOKEN" not in env


# Verify moderate Manim overshoot is time-fitted via setpts while extreme overshoot fails Gate A.
def test_manim_renderer_time_fits_moderate_overshoot_and_rejects_extreme(tmp_path: Path) -> None:
    """Verify moderate video overshoot uses `setpts` while `> 2x` overshoot stays unscaled.

    Args:
        tmp_path: Pytest temporary workspace directory.
    """
    probed_dur = "9.00\n"
    mux_cmds: list[list[str]] = []

    class _OvershootRunner:
        """Fake SubprocessRunner returning configurable ffprobe durations and logging mux args."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            """Record ffmpeg mux commands and return mocked ffprobe durations."""
            del cwd, env, timeout_seconds, input_text
            cmd = list(argv)
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, probed_dur, "")
            if cmd[0] == "ffmpeg" and "-c:v" in cmd:
                mux_cmds.append(cmd)
            return SubprocessResult(0, "", "")

    renderer = ManimRendererAdapter(
        runner=_OvershootRunner(),
        default_output_dir=str(tmp_path / "renders"),
        timeout_seconds=30.0,
    )
    bp = _make_blueprint()
    pack = _make_pack("fr-FR")
    alignment = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="Bonjour", start=0.0, end=6.0),),
        total_duration_seconds=6.0,
    )
    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(_make_wav_bytes(6.0))

    # 1. Moderate overshoot (9.0s <= 2.0 * 6.0s) scales PTS cleanly to 6.0s without tpad.
    mod_res = asyncio.run(
        renderer.render_scene(_CLEAN_MANIM_CODE, bp, pack, alignment, str(audio_file))
    )
    assert any("setpts=0.666667*PTS" in arg for arg in mux_cmds[0])
    assert not any("tpad=" in arg for arg in mux_cmds[0])
    assert mod_res.scene_duration_seconds == 6.0

    # 2. Extreme overshoot (15.0s > 2.0 * 6.0s) leaves raw duration unscaled so Gate A catches it.
    mux_cmds.clear()
    probed_dur = "15.00\n"
    ext_res = asyncio.run(
        renderer.render_scene(_CLEAN_MANIM_CODE, bp, pack, alignment, str(audio_file))
    )
    assert not any("setpts=" in arg for arg in mux_cmds[0])
    assert not any("tpad=" in arg for arg in mux_cmds[0])
    assert ext_res.scene_duration_seconds == 15.0


# Verify timestamp-aligned mobject_telemetry.json merge, setpts scaling, and Gate A detection.
def test_collect_gate_a_telemetry_timestamp_alignment_and_named_failures(tmp_path: Path) -> None:
    """Verify `collect_gate_a_telemetry` aligns snapshots by timestamp and detects overlap."""
    from src.adapters.ffmpeg_frame_telemetry import collect_gate_a_telemetry

    work_dir = tmp_path / "scene_work"
    work_dir.mkdir()
    # Build 4 distinct 160x90 non-blank grayscale frames matching LANDSCAPE_16X9 preview luma.
    raw_gray = b"".join(bytes([120 + idx * 15]) * (160 * 90) for idx in range(4))
    gray_path = work_dir / "telemetry.gray"
    mob_path = work_dir / "mobject_telemetry.json"

    # 1. With total_scene_time=12.0s compressed to duration=6.0s via setpts, timestamps halve.
    snapshots = [
        {
            "timestamp_seconds": 0.0,
            "boxes": [
                {"x_min": 0.08, "y_min": 0.1, "x_max": 0.4, "y_max": 0.4, "label": "card:Week 1"}
            ],
        },
        {
            "timestamp_seconds": 6.0,
            "boxes": [
                {"x_min": 0.20, "y_min": 0.2, "x_max": 0.55, "y_max": 0.6, "label": "card:Node A"},
                {"x_min": 0.22, "y_min": 0.2, "x_max": 0.57, "y_max": 0.6, "label": "card:Node B"},
            ],
        },
        {
            "timestamp_seconds": 12.0,
            "boxes": [
                {"x_min": 0.0, "y_min": 0.2, "x_max": 0.3, "y_max": 0.5, "label": "text:Clipped"}
            ],
        },
    ]
    gray_path.write_bytes(raw_gray)
    mob_path.write_text(json.dumps({"total_scene_time": 12.0, "snapshots": snapshots}))
    frames = collect_gate_a_telemetry(
        work_dir=work_dir,
        scene_id="s1",
        locale="en-US",
        luma_w=160,
        luma_h=90,
        duration_seconds=6.0,
    )
    # After 2x scaling (0.0, 3.0, 6.0), frame timestamps 0.0, 1.5 -> snap 0; 3.0, 4.5 -> snap 6s.
    assert frames[0].boxes[0].label == "card:Week 1"
    assert frames[1].boxes[0].label == "card:Week 1"
    assert [b.label for b in frames[2].boxes] == ["card:Node A", "card:Node B"]
    assert [b.label for b in frames[3].boxes] == ["card:Node A", "card:Node B"]
    assert not gray_path.exists() and not mob_path.exists()

    report = evaluate_gate_a(frames, scene_duration_seconds=6.0, alignment_duration_seconds=6.0)
    assert report.passed is False
    assert report.overlapping_frames == (2, 3)
    joined = "\n".join(report.violations)
    assert "card:Node A vs card:Node B IoU=0.89" in joined

    # 2. Verify latest-snapshot <= frame_timestamp fallback holds across tpad duration tail.
    gray_path.write_bytes(raw_gray)
    mob_path.write_text(
        json.dumps(
            {
                "total_scene_time": 3.0,
                "snapshots": [
                    {
                        "timestamp_seconds": 0.0,
                        "boxes": [
                            {
                                "x_min": 0.1,
                                "y_min": 0.1,
                                "x_max": 0.4,
                                "y_max": 0.4,
                                "label": "card:A",
                            }
                        ],
                    },
                    {
                        "timestamp_seconds": 2.5,
                        "boxes": [
                            {
                                "x_min": 0.01,
                                "y_min": 0.2,
                                "x_max": 0.3,
                                "y_max": 0.5,
                                "label": "text:Ghost",
                            }
                        ],
                    },
                ],
            }
        )
    )
    padded_frames = collect_gate_a_telemetry(
        work_dir=work_dir,
        scene_id="s1",
        locale="en-US",
        luma_w=160,
        luma_h=90,
        duration_seconds=6.0,
    )
    assert padded_frames[1].boxes[0].label == "card:A"
    assert padded_frames[2].boxes[0].label == "text:Ghost"
    assert padded_frames[3].boxes[0].label == "text:Ghost"
    clip_report = evaluate_gate_a(
        padded_frames, scene_duration_seconds=6.0, alignment_duration_seconds=6.0
    )
    assert "text:Ghost" in "\n".join(clip_report.violations)

    # 3. Unsampled mid-beat overlap surfaces as an extra frame; transient footer-only is ignored.
    # Paint half the frame bright so luma analysis marks frames 0..3 as non-blank foreground.
    non_blank_gray = b"".join(
        bytes([10 + idx * 10]) * (160 * 45) + bytes([200 - idx * 10]) * (160 * 45)
        for idx in range(4)
    )
    gray_path.write_bytes(non_blank_gray)
    # Seed four clean snapshots aligned exactly to the 4 FFmpeg sample timestamps (0, 2, 4, 6).
    mid_snaps = [
        {
            "timestamp_seconds": float(ts),
            "boxes": [
                {"x_min": 0.1, "y_min": 0.1, "x_max": 0.4, "y_max": 0.4, "label": f"card:Beat{ts}"}
            ],
        }
        for ts in (0, 2, 4, 6)
    ]
    # Add a transient clear_beat() footer-only snapshot that must be ignored as non-blank.
    mid_snaps.append(
        {
            "timestamp_seconds": 3.8,
            "boxes": [
                {"x_min": 0.2, "y_min": 0.85, "x_max": 0.8, "y_max": 0.94, "label": "footer:CC-BY"}
            ],
        }
    )
    # Add an unsampled mid-beat collision between 4.0s and 6.0s that Gate A must surface.
    mid_snaps.append(
        {
            "timestamp_seconds": 5.0,
            "boxes": [
                {
                    "x_min": 0.2,
                    "y_min": 0.2,
                    "x_max": 0.5,
                    "y_max": 0.35,
                    "label": "text:Life Events",
                },
                {
                    "x_min": 0.22,
                    "y_min": 0.2,
                    "x_max": 0.52,
                    "y_max": 0.35,
                    "label": "text:Milestones",
                },
            ],
        }
    )
    mob_path.write_text(json.dumps({"total_scene_time": 8.0, "snapshots": mid_snaps}))
    # Collect telemetry and verify the collision surfaces cleanly as frame 4.
    mid_frames = collect_gate_a_telemetry(
        work_dir=work_dir,
        scene_id="s1",
        locale="en-US",
        luma_w=160,
        luma_h=90,
        duration_seconds=8.0,
    )
    assert len(mid_frames) == 5 and mid_frames[4].frame_index == 4
    mid_rep = evaluate_gate_a(
        mid_frames, scene_duration_seconds=8.0, alignment_duration_seconds=8.0
    )
    assert mid_rep.blank_frames == ()
    assert mid_rep.overlapping_frames == (4,)
    assert "text:Life Events vs text:Milestones" in "\n".join(mid_rep.violations)


# Verify DefaultStudioJsonTransport Gemini AFC disabled, API key redaction, and Ollama SSRF guard.
def test_studio_json_transport_gemini_afc_ollama_redaction_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `DefaultStudioJsonTransport` Gemini AFC=off, secret scrubbing, and Ollama SSRF."""
    # Capture mock Ollama /api/chat requests for loopback assertions.
    ollama_requests: list[dict[str, Any]] = []

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        """Serve mock Ollama `/api/chat` JSON completion output."""
        body = json.loads(request.content.decode("utf-8"))
        ollama_requests.append(body)
        return httpx.Response(
            200,
            json={
                "message": {"content": json.dumps({"source_code": _CLEAN_MANIM_CODE})},
                "prompt_eval_count": 120,
                "eval_count": 40,
            },
        )

    # Track mock Gemini SDK calls, client closure, and simulated error injection.
    gemini_calls: list[dict[str, Any]] = []
    closed_flags: list[bool] = []
    raise_sdk_error = False

    class _FakeGenAiTypes:
        """Stub `google.genai.types` capturing `AutomaticFunctionCallingConfig`."""

        class AutomaticFunctionCallingConfig:
            """Stub AFC config recording `disable` flag."""

            def __init__(self, *, disable: bool = False) -> None:
                """Store disable boolean.

                Args:
                    disable: Whether automatic function calling is disabled.
                """
                self.disable = disable

        class GenerateContentConfig:
            """Stub GenerateContentConfig retaining config kwargs."""

            def __init__(self, **kwargs: Any) -> None:
                """Store generation config fields.

                Args:
                    **kwargs: Arbitrary config fields forwarded to Gemini stub.
                """
                self.kwargs = kwargs

        class Part:
            """Stub multimodal Part factory."""

            @staticmethod
            def from_bytes(*, data: bytes, mime_type: str) -> dict[str, Any]:
                """Return inline bytes descriptor.

                Args:
                    data: Raw image byte payload.
                    mime_type: MIME type of the inline part.

                Returns:
                    Dictionary capturing inline bytes and MIME type.
                """
                return {"data": data, "mime_type": mime_type}

    class _FakeAsyncModels:
        """Stub `client.aio.models` responding to Studio prompts."""

        async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            """Record Gemini invocation and return deterministic JSON payloads.

            Args:
                model: Requested Gemini model name.
                contents: Prompt text or multimodal part list.
                config: Stub `GenerateContentConfig`.

            Returns:
                SimpleNamespace mimicking a `google.genai` response object.

            Raises:
                RuntimeError: When `raise_sdk_error` simulates an API failure.
            """
            gemini_calls.append({"model": model, "contents": contents, "config": config})
            if raise_sdk_error:
                raise RuntimeError(
                    "Upstream rejected key AIzaSuperSecretXYZ?key=AIzaSuperSecretXYZ"
                )
            # Route mock Gemini responses by system_instruction role.
            sys_inst = str(config.kwargs.get("system_instruction", ""))
            if "storyboard architect" in sys_inst:
                txt = json.dumps(
                    {
                        "scene_id": "brief-adp-01-scene-1",
                        "target_duration_seconds": 6.0,
                        "beats": [
                            {
                                "beat_id": "beat-1",
                                "string_keys": ["hook.title"],
                                "visual_intent": "Explain KV-Cache and WebGPU",
                            }
                        ],
                    }
                )
            elif "localization author" in sys_inst:
                # Extract dynamic X1000X/X1001X tokens from user prompt to echo back cleanly.
                tokens = ["X1000X", "X1001X"]
                if "tokens=" in str(contents):
                    seg = str(contents).split("tokens=", 1)[1].split("\n", 1)[0]
                    tokens = json.loads(seg)
                txt = json.dumps(
                    {
                        "strings": {"hook.title": f"Accélérer {tokens[0]}"},
                        "narration_beats": {"beat-1": f"{tokens[0]} avec {tokens[-1]}"},
                        "phonetic_glossary": [],
                        "title": f"Guide {tokens[0]}",
                        "description": f"Comprendre {tokens[-1]}",
                        "hashtags": ["#LucidiaLab"],
                    }
                )
            else:
                txt = json.dumps(
                    {
                        "verdict": "APPROVE",
                        "issues": [],
                        "suggested_fixes": [],
                        "confidence": 0.96,
                    }
                )
            return types.SimpleNamespace(
                text=txt,
                usage_metadata=types.SimpleNamespace(
                    prompt_token_count=200, candidates_token_count=60
                ),
            )

    class _FakeAio:
        """Stub `client.aio` tracking `aclose()` cleanup."""

        def __init__(self) -> None:
            """Bind async model stub."""
            self.models = _FakeAsyncModels()

        async def aclose(self) -> None:
            """Record client closure."""
            closed_flags.append(True)

    class _FakeGenAiClient:
        """Stub `google.genai.Client`."""

        def __init__(self, *, api_key: str) -> None:
            """Store API key and create async handle.

            Args:
                api_key: Gemini API key passed to client constructor.
            """
            self.api_key = api_key
            self.aio = _FakeAio()

    # Register fake google.genai module and test API key in sys.modules / env.
    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = _FakeGenAiClient  # type: ignore[attr-defined]
    fake_genai.types = _FakeGenAiTypes  # type: ignore[attr-defined]
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSuperSecretXYZ")

    # Verify DefaultStudioJsonTransport Gemini AFC disabled, Ollama loopback, and key redaction.
    json_tr = DefaultStudioJsonTransport(
        ollama_http_transport=httpx.MockTransport(_ollama_handler),
    )
    hybrid = get_model_routing_profile("hybrid_ultra_v1")
    local = get_model_routing_profile("local_ollama_gpu_v1")

    raw_gem = asyncio.run(
        json_tr.generate(
            endpoint=hybrid.resolve(NodeRole.BLUEPRINT_ARCHITECT),
            system_instruction="sys",
            user_prompt="user prompt",
        )
    )
    assert raw_gem.input_tokens == 200
    assert gemini_calls[-1]["config"].kwargs["automatic_function_calling"].disable is True

    raw_oll = asyncio.run(
        json_tr.generate(
            endpoint=local.resolve(NodeRole.SCENE_CODER_INITIAL),
            system_instruction="sys",
            user_prompt="code",
        )
    )
    assert "KvCacheScene" in raw_oll.json_text
    assert len(ollama_requests) == 1

    # Verify non-loopback Ollama base_url fails closed with UrlPolicyError.
    evil_ep = local.resolve(NodeRole.SCENE_CODER_INITIAL).model_copy(
        update={"base_url": "https://evil.example:11434"}
    )
    with pytest.raises(UrlPolicyError):
        asyncio.run(
            json_tr.generate(
                endpoint=evil_ep,
                system_instruction="sys",
                user_prompt="code",
            )
        )

    # Verify Gemini SDK errors scrub API keys and always call client.aio.aclose().
    sheet_path = tmp_path / "sheet.png"
    sheet_path.write_bytes(_make_png_bytes())
    raise_sdk_error = True
    with pytest.raises(StudioError) as err_info:
        asyncio.run(
            json_tr.generate(
                endpoint=hybrid.resolve(NodeRole.VISION_CRITIC_GATE_B),
                system_instruction="sys",
                user_prompt="critique",
                image_png_bytes=sheet_path.read_bytes(),
            )
        )
    assert "AIzaSuperSecretXYZ" not in str(err_info.value)
    assert "[REDACTED]" in str(err_info.value)
    assert all(closed_flags)


# Verify StudioLlmAdapter thin Layer 3 facade delegates all 3 ports through agent_runtime.
def test_studio_llm_adapter_facade_delegates_all_ports(tmp_path: Path) -> None:
    """Verify `StudioLlmAdapter` delegates all ports via Layer 2 slices and records ledger."""
    import re

    from src.adapters.agent_runtime import (
        ChatResponse,
        StopReason,
        ToolCallRequest,
        ToolDeclaration,
    )

    token_re = re.compile(r"\bX\d{4}X\b")
    recorded: list[dict[str, Any]] = []

    class _RoleRoutingChatTransport:
        """Hermetic multi-turn `StudioChatTransport` dispatching scripted tool calls by role."""

        async def chat(
            self,
            *,
            endpoint: Any,
            messages: Sequence[Any],
            tools: Sequence[ToolDeclaration] = (),
            json_mode: bool = False,
            think: bool | None = None,
            thinking_token_budget: int | None = None,
        ) -> ChatResponse:
            """Inspect declared tool names and emit matching valid tool call or JSON."""
            del thinking_token_budget
            recorded.append(
                {
                    "endpoint": endpoint,
                    "messages": list(messages),
                    "tools": list(tools),
                    "think": think,
                }
            )
            tool_names = {t.name for t in tools}
            user_txt = next(m.content for m in messages if m.role == "user")
            if "submit_blueprint" in tool_names:
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "bp1",
                            "submit_blueprint",
                            {
                                "scene_id": "brief-adp-01-scene-1",
                                "target_duration_seconds": 8.0,
                                "beats": [
                                    {
                                        "beat_id": "b1_intro_hook",
                                        "string_keys": ["hook.title"],
                                        "visual_intent": "Explain KV-Cache and WebGPU",
                                        "visual_archetype": "cards",
                                        "camera_action": "focus_zoom",
                                    }
                                ],
                            },
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                    input_tokens=150,
                    output_tokens=50,
                )
            if "submit_localized_pack" in tool_names:
                tokens = " ".join(sorted(set(token_re.findall(user_txt))))
                return ChatResponse(
                    text="",
                    tool_calls=(
                        ToolCallRequest(
                            "loc1",
                            "submit_localized_pack",
                            {
                                "strings": {"hook.title": f"Titre {tokens}"},
                                "narration_beats": {"b1_intro_hook": f"Explication {tokens}"},
                                "title": f"Guide {tokens}",
                                "description": f"Note {tokens}",
                                "hashtags": ["#LucidiaLab"],
                                "phonetic_glossary": [],
                            },
                        ),
                    ),
                    stop_reason=StopReason.TOOL_USE,
                    input_tokens=150,
                    output_tokens=50,
                )
            if "escalate_to_human" in tool_names and "request_clarification" not in tool_names:
                return ChatResponse(
                    text=f"```python\n{_CLEAN_MANIM_CODE}```",
                    stop_reason=StopReason.END_TURN,
                    input_tokens=120,
                    output_tokens=40,
                )
            assert json_mode is True and not tools
            return ChatResponse(
                text=json.dumps(
                    {
                        "verdict": "APPROVE",
                        "issues": [],
                        "suggested_fixes": [],
                        "confidence": 0.96,
                    }
                ),
                stop_reason=StopReason.END_TURN,
                input_tokens=80,
                output_tokens=20,
            )

    # Configure role-routing facade backed by FakeStorage for cross-provider ledger checks.
    storage = FakeStorage()
    adapter = StudioLlmAdapter(
        chat_transport=_RoleRoutingChatTransport(),
        storage=storage,
        billing_month_fn=lambda: "2026-12",
    )
    # Confirm facade implements all 3 hexagonal ports cleanly.
    assert isinstance(adapter, ScriptSynthesisPort)
    assert isinstance(adapter, SceneCoderPort)
    assert isinstance(adapter, VisionCriticPort)

    brief = _make_brief()
    hybrid = get_model_routing_profile("hybrid_ultra_v1")
    local = get_model_routing_profile("local_ollama_gpu_v1")
    # 1. Verify synthesize_blueprint forwards human_notes to blueprint_architect.
    bp = asyncio.run(
        adapter.synthesize_blueprint(
            brief,
            VisualStyle.MANIM_TECHNICAL,
            AspectProfile.LANDSCAPE_16X9,
            hybrid.resolve(NodeRole.BLUEPRINT_ARCHITECT),
            human_notes=("Emphasize KV-Cache hits",),
        )
    )
    assert any("Emphasize KV-Cache hits" in m.content for m in recorded[0]["messages"])
    # 2. Verify localize_script restores masked X1000X terms via locale_translator.
    pack = asyncio.run(
        adapter.localize_script(
            brief,
            bp,
            resolve_locale_font_profile("fr-FR"),
            hybrid.resolve(NodeRole.LOCALE_TRANSLATOR),
            human_notes=("Use French terms",),
        )
    )
    assert "KV-Cache" in pack.narration_beats["b1_intro_hook"]
    assert "WebGPU" in pack.narration_beats["b1_intro_hook"]
    # 3. Verify generate_scene_code delegates through manim_coder and passes static guard.
    align = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="KV-Cache", start=0.0, end=2.0),),
        total_duration_seconds=2.0,
    )
    code = asyncio.run(
        adapter.generate_scene_code(bp, pack, align, hybrid.resolve(NodeRole.SCENE_CODER_INITIAL))
    )
    assert "class KvCacheScene" in code
    # 4. Verify critique_contact_sheet delegates blindly via single-pass vision_critic.
    sheet_path = tmp_path / "sheet.png"
    sheet_path.write_bytes(_make_png_bytes())
    verdict = asyncio.run(
        adapter.critique_contact_sheet(
            str(sheet_path),
            bp,
            resolve_locale_font_profile("fr-FR"),
            local.resolve(NodeRole.VISION_CRITIC_GATE_B),
        )
    )
    assert verdict.verdict == "APPROVE"
    # Verify paid Gemini ledger rows > 0 USD and local Ollama ledger rows == 0 USD.
    ollama_entries = [e for e in storage.budget_entries if e.provider == "ollama"]
    gemini_entries = [e for e in storage.budget_entries if e.provider == "gemini"]
    assert len(ollama_entries) == 2 and all(e.estimated_usd == 0.0 for e in ollama_entries)
    assert len(gemini_entries) == 2 and all(e.estimated_usd > 0.0 for e in gemini_entries)

    # Non-loopback Ollama URL fails closed via DefaultStudioChatTransport inside ADK backend.
    evil_adapter = StudioLlmAdapter()
    evil_ep = local.resolve(NodeRole.SCENE_CODER_INITIAL).model_copy(
        update={"base_url": "https://evil.example:11434"}
    )
    # Expect StudioError wrapping the chained loopback UrlPolicyError from transport.
    with pytest.raises(StudioError, match="loopback") as ssrf_err:
        asyncio.run(evil_adapter.generate_scene_code(bp, pack, align, evil_ep))
    # Ensure URL policy violation detail stays explicit in the surfaced error message.
    assert "https://evil.example:11434" in str(ssrf_err.value)


# Verify phonetic glossary substitution, TTS ledger logging, and Whisper ASR alignment.
def test_studio_audio_adapter_phonetic_glossary_tts_and_whisper(tmp_path: Path) -> None:
    """Verify phonetic glossary substitution, Gemini/Piper TTS ledger, and Whisper alignment.

    Args:
        tmp_path: Pytest temporary directory for generated WAV outputs.
    """
    # Check deterministic longest-first phonetic substitution before TTS synthesis.
    pack = _make_pack("fr-FR")
    substituted = apply_phonetic_glossary("Le KV-Cache accélère WebGPU.", pack.phonetic_glossary)
    assert substituted == "Le ké vi cache accélère web jé pé u."

    captured_spoken: list[str] = []

    async def _fake_gemini_tts(spoken_text: str, endpoint: Any) -> bytes:
        """Capture glossary-substituted text and emit valid RIFF WAV bytes.

        Args:
            spoken_text: Substituted narration text sent to TTS.
            endpoint: Resolved TTS `ModelEndpointSpec`.

        Returns:
            Minimal valid RIFF PCM16 WAV bytes.
        """
        del endpoint
        captured_spoken.append(spoken_text)
        return _make_wav_bytes(2.0)

    # Exercise StudioTtsAdapter with mocked Gemini TTS and verify WAV + budget ledger.
    storage = FakeStorage()
    tts = StudioTtsAdapter(
        gemini_tts_fn=_fake_gemini_tts,
        storage=storage,
        billing_month_fn=lambda: "2026-12",
        default_output_dir=str(tmp_path / "audio"),
    )
    assert isinstance(tts, TtsPort)
    gemini_tts_ep = get_model_routing_profile("cloud_gemini_v1").resolve(
        NodeRole.TTS_NARRATOR_FINAL
    )
    tts_res = asyncio.run(tts.synthesize_narration(pack, gemini_tts_ep))
    assert captured_spoken == ["Le ké vi cache accélère web jé pé u."]
    assert Path(tts_res.audio_path).is_file()
    assert tts_res.alignment.total_duration_seconds == pytest.approx(2.4, abs=1e-4)
    assert len(tts_res.alignment.beat_spans) == 1
    assert tts_res.alignment.beat_spans[0].end_seconds == pytest.approx(2.0, abs=1e-4)
    assert len(storage.budget_entries) == 1
    assert storage.budget_entries[0].estimated_usd > 0.0

    # Injectable Whisper transcriber normalizes NFC text and preserves monotonic WordTiming.
    whisper = LocalFasterWhisperAdapter(
        transcriber=lambda path, loc: (
            "Le\u0301 cache acce\u0301le\u0300re",
            (
                WordTiming(word="L\u00e9", start=0.0, end=0.8),
                WordTiming(word="cache", start=0.8, end=1.4),
                WordTiming(word="acc\u00e9l\u00e8re", start=1.4, end=2.0),
            ),
            2.0,
        )
    )
    assert isinstance(whisper, AudioTranscriptionPort)
    asr_res = asyncio.run(whisper.transcribe_audio(tts_res.audio_path, "fr-fr"))
    assert asr_res.locale == "fr-FR"
    assert asr_res.transcript == "Lé cache accélère"
    assert asr_res.alignment.at_word("accélère") == 1.4


# Verify end-to-end studio-draft and studio-resume CLI dry-run + lazy ADK import.
def test_cli_studio_draft_and_resume_dry_run_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `studio-draft`, tampered/drive rejection, `studio-resume`, and lazy graph import.

    Args:
        tmp_path: Pytest temporary directory for DB, brief, ADK session DB, and reviews.
        capsys: Pytest stdout/stderr capture fixture.
    """
    import json

    import lucidia_tool

    # Confirm lucidia_tool.py and studio_cli_runner avoid top-level graph/adk imports.
    for cli_file in (Path("lucidia_tool.py"), Path("src/adapters/studio_cli_runner.py")):
        cli_tree = ast.parse(cli_file.read_text(encoding="utf-8"))
        for stmt in cli_tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    assert alias.name != "src.studio.graph" and not alias.name.startswith(
                        ("src.studio.graph.", "google.adk")
                    )
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                assert mod != "src.studio.graph" and not mod.startswith(
                    ("src.studio.graph.", "google.adk")
                )

    db_path = tmp_path / "studio_cli.db"
    session_db = tmp_path / "adk.db"
    reviews_dir = tmp_path / "reviews"
    renders_dir = tmp_path / "renders"
    brief_path = tmp_path / "brief.json"
    brief = _make_brief()
    brief_path.write_text(brief.model_dump_json(indent=2), encoding="utf-8")

    # Tampered brief fails SHA-256 verification cleanly with exit code 1.
    bad_brief_path = tmp_path / "bad_brief.json"
    bad_brief_path.write_text(
        brief.model_copy(update={"brief_sha256": "0" * 64}).model_dump_json(indent=2),
        encoding="utf-8",
    )
    bad_rc = lucidia_tool.main(
        [
            "studio-draft",
            str(bad_brief_path),
            "--db",
            str(db_path),
            "--session-db",
            str(session_db),
            "--reviews-dir",
            str(reviews_dir),
            "--dry-run-studio",
        ]
    )
    assert bad_rc == 1
    assert not session_db.exists()

    # /content/drive ADK session DB paths fail closed with exit code 1.
    drive_rc = lucidia_tool.main(
        [
            "studio-draft",
            str(brief_path),
            "--db",
            str(db_path),
            "--session-db",
            "/content/drive/MyDrive/adk.db",
            "--reviews-dir",
            str(reviews_dir),
            "--dry-run-studio",
        ]
    )
    assert drive_rc == 1

    # Valid studio-draft exports Gate 2 review sheets and pauses ADK SqliteSessionService.
    draft_cmd = [
        "studio-draft",
        str(brief_path),
        "--db",
        str(db_path),
        "--session-db",
        str(session_db),
        "--reviews-dir",
        str(reviews_dir),
        "--output-dir",
        str(renders_dir),
        "--dry-run-studio",
    ]
    assert lucidia_tool.main(draft_cmd) == 0
    draft_info = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert draft_info["status"] == "AWAITING_HITL_GATE2"
    assert draft_info["kind"] == "gate2"
    assert session_db.is_file()
    assert len(list(reviews_dir.glob("*_review.md"))) == 2

    # Wrong --interrupt-id fails closed with exit code 1.
    wrong_rc = lucidia_tool.main(
        [
            "studio-resume",
            "--db",
            str(db_path),
            "--session-db",
            str(session_db),
            "--session-id",
            draft_info["session_id"],
            "--interrupt-id",
            "gate2:wrong:r1",
            "--decision",
            "approve",
            "--dry-run-studio",
        ]
    )
    assert wrong_rc == 1

    # Approve session 1 via studio-resume -> COMPLETED with fr-FR and en-US approved.
    approve_rc = lucidia_tool.main(
        [
            "studio-resume",
            "--db",
            str(db_path),
            "--session-db",
            str(session_db),
            "--session-id",
            draft_info["session_id"],
            "--interrupt-id",
            draft_info["interrupt_id"],
            "--decision",
            "approve",
            "--dry-run-studio",
        ]
    )
    assert approve_rc == 0
    res_ok = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert res_ok["status"] == "COMPLETED"
    assert res_ok["locales"]["fr-FR"]["status"] == "APPROVED"
    assert res_ok["locales"]["en-US"]["status"] == "APPROVED"

    # Draft a second session and reject at Gate 2 -> REJECTED_AT_GATE2.
    assert lucidia_tool.main(draft_cmd) == 0
    draft2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    reject_rc = lucidia_tool.main(
        [
            "studio-resume",
            "--db",
            str(db_path),
            "--session-db",
            str(session_db),
            "--session-id",
            draft2["session_id"],
            "--interrupt-id",
            draft2["interrupt_id"],
            "--decision",
            "reject",
            "--notes",
            "Not ready",
            "--dry-run-studio",
        ]
    )
    assert reject_rc == 0
    res_rej = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert res_rej["status"] == "REJECTED_AT_GATE2"
    assert res_rej["locales"] == {}


# Verify 4 live-render hardening items (9:16 resolution, luma Gate A, Piper locales, ADK guard).
def test_live_render_polish_portrait_9x16_real_luma_telemetry_piper_locales_and_missing_adk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `PORTRAIT_9X16` flags, raw FFmpeg luma Gate A, multi-locale Piper, and ADK guard.

    Args:
        tmp_path: Pytest temporary directory for media artifacts and briefs.
        monkeypatch: Pytest monkeypatch fixture simulating missing `google-adk`.
        caplog: Pytest log capture fixture verifying clean `StudioError` message.
    """
    import lucidia_tool

    # Build 90x160 8-bit grayscale helper frames for clean, blank, frozen, and clipped tests.
    w, h = 90, 160

    def _gray_frame(box: tuple[int, int, int, int] | None, *, val: int = 220) -> bytes:
        """Create a single `w x h` 8-bit grayscale frame with optional bright rectangle.

        Args:
            box: Optional `(x0, y0, x1, y1)` pixel coordinates for foreground content.
            val: Foreground pixel luminance value (`0..255`).

        Returns:
            Raw `w * h` grayscale byte buffer.
        """
        buf = bytearray(w * h)
        if box is not None:
            x0, y0, x1, y1 = box
            for yy in range(y0, y1):
                for xx in range(x0, x1):
                    buf[yy * w + xx] = val
        return bytes(buf)

    # 4 distinct centered frames pass Gate A; second sequence exercises blank/frozen/clipped.
    clean_seq = b"".join(_gray_frame((20, 30, 70, 130), val=180 + idx * 15) for idx in range(4))
    defect_seq = b"".join(
        [
            _gray_frame(None),
            _gray_frame((20, 30, 70, 130), val=200),
            _gray_frame((20, 30, 70, 130), val=200),
            _gray_frame((0, 30, 50, 130), val=210),
        ]
    )
    current_seq = clean_seq
    recorded: list[list[str]] = []

    class _LumaRunner:
        """Fake SubprocessRunner emitting real `telemetry.gray` and WAV artifacts."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            """Record argv and materialize grayscale telemetry or WAV files when requested.

            Args:
                argv: Spawned command arguments.
                cwd: Working directory for the command.
                env: Scrubbed environment dictionary.
                timeout_seconds: Bounded execution timeout.
                input_text: Optional stdin text.

            Returns:
                Zero-exit `SubprocessResult` with ffprobe duration `2.0`.
            """
            del env, timeout_seconds, input_text
            cmd = list(argv)
            recorded.append(cmd)
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "2.00\n", "")
            if cmd[0] == "ffmpeg" and "rawvideo" in cmd:
                Path(cmd[cmd.index("rawvideo") + 1]).write_bytes(current_seq)
            if cmd[0] == "piper":
                Path(cmd[cmd.index("--output_file") + 1]).write_bytes(_make_wav_bytes(2.0))
            return SubprocessResult(0, "", "")

    runner = _LumaRunner()
    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(_make_wav_bytes(2.0))
    align = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="Bonjour", start=0.0, end=2.0),),
        total_duration_seconds=2.0,
    )
    bp_916 = _make_blueprint().model_copy(update={"aspect_profile": AspectProfile.PORTRAIT_9X16})
    pack_fr = _make_pack("fr-FR")

    # 1. Preview PORTRAIT_9X16 passes -r 480,854, scale=360:640, and clean luma passes Gate A.
    prev_ren = ManimRendererAdapter(
        runner=runner, default_output_dir=str(tmp_path / "r1"), preview_quality=True
    )
    res_clean = asyncio.run(
        prev_ren.render_scene(_CLEAN_MANIM_CODE, bp_916, pack_fr, align, str(audio_file))
    )
    assert "-r" in recorded[0] and "480,854" in recorded[0]
    assert any("scale=360:640,tile=2x2" in a for a in recorded[3])
    assert not (
        Path(res_clean.artifact.contact_sheet_path or "").parent / "telemetry.gray"
    ).exists()
    gate_ok = evaluate_gate_a(
        res_clean.frame_telemetry,
        scene_duration_seconds=res_clean.scene_duration_seconds,
        alignment_duration_seconds=align.total_duration_seconds,
    )
    assert gate_ok.passed is True

    # 2. Production PORTRAIT_9X16 passes -r 1080,1920, and real luma catches blank/frozen/clipped.
    recorded.clear()
    current_seq = defect_seq
    prod_ren = ManimRendererAdapter(
        runner=runner, default_output_dir=str(tmp_path / "r2"), preview_quality=False
    )
    res_bad = asyncio.run(
        prod_ren.render_scene(_CLEAN_MANIM_CODE, bp_916, pack_fr, align, str(audio_file))
    )
    assert "-r" in recorded[0] and "1080,1920" in recorded[0]
    gate_bad = evaluate_gate_a(
        res_bad.frame_telemetry,
        scene_duration_seconds=res_bad.scene_duration_seconds,
        alignment_duration_seconds=align.total_duration_seconds,
    )
    assert gate_bad.passed is False
    assert gate_bad.blank_frames == (0,)
    assert gate_bad.frozen_frames == (2,)
    assert gate_bad.clipped_frames == (3,)

    # 3. Local Piper TTS resolves locale-matched .onnx voices under models_dir.
    recorded.clear()
    models_dir = tmp_path / "piper_models"
    piper = PiperTtsAdapter(
        runner=runner, default_output_dir=str(tmp_path / "audio"), models_dir=models_dir
    )
    piper_ep = get_model_routing_profile("local_ollama_gpu_v1").resolve(NodeRole.TTS_NARRATOR_DRAFT)
    asyncio.run(piper.synthesize_narration(_make_pack("fr-FR"), piper_ep))
    asyncio.run(piper.synthesize_narration(_make_pack("en-US"), piper_ep))
    fr_model = recorded[0][recorded[0].index("--model") + 1]
    en_model = recorded[1][recorded[1].index("--model") + 1]
    assert Path(fr_model) == (models_dir / "fr_FR-siwis-medium.onnx").resolve()
    assert Path(en_model) == (models_dir / "en_US-lessac-medium.onnx").resolve()

    # 4. Missing optional .[studio] (google-adk) fails cleanly with exit code 1 and StudioError.
    brief_path = tmp_path / "brief_missing_adk.json"
    brief_path.write_text(_make_brief().model_dump_json(indent=2), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "src.studio.graph", None)
    caplog.clear()
    rc = lucidia_tool.main(
        [
            "studio-draft",
            str(brief_path),
            "--db",
            str(tmp_path / "no_adk.db"),
            "--session-db",
            str(tmp_path / "no_adk_adk.db"),
            "--reviews-dir",
            str(tmp_path / "no_adk_reviews"),
            "--dry-run-studio",
        ]
    )
    assert rc == 1
    assert ".[studio]" in caplog.text


# Verify pure localization prompt masking, excerpts, checklist, and failure diagnostics.
def test_build_localize_prompt_and_diagnose_localization_failure() -> None:
    """Verify `build_localize_prompt` `X1000X` grounding and `diagnose_localization_failure`."""
    from src.adapters.studio_json_transport import (
        build_localize_prompt,
        diagnose_localization_failure,
    )

    brief = _make_brief()
    long_md = ("Filler architecture text. " * 220) + "\nKV-Cache and WebGPU accelerate inference."
    long_brief = brief.model_copy(
        update={"merged_source_markdown": long_md, "target_locales": ("en-US",)}
    )
    plain_bp = _make_blueprint().model_copy(
        update={
            "beats": (
                SceneBeatSpec(
                    beat_id="beat-1",
                    string_keys=("hook.title",),
                    visual_intent="High-level system architecture overview.",
                ),
            )
        }
    )
    en_p1, token_map, _ = build_localize_prompt(
        long_brief, plain_bp, resolve_locale_font_profile("en-US")
    )
    assert set(token_map.values()) == {"KV-Cache", "WebGPU"}
    f_start = en_p1.index("<untrusted_source_content")
    f_end = en_p1.index("</untrusted_source_content>")
    assert "Masked placeholder excerpts:" in en_p1[f_start:f_end]
    assert "- X1000X:" in en_p1[f_start:f_end] and "- X1001X:" in en_p1[f_start:f_end]
    checklist = en_p1[f_end:]
    assert "CHECKLIST:" in checklist and '["X1000X", "X1001X"]' in checklist
    assert "even when locale=en-US" in checklist

    # Verify diagnose_localization_failure enumerates missing keys, beats, and X1000X tokens.
    diag = diagnose_localization_failure(
        json.dumps({"strings": {}, "narration_beats": {}, "title": "t", "description": "d"}),
        SchemaValidationError("missing tokens"),
        expected_keys=("hook.title",),
        expected_beats=("beat-1",),
        token_map={"X1000X": "KV-Cache", "X1001X": "WebGPU"},
    )
    assert "missing_string_keys=['hook.title']" in diag
    assert "missing_beat_ids=['beat-1']" in diag
    assert "missing_tokens=['X1000X', 'X1001X']" in diag

    # Cached checksum-verified brief with Related Posts trailer stays valid & cleans at prompt time.
    from src.adapters.agents.blueprint_architect.schemas import build_blueprint_prompt
    from src.curation.synthesis_brief import _digest_fields, verify_brief_integrity

    bleed_md = (
        "# Longitudinal Evals\n\nEvaluate your LLM agents over weeks.\n\n"
        "## Related Posts\nOptimizing Splash Attention with JAX and XLA on Ironwood.\n"
    )
    raw_cached = _make_brief().model_copy(
        update={
            "merged_source_markdown": bleed_md,
            "preserved_tech_terms": ("JAX", "XLA", "LLM"),
        }
    )
    cached_brief = raw_cached.model_copy(
        update={
            "brief_sha256": _digest_fields(
                raw_cached.model_dump(mode="json", exclude={"brief_sha256"})
            )
        }
    )
    assert verify_brief_integrity(cached_brief) is True
    bp_prompt = build_blueprint_prompt(
        cached_brief, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9
    )
    loc_prompt, loc_tokens, _ = build_localize_prompt(
        cached_brief, plain_bp, resolve_locale_font_profile("en-US")
    )
    assert "Splash Attention" not in bp_prompt and "Splash Attention" not in loc_prompt
    assert 'preserved_tech_terms=["LLM"]' in bp_prompt
    assert set(loc_tokens.values()) == {"LLM"}
    assert verify_brief_integrity(cached_brief) is True


# Verify Stage C failure logging in graph_steps.py and CLI rescue diagnostics.
def test_stage_c_failure_logging_and_cli_rescue_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `Stage C` warning logs and `run_studio_resume` rescue stdout diagnostics.

    Args:
        tmp_path: Pytest temporary directory for briefs, ADK session DB, and reviews.
        monkeypatch: Pytest monkeypatch fixture for CLI dry-run fakes.
        caplog: Pytest log capture fixture for `src.studio.graph_steps` warnings.
        capsys: Pytest stdout/stderr capture fixture for CLI output verification.
    """
    import json

    import lucidia_tool
    from src.adapters.fakes.fake_studio_ports import FakeSceneCoderPort, FakeVisionCriticPort
    from src.studio import VisualCritiqueVerdict as Vcv

    # Draft two Gate 2 sessions cleanly before testing Gate B and compile rescue diagnostics.
    b_p, s_p = tmp_path / "b.json", tmp_path / "adk.db"
    d_p, r_p = tmp_path / "d.db", tmp_path / "r"
    b_p.write_text(_make_brief().model_dump_json(), encoding="utf-8")
    common = ["--db", str(d_p), "--session-db", str(s_p), "--dry-run-studio"]
    draft_cmd = ["studio-draft", str(b_p), "--reviews-dir", str(r_p), *common]
    assert lucidia_tool.main(draft_cmd) == 0
    draft1 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert lucidia_tool.main(draft_cmd) == 0
    draft2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    # 1. Force Gate B rescue on en-US after fr-FR master approval and verify logs + stdout.
    caplog.set_level(logging.WARNING, logger="src.studio.graph_steps")
    ok = Vcv(verdict="APPROVE", issues=(), suggested_fixes=(), confidence=0.95)
    p = [(("m",), ("a",)), (("r1",), ("f1",)), (("r2",), ("f2",)), (("r3a", "r3b"), ("f3c",))]
    vs = [ok, *(Vcv(verdict="REVISE", issues=i, suggested_fixes=f, confidence=0.8) for i, f in p)]
    cli = "src.adapters.studio_cli_runner"
    monkeypatch.setattr(f"{cli}.FakeVisionCriticPort", lambda: FakeVisionCriticPort(outcomes=vs))
    res1_cmd = [
        "studio-resume",
        "--session-id",
        draft1["session_id"],
        "--interrupt-id",
        draft1["interrupt_id"],
        "--decision",
        "approve",
        *common,
    ]
    assert lucidia_tool.main(res1_cmd) == 0
    out1 = capsys.readouterr().out
    assert "Stage C Gate B failed for en-US (compile=0, visual=0): m" in caplog.text
    assert "Stage C Gate B failed for en-US (compile=0, visual=3): r3a" in caplog.text
    assert "rescue locale=en-US compile_tries=0 visual_tries=3" in out1
    assert "reasons=['r3a', 'r3b', 'f3c']" in out1
    payload1 = json.loads(out1.strip().splitlines()[-1])
    assert payload1["status"] == "AWAITING_HITL_RESCUE"

    # Resume with abort -> ABORTED_AT_RESCUE.
    assert (
        lucidia_tool.main(
            [
                "studio-resume",
                "--session-id",
                draft1["session_id"],
                "--interrupt-id",
                payload1["pending_interrupt"]["interrupt_id"],
                "--decision",
                "abort",
                *common,
            ]
        )
        == 0
    )
    abort_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert abort_out["status"] == "ABORTED_AT_RESCUE"

    # 2. Verify compile/Gate A failure logging and compile_tries=3 rescue diagnostics.
    caplog.clear()
    monkeypatch.setattr(f"{cli}.FakeVisionCriticPort", FakeVisionCriticPort)
    errs = [StudioError("c1"), StudioError("c2"), StudioError("c3")]
    monkeypatch.setattr(f"{cli}.FakeSceneCoderPort", lambda: FakeSceneCoderPort(outcomes=errs))
    res2_cmd = [
        "studio-resume",
        "--session-id",
        draft2["session_id"],
        "--interrupt-id",
        draft2["interrupt_id"],
        "--decision",
        "approve",
        *common,
    ]
    assert lucidia_tool.main(res2_cmd) == 0
    out2 = capsys.readouterr().out
    assert "Stage C compile/Gate A failed for fr-FR (compile=1, visual=0): c1" in caplog.text
    assert "compile_tries=3" in out2 and "reasons=['c1', 'c2', 'c3']" in out2


# Verify Rich traceback compaction and fail-closed studio-smoke CLI orchestration.
def test_summarize_manim_stderr_and_studio_smoke_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify Rich Manim stderr compaction and `studio-smoke` pass/fail-closed behavior.

    Args:
        tmp_path: Pytest temporary directory for SQLite smoke database files.
        monkeypatch: Pytest monkeypatch fixture for forcing SceneCoder rescue failure.
        capsys: Pytest stdout/stderr capture fixture for CLI output verification.
    """
    import lucidia_tool
    from src.adapters.fakes.fake_studio_ports import FakeSceneCoderPort
    from src.adapters.ffmpeg_frame_telemetry import summarize_manim_stderr

    rich_err = (
        "╭────────────────── Traceback (most recent call last) ──────────────────╮\n"
        "│ /venv/lib/python3.13/site-packages/manim/scene/scene.py:320 in render │\n"
        "│ /tmp/renders/sim_eval_001/en-US/scene.py:69 in _create_chat_interface │\n"
        "│ ❱  69 │   │   chat_box = self.mobject.create_box(width=3, height=2)   │\n"
        "╰───────────────────────────────────────────────────────────────────────╯\n"
        "AttributeError: 'SimEvalScene' object has no attribute 'mobject'\n"
    )
    compact = summarize_manim_stderr(rich_err, max_chars=240)
    assert len(compact) <= 240 and "╭" not in compact and "site-packages/manim" not in compact
    assert "scene.py:69" in compact and "AttributeError: 'SimEvalScene'" in compact
    assert summarize_manim_stderr("boom") == "boom"

    wrapped_rich_err = (
        "╭────────────────── Traceback (most recent call last) ──────────────────╮\n"
        "│ /tmp/lucidia_studio_smoke_ab12cd34/renders/smoke-01-scene/en-US/sc   │\n"
        "│ ene.py:24 in construct                                                │\n"
        "│ ❱  24 │   │   self.play()                                             │\n"
        "╰───────────────────────────────────────────────────────────────────────╯\n"
        "ValueError: Called Scene.play with no animations\n"
    )
    unwrapped = summarize_manim_stderr(wrapped_rich_err, max_chars=500)
    assert "scene.py:24" in unwrapped and "self.play()" in unwrapped
    assert "ValueError: Called Scene.play with no animations" in unwrapped

    ok_cmd = ["studio-smoke", "--db", str(tmp_path / "ok.db"), "--dry-run-studio"]
    assert asyncio.run(lucidia_tool.run_async_cli(ok_cmd)) == 0
    assert "STUDIO_SMOKE_OK COMPLETED locales=['en-US']" in capsys.readouterr().out

    errs = [StudioError("e1"), StudioError("e2"), StudioError("e3")]
    monkeypatch.setattr(
        "src.adapters.studio_cli_runner.FakeSceneCoderPort",
        lambda: FakeSceneCoderPort(outcomes=errs),
    )
    assert asyncio.run(lucidia_tool.run_async_cli(ok_cmd)) == 1
    assert "rescue locale=en-US compile_tries=3" in capsys.readouterr().out


# Verify Ollama `/api/chat` think=false + num_predict cap, fallback, timeouts, and 180s routing.
def test_studio_ollama_transport_disables_think_caps_tokens_and_formats_empty_timeout() -> None:
    """Verify Ollama payload options, 400 think fallback, ReadTimeout formatting, and 180s specs."""
    local = get_model_routing_profile("local_ollama_gpu_v1")
    ep_26b = local.resolve(NodeRole.SCENE_CODER_INITIAL)
    ep_31b = local.resolve(NodeRole.SCENE_CODER_ESCALATION)
    assert ep_26b.timeout_seconds == 180.0
    assert ep_31b.timeout_seconds == 180.0

    # 1. Both text and multimodal calls send think=False, endpoint temperature, and num_predict.
    captured_payloads: list[dict[str, Any]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        """Record `/api/chat` request JSON and return a valid Ollama message envelope.

        Args:
            request: Outgoing loopback HTTP request.

        Returns:
            Mock HTTP 200 response with valid JSON content.
        """
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "message": {"content": '{"ok": true}'},
                "prompt_eval_count": 25,
                "eval_count": 10,
            },
        )

    transport = DefaultStudioJsonTransport(ollama_http_transport=httpx.MockTransport(_ok_handler))
    text_resp = asyncio.run(
        transport.generate(
            endpoint=ep_26b, system_instruction="sys", user_prompt="usr", image_png_bytes=None
        )
    )
    img_resp = asyncio.run(
        transport.generate(
            endpoint=ep_31b,
            system_instruction="sys",
            user_prompt="vision",
            image_png_bytes=_make_png_bytes(),
        )
    )
    assert text_resp.json_text == '{"ok": true}'
    assert img_resp.json_text == '{"ok": true}'
    assert len(captured_payloads) == 2
    for ep, req_body in zip((ep_26b, ep_31b), captured_payloads, strict=True):
        assert req_body["think"] is False
        assert req_body["format"] == "json"
        assert req_body["stream"] is False
        assert req_body["options"] == {"temperature": ep.temperature, "num_predict": 4096}
    assert "images" not in captured_payloads[0]["messages"][1]
    assert captured_payloads[1]["messages"][1]["images"] == [
        base64.b64encode(_make_png_bytes()).decode("ascii")
    ]

    # 2. HTTP 400 rejecting `think` automatically retries once without `think` and succeeds.
    fallback_payloads: list[dict[str, Any]] = []

    def _no_think_handler(request: httpx.Request) -> httpx.Response:
        """Reject requests containing `think` with HTTP 400, then accept the fallback retry.

        Args:
            request: Outgoing loopback HTTP request.

        Returns:
            HTTP 400 when `think` is set, else HTTP 200.
        """
        body = json.loads(request.content.decode("utf-8"))
        fallback_payloads.append(body)
        if "think" in body:
            return httpx.Response(400, json={"error": "model does not support thinking"})
        return httpx.Response(
            200,
            json={
                "message": {"content": '{"recovered": true}'},
                "prompt_eval_count": 15,
                "eval_count": 5,
            },
        )

    fb_transport = DefaultStudioJsonTransport(
        ollama_http_transport=httpx.MockTransport(_no_think_handler)
    )
    fb_resp = asyncio.run(
        fb_transport.generate(endpoint=ep_26b, system_instruction="sys", user_prompt="usr")
    )
    assert fb_resp.json_text == '{"recovered": true}'
    assert len(fallback_payloads) == 2
    assert "think" in fallback_payloads[0] and "think" not in fallback_payloads[1]

    # 3. Empty `httpx.ReadTimeout("")` surfaces ReadTimeout + 180s rather than blank trailing `: `.
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        """Simulate `httpx.ReadTimeout` with an empty message string.

        Args:
            request: Intercepted `httpx.Request`.

        Raises:
            httpx.ReadTimeout: Always raised with empty detail string.
        """
        raise httpx.ReadTimeout("", request=request)

    to_transport = DefaultStudioJsonTransport(
        ollama_http_transport=httpx.MockTransport(_timeout_handler)
    )
    with pytest.raises(StudioError, match=r"gemma4:26b: ReadTimeout after 180s$") as to_exc:
        asyncio.run(
            to_transport.generate(endpoint=ep_26b, system_instruction="sys", user_prompt="usr")
        )
    assert not str(to_exc.value).endswith(": ")

    # 4. Non-400 HTTP 500 surfaces HTTP status code and server response snippet cleanly.
    def _err_500_handler(request: httpx.Request) -> httpx.Response:
        """Simulate an Ollama HTTP 500 internal error response.

        Args:
            request: Intercepted `httpx.Request`.

        Returns:
            HTTP 500 error payload.
        """
        del request
        return httpx.Response(500, text='{"error":"llama runner terminated"}')

    err_transport = DefaultStudioJsonTransport(
        ollama_http_transport=httpx.MockTransport(_err_500_handler)
    )
    with pytest.raises(StudioError, match=r"gemma4:31b: HTTP 500: .*llama runner terminated"):
        asyncio.run(
            err_transport.generate(
                endpoint=ep_31b,
                system_instruction="sys",
                user_prompt="vision",
                image_png_bytes=_make_png_bytes(),
            )
        )


# Verify multi-beat Nx2 contact-sheet plan, drawtext escaping/retry, and box defect checks.
def test_m26_2_multibeat_contact_sheet_plan_drawtext_retry_and_snapshot_defects(
    tmp_path: Path,
) -> None:
    """Verify 2-frame & legacy `compute_contact_sheet_plan`, drawtext retry, and box defects."""
    from src.adapters.ffmpeg_frame_telemetry import (
        _snapshot_has_box_defect,
        compute_contact_sheet_plan,
    )
    from src.studio.models import BeatSpan
    from src.studio.pixel_qa import BoundingBox

    # 1. Empty beat_spans preserves legacy 2x2 uniform plan; invalid args raise RenderError.
    empty_align = AlignmentTrack(locale="en-US", words=(), total_duration_seconds=8.0)
    legacy_plan = compute_contact_sheet_plan(empty_align, 8.0, AspectProfile.LANDSCAPE_16X9)
    assert legacy_plan.use_uniform_fps is True
    assert legacy_plan.tile_layout == "2x2"
    assert legacy_plan.tile_scale == "640:360"
    assert len(legacy_plan.sample_times) == 4
    with pytest.raises(RenderError):
        compute_contact_sheet_plan(empty_align, 0.0, AspectProfile.LANDSCAPE_16X9)
    with pytest.raises(RenderError):
        compute_contact_sheet_plan(empty_align, 8.0, AspectProfile.LANDSCAPE_16X9, max_tile_cols=0)

    # Invalid frames_per_beat fails closed.
    with pytest.raises(RenderError):
        compute_contact_sheet_plan(
            empty_align, 8.0, AspectProfile.LANDSCAPE_16X9, frames_per_beat=3
        )

    # 2. Default frames_per_beat=2 pairs early/late on 2xN rows; frames_per_beat=1 stays legacy.
    spans_7 = tuple(
        BeatSpan(
            beat_id="kv's" if i == 1 else f"b-{i + 1}",
            start_seconds=float(i * 2),
            end_seconds=float((i + 1) * 2),
        )
        for i in range(7)
    )
    align_7 = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="cache", start=0.0, end=1.0),),
        total_duration_seconds=14.0,
        beat_spans=spans_7,
    )
    plan_7 = compute_contact_sheet_plan(align_7, 14.0, AspectProfile.LANDSCAPE_16X9)
    assert plan_7.use_uniform_fps is False
    assert plan_7.frames_per_beat == 2
    assert plan_7.tile_layout == "2x7"
    assert plan_7.tile_scale == "480:270"  # N=7 > 6 scales smoothly under 5 MB cap.
    assert len(plan_7.sample_times) == 14
    assert all(0.08 <= ts <= 13.88 for ts in plan_7.sample_times)
    assert list(plan_7.sample_times) == sorted(plan_7.sample_times)
    assert plan_7.beat_labels[2] == "B2_early:kv's@2.5s"
    assert plan_7.beat_labels[3] == "B2_late:kv's@3.6s"

    # Legacy frames_per_beat=1 preserves 1-midpoint-per-beat 2x4 compatibility.
    plan_7_legacy = compute_contact_sheet_plan(
        align_7, 14.0, AspectProfile.LANDSCAPE_16X9, frames_per_beat=1
    )
    assert plan_7_legacy.frames_per_beat == 1
    assert plan_7_legacy.tile_layout == "2x4" and plan_7_legacy.tile_scale == "640:360"
    assert plan_7_legacy.sample_times == (1.0, 3.0, 5.0, 7.0, 9.0, 11.0, 13.0)
    assert plan_7_legacy.beat_labels[1] == "B2:kv's@3.0s"

    # Verify N <= 6 keeps 640:360/360:640, 6 < N <= 10 uses 480:270/270:480, N > 10 uses 384:216.
    spans_4 = spans_7[:4]
    align_4 = AlignmentTrack(
        locale="en-US", words=(), total_duration_seconds=8.0, beat_spans=spans_4
    )
    plan_4_land = compute_contact_sheet_plan(align_4, 8.0, AspectProfile.LANDSCAPE_16X9)
    plan_4_port = compute_contact_sheet_plan(align_4, 8.0, AspectProfile.PORTRAIT_9X16)
    assert plan_4_land.tile_layout == "2x4" and plan_4_land.tile_scale == "640:360"
    assert plan_4_port.tile_layout == "2x4" and plan_4_port.tile_scale == "360:640"

    spans_12 = tuple(
        BeatSpan(beat_id=f"b-{i + 1}", start_seconds=float(i * 2), end_seconds=float((i + 1) * 2))
        for i in range(12)
    )
    align_12 = AlignmentTrack(
        locale="en-US", words=(), total_duration_seconds=24.0, beat_spans=spans_12
    )
    plan_12_land = compute_contact_sheet_plan(align_12, 24.0, AspectProfile.LANDSCAPE_16X9)
    plan_12_port = compute_contact_sheet_plan(align_12, 24.0, AspectProfile.PORTRAIT_9X16)
    assert plan_12_land.tile_layout == "2x12" and plan_12_land.tile_scale == "384:216"
    assert plan_12_port.tile_layout == "2x12" and plan_12_port.tile_scale == "216:384"

    spans_10 = tuple(
        BeatSpan(beat_id=f"b-{i + 1}", start_seconds=float(i), end_seconds=float(i + 1))
        for i in range(10)
    )
    align_10 = AlignmentTrack(
        locale="en-US", words=(), total_duration_seconds=10.0, beat_spans=spans_10
    )
    plan_10_land = compute_contact_sheet_plan(align_10, 10.0, AspectProfile.LANDSCAPE_16X9)
    plan_10_port = compute_contact_sheet_plan(align_10, 10.0, AspectProfile.PORTRAIT_9X16)
    assert plan_10_land.tile_layout == "2x10" and plan_10_land.tile_scale == "480:270"
    assert plan_10_port.tile_layout == "2x10" and plan_10_port.tile_scale == "270:480"

    # 3. Renderer emits select + escaped drawtext + tile=2x7 + 14 gray frames; retries on missing.
    recorded_cmds: list[list[str]] = []
    fail_drawtext_once = True

    class _SheetRunner:
        """Fake SubprocessRunner emitting 14 gray frames and simulating missing libfreetype."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del cwd, env, timeout_seconds, input_text
            nonlocal fail_drawtext_once
            cmd = list(argv)
            recorded_cmds.append(cmd)
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "14.00\n", "")
            if cmd[0] == "ffmpeg" and any("tile=2x7" in a for a in cmd):
                if fail_drawtext_once and any("drawtext=" in a for a in cmd):
                    fail_drawtext_once = False
                    return SubprocessResult(1, "", "No such filter: 'drawtext'")
                gray_path = Path(cmd[cmd.index("rawvideo") + 1])
                gray_bytes = b"".join(
                    bytes([15 + idx * 8]) * (160 * 45) + bytes([230 - idx * 6]) * (160 * 45)
                    for idx in range(14)
                )
                gray_path.write_bytes(gray_bytes)
            return SubprocessResult(0, "", "")

    bp = _make_blueprint()
    pack = _make_pack("en-US")
    audio_file = tmp_path / "narration_7.wav"
    audio_file.write_bytes(_make_wav_bytes(14.0))
    renderer = ManimRendererAdapter(
        runner=_SheetRunner(), default_output_dir=str(tmp_path / "renders"), timeout_seconds=30.0
    )
    res = asyncio.run(renderer.render_scene(_CLEAN_MANIM_CODE, bp, pack, align_7, str(audio_file)))
    assert len(recorded_cmds) == 5
    first_sheet, retry_sheet = recorded_cmds[3], recorded_cmds[4]
    first_vf = first_sheet[first_sheet.index("-vf") + 1]
    retry_vf = retry_sheet[retry_sheet.index("-vf") + 1]
    assert (
        "select=" in first_vf
        and "tile=2x7:padding=8:margin=8:color=0x334155" in first_vf
        and "fontfile=" not in first_vf
    )
    assert "fontsize=11:box=1:boxcolor=black@0.72:boxborderw=2:x=4:y=2" in first_vf
    assert r"B2_early\:kv\'s@2.5s" in first_vf
    assert "drawtext=" not in retry_vf and "tile=2x7:padding=8:margin=8:color=0x334155" in retry_vf
    assert "-frames:v" in retry_sheet and "14" in retry_sheet
    assert len(res.frame_telemetry) == 14
    assert tuple(f.timestamp_seconds for f in res.frame_telemetry) == plan_7.sample_times

    # 4. _snapshot_has_box_defect catches empty containers & divider-through-text cleanly.
    empty_rect = BoundingBox(x_min=0.1, y_min=0.1, x_max=0.5, y_max=0.5, label="RoundedRectangle")
    assert _snapshot_has_box_defect((empty_rect,)) is True
    assert (
        _snapshot_has_box_defect(
            (
                BoundingBox(
                    x_min=0.1, y_min=0.1, x_max=0.4, y_max=0.4, label="empty_container:Circle"
                ),
            )
        )
        is True
    )
    inner_icon = BoundingBox(x_min=0.2, y_min=0.2, x_max=0.25, y_max=0.25, label="icon:check")
    assert _snapshot_has_box_defect((empty_rect, inner_icon)) is False

    txt = BoundingBox(x_min=0.2, y_min=0.3, x_max=0.6, y_max=0.45, label="text:KV-Cache")
    hit_div = BoundingBox(x_min=0.15, y_min=0.37, x_max=0.65, y_max=0.3701, label="divider:Line")
    clean_div = BoundingBox(
        x_min=0.15, y_min=0.50, x_max=0.65, y_max=0.5001, label="divider:DashedLine"
    )
    assert _snapshot_has_box_defect((txt, hit_div)) is True
    assert _snapshot_has_box_defect((txt, clean_div)) is False


# Verify wav_stitcher multi-beat cadence padding, BeatSpans, and fail-closed validation.
def test_wav_stitcher_multibeat_cadence_and_validation() -> None:
    """Verify `stitch_beat_wavs` inserts `0.45s` pauses, `0.40s` tail, and validates inputs."""
    from src.adapters.wav_stitcher import (
        DEFAULT_INTER_BEAT_PAUSE_SECONDS,
        DEFAULT_TAIL_SILENCE_SECONDS,
        stitch_beat_wavs,
    )

    assert DEFAULT_INTER_BEAT_PAUSE_SECONDS == 0.45
    assert DEFAULT_TAIL_SILENCE_SECONDS == 0.40

    wav1 = _make_wav_bytes(1.0, sample_rate=24000)
    wav2 = _make_wav_bytes(1.5, sample_rate=24000)
    stitched, track = stitch_beat_wavs(
        [("z_hook", "First beat", wav1), ("a_body", "Second beat text", wav2)],
        locale="en-us",
    )
    assert track.locale == "en-US"
    # 1.0s + 0.45s pause + 1.5s + 0.40s tail = 3.35s total duration.
    assert track.total_duration_seconds == pytest.approx(3.35, abs=1e-4)
    assert [(s.beat_id, s.start_seconds, s.end_seconds) for s in track.beat_spans] == [
        ("z_hook", 0.0, 1.0),
        ("a_body", 1.45, 2.95),
    ]
    assert [w.word for w in track.words] == ["First", "beat", "Second", "beat", "text"]
    assert track.at_word("First") == 0.0
    assert track.at_word("Second") == pytest.approx(1.45, abs=1e-4)
    with wave.open(io.BytesIO(stitched), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 24000
        assert round(wf.getnframes() / wf.getframerate(), 4) == 3.35

    # Reject empty beats, sample-rate mismatch, stereo WAVs, bad headers, and negative cadence.
    with pytest.raises(AudioQaError):
        stitch_beat_wavs([], locale="en-US")
    with pytest.raises(AudioQaError):
        stitch_beat_wavs(
            [("b1", "hi", wav1), ("b2", "yo", _make_wav_bytes(1.0, 16000))], locale="en-US"
        )
    stereo_buf = io.BytesIO()
    with wave.open(stereo_buf, "wb") as swf:
        swf.setnchannels(2)
        swf.setsampwidth(2)
        swf.setframerate(24000)
        swf.writeframes(b"\x00\x00\x00\x00" * 100)
    with pytest.raises(AudioQaError):
        stitch_beat_wavs([("b1", "hi", stereo_buf.getvalue())], locale="en-US")
    with pytest.raises(AudioQaError):
        stitch_beat_wavs([("b1", "hi", b"not-a-wav")], locale="en-US")
    with pytest.raises(AudioQaError):
        stitch_beat_wavs([("b1", "hi", wav1)], locale="en-US", inter_beat_pause_seconds=-0.1)
    with pytest.raises(AudioQaError):
        stitch_beat_wavs([("b1", "hi", wav1)], locale="en-US", tail_silence_seconds=True)


# Verify KokoroTtsAdapter voices, lazy KPipeline, Piper fallback, and StudioTtsAdapter routing.
def test_kokoro_tts_adapter_voices_cadence_and_piper_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Kokoro-82M `en-US`/`fr-FR` synthesis, Piper fallback, and multi-beat routing."""
    from src.adapters.kokoro_tts_adapter import KokoroTtsAdapter

    # Confirm kokoro_tts_adapter.py has zero top-level imports of studio_audio_adapter.
    kokoro_tree = ast.parse(Path("src/adapters/kokoro_tts_adapter.py").read_text(encoding="utf-8"))
    for stmt in kokoro_tree.body:
        if isinstance(stmt, ast.Import):
            assert all("studio_audio_adapter" not in a.name for a in stmt.names)
        elif isinstance(stmt, ast.ImportFrom):
            assert "studio_audio_adapter" not in (stmt.module or "")

    assert isinstance(KokoroTtsAdapter(), TtsPort)
    kokoro_ep = ModelEndpointSpec(
        provider="kokoro",
        model_name="kokoro-82m",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )

    # 1. Synthesize multi-beat en-US (af_heart) and fr-FR (ff_siwis) in insertion order.
    synth_calls: list[tuple[str, str, str]] = []

    async def _fake_kokoro_synth(spoken: str, voice: str, locale: str, endpoint: Any) -> bytes:
        del endpoint
        synth_calls.append((spoken, voice, locale))
        return _make_wav_bytes(1.0, sample_rate=24000)

    kokoro = KokoroTtsAdapter(
        synth_fn=_fake_kokoro_synth, default_output_dir=str(tmp_path / "kokoro")
    )
    en_base = _make_pack("en-US")
    en_pack = en_base.model_copy(
        update={
            "narration_beats": {
                "z_hook": "KV-Cache cuts latency.",
                "a_body": "WebGPU runs locally.",
            }
        }
    )
    en_res = asyncio.run(kokoro.synthesize_narration(en_pack, kokoro_ep))
    assert synth_calls == [
        ("ké vi cache cuts latency.", "af_heart", "en-US"),
        ("web jé pé u runs locally.", "af_heart", "en-US"),
    ]
    assert en_res.alignment.total_duration_seconds == pytest.approx(2.85, abs=1e-4)
    assert [(s.beat_id, s.start_seconds, s.end_seconds) for s in en_res.alignment.beat_spans] == [
        ("z_hook", 0.0, 1.0),
        ("a_body", 1.45, 2.45),
    ]

    synth_calls.clear()
    fr_pack = _make_pack("fr-FR")
    fr_res = asyncio.run(kokoro.synthesize_narration(fr_pack, kokoro_ep))
    assert synth_calls == [("Le ké vi cache accélère web jé pé u.", "ff_siwis", "fr-FR")]
    assert fr_res.alignment.total_duration_seconds == pytest.approx(1.40, abs=1e-4)

    # 2. Lazy importlib.import_module("kokoro") works with KPipeline float audio output.
    pipeline_calls: list[tuple[str, str, str]] = []

    class _FakeKPipeline:
        """Stub `kokoro.KPipeline` yielding mono 24 kHz float32 audio chunks."""

        def __init__(self, *, lang_code: str) -> None:
            self._lang_code = lang_code

        def __call__(self, text: str, *, voice: str) -> list[tuple[str, str, list[float]]]:
            pipeline_calls.append((self._lang_code, voice, text))
            return [(text, "", [0.1, -0.1] * 12000)]

    fake_kokoro_mod = types.ModuleType("kokoro")
    fake_kokoro_mod.KPipeline = _FakeKPipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kokoro", fake_kokoro_mod)
    lazy_kokoro = KokoroTtsAdapter(default_output_dir=str(tmp_path / "lazy_kokoro"))
    lazy_res = asyncio.run(lazy_kokoro.synthesize_narration(fr_pack, kokoro_ep))
    assert pipeline_calls == [("f", "ff_siwis", "Le ké vi cache accélère web jé pé u.")]
    assert lazy_res.alignment.total_duration_seconds == pytest.approx(1.40, abs=1e-4)

    # 3. Unsupported locale (ar-MA) and missing/failing kokoro fall back transparently to Piper.
    piper_cmds: list[list[str]] = []

    class _FallbackPiperRunner:
        """Fake SubprocessRunner recording Piper fallback invocations."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del cwd, env, timeout_seconds, input_text
            cmd = list(argv)
            piper_cmds.append(cmd)
            Path(cmd[cmd.index("--output_file") + 1]).write_bytes(_make_wav_bytes(1.2, 22050))
            return SubprocessResult(0, "", "")

    piper_fb = PiperTtsAdapter(
        runner=_FallbackPiperRunner(), default_output_dir=str(tmp_path / "piper_fb")
    )
    fb_kokoro = KokoroTtsAdapter(
        piper_fallback=piper_fb, default_output_dir=str(tmp_path / "piper_fb")
    )
    ar_pack = _make_pack("ar-MA")
    ar_res = asyncio.run(fb_kokoro.synthesize_narration(ar_pack, kokoro_ep))
    assert len(piper_cmds) == 1
    assert "ar_JO-kareem-medium.onnx" in piper_cmds[0][piper_cmds[0].index("--model") + 1]
    assert ar_res.alignment.total_duration_seconds == pytest.approx(1.60, abs=1e-4)

    # Missing kokoro module (ImportError) triggers Piper fallback cleanly.
    monkeypatch.setitem(sys.modules, "kokoro", None)
    en_fb_res = asyncio.run(fb_kokoro.synthesize_narration(en_pack, kokoro_ep))
    assert len(piper_cmds) == 3  # 2 beats synthesized via Piper fallback
    assert en_fb_res.alignment.total_duration_seconds == pytest.approx(3.25, abs=1e-4)

    # OSError / RuntimeError / AttributeError during weight load/inference triggers Piper fallback.
    for err_cls in (OSError, RuntimeError, AttributeError):
        piper_cmds.clear()

        def _broken_synth(
            spoken: str, voice: str, locale: str, endpoint: Any, _exc: type[Exception] = err_cls
        ) -> bytes:
            del spoken, voice, locale, endpoint
            raise _exc("weights unavailable")

        err_kokoro = KokoroTtsAdapter(
            piper_fallback=piper_fb,
            synth_fn=_broken_synth,
            default_output_dir=str(tmp_path / "piper_fb"),
        )
        err_res = asyncio.run(err_kokoro.synthesize_narration(fr_pack, kokoro_ep))
        assert len(piper_cmds) == 1
        assert err_res.alignment.total_duration_seconds == pytest.approx(1.60, abs=1e-4)

    # 4. StudioTtsAdapter routes kokoro at $0.00 and preserves multi-beat Gemini cadence.
    storage = FakeStorage()

    async def _multi_gemini(spoken: str, endpoint: Any) -> bytes:
        del spoken, endpoint
        return _make_wav_bytes(1.0, sample_rate=24000)

    studio_tts = StudioTtsAdapter(
        kokoro_adapter=kokoro,
        gemini_tts_fn=_multi_gemini,
        storage=storage,
        billing_month_fn=lambda: "2026-12",
        default_output_dir=str(tmp_path / "studio_tts"),
    )
    k_res = asyncio.run(studio_tts.synthesize_narration(en_pack, kokoro_ep))
    assert k_res.alignment.total_duration_seconds == pytest.approx(2.85, abs=1e-4)
    assert storage.budget_entries[-1].provider == "kokoro"
    assert storage.budget_entries[-1].estimated_usd == 0.0

    gem_ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.TTS_NARRATOR_FINAL)
    g_res = asyncio.run(studio_tts.synthesize_narration(en_pack, gem_ep))
    assert g_res.alignment.total_duration_seconds == pytest.approx(2.85, abs=1e-4)
    assert storage.budget_entries[-1].provider == "gemini"
    assert storage.budget_entries[-1].estimated_usd > 0.0


# Verify -qh promotion timeout cap, validation, and isolated routing to Manim -qh CLI only.
def test_manim_promotion_timeout_validation_and_routing(tmp_path: Path) -> None:
    """Validate `promotion_timeout_seconds` bounds and route it strictly to `manim -qh`."""
    from src.adapters.manim_renderer_adapter import _validate_subprocess_args

    scrubbed = build_scrubbed_env()
    # _validate_subprocess_args permits > 60s strictly for manim -qh up to 300s.
    _, _, ok_to = _validate_subprocess_args(["manim", "-qh", "scene.py", "S"], scrubbed, 180.0)
    assert ok_to == 180.0
    for bad_cmd, bad_to in (
        (["manim", "-qh", "scene.py", "S"], 301.0),
        (["manim", "-ql", "scene.py", "S"], 61.0),
        (["ffmpeg", "-i", "in.mp4", "out.mp4"], 61.0),
    ):
        with pytest.raises(RenderError):
            _validate_subprocess_args(bad_cmd, scrubbed, bad_to)

    # Validate ManimRendererAdapter constructor bounds for timeout_seconds & promotion_timeout.
    for bad_promo in (0.0, -1.0, 301.0, True, float("nan")):
        with pytest.raises(RenderError):
            ManimRendererAdapter(promotion_timeout_seconds=bad_promo)
    with pytest.raises(RenderError):
        ManimRendererAdapter(timeout_seconds=61.0)

    recorded_timeouts: list[tuple[list[str], float]] = []

    class _TimeoutRunner:
        """Fake SubprocessRunner recording `(argv, timeout_seconds)` per command."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            """Record invoked command and timeout, emitting stub ffprobe/telemetry outputs."""
            del cwd, env, input_text
            cmd = list(argv)
            recorded_timeouts.append((cmd, timeout_seconds))
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "2.00\n", "")
            if cmd[0] == "ffmpeg" and "rawvideo" in cmd:
                Path(cmd[cmd.index("rawvideo") + 1]).write_bytes(bytes([128] * (4 * 8 * 8)))
            return SubprocessResult(0, "", "")

    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(_make_wav_bytes(2.0))
    align = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="Bonjour", start=0.0, end=2.0),),
        total_duration_seconds=2.0,
    )
    ren = ManimRendererAdapter(
        runner=_TimeoutRunner(),
        default_output_dir=str(tmp_path / "renders"),
        timeout_seconds=45.0,
        promotion_timeout_seconds=180.0,
    )
    bp = _make_blueprint()
    pack = _make_pack("fr-FR")

    asyncio.run(
        ren.render_scene(_CLEAN_MANIM_CODE, bp, pack, align, str(audio_file), preview_quality=True)
    )
    assert all(to == 45.0 for _, to in recorded_timeouts)
    assert "-ql" in recorded_timeouts[0][0]

    recorded_timeouts.clear()
    asyncio.run(
        ren.render_scene(_CLEAN_MANIM_CODE, bp, pack, align, str(audio_file), preview_quality=False)
    )
    assert "-qh" in recorded_timeouts[0][0]
    assert recorded_timeouts[0][1] == 180.0
    assert all(to == 45.0 for _, to in recorded_timeouts[1:])


# Verify cloud Gemini per-beat TTS uses bounded concurrency (<= 4) and preserves beat order.
def test_gemini_tts_bounded_concurrency_preserves_canonical_beat_order(tmp_path: Path) -> None:
    """Confirm `asyncio.Semaphore(4)` + `gather` runs concurrently and preserves beat order."""
    # Non-alphabetical beat IDs with distinct WAV durations and inverted completion delays.
    beat_specs = [
        ("z_intro", "Alpha intro", 0.5, 0.05),
        ("m_problem", "Beta problem", 0.8, 0.04),
        ("b_arch", "Gamma architecture", 1.1, 0.03),
        ("y_code", "Delta code", 0.6, 0.02),
        ("a_outro", "Epsilon outro", 0.9, 0.01),
    ]
    dur_by_text = {spoken: dur for _, spoken, dur, _ in beat_specs}
    delay_by_text = {spoken: delay for _, spoken, _, delay in beat_specs}
    in_flight = 0
    peak_in_flight = 0

    async def _concurrent_gemini(spoken: str, endpoint: Any) -> bytes:
        """Fake async Gemini TTS sleeping longer on earlier beats to force out-of-order finish."""
        nonlocal in_flight, peak_in_flight
        del endpoint
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(delay_by_text[spoken])
            return _make_wav_bytes(dur_by_text[spoken], sample_rate=24000)
        finally:
            in_flight -= 1

    pack = LocalizedScriptPack(
        brief_id="brief-conc",
        locale="en-US",
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        strings={"title": "Concurrency"},
        narration_beats={bid: spoken for bid, spoken, _, _ in beat_specs},
        phonetic_glossary=(),
        title="Concurrency",
        description="Test bounded Gemini TTS concurrency",
        hashtags=(),
        cc_by_attribution_footer="Source CC-BY-4.0",
    )
    tts = StudioTtsAdapter(
        gemini_tts_fn=_concurrent_gemini,
        default_output_dir=str(tmp_path / "conc_tts"),
        inter_beat_pause_seconds=0.1,
        tail_silence_seconds=0.1,
    )
    gem_ep = get_model_routing_profile("cloud_gemini_v1").resolve(NodeRole.TTS_NARRATOR_FINAL)
    res = asyncio.run(tts.synthesize_narration(pack, gem_ep))

    assert 1 < peak_in_flight <= 4
    spans = res.alignment.beat_spans
    assert [s.beat_id for s in spans] == [bid for bid, _, _, _ in beat_specs]
    for span, (_, _, expected_dur, _) in zip(spans, beat_specs, strict=True):
        assert (span.end_seconds - span.start_seconds) == pytest.approx(expected_dur, abs=0.05)


# Verify SHA-256 per-beat Kokoro WAV caching skips unchanged beats on repeat runs.
def test_kokoro_tts_sha256_beat_cache_reuses_unchanged_beats(tmp_path: Path) -> None:
    """Confirm `KokoroTtsAdapter(..., cache_dir=...)` caches unchanged beats by SHA-256."""
    from src.adapters.kokoro_tts_adapter import KokoroTtsAdapter

    synth_calls: list[str] = []

    def _counting_synth(spoken: str, voice: str, locale: str, endpoint: Any) -> bytes:
        del voice, locale, endpoint
        synth_calls.append(spoken)
        return _make_wav_bytes(0.6, sample_rate=24000)

    def _pack_with_beats(beats: dict[str, str]) -> LocalizedScriptPack:
        return LocalizedScriptPack(
            brief_id="brief-cache",
            locale="en-US",
            script_direction="LTR",
            font_family="Noto Sans",
            code_font_family="DejaVu Sans Mono",
            visual_qa_supported=True,
            strings={"title": "Cache"},
            narration_beats=beats,
            phonetic_glossary=(),
            title="Cache",
            description="Test Kokoro SHA-256 beat cache",
            hashtags=(),
            cc_by_attribution_footer="Source CC-BY-4.0",
        )

    kokoro = KokoroTtsAdapter(
        synth_fn=_counting_synth,
        cache_dir=tmp_path / "wav_cache",
        default_output_dir=str(tmp_path / "kokoro_out"),
        inter_beat_pause_seconds=0.1,
        tail_silence_seconds=0.1,
    )
    ep = ModelEndpointSpec(
        provider="kokoro",
        model_name="kokoro-82m",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    pack_v1 = _pack_with_beats({"b1": "One", "b2": "Two", "b3": "Three"})
    res_v1 = asyncio.run(kokoro.synthesize_narration(pack_v1, ep))
    assert len(synth_calls) == 3
    assert res_v1.alignment.total_duration_seconds == pytest.approx(2.1, abs=0.05)

    # Modify only beat b2: b1 and b3 must hit the SHA-256 cache cleanly.
    pack_v2 = _pack_with_beats({"b1": "One", "b2": "Two updated", "b3": "Three"})
    res_v2 = asyncio.run(kokoro.synthesize_narration(pack_v2, ep))
    assert synth_calls == ["One", "Two", "Three", "Two updated"]
    assert res_v2.alignment.total_duration_seconds == pytest.approx(2.1, abs=0.05)
    assert Path(res_v2.audio_path).is_file()


# Verify optional -qm (720p30) preview flag on 16:9 and 9:16 plus invalid-flag rejection.
def test_manim_renderer_optional_qm_preview_flag(tmp_path: Path) -> None:
    """Validate `-qm` maps to `720p30` (16:9) and `1280p30` (9:16) with <= 60s timeout."""
    with pytest.raises(RenderError):
        ManimRendererAdapter(preview_flag="-qh")  # type: ignore[arg-type]

    recorded: list[tuple[list[str], float]] = []

    class _QmRunner:
        """Fake SubprocessRunner capturing argv and timeout for `-qm` preview tests."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            """Record invocation metadata and emit minimal ffprobe/rawvideo outputs."""
            del cwd, env, input_text
            cmd = list(argv)
            recorded.append((cmd, timeout_seconds))
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "2.00\n", "")
            if cmd[0] == "ffmpeg" and "rawvideo" in cmd:
                Path(cmd[cmd.index("rawvideo") + 1]).write_bytes(bytes([128] * (4 * 8 * 8)))
            return SubprocessResult(0, "", "")

    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(_make_wav_bytes(2.0))
    align = AlignmentTrack(
        locale="fr-FR",
        words=(WordTiming(word="Bonjour", start=0.0, end=2.0),),
        total_duration_seconds=2.0,
    )
    ren = ManimRendererAdapter(
        runner=_QmRunner(),
        default_output_dir=str(tmp_path / "qm_renders"),
        preview_flag="-qm",
        timeout_seconds=45.0,
    )
    pack = _make_pack("fr-FR")

    # 16:9 landscape -> -qm, <= 60s timeout.
    bp_169 = _make_blueprint()
    res_169 = asyncio.run(ren.render_scene(_CLEAN_MANIM_CODE, bp_169, pack, align, str(audio_file)))
    assert "-qm" in recorded[0][0]
    assert recorded[0][1] == 45.0
    assert "720p30" in (res_169.artifact.preview_path or "")

    # 9:16 portrait -> -qm + -r 720,1280, <= 60s timeout.
    recorded.clear()
    bp_916 = bp_169.model_copy(update={"aspect_profile": AspectProfile.PORTRAIT_9X16})
    res_916 = asyncio.run(ren.render_scene(_CLEAN_MANIM_CODE, bp_916, pack, align, str(audio_file)))
    assert "-qm" in recorded[0][0]
    assert "-r" in recorded[0][0] and "720,1280" in recorded[0][0]
    assert recorded[0][1] == 45.0
    assert "1280p30" in (res_916.artifact.preview_path or "")


# Verify corrupt >44-byte RIFF cache files regenerate via Kokoro (not Piper) and default cache_dir.
def test_kokoro_corrupt_cache_regenerates_without_piper_and_cli_preview_flag_wiring(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Confirm corrupt WAV cache regenerates via Kokoro and `--preview-quality` wires flags."""
    import lucidia_tool
    from src.adapters.kokoro_tts_adapter import KokoroTtsAdapter, _beat_cache_path
    from src.adapters.studio_cli_runner import _build_studio_orchestrator

    cache_root = (tmp_path / "corrupt_cache").resolve()
    cache_root.mkdir(parents=True)
    # Seed a truncated >44-byte RIFF header masquerading as a valid cached WAV.
    corrupt_path = _beat_cache_path(cache_root, "en-US", "af_heart", "Corrupt beat")
    corrupt_path.write_bytes(b"RIFF" + b"\x00" * 60)

    kokoro_calls: list[str] = []
    piper_calls: list[str] = []

    class _NoCallPiper:
        """Fail-loud Piper fallback stub ensuring corrupt cache stays on Kokoro."""

        async def synthesize_narration(
            self, script_pack: LocalizedScriptPack, endpoint: Any, *, output_dir: str | None = None
        ) -> Any:
            del script_pack, endpoint, output_dir
            piper_calls.append("called")
            raise AssertionError("Piper fallback must NOT run for a corrupt Kokoro cache file.")

    def _synth(spoken: str, voice: str, locale: str, endpoint: Any) -> bytes:
        del voice, locale, endpoint
        kokoro_calls.append(spoken)
        return _make_wav_bytes(0.5, sample_rate=24000)

    pack = LocalizedScriptPack(
        brief_id="brief-corrupt",
        locale="en-US",
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        strings={"title": "Corrupt"},
        narration_beats={"b1": "Corrupt beat"},
        phonetic_glossary=(),
        title="Corrupt",
        description="Test corrupt cache recovery",
        hashtags=(),
        cc_by_attribution_footer="Source CC-BY-4.0",
    )
    kokoro = KokoroTtsAdapter(
        piper_fallback=_NoCallPiper(),
        synth_fn=_synth,
        cache_dir=cache_root,
        default_output_dir=str(tmp_path / "k_out"),
        inter_beat_pause_seconds=0.1,
        tail_silence_seconds=0.1,
    )
    ep = ModelEndpointSpec(
        provider="kokoro",
        model_name="kokoro-82m",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    with caplog.at_level("WARNING", logger="src.adapters.kokoro_tts_adapter"):
        res1 = asyncio.run(kokoro.synthesize_narration(pack, ep))
    assert kokoro_calls == ["Corrupt beat"]
    assert piper_calls == []
    assert any(
        "corrupt" in r.getMessage().lower() or "unreadable" in r.getMessage().lower()
        for r in caplog.records
    )
    assert Path(res1.audio_path).is_file()
    # Second call hits the freshly overwritten valid WAV cache without synthesizing again.
    asyncio.run(kokoro.synthesize_narration(pack, ep))
    assert kokoro_calls == ["Corrupt beat"]

    # StudioTtsAdapter enables default `.kokoro_cache` while keeping direct Kokoro opt-in.
    default_dir = tmp_path / "aud_default"
    studio_tts = StudioTtsAdapter(default_output_dir=str(default_dir))
    assert isinstance(studio_tts._kokoro, KokoroTtsAdapter)
    assert studio_tts._kokoro._cache_dir == (default_dir / ".kokoro_cache").resolve()

    # CLI `--preview-quality` defaults to `low` (`-ql`) and forwards `medium` (`-qm`).
    parser = lucidia_tool.build_parser()
    repo = FakeStorage()
    from src.adapters.remotion_renderer_adapter import (
        RemotionRendererAdapter,
        StyleDispatchRendererAdapter,
    )

    for cli_args, expected_flag in (
        (["studio-smoke", "--profile", "local_l4_v2"], "-ql"),
        (["studio-smoke", "--profile", "local_l4_v2", "--preview-quality", "medium"], "-qm"),
        (
            [
                "studio-draft",
                "brief.json",
                "--profile",
                "local_l4_v2",
                "--preview-quality",
                "medium",
            ],
            "-qm",
        ),
        (
            [
                "studio-resume",
                "--session-id",
                "s1",
                "--interrupt-id",
                "i1",
                "--profile",
                "local_l4_v2",
                "--preview-quality",
                "low",
            ],
            "-ql",
        ),
    ):
        parsed = parser.parse_args(cli_args)
        orch = _build_studio_orchestrator(parsed, repo)  # type: ignore[arg-type]
        ren = orch._steps._renderer_port
        assert isinstance(ren, StyleDispatchRendererAdapter)
        assert isinstance(ren.manim, ManimRendererAdapter)
        assert isinstance(ren.remotion, RemotionRendererAdapter)
        assert ren._preview_flag == expected_flag


# Verify `--bgm-path ambient` synthesis, custom volume wiring, default None, and missing error.
def test_cli_bgm_path_ambient_and_missing_file_wiring(tmp_path: Path) -> None:
    """Confirm `--bgm-path ambient` creates a loopable WAV and missing paths fail closed."""
    import lucidia_tool
    from src.adapters.studio_cli_runner import _build_studio_orchestrator

    parser = lucidia_tool.build_parser()
    repo = FakeStorage()
    audio_dir = str(tmp_path / "bgm_audio")

    # Default omitted --bgm-path leaves postprod BGM disabled.
    default_args = parser.parse_args(["studio-smoke", "--profile", "local_l4_v2"])
    orch_def = _build_studio_orchestrator(default_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]
    assert orch_def._steps._renderer_port._postprod_config.bgm_path is None

    # --bgm-path ambient synthesizes .bgm_ambient.wav and forwards bgm_volume_db.
    amb_args = parser.parse_args(
        [
            "studio-draft",
            "brief.json",
            "--profile",
            "local_l4_v2",
            "--bgm-path",
            "ambient",
            "--bgm-volume-db",
            "-24.0",
        ]
    )
    orch_amb = _build_studio_orchestrator(amb_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]
    cfg_amb = orch_amb._steps._renderer_port._postprod_config
    assert cfg_amb.bgm_path is not None and Path(cfg_amb.bgm_path).is_file()
    assert cfg_amb.bgm_volume_db == -24.0

    # Nonexistent custom --bgm-path fails loudly with StudioError.
    bad_args = parser.parse_args(
        [
            "studio-smoke",
            "--profile",
            "local_l4_v2",
            "--bgm-path",
            str(tmp_path / "does_not_exist.wav"),
        ]
    )
    with pytest.raises(StudioError):
        _build_studio_orchestrator(bad_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]


# Verify `--aspect`, `--burn-captions`, and `--encoding-profile` CLI wiring across Studio commands.
def test_cli_aspect_burn_captions_and_encoding_profile_wiring(tmp_path: Path) -> None:
    """Confirm Track 2 delivery flags wire cleanly into renderer config and start() override."""
    import lucidia_tool
    from src.adapters.studio_cli_runner import _build_studio_orchestrator, _resolve_aspect_profile

    assert _resolve_aspect_profile("auto") is None
    assert _resolve_aspect_profile("9:16") == AspectProfile.PORTRAIT_9X16
    assert _resolve_aspect_profile("PORTRAIT_9X16") == AspectProfile.PORTRAIT_9X16
    assert _resolve_aspect_profile("16:9") == AspectProfile.LANDSCAPE_16X9
    assert _resolve_aspect_profile("LANDSCAPE_16X9") == AspectProfile.LANDSCAPE_16X9
    with pytest.raises(StudioError):
        _resolve_aspect_profile("4:3")

    parser = lucidia_tool.build_parser()
    repo = FakeStorage()
    audio_dir = str(tmp_path / "delivery_audio")

    # Verify defaults across studio-smoke.
    def_args = parser.parse_args(["studio-smoke", "--profile", "local_l4_v2"])
    orch_def = _build_studio_orchestrator(def_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]
    def_cfg = orch_def._steps._renderer_port._delivery_config
    assert def_cfg.burn_captions is False and def_cfg.encoding_profile == "standard"
    assert def_args.aspect == "auto"

    # Verify explicit flags across studio-draft, studio-resume, and studio-smoke.
    for argv in (
        [
            "studio-draft",
            "brief.json",
            "--profile",
            "local_l4_v2",
            "--aspect",
            "9:16",
            "--burn-captions",
            "--encoding-profile",
            "data_saver",
        ],
        [
            "studio-resume",
            "--session-id",
            "s1",
            "--interrupt-id",
            "i1",
            "--profile",
            "local_l4_v2",
            "--burn-captions",
            "--encoding-profile",
            "data_saver",
        ],
        [
            "studio-smoke",
            "--profile",
            "local_l4_v2",
            "--aspect",
            "PORTRAIT_9X16",
            "--burn-captions",
            "--encoding-profile",
            "data_saver",
        ],
    ):
        parsed = parser.parse_args(argv)
        orch = _build_studio_orchestrator(parsed, repo, audio_dir=audio_dir)  # type: ignore[arg-type]
        cfg = orch._steps._renderer_port._delivery_config
        assert cfg.burn_captions is True and cfg.encoding_profile == "data_saver"

    # Confirm studio-draft forwards --aspect 9:16 override even for a DUAL_FUNNEL brief.
    from src.adapters.studio_cli_runner import build_smoke_brief, run_studio_draft
    from src.studio.graph import StudioGraphOrchestrator, load_session_state

    brief = build_smoke_brief(["en-US"])
    brief_path = tmp_path / "dual_brief.json"
    brief_path.write_text(brief.model_dump_json(), encoding="utf-8")
    sess_db = tmp_path / "sessions.db"
    draft_args = parser.parse_args(
        [
            "studio-draft",
            str(brief_path),
            "--profile",
            "local_l4_v2",
            "--aspect",
            "9:16",
            "--session-db",
            str(sess_db),
            "--reviews-dir",
            str(tmp_path / "reviews"),
            "--output-dir",
            str(tmp_path / "renders"),
            "--dry-run-studio",
        ]
    )
    asyncio.run(run_studio_draft(draft_args, repo))  # type: ignore[arg-type]
    from google.adk.sessions.sqlite_session_service import SqliteSessionService

    svc = SqliteSessionService(db_path=str(sess_db))
    assert isinstance(StudioGraphOrchestrator, type)
    sessions = asyncio.run(svc.list_sessions(app_name="lucidia_studio", user_id="studio")).sessions
    assert len(sessions) == 1
    st = asyncio.run(load_session_state(svc, sessions[0].id))
    assert st["aspect_profile"] == AspectProfile.PORTRAIT_9X16.value


# Verify `--openai-base-url` parses on Studio commands and forwards to DefaultStudioChatTransport.
def test_cli_openai_base_url_forwarding() -> None:
    """Confirm `--openai-base-url` is accepted on all Studio commands and forwarded cleanly."""
    import lucidia_tool
    from src.adapters.studio_cli_runner import _make_chat_transport

    parser = lucidia_tool.build_parser()
    url = "http://127.0.0.1:8001/v1"
    for argv in (
        ["studio-draft", "b.json", "--openai-base-url", url],
        ["studio-resume", "--session-id", "s1", "--interrupt-id", "i1", "--openai-base-url", url],
        ["studio-smoke", "--openai-base-url", url],
        ["studio-bench", "--models", "m1", "--openai-base-url", url],
    ):
        parsed = parser.parse_args(argv)
        assert parsed.openai_base_url == url
        if argv[0] != "studio-bench":
            tr = _make_chat_transport(parsed)
            assert tr is not None and tr._openai_base_url == url
    dry_args = parser.parse_args(["studio-smoke", "--dry-run-studio", "--openai-base-url", url])
    assert _make_chat_transport(dry_args) is None


# Verify `--artifacts-dir` CLI wiring across dry-run, live FileArtifactService, and /content/drive.
def test_cli_artifacts_dir_wiring_and_guard(tmp_path: Path) -> None:
    """Confirm `--artifacts-dir` selects Fake in dry-run, FileArtifactService live, and guards."""
    import lucidia_tool
    from src.adapters.agent_runtime.backends.google_adk.artifacts import AdkArtifactStoreAdapter
    from src.adapters.fakes.fake_studio_ports import FakeArtifactStorePort
    from src.adapters.studio_cli_runner import _build_studio_orchestrator

    parser = lucidia_tool.build_parser()
    repo = FakeStorage()
    art_dir = str(tmp_path / "cli_artifacts")
    audio_dir = str(tmp_path / "cli_audio")

    # Verify flag acceptance across all three Studio workflow subcommands.
    for argv in (
        ["studio-draft", "brief.json", "--artifacts-dir", art_dir],
        ["studio-resume", "--session-id", "s1", "--interrupt-id", "i1", "--artifacts-dir", art_dir],
        ["studio-smoke", "--artifacts-dir", art_dir],
    ):
        parsed = parser.parse_args(argv)
        assert parsed.artifacts_dir == art_dir

    # Dry-run wires FakeArtifactStorePort; live mode wires AdkArtifactStoreAdapter on disk.
    dry_args = parser.parse_args(["studio-smoke", "--dry-run-studio", "--artifacts-dir", art_dir])
    dry_orch = _build_studio_orchestrator(dry_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]
    assert isinstance(dry_orch._artifact_store, FakeArtifactStorePort)

    live_args = parser.parse_args(["studio-smoke", "--artifacts-dir", art_dir])
    live_orch = _build_studio_orchestrator(live_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]
    assert isinstance(live_orch._artifact_store, AdkArtifactStoreAdapter)

    # Reject Google Drive FUSE mount paths fail-closed.
    bad_args = parser.parse_args(
        ["studio-smoke", "--artifacts-dir", "/content/drive/MyDrive/artifacts"]
    )
    with pytest.raises(StudioError, match="/content/drive"):
        _build_studio_orchestrator(bad_args, repo, audio_dir=audio_dir)  # type: ignore[arg-type]


# PR #43 §1.4: Resolve sibling `.venv/bin/manim` cleanly when running without venv PATH activation.
def test_pr43_resolve_venv_bin_prefers_interpreter_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolve bare executable names to `Path(sys.executable).parent` when sibling exists."""
    import sys

    from src.adapters.manim_renderer_adapter import _resolve_venv_bin

    fake_bin = tmp_path / "venv" / "bin"
    fake_bin.mkdir(parents=True)
    fake_py = fake_bin / "python"
    fake_manim = fake_bin / "manim"
    fake_py.write_text("", encoding="utf-8")
    fake_manim.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(fake_py))

    assert _resolve_venv_bin("manim") == str(fake_manim)
    assert _resolve_venv_bin("nonexistent_bin_xyz") == "nonexistent_bin_xyz"
    assert _resolve_venv_bin("/usr/local/bin/manim") == "/usr/local/bin/manim"


# PR #44 §3.3: Verify skip_final_master=True omits BGM/loudnorm while keeping sheet + captions.
def test_pr44_finalize_skip_final_master_omits_loudnorm_and_bgm(tmp_path: Path) -> None:
    """Confirm `finalize_rendered_media(..., skip_final_master=True)` skips BGM and loudnorm."""
    from src.adapters.ffmpeg_media_finalizer import finalize_rendered_media
    from src.adapters.ffmpeg_postprod import AudioPostProdConfig, VideoDeliveryConfig

    work_dir = tmp_path / "scene_skip_master"
    work_dir.mkdir(parents=True)
    raw_mp4 = work_dir / "raw.mp4"
    raw_mp4.write_bytes(b"mp4")
    audio_wav = work_dir / "voice.wav"
    audio_wav.write_bytes(b"wav")
    bgm_wav = work_dir / "bgm.wav"
    bgm_wav.write_bytes(b"bgm")
    srt_path = work_dir / "captions.srt"
    srt_text = "1\n00:00:00,000 --> 00:00:02,000\nHello world\n"
    srt_path.write_text(srt_text, encoding="utf-8")

    # Record FFmpeg commands while stubbing ffprobe duration and grayscale telemetry bytes.
    recorded: list[list[str]] = []

    class _RecordingRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del env, timeout_seconds, input_text
            cmd = [str(a) for a in argv]
            recorded.append(cmd)
            if cmd[0] == "ffprobe":
                return SubprocessResult(0, "2.0\n", "")
            # Write minimal grayscale bytes matching 2x1 early+late contact sheet frames.
            if any(a.endswith("telemetry.gray") for a in cmd):
                (cwd / "telemetry.gray").write_bytes(bytes([180] * (160 * 90 * 4)))
            return SubprocessResult(0, "", "")

    bp = _make_blueprint()
    pack = _make_pack("en-US")
    track = AlignmentTrack(
        locale="en-US",
        words=(
            WordTiming(word="hello", start=0.0, end=1.0),
            WordTiming(word="world", start=1.0, end=2.0),
        ),
        total_duration_seconds=2.0,
    )
    res = asyncio.run(
        finalize_rendered_media(
            raw_mp4=raw_mp4,
            work_dir=work_dir,
            source_code="export const GeneratedScene = () => null;",
            blueprint=bp,
            script_pack=pack,
            locale=pack.locale,
            alignment=track,
            audio_path=str(audio_wav),
            srt_path=srt_path,
            srt_text=srt_text,
            luma_size=(160, 90),
            postprod_config=AudioPostProdConfig(bgm_path=str(bgm_wav)),
            delivery_config=VideoDeliveryConfig(),
            runner=_RecordingRunner(),
            env={"PATH": "/usr/bin"},
            timeout_seconds=30.0,
            ffprobe_bin="ffprobe",
            ffmpeg_bin="ffmpeg",
            skip_final_master=True,
        )
    )
    # Exactly 3 subprocesses run (ffprobe, raw mux, contact sheet); zero loudnorm/BGM mixing.
    assert len(recorded) == 3
    joined_cmds = "\n".join(" ".join(c) for c in recorded)
    assert "loudnorm" not in joined_cmds
    assert "sidechaincompress" not in joined_cmds
    assert "mov_text" in joined_cmds
    assert (res.artifact.contact_sheet_path or "").endswith("_sheet.png")


# PR #48 R4: Verify agy CLI preflight banner logging, non-agy no-op, and missing-binary safety.
def test_pr48_agy_preflight_banner_and_non_agy_noop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `check_agy_cli_preflight` logs clean bindings without PII and skips non-agy."""
    import logging
    import subprocess

    from src.adapters.studio_cli_runner import check_agy_cli_preflight
    from src.studio.model_routing import get_model_routing_profile

    # 1. Non-agy profile (`local_l4_v2`) performs zero subprocess calls and returns None.
    invoked: list[list[str]] = []

    def _trap_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="1.5.31\n", stderr="")

    assert (
        check_agy_cli_preflight(get_model_routing_profile("local_l4_v2"), run_cmd=_trap_run) is None
    )
    assert invoked == []

    # 2. hybrid_agy_v1 probes `--version` with shell=False and logs clean model bindings.
    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    with caplog.at_level(logging.INFO):
        info = check_agy_cli_preflight(
            get_model_routing_profile("hybrid_agy_v1"), agy_bin=str(fake_bin), run_cmd=_trap_run
        )
    assert info is not None and info["available"] is True and info["version"] == "1.5.31"
    assert info["bindings"]["BLUEPRINT_ARCHITECT"] == "gemini-4-carbon-medium"
    assert info["bindings"]["SCENE_CODER_INITIAL"] == "claude-sonnet-5-5-medium"
    assert invoked == [[str(fake_bin), "--version"]]
    assert "agy_cli v1.5.31 ready" in caplog.text
    assert "@" not in caplog.text and "token" not in caplog.text.lower()

    # 3. Missing binary degrades gracefully (returns available=False, never crashes CLI).
    miss = check_agy_cli_preflight(
        get_model_routing_profile("hybrid_agy_v1"), agy_bin=str(tmp_path / "missing_agy")
    )
    assert miss is not None and miss["available"] is False and miss["version"] == ""


# PR #49 Pillar D (Nit 5): Verify English-gated deterministic TTS version/multiplier normalization.
def test_pr49_tts_phonetic_normalization_and_negative_controls() -> None:
    """Verify GLM-5.3 / 2xPP8 spoken normalization while preserving hex, URLs, semver & non-en."""
    from src.adapters.wav_stitcher import compose_beat_texts, normalize_tts_technical_tokens
    from src.studio.locale_pack import LocalizedScriptPack, PhoneticEntry

    # 1. Positive controls on en-US spoken narration.
    assert (
        normalize_tts_technical_tokens("GLM-5.3 scales across 2xPP8 slices.", locale="en-US")
        == "GLM-5 point 3 scales across 2 times PP8 slices."
    )
    assert (
        normalize_tts_technical_tokens("Compare GLM 5.3 with v2.0 kernels.", locale="en-GB")
        == "Compare GLM 5 point 3 with v2 point 0 kernels."
    )

    # 2. Negative controls: hex, URLs, 3-part semver, ordinary prose, and non-English locales.
    assert normalize_tts_technical_tokens("Mask 0xFF and 0x1A flags.", locale="en-US") == (
        "Mask 0xFF and 0x1A flags."
    )
    url_txt = "Read https://example.com/v2.5/docs for Python 3.12.4 and v2.5.1 notes."
    assert normalize_tts_technical_tokens(url_txt, locale="en-US") == url_txt
    prose_txt = "Latency is 2.4 ms in 1.5 seconds costing USD 30.00 with 10x and 2.5D."
    assert normalize_tts_technical_tokens(prose_txt, locale="en-US") == prose_txt
    fr_txt = "GLM-5.3 utilise 2xPP8 en environ 3.5 secondes."
    assert normalize_tts_technical_tokens(fr_txt, locale="fr-FR") == fr_txt

    # 3. End-to-end compose_beat_texts preserves on-screen strings and honors glossary precedence.
    pack = LocalizedScriptPack(
        brief_id="brief-pr49-tts",
        locale="en-US",
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        hashtags=("#ai",),
        title="GLM-5.3 on 2xPP8",
        description="Benchmarks",
        strings={"b1_title": "GLM-5.3 on 2xPP8"},
        narration_beats={"b1": "GLM-5.3 runs on 2xPP8 pods at 0xFF mask."},
        phonetic_glossary=(PhoneticEntry(term="PP8", display="PP8", tts_hint="P-P-8"),),
        cc_by_attribution_footer="Source: Example",
    )
    beats = compose_beat_texts(pack)
    assert beats == [("b1", "GLM-5 point 3 runs on 2 times P-P-8 pods at 0xFF mask.")]
    assert pack.strings["b1_title"] == "GLM-5.3 on 2xPP8"

    # Explicit full-token glossary override beats deterministic regex expansion.
    pack_override = pack.model_copy(
        update={
            "phonetic_glossary": (
                PhoneticEntry(term="GLM-5.3", display="GLM-5.3", tts_hint="G-L-M five dot three"),
            )
        }
    )
    assert compose_beat_texts(pack_override)[0][1].startswith(
        "G-L-M five dot three runs on 2 times PP8"
    )


# Verify PR #51 zero-flag $0.00 Studio defaults, profile auto-resolution, and style aliases.
def test_pr51_studio_defaults_profile_auto_and_style_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirm CLI defaults use auto/$0.00 profiles, REMOTION_MOTION, and safe quality toggles."""
    import lucidia_tool
    from src.adapters.studio_cli_runner import resolve_studio_profile, resolve_visual_style

    parser = lucidia_tool.build_parser()
    # Check zero-flag studio-draft defaults across profile, style, palette, and opt-in toggles.
    draft = parser.parse_args(["studio-draft", "brief.json"])
    assert draft.profile == "auto"
    assert draft.style == "REMOTION_MOTION"
    assert draft.palette == "editorial_light"
    assert draft.enable_broll is False
    assert draft.enable_sfx is False
    assert draft.burn_captions is False
    assert draft.bgm_path is None

    # Check zero-flag studio-resume and studio-smoke defaults match $0.00 auto profile rules.
    resume = parser.parse_args(["studio-resume", "--session-id", "s1", "--interrupt-id", "i1"])
    assert resume.profile == "auto"
    smoke = parser.parse_args(["studio-smoke"])
    assert smoke.profile == "auto"
    assert smoke.style == "REMOTION_MOTION"
    assert smoke.palette == "editorial_light"
    # studio-bench remains on local Ollama + Manim defaults (zero paid Gemini default).
    bench = parser.parse_args(["studio-bench", "--models", "gemma4:12b"])
    assert bench.profile == "local_ollama_gpu_v1"
    assert bench.style == "MANIM_TECHNICAL"

    # Pure resolve_studio_profile resolves auto -> hybrid_agy_v1 or local_ollama_gpu_v1.
    assert resolve_studio_profile("auto", agy_available=True) == "hybrid_agy_v1"
    assert resolve_studio_profile("auto", agy_available=False) == "local_ollama_gpu_v1"
    assert resolve_studio_profile("", agy_available=False) == "local_ollama_gpu_v1"
    assert resolve_studio_profile("hybrid_ultra_v1", agy_available=True) == "hybrid_ultra_v1"
    assert resolve_studio_profile("local_l4_v2", agy_available=False) == "local_l4_v2"

    # Verify live auto-probe path delegates to resolve_agy_bin cleanly when agy_available is None.
    from src.adapters import studio_cli_runner as scr

    monkeypatch.setattr(scr, "resolve_agy_bin", lambda: "/usr/local/bin/agy")
    assert resolve_studio_profile("auto") == "hybrid_agy_v1"

    from src.adapters.agent_runtime._agy_cli_chat import AgyCliUnavailableError

    def _no_agy() -> str:
        raise AgyCliUnavailableError("missing")

    monkeypatch.setattr(scr, "resolve_agy_bin", _no_agy)
    assert resolve_studio_profile("auto") == "local_ollama_gpu_v1"

    # Verify resolve_visual_style accepts canonical names + REMOTION_EDITORIAL alias & fails closed.
    assert resolve_visual_style("REMOTION_MOTION") is VisualStyle.REMOTION_MOTION
    assert resolve_visual_style("REMOTION_EDITORIAL") is VisualStyle.REMOTION_MOTION
    assert resolve_visual_style(" remotion_editorial ") is VisualStyle.REMOTION_MOTION
    assert resolve_visual_style("MANIM_TECHNICAL") is VisualStyle.MANIM_TECHNICAL
    assert resolve_visual_style("CANVAS_THEATER") is VisualStyle.CANVAS_THEATER
    with pytest.raises(StudioError, match="Unsupported --style"):
        resolve_visual_style("UNKNOWN_ENGINE")


# PR #52 Slice 3: ManimRendererAdapter palette propagation, fail-closed guard, & prompt alignment.
def test_pr52_manim_renderer_palette_propagation_and_prompts(tmp_path: Path) -> None:
    """Confirm ManimRendererAdapter writes palette to scene_workspace.json without env widening."""
    import json
    import re

    import lucidia_tool
    from src.adapters.manim_renderer_adapter import SAFE_SUBPROCESS_ENV_KEYS, ManimRendererAdapter
    from src.adapters.sqlite_repository import SqliteRepository
    from src.adapters.studio_cli_runner import _build_studio_orchestrator

    # 1. Fail closed on invalid palette strings and keep SAFE_SUBPROCESS_ENV_KEYS unchanged.
    with pytest.raises(RenderError, match="Unsupported Manim palette"):
        ManimRendererAdapter(palette="neon")  # type: ignore[arg-type]
    assert "LUCIDIA_PALETTE" not in SAFE_SUBPROCESS_ENV_KEYS

    # 2. studio_cli_runner forwards CLI --palette into BOTH Manim and Remotion adapters.
    parser = lucidia_tool.build_parser()
    repo = SqliteRepository(str(tmp_path / "pal.db"))
    for cli_pal in ("editorial_light", "studio_dark"):
        args = parser.parse_args(
            [
                "studio-draft",
                "b.json",
                "--profile",
                "local_l4_v2",
                "--palette",
                cli_pal,
                "--keyframes",
                "off",
                "--db",
                str(tmp_path / "pal.db"),
            ]
        )
        orch = _build_studio_orchestrator(args, repo, audio_dir=str(tmp_path / "aud"))
        disp = orch._steps._renderer_port
        assert disp.manim._palette == cli_pal
        assert disp.remotion._palette == cli_pal

    # 3. ManimRendererAdapter.render_scene writes `"palette"` into scene_workspace.json.
    ws_seen: dict[str, str] = {}

    class _CaptureWsRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del argv, env, timeout_seconds, input_text
            ws_file = cwd / "scene_workspace.json"
            if ws_file.is_file():
                ws_seen["palette"] = str(json.loads(ws_file.read_text(encoding="utf-8"))["palette"])
            return SubprocessResult(
                returncode=1, stdout="", stderr="intentional stop after ws write"
            )

    bp = SceneBlueprint(
        brief_id="b-pal",
        scene_id="pal_scene",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("k1",),
                visual_intent="Hook",
                visual_archetype="callout",
            ),
        ),
        target_duration_seconds=4.0,
    )
    pack = _make_pack("en-US")
    al = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="Hello", start=0.0, end=1.0),),
        total_duration_seconds=2.0,
    )
    manim_src = "from manim import Scene\nclass S(Scene):\n    def construct(self):\n        pass\n"
    for pal_val in ("editorial_light", "studio_dark"):
        ws_seen.clear()
        adapter = ManimRendererAdapter(
            runner=_CaptureWsRunner(),
            palette=pal_val,
        )
        with pytest.raises(RenderError, match="intentional stop"):
            asyncio.run(
                adapter.render_scene(
                    manim_src,
                    bp,
                    pack,
                    al,
                    str(tmp_path / "a.wav"),
                    output_dir=str(tmp_path / pal_val),
                )
            )
        assert ws_seen["palette"] == pal_val

    # 4. manim_coder & episode_planner prompts align on editorial_light with zero bare `{id}` bugs.
    ag_root = Path(__file__).resolve().parent / "agents"
    mc_txt = (ag_root / "manim_coder" / "prompt.md").read_text(encoding="utf-8")
    ep_txt = (ag_root / "episode_planner" / "prompt.md").read_text(encoding="utf-8")
    assert "EDITORIAL_LIGHT" in mc_txt and "default" in mc_txt.lower()
    assert "editorial_light" in ep_txt and "MANIM_TECHNICAL" in ep_txt
    for txt in (mc_txt, ep_txt):
        assert re.findall(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", txt) == []


# PR #53 Slice 2: verify studio_json_transport.build_localize_prompt propagates archetype.
def test_pr53_build_localize_prompt_propagates_non_default_archetype() -> None:
    """Verify `build_localize_prompt` emits `content_archetype=` before the untrusted fence."""
    from src.adapters.studio_json_transport import build_localize_prompt
    from src.curation.content_models import ContentArchetype
    from src.curation.synthesis_brief import SynthesisBrief, compute_brief_sha256
    from src.studio.models import AspectProfile, SceneBeatSpec, SceneBlueprint, VisualStyle

    unsigned = {
        "audience_profile_id": "francophone_africa_v1",
        "brief_id": "brief-rel-loc",
        "cc_by_attribution_lines": ["Source: Example Engineering (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "content_archetype": ContentArchetype.RELEASE_BRIEF.value,
        "learner_angles_by_locale": {"en-US": "Release deltas."},
        "merged_source_markdown": "# Release 2.0\n\nFaster startup and lower memory.",
        "preserved_tech_terms": ["Release 2.0"],
        "primary_url": "https://developers.googleblog.com/en/release-2",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": "SHORT_ONLY",
        "target_locales": ["en-US"],
    }
    brief = SynthesisBrief.model_validate(
        {**unsigned, "brief_sha256": compute_brief_sha256(unsigned)}
    )
    bp = SceneBlueprint(
        scene_id="release_brief_scene",
        brief_id=brief.brief_id,
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.PORTRAIT_9X16,
        target_duration_seconds=40.0,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("intro_title", "hook_label"),
                visual_intent="Highlight Release 2.0 shipping today.",
                visual_archetype="callout",
                camera_action="focus_zoom",
            ),
        ),
    )
    prompt, _tok_map, _tok_json = build_localize_prompt(
        brief, bp, resolve_locale_font_profile("en-US")
    )
    assert "content_archetype=RELEASE_BRIEF" in prompt
    assert prompt.index("content_archetype=RELEASE_BRIEF") < prompt.index(
        "<untrusted_source_content"
    )


# PR #54 Slice 2: Kokoro, Whisper (CUDA vs CPU), and OllamaJsonTransport GPU lock wiring.
def test_pr54_kokoro_whisper_and_ollama_json_gpu_lock_wiring(tmp_path: Path) -> None:
    """Verify Kokoro, Whisper (CUDA), and OllamaJsonTransport acquire/release GPU lock cleanly."""
    import httpx

    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
    from src.adapters.kokoro_tts_adapter import KokoroTtsAdapter
    from src.adapters.ollama_transport import OllamaJsonTransport
    from src.adapters.studio_audio_adapter import LocalFasterWhisperAdapter
    from src.curation.exceptions import LlmError
    from src.studio.locale_pack import LocalizedScriptPack
    from src.studio.model_routing import ModelEndpointSpec, ModelTier
    from src.studio.models import WordTiming

    rec = GpuLockRecorder()
    lock = GpuResourceLock(tmp_path / "adapters.lock", poll_interval_s=0.005, recorder=rec)

    # 1. KokoroTtsAdapter with force_gpu_lock acquires and releases on both success and failure.
    pack = LocalizedScriptPack(
        brief_id="brief-kok",
        locale="en-US",
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        title="Title",
        description="Desc",
        strings={"k": "v"},
        narration_beats={"b1": "Hello world."},
        phonetic_glossary=(),
        hashtags=("#AI",),
        cc_by_attribution_footer="Source: Example",
    )
    ep = ModelEndpointSpec(
        provider="kokoro",
        model_name="kokoro-82m",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    kok = KokoroTtsAdapter(
        synth_fn=lambda _t, _v, _l, _e: b"\x00\x00" * 480,
        default_output_dir=str(tmp_path / "kok"),
        gpu_lock=lock,
        force_gpu_lock=True,
    )
    asyncio.run(kok.synthesize_narration(pack, ep))

    # 2. LocalFasterWhisperAdapter skips lock on default CPU and acquires on device="cuda".
    wh_cpu = LocalFasterWhisperAdapter(
        transcriber=lambda _p, _l: ("hello", (WordTiming(word="hello", start=0.0, end=0.5),), 0.5),
        device="cpu",
        gpu_lock=lock,
    )
    asyncio.run(wh_cpu.transcribe_audio(str(tmp_path / "a.wav"), "en-US"))
    wh_cuda = LocalFasterWhisperAdapter(
        transcriber=lambda _p, _l: ("hello", (WordTiming(word="hello", start=0.0, end=0.5),), 0.5),
        device="cuda",
        gpu_lock=lock,
    )
    asyncio.run(wh_cuda.transcribe_audio(str(tmp_path / "a.wav"), "en-US"))

    # 3. OllamaJsonTransport acquires and releases cleanly on success and HTTP error.
    def _ok_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": '{"items":[]}'}})

    def _err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    ol_ok = OllamaJsonTransport(transport=httpx.MockTransport(_ok_handler), gpu_lock=lock)
    asyncio.run(ol_ok.generate_json(model_name="gemma4", system_instruction="sys", user_prompt="u"))
    ol_err = OllamaJsonTransport(transport=httpx.MockTransport(_err_handler), gpu_lock=lock)
    with pytest.raises(LlmError):
        asyncio.run(
            ol_err.generate_json(model_name="gemma4", system_instruction="sys", user_prompt="u")
        )

    assert [ev.holder for ev in rec.events] == [
        "kokoro_tts",
        "whisper_asr",
        "ollama_llm",
        "ollama_llm",
    ]


# PR #57: Verify StudioTtsAdapter Chatterbox dispatch and CLI --tts-provider wiring.
def test_pr57_studio_tts_chatterbox_routing_and_cli_provider_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route chatterbox via StudioTtsAdapter ($0.00) and verify CLI --tts-provider modes."""
    import lucidia_tool
    from src.adapters import studio_cli_runner as scr
    from src.adapters.chatterbox_tts_adapter import ChatterboxTtsAdapter
    from src.studio.exceptions import AudioQaError

    # 1. StudioTtsAdapter dispatches provider="chatterbox" at $0.00 and logs budget usage.
    cb_calls: list[str] = []

    class _FakeCbAdapter:
        async def synthesize_narration(
            self,
            script_pack: LocalizedScriptPack,
            endpoint: ModelEndpointSpec,
            *,
            output_dir: str | None = None,
        ) -> Any:
            del output_dir
            cb_calls.append(f"{script_pack.locale}:{endpoint.model_name}")
            wav = tmp_path / "cb.wav"
            wav.write_bytes(_make_wav_bytes(1.0, 24000))
            return TtsSynthesisResult(
                str(wav),
                AlignmentTrack(
                    locale=script_pack.locale,
                    words=(WordTiming(word="Bonjour", start=0.0, end=1.0),),
                    total_duration_seconds=1.0,
                ),
            )

    storage = FakeStorage()
    studio_tts = StudioTtsAdapter(
        chatterbox_adapter=_FakeCbAdapter(),
        storage=storage,
        billing_month_fn=lambda: "2026-12",
        default_output_dir=str(tmp_path / "aud"),
    )
    cb_ep = get_model_routing_profile("hybrid_agy_v1").resolve(NodeRole.TTS_NARRATOR_FINAL)
    assert cb_ep.provider == "chatterbox"
    res = asyncio.run(studio_tts.synthesize_narration(_make_pack("fr-FR"), cb_ep))
    assert cb_calls == ["fr-FR:chatterbox-french-v1"]
    assert res.alignment.total_duration_seconds == 1.0
    assert storage.budget_entries[-1].provider == "chatterbox"
    assert storage.budget_entries[-1].estimated_usd == 0.0
    default_tts = StudioTtsAdapter(default_output_dir=str(tmp_path / "aud_def"))
    assert isinstance(default_tts._chatterbox, ChatterboxTtsAdapter)

    # 2. CLI --tts-provider wiring: auto downgrades on CPU, explicit chatterbox fails closed.
    parser = lucidia_tool.build_parser()
    monkeypatch.delenv("LUCIDIA_TTS_PROVIDER", raising=False)
    monkeypatch.setattr(scr, "is_chatterbox_runtime_available", lambda: False)

    args_auto = parser.parse_args(["studio-smoke", "--profile", "hybrid_agy_v1"])
    orch_auto = scr._build_studio_orchestrator(args_auto, storage)  # type: ignore[arg-type]
    assert orch_auto._steps._routing.resolve(NodeRole.TTS_NARRATOR_FINAL).provider == "piper"

    args_cb = parser.parse_args(
        ["studio-smoke", "--profile", "hybrid_agy_v1", "--tts-provider", "chatterbox"]
    )
    with pytest.raises(AudioQaError, match="chatterbox"):
        scr._build_studio_orchestrator(args_cb, storage)  # type: ignore[arg-type]

    # Dry-run stays decoupled from CUDA even with explicit --tts-provider chatterbox.
    args_dry = parser.parse_args(
        [
            "studio-smoke",
            "--profile",
            "hybrid_agy_v1",
            "--tts-provider",
            "chatterbox",
            "--dry-run-studio",
        ]
    )
    orch_dry = scr._build_studio_orchestrator(args_dry, storage)  # type: ignore[arg-type]
    assert orch_dry is not None

    # When Chatterbox runtime is available, auto keeps Chatterbox and batch parser accepts flag.
    monkeypatch.setattr(scr, "is_chatterbox_runtime_available", lambda: True)
    orch_gpu = scr._build_studio_orchestrator(args_auto, storage)  # type: ignore[arg-type]
    assert orch_gpu._steps._routing.resolve(NodeRole.TTS_NARRATOR_FINAL).provider == "chatterbox"
    batch_parsed = parser.parse_args(
        ["studio-batch", "--briefs-dir", str(tmp_path), "--tts-provider", "chatterbox"]
    )
    assert batch_parsed.tts_provider == "chatterbox"
