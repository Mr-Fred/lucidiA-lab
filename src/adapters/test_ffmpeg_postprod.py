"""Hermetic unit tests for `ffmpeg_postprod` and two-pass `ManimRendererAdapter`.

Covers `AudioPostProdConfig`, `build_postprod_ffmpeg_args` (`loudnorm=I=-16:TP=-1.5:LRA=11`,
`sidechaincompress` BGM ducking, `adelay`/`amix` SFX overlays), `postprocess_audio`
containment/env/timeout checks, inline `loudnorm` vs separate BGM/SFX mixing,
`preview_quality` per-call overrides, and `-ql`/`-qh` `raw_mp4` selection without
`partial_movie_files` collisions.
"""

from __future__ import annotations

import asyncio
import io
import socket
import sys
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from src.adapters.ffmpeg_postprod import (
    AudioPostProdConfig,
    build_loudnorm_filter,
    build_postprod_ffmpeg_args,
    postprocess_audio,
)
from src.adapters.manim_renderer_adapter import (
    SAFE_SUBPROCESS_ENV_KEYS,
    ManimRendererAdapter,
    SubprocessResult,
    build_scrubbed_env,
)
from src.curation.locale_policy import resolve_locale_font_profile
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneBeatSpec,
    SceneBlueprint,
    VisualStyle,
    WordTiming,
)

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


# Block all non-loopback network sockets in hermetic unit tests.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real network sockets while allowing `asyncio` event-loop self-pipes."""
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed.add(af_unix)
            if args and args[0] not in allowed:
                raise AssertionError("Non-loopback socketpair is forbidden.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-UNIX socketpair is forbidden.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    class _GuardedSocket(_ORIG_SOCKET):
        def __new__(
            cls,
            family: int = socket.AF_INET,
            type_: int = socket.SOCK_STREAM,
            proto: int = 0,
            fileno: int | None = None,
        ) -> _GuardedSocket:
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

    def _forbid_net(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Real DNS or network connections are forbidden.")

    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)


def _make_wav_bytes(duration_seconds: float = 2.0, sample_rate: int = 8000) -> bytes:
    """Build valid RIFF PCM16 WAV bytes for hermetic renderer tests."""
    # Build minimal mono PCM16 RIFF WAV payload for duration assertions.
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * int(duration_seconds * sample_rate))
    return buf.getvalue()


def _make_blueprint() -> SceneBlueprint:
    """Build a minimal valid Manim `SceneBlueprint`."""
    return SceneBlueprint(
        brief_id="brief-pp-01",
        scene_id="pp-scene-1",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="beat-1",
                string_keys=("hook.title",),
                visual_intent="Explain KV-Cache flow",
            ),
        ),
        target_duration_seconds=4.0,
    )


def _make_pack(locale: str = "en-US") -> LocalizedScriptPack:
    """Build a minimal valid `LocalizedScriptPack`."""
    fp = resolve_locale_font_profile(locale)
    return LocalizedScriptPack(
        brief_id="brief-pp-01",
        locale=fp.locale,
        script_direction=fp.direction,
        font_family=fp.font_family,
        code_font_family=fp.code_font_family,
        visual_qa_supported=fp.visual_qa_supported,
        strings={"hook.title": "KV-Cache"},
        narration_beats={"beat-1": "KV-Cache speeds up inference."},
        phonetic_glossary=(),
        title="KV-Cache",
        description="Guide",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="Example (CC-BY-4.0)",
    )


# 1. Verify AudioPostProdConfig bounds, loudnorm expression, BGM ducking, and SFX args.
def test_ffmpeg_postprod_config_and_filtergraph_args(tmp_path: Path) -> None:
    """Verify `build_loudnorm_filter` and `build_postprod_ffmpeg_args` filtergraphs."""
    cfg = AudioPostProdConfig()
    assert build_loudnorm_filter(cfg) == "loudnorm=I=-16:TP=-1.5:LRA=11"

    work = tmp_path / "work"
    work.mkdir()
    narr = tmp_path / "narration.wav"
    out_wav = work / "mixed.wav"

    # Loudnorm-only path emits `-af loudnorm=...` without filter_complex.
    simple_argv = build_postprod_ffmpeg_args(narr, out_wav, cfg, work_dir=work)
    assert "-af" in simple_argv
    assert simple_argv[simple_argv.index("-af") + 1] == "loudnorm=I=-16:TP=-1.5:LRA=11"
    assert "-c:a" in simple_argv and "pcm_s16le" in simple_argv
    assert simple_argv[simple_argv.index("-ar") + 1] == "48000"

    # BGM + SFX path builds sidechaincompress ducking + adelay + amix + loudnorm.
    mix_cfg = AudioPostProdConfig(
        bgm_path="/assets/bgm.mp3",
        bgm_volume_db=-20.0,
        sfx_events=(("/assets/whoosh.wav", 1.25), ("/assets/pop.wav", 3.5)),
        duck_threshold=0.04,
        duck_ratio=5.0,
    )
    out_m4a = work / "mixed.m4a"
    mix_argv = build_postprod_ffmpeg_args(narr, out_m4a, mix_cfg, work_dir=work)
    assert "-stream_loop" in mix_argv and "/assets/bgm.mp3" in mix_argv
    fc = mix_argv[mix_argv.index("-filter_complex") + 1]
    assert "volume=-20dB" in fc
    assert "sidechaincompress=threshold=0.04:ratio=5" in fc
    assert "adelay=1250|1250[sfx0]" in fc
    assert "adelay=3500|3500[sfx1]" in fc
    assert "amix=inputs=4:duration=first:normalize=0[mixed]" in fc
    assert "[mixed]loudnorm=I=-16:TP=-1.5:LRA=11[out]" in fc
    assert "-c:a" in mix_argv and "aac" in mix_argv
    assert mix_argv[mix_argv.index("-ar") + 1] == "48000"

    # Reject invalid numeric/path configs and escaping outputs fail-closed.
    # Verify default config rejects invalid bounds and escaping output paths.
    for bad_kwargs in (
        {"lra": 0.0},
        {"duck_threshold": 0.0},
        {"duck_ratio": 0.5},
        {"bgm_path": "   "},
        {"sfx_events": (("ok.wav", -0.2),)},
    ):
        with pytest.raises(RenderError):
            AudioPostProdConfig(**bad_kwargs)

    with pytest.raises(RenderError, match="escapes workspace"):
        build_postprod_ffmpeg_args(narr, tmp_path / "escape.wav", cfg, work_dir=work)


# 2. Verify postprocess_audio containment, scrubbed env, timeout <= 60s, and failure errors.
def test_postprocess_audio_runner_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify `postprocess_audio` enforces timeout, scrubbed env, containment, and rc!=0."""
    monkeypatch.setenv("GEMINI_API_KEY", "secret-token")
    work = tmp_path / "work"
    work.mkdir()
    narr = tmp_path / "narr.wav"
    out_wav = work / "out.wav"
    seen: list[tuple[list[str], Path, dict[str, str], float]] = []

    class _StubRunner:
        def __init__(self, rc: int = 0) -> None:
            self._rc = rc

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del input_text
            seen.append((list(argv), cwd, dict(env), timeout_seconds))
            return SubprocessResult(self._rc, "", "boom" if self._rc else "")

    # Verify scrubbed env, zero-exit execution, and fail-closed error paths.
    res_path = asyncio.run(
        postprocess_audio(
            narr,
            out_wav,
            work_dir=work,
            config=AudioPostProdConfig(),
            runner=_StubRunner(0),
            timeout_seconds=30.0,
        )
    )
    assert res_path == out_wav.resolve()
    assert len(seen) == 1
    assert set(seen[0][2].keys()) <= SAFE_SUBPROCESS_ENV_KEYS
    assert "GEMINI_API_KEY" not in seen[0][2]

    # Reject > 60s timeout, unscrubbed env keys, and non-zero FFmpeg exit status.
    with pytest.raises(RenderError, match="timeout"):
        asyncio.run(
            postprocess_audio(
                narr, out_wav, work_dir=work, runner=_StubRunner(0), timeout_seconds=61.0
            )
        )
    with pytest.raises(RenderError, match="Unscrubbed"):
        asyncio.run(
            postprocess_audio(
                narr,
                out_wav,
                work_dir=work,
                runner=_StubRunner(0),
                env={**build_scrubbed_env(), "GEMINI_API_KEY": "bad"},
            )
        )
    with pytest.raises(RenderError, match="ffmpeg postprod failed"):
        asyncio.run(postprocess_audio(narr, out_wav, work_dir=work, runner=_StubRunner(1)))


# 3. Verify ManimRendererAdapter two-pass quality override, -ql/-qh MP4 selection, and BGM/SFX.
def test_manim_renderer_two_pass_mp4_selection_and_bgm_postprod(tmp_path: Path) -> None:
    """Verify per-call `preview_quality`, no `-ql`/`-qh` collision, and BGM/SFX post-prod."""
    recorded: list[list[str]] = []

    class _TwoPassRunner:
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
            cmd = list(argv)
            recorded.append(cmd)
            if cmd[0] == "manim":
                media_dir = Path(cmd[cmd.index("--media_dir") + 1])
                q_sub = "480p15" if "-ql" in cmd else "1080p60"
                # Write partial_movie_files decoy AND real scene MP4 to verify exclusion.
                part_dir = media_dir / "videos" / "scene" / q_sub / "partial_movie_files" / "S"
                part_dir.mkdir(parents=True, exist_ok=True)
                (part_dir / "0001.mp4").write_bytes(b"partial")
                target = media_dir / "videos" / "scene" / q_sub / "KvCacheScene.mp4"
                target.write_bytes(f"mp4-{q_sub}".encode("ascii"))
            elif cmd[0] == "ffprobe":
                return SubprocessResult(0, "4.00\n", "")
            elif cmd[0] == "ffmpeg" and cmd[-1].endswith("_postprod.wav"):
                assert cwd == (tmp_path / "renders" / "pp-scene-1" / "en-US").resolve()
                Path(cmd[-1]).write_bytes(_make_wav_bytes(4.0))
            return SubprocessResult(0, "", "")

    bp = _make_blueprint()
    pack = _make_pack("en-US")
    align = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="KV-Cache", start=0.0, end=4.0),),
        total_duration_seconds=4.0,
    )
    audio_file = tmp_path / "narr.wav"
    audio_file.write_bytes(_make_wav_bytes(4.0))

    # A. Default config: inline loudnorm in mux step (4 subprocesses), -ql then -qh isolation.
    # Verify default config renders inline loudnorm and -ql -> -qh isolation.
    ren_inline = ManimRendererAdapter(
        runner=_TwoPassRunner(),
        default_output_dir=str(tmp_path / "renders"),
        preview_quality=True,
    )
    res_ql = asyncio.run(
        ren_inline.render_scene(_CLEAN_MANIM_CODE, bp, pack, align, str(audio_file))
    )
    assert len(recorded) == 4
    assert "-ql" in recorded[0]
    assert "480p15/KvCacheScene.mp4" in (res_ql.artifact.preview_path or "")
    assert "loudnorm=I=-16:TP=-1.5:LRA=11" in recorded[2][recorded[2].index("-af") + 1]
    assert recorded[2][recorded[2].index("-ar") + 1] == "48000"

    # Second call with preview_quality=False MUST select 1080p60 even though 480p15 exists.
    # Verify BGM + SFX config triggers separate postprocess_audio pass before mux.
    recorded.clear()
    res_qh = asyncio.run(
        ren_inline.render_scene(
            _CLEAN_MANIM_CODE, bp, pack, align, str(audio_file), preview_quality=False
        )
    )
    assert len(recorded) == 4
    assert "-qh" in recorded[0]
    assert "1080p60/KvCacheScene.mp4" in (res_qh.artifact.preview_path or "")
    assert "partial_movie_files" not in (res_qh.artifact.preview_path or "")

    # B. With BGM/SFX configured: runs dedicated postprocess_audio pass (5 subprocesses).
    # Verify BGM + SFX config triggers separate postprocess_audio pass before mux.
    recorded.clear()
    ren_mix = ManimRendererAdapter(
        runner=_TwoPassRunner(),
        default_output_dir=str(tmp_path / "renders"),
        preview_quality=True,
        postprod_config=AudioPostProdConfig(
            bgm_path="/assets/bgm.mp3",
            sfx_events=(("/assets/ding.wav", 0.5),),
        ),
    )
    asyncio.run(ren_mix.render_scene(_CLEAN_MANIM_CODE, bp, pack, align, str(audio_file)))
    assert [cmd[0] for cmd in recorded] == ["manim", "ffprobe", "ffmpeg", "ffmpeg", "ffmpeg"]
    assert "-filter_complex" in recorded[2]
    assert "sidechaincompress=" in recorded[2][recorded[2].index("-filter_complex") + 1]
    assert recorded[3][recorded[3].index("-i", 4) + 1].endswith("pp-scene-1_en-US_postprod.wav")
    assert recorded[3][recorded[3].index("-ar") + 1] == "48000"
    assert "-af" not in recorded[3]


# Verify pure-stdlib ambient BGM WAV synthesis, containment, and ducked FFmpeg integration.
def test_synthesize_ambient_bgm_wav_and_sidechain_ducking(tmp_path: Path) -> None:
    """Confirm `synthesize_ambient_bgm_wav` emits valid mono PCM16 WAV and ducks cleanly."""
    import wave

    from src.adapters.ffmpeg_postprod import synthesize_ambient_bgm_wav

    out_wav = tmp_path / "ambient_bed.wav"
    written = synthesize_ambient_bgm_wav(
        out_wav, duration_seconds=2.0, sample_rate=24000, work_dir=tmp_path
    )
    assert written == out_wav.resolve() and written.is_file()
    with wave.open(str(written), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 24000
        assert wf.getnframes() == 48000

    # Escape outside work_dir fails closed with RenderError.
    with pytest.raises(RenderError):
        synthesize_ambient_bgm_wav(tmp_path.parent / "escape.wav", work_dir=tmp_path)

    # Generated WAV wires cleanly into sidechain-ducked FFmpeg post-prod args.
    cfg = AudioPostProdConfig(bgm_path=str(written), bgm_volume_db=-24.0)
    argv = build_postprod_ffmpeg_args(
        tmp_path / "voice.wav", tmp_path / "out.wav", cfg, work_dir=tmp_path
    )
    fc = argv[argv.index("-filter_complex") + 1]
    assert "sidechaincompress" in fc
    assert "volume=-24dB" in fc
