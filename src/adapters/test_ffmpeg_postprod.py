"""Hermetic unit tests for `ffmpeg_postprod` and two-pass `ManimRendererAdapter`.

Covers `AudioPostProdConfig`, `build_postprod_ffmpeg_args` (`loudnorm=I=-14:TP=-1.5:LRA=11`,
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
    assert build_loudnorm_filter(cfg) == "loudnorm=I=-14:TP=-1.5:LRA=11"

    work = tmp_path / "work"
    work.mkdir()
    narr = tmp_path / "narration.wav"
    out_wav = work / "mixed.wav"

    # Loudnorm-only path emits `-af loudnorm=...` without filter_complex and upmixes stereo.
    simple_argv = build_postprod_ffmpeg_args(narr, out_wav, cfg, work_dir=work)
    assert "-af" in simple_argv
    assert simple_argv[simple_argv.index("-af") + 1] == "loudnorm=I=-14:TP=-1.5:LRA=11"
    assert "-c:a" in simple_argv and "pcm_s16le" in simple_argv
    assert simple_argv[simple_argv.index("-ac") + 1] == "2"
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
    assert "[mixed]loudnorm=I=-14:TP=-1.5:LRA=11[out]" in fc
    assert "-c:a" in mix_argv and "aac" in mix_argv
    assert mix_argv[mix_argv.index("-ac") + 1] == "2"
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

    # Verify scrubbed env, two-pass execution (empty-stderr fallback), and fail-closed paths.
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
    assert len(seen) == 2
    assert seen[0][0][-2:] == ["-f", "null"] or seen[0][0][-3:] == ["-f", "null", "-"]
    assert "print_format=json" in seen[0][0][seen[0][0].index("-af") + 1]
    assert set(seen[0][2].keys()) <= SAFE_SUBPROCESS_ENV_KEYS
    assert "GEMINI_API_KEY" not in seen[0][2]

    # Realistic Pass-1 FFmpeg JSON stderr triggers linear two-pass normalization.
    tp_seen: list[list[str]] = []
    fake_json_stderr = (
        "[Parsed_loudnorm_0 @ 0x1] {\n"
        '\t"input_i" : "-18.42",\n'
        '\t"input_tp" : "-2.10",\n'
        '\t"input_lra" : "6.30",\n'
        '\t"input_thresh" : "-28.80",\n'
        '\t"target_offset" : "0.15"\n'
        "}\n"
    )

    class _TwoPassLoudnormRunner:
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
            tp_seen.append(list(argv))
            return SubprocessResult(0, "", fake_json_stderr if argv[-1] == "-" else "")

    asyncio.run(
        postprocess_audio(
            narr,
            out_wav,
            work_dir=work,
            config=AudioPostProdConfig(),
            runner=_TwoPassLoudnormRunner(),
            timeout_seconds=30.0,
        )
    )
    assert len(tp_seen) == 2
    pass2_af = tp_seen[1][tp_seen[1].index("-af") + 1]
    assert "linear=true:measured_I=-18.42:measured_LRA=6.30" in pass2_af
    assert "measured_TP=-2.10:measured_thresh=-28.80:offset=0.15" in pass2_af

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
    assert "480p15/KvCacheScene.mp4" in Path(res_ql.artifact.preview_path or "").as_posix()
    assert "loudnorm=I=-14:TP=-1.5:LRA=11" in recorded[2][recorded[2].index("-af") + 1]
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
    assert "1080p60/KvCacheScene.mp4" in Path(res_qh.artifact.preview_path or "").as_posix()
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
    # Expect 6 commands: manim, ffprobe, loudnorm pass1 (-f null), pass2 mix, mux, contact sheet.
    assert [cmd[0] for cmd in recorded] == [
        "manim",
        "ffprobe",
        "ffmpeg",
        "ffmpeg",
        "ffmpeg",
        "ffmpeg",
    ]
    assert recorded[2][-3:] == ["-f", "null", "-"]
    assert "-filter_complex" in recorded[3]
    assert "sidechaincompress=" in recorded[3][recorded[3].index("-filter_complex") + 1]
    assert recorded[4][recorded[4].index("-i", 4) + 1].endswith("pp-scene-1_en-US_postprod.wav")
    assert recorded[4][recorded[4].index("-ar") + 1] == "48000"
    assert "-af" not in recorded[4]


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
        assert wf.getnchannels() == 2
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 24000
        assert wf.getnframes() == 48000

    # Pure-stdlib transition chime emits valid stereo PCM16 WAV bounded in work_dir.
    from src.adapters.ffmpeg_postprod import synthesize_transition_sfx_wav

    sfx_wav = tmp_path / "chime.wav"
    written_sfx = synthesize_transition_sfx_wav(
        sfx_wav, duration_seconds=0.28, sample_rate=24000, work_dir=tmp_path
    )
    assert written_sfx == sfx_wav.resolve() and written_sfx.is_file()
    with wave.open(str(written_sfx), "rb") as wf_s:
        assert wf_s.getnchannels() == 2
        assert wf_s.getsampwidth() == 2
        assert wf_s.getframerate() == 24000
        assert wf_s.getnframes() == round(0.28 * 24000)
    with pytest.raises(RenderError):
        synthesize_transition_sfx_wav(tmp_path.parent / "escape_sfx.wav", work_dir=tmp_path)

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


# Verify VideoDeliveryConfig, burned-in captions filter, mobile encoding, and portrait mux.
def test_video_delivery_burn_captions_and_mobile_data_saver_mux(tmp_path: Path) -> None:
    """Confirm burned-in captions escaping/containment, data_saver args, and 9:16 muxing."""
    from src.adapters.ffmpeg_postprod import (
        VideoDeliveryConfig,
        build_burn_captions_filter,
        build_video_encoding_args,
    )

    with pytest.raises(RenderError):
        VideoDeliveryConfig(burn_captions="yes")  # type: ignore[arg-type]
    with pytest.raises(RenderError):
        VideoDeliveryConfig(encoding_profile="ultra")  # type: ignore[arg-type]

    # Standard vs mobile data-saver H.264/AAC delivery flags with BT.709 colorimetry and stereo.
    std_args = build_video_encoding_args(VideoDeliveryConfig())
    assert "-pix_fmt" in std_args and "yuv420p" in std_args
    assert std_args[std_args.index("-colorspace") + 1] == "bt709"
    assert std_args[std_args.index("-color_primaries") + 1] == "bt709"
    assert std_args[std_args.index("-color_trc") + 1] == "bt709"
    assert std_args[std_args.index("-ac") + 1] == "2"
    assert "-movflags" in std_args and "+faststart" in std_args
    assert std_args[std_args.index("-ar") + 1] == "48000"

    saver_args = build_video_encoding_args(VideoDeliveryConfig(encoding_profile="data_saver"))
    assert saver_args[saver_args.index("-colorspace") + 1] == "bt709"
    assert saver_args[saver_args.index("-color_primaries") + 1] == "bt709"
    assert saver_args[saver_args.index("-color_trc") + 1] == "bt709"
    assert saver_args[saver_args.index("-ac") + 1] == "2"
    assert saver_args[saver_args.index("-tune") + 1] == "animation"
    assert saver_args[saver_args.index("-crf") + 1] == "28"
    assert saver_args[saver_args.index("-maxrate") + 1] == "900k"
    assert saver_args[saver_args.index("-bufsize") + 1] == "1800k"
    assert saver_args[saver_args.index("-b:a") + 1] == "96k"
    assert "+faststart" in saver_args

    # Burned-in captions filter for 16:9, 9:16, RTL font, escaping, and work_dir containment.
    work = tmp_path / "cap_work"
    work.mkdir()
    srt_file = work / "captions.srt"
    srt_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nBonjour\n", encoding="utf-8")

    f16 = build_burn_captions_filter(
        srt_file, aspect_profile=AspectProfile.LANDSCAPE_16X9, work_dir=work
    )
    assert "subtitles='captions.srt'" in f16
    assert "FontSize=15,MarginV=36" in f16 and "BackColour=&H332A170F" in f16

    f9 = build_burn_captions_filter(
        srt_file,
        aspect_profile=AspectProfile.PORTRAIT_9X16,
        font_family="Noto Naskh Arabic,Bold",
        work_dir=work,
    )
    assert "FontName=Noto Naskh ArabicBold" in f9
    assert "FontSize=12,MarginV=40" in f9

    f_esc = build_burn_captions_filter(
        "C:/dir:a/sub'1,[x];y.srt", aspect_profile=AspectProfile.LANDSCAPE_16X9
    )
    assert "C\\:/dir\\:a/sub\\'1\\,\\[x\\]\\;y.srt" in f_esc

    with pytest.raises(RenderError):
        build_burn_captions_filter(
            tmp_path / "outside.srt", aspect_profile=AspectProfile.PORTRAIT_9X16, work_dir=work
        )

    # Full ManimRendererAdapter mux with PORTRAIT_9X16, burn_captions=True, and data_saver.
    recorded: list[list[str]] = []

    class _PortRunner:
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
            recorded.append(list(argv))
            if argv[0] == "manim":
                out_dir = Path(argv[argv.index("--media_dir") + 1]) / "videos" / "scene" / "854p15"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "KvCacheScene.mp4").write_bytes(b"mp4")
                return SubprocessResult(0, "", "")
            if argv[0] == "ffprobe":
                return SubprocessResult(0, "1.5\n", "")
            return SubprocessResult(0, "", "")

    audio_file = tmp_path / "port_narr.wav"
    audio_file.write_bytes(_make_wav_bytes(3.0))
    bp_916 = _make_blueprint().model_copy(update={"aspect_profile": AspectProfile.PORTRAIT_9X16})
    words = (
        WordTiming(word="Understanding", start=0.0, end=0.5),
        WordTiming(word="distributed", start=0.5, end=1.0),
        WordTiming(word="inference", start=1.0, end=1.5),
        WordTiming(word="caching", start=1.5, end=2.0),
        WordTiming(word="patterns", start=2.0, end=2.5),
        WordTiming(word="locally", start=2.5, end=3.0),
    )
    align = AlignmentTrack(locale="en-US", words=words, total_duration_seconds=3.0)
    ren = ManimRendererAdapter(
        runner=_PortRunner(),
        default_output_dir=str(tmp_path / "port_renders"),
        delivery_config=VideoDeliveryConfig(burn_captions=True, encoding_profile="data_saver"),
    )
    res = asyncio.run(
        ren.render_scene(_CLEAN_MANIM_CODE, bp_916, _make_pack("en-US"), align, str(audio_file))
    )
    assert res.artifact.final_mp4_path is not None
    # Verify compact portrait SRT cues (<= 4 words, <= 28 chars per cue line).
    srt_lines = (
        (Path(res.artifact.final_mp4_path).parent / "captions.srt")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    cue_lines = [ln for ln in srt_lines if ln and not ln.isdigit() and "-->" not in ln]
    assert cue_lines and all(len(ln.split()) <= 4 and len(ln) <= 28 for ln in cue_lines)
    # Verify composed mux -vf carries both tpad and subtitles filter plus data_saver flags.
    mux_argv = recorded[2]
    vf = mux_argv[mux_argv.index("-vf") + 1]
    assert "tpad=stop_mode=clone:stop_duration=1.500000" in vf
    assert "subtitles='captions.srt':force_style=" in vf
    assert "-tune" in mux_argv and "animation" in mux_argv
    assert "-c:s" in mux_argv and "mov_text" in mux_argv

    # Verify portrait manim.cfg writes 4.5 x 8.0 and landscape removes stale portrait cfg.
    port_dir = Path(res.artifact.final_mp4_path).parent
    manim_cfg = port_dir / "manim.cfg"
    assert manim_cfg.is_file()
    cfg_text = manim_cfg.read_text(encoding="utf-8")
    assert "frame_width = 4.5" in cfg_text and "frame_height = 8.0" in cfg_text

    bp_169 = _make_blueprint().model_copy(update={"aspect_profile": AspectProfile.LANDSCAPE_16X9})
    asyncio.run(
        ren.render_scene(_CLEAN_MANIM_CODE, bp_169, _make_pack("en-US"), align, str(audio_file))
    )
    assert not manim_cfg.exists()


# PR #45 Part B.3: Verify procedural Micro-SFX presets (whoosh, tick, ping) and pure default config.
def test_pr45_synthesize_micro_sfx_wav_presets_and_pure_config(tmp_path: Path) -> None:
    """Confirm Micro-SFX WAV presets meet duration, stereo, peak dBFS, and containment rules."""
    import math
    import struct
    import wave

    from src.adapters.ffmpeg_postprod import synthesize_micro_sfx_wav

    # Default AudioPostProdConfig() must stay strictly pure (no implicit BGM or SFX paths).
    pure_cfg = AudioPostProdConfig()
    assert pure_cfg.bgm_path is None
    assert pure_cfg.sfx_events == ()
    assert pure_cfg.transition_sfx_path is None
    assert pure_cfg.accent_sfx_path is None

    expected_specs = {
        "camera_whoosh": (0.28, -20.0),
        "ui_tick": (0.045, -22.0),
        "lock_on_ping": (0.35, -18.0),
    }
    for kind, (exp_dur, exp_dbfs) in expected_specs.items():
        out_wav = tmp_path / f"{kind}.wav"
        written = synthesize_micro_sfx_wav(
            kind,  # type: ignore[arg-type]
            out_wav,
            sample_rate=24000,
            work_dir=tmp_path,
        )
        assert written == out_wav.resolve() and written.is_file()
        with wave.open(str(written), "rb") as wf:
            assert wf.getnchannels() == 2
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 24000
            assert wf.getnframes() == round(exp_dur * 24000)
            raw = wf.readframes(wf.getnframes())
        samples = struct.unpack(f"<{len(raw) // 2}h", raw)
        peak_norm = max(abs(s) for s in samples) / 32767.0
        assert peak_norm > 0.01
        peak_dbfs = 20.0 * math.log10(peak_norm)
        # Peak level stays strictly within +/-0.6 dB of the preset ceiling.
        assert abs(peak_dbfs - exp_dbfs) <= 0.6, f"{kind}: peak {peak_dbfs:.2f} vs {exp_dbfs}"

    # Invalid preset names, bad sample rates, blank accent paths, and work_dir escapes fail closed.
    with pytest.raises(RenderError):
        synthesize_micro_sfx_wav("laser_zap", tmp_path / "bad.wav", work_dir=tmp_path)  # type: ignore[arg-type]
    with pytest.raises(RenderError):
        synthesize_micro_sfx_wav("ui_tick", tmp_path / "bad_sr.wav", sample_rate=4000)
    with pytest.raises(RenderError):
        synthesize_micro_sfx_wav("camera_whoosh", tmp_path.parent / "escape.wav", work_dir=tmp_path)
    with pytest.raises(RenderError):
        AudioPostProdConfig(accent_sfx_path="   ")


# PR #47: Verify chapter_riser_subbass (-15 dBFS, 1.8s, 30->80Hz + 120Hz), v2 aliases & guards.
def test_pr47_chapter_riser_subbass_and_sfx_aliases(tmp_path: Path) -> None:
    """Confirm chapter_riser_subbass duration/ceiling/harmonics, alias parity, and path guards."""
    import math
    import struct
    import wave

    from src.adapters.ffmpeg_postprod import (
        VALID_MICRO_SFX_KINDS,
        MicroSfxKind,
        synthesize_micro_sfx_wav,
    )

    assert {
        "camera_whoosh",
        "whoosh_tactile_paper",
        "ui_tick",
        "ui_tick_crisp",
        "lock_on_ping",
        "lock_on_ping_glass",
        "chapter_riser_subbass",
    } <= VALID_MICRO_SFX_KINDS

    # 1. Synthesize chapter_riser_subbass deterministically and inspect duration, peak, & spectrum.
    riser_a = synthesize_micro_sfx_wav(
        "chapter_riser_subbass", tmp_path / "riser_a.wav", work_dir=tmp_path
    )
    riser_b = synthesize_micro_sfx_wav(
        "chapter_riser_subbass", tmp_path / "riser_b.wav", work_dir=tmp_path
    )
    assert riser_a.read_bytes() == riser_b.read_bytes()
    with wave.open(str(riser_a), "rb") as wf:
        assert wf.getnchannels() == 2 and wf.getsampwidth() == 2 and wf.getframerate() == 24000
        n_frames = wf.getnframes()
        assert abs((n_frames / 24000.0) - 1.80) < 0.01
        raw = wf.readframes(n_frames)
    samples = struct.unpack(f"<{n_frames * 2}h", raw)
    left = [samples[i] / 32767.0 for i in range(0, len(samples), 2)]
    right = [samples[i + 1] / 32767.0 for i in range(0, len(samples), 2)]
    peak_l = 20.0 * math.log10(max(abs(v) for v in left))
    peak_r = 20.0 * math.log10(max(abs(v) for v in right))
    # Strictly clamped <= -15.0 dBFS on BOTH L and R channels while staying audible (>= -15.6 dBFS).
    assert -15.6 <= peak_l <= -15.0 and -15.6 <= peak_r <= -15.0

    # Confirm measurable 120Hz harmonic energy (audible on mobile speakers) in the middle window.
    mid = left[12000:24000]
    re_120 = sum(v * math.cos(2.0 * math.pi * 120.0 * k / 24000.0) for k, v in enumerate(mid))
    im_120 = sum(v * math.sin(2.0 * math.pi * 120.0 * k / 24000.0) for k, v in enumerate(mid))
    mag_120 = math.hypot(re_120, im_120) / len(mid)
    assert mag_120 > 0.005, f"Expected audible 120Hz harmonic, got mag={mag_120:.6f}"

    # 2. Verify PR #47 playbook SFX aliases match PR #45 base presets bit-for-bit.
    pairs: tuple[tuple[MicroSfxKind, MicroSfxKind], ...] = (
        ("camera_whoosh", "whoosh_tactile_paper"),
        ("ui_tick", "ui_tick_crisp"),
        ("lock_on_ping", "lock_on_ping_glass"),
    )
    for v1_id, v2_id in pairs:
        p1 = synthesize_micro_sfx_wav(v1_id, tmp_path / f"{v1_id}.wav", work_dir=tmp_path)
        p2 = synthesize_micro_sfx_wav(v2_id, tmp_path / f"{v2_id}.wav", work_dir=tmp_path)
        assert p1.read_bytes() == p2.read_bytes()

    # 3. Negative security controls: reject invalid SFX kind, symlink target, and work_dir escape.
    bad_kind: Any = "boom_invalid"
    with pytest.raises(RenderError, match="Unsupported micro-SFX"):
        synthesize_micro_sfx_wav(bad_kind, tmp_path / "bad.wav", work_dir=tmp_path)
    with pytest.raises(RenderError, match="escapes workspace"):
        synthesize_micro_sfx_wav(
            "chapter_riser_subbass", tmp_path.parent / "esc.wav", work_dir=tmp_path
        )
    sym_out = tmp_path / "sym.wav"
    sym_out.symlink_to(tmp_path / "riser_a.wav")
    with pytest.raises(RenderError, match="symlink"):
        synthesize_micro_sfx_wav("chapter_riser_subbass", sym_out, work_dir=tmp_path)
    # Also reject symlinked parent directory even when work_dir=None.
    ext_dir = tmp_path / "ext_target"
    ext_dir.mkdir()
    link_parent = tmp_path / "link_parent"
    link_parent.symlink_to(ext_dir)
    with pytest.raises(RenderError, match="symlink"):
        synthesize_micro_sfx_wav("chapter_riser_subbass", link_parent / "sub.wav")


def test_pr47_cli_accent_sfx_flag_and_soundscape_wiring(tmp_path: Path) -> None:
    """Verify `--accent-sfx` parses chapter_riser_subbass and wires soundscape WAV synthesis."""
    from lucidia_tool import build_parser
    from src.adapters.studio_cli_runner import _build_default_soundscape_config

    parser = build_parser()
    parsed = parser.parse_args(
        ["studio-draft", "brief.json", "--accent-sfx", "chapter_riser_subbass"]
    )
    assert parsed.accent_sfx == "chapter_riser_subbass"
    cfg = _build_default_soundscape_config(
        tmp_path, volume_db=-14.0, accent_sfx_kind="chapter_riser_subbass"
    )
    assert cfg.accent_sfx_path is not None
    accent_file = Path(cfg.accent_sfx_path)
    assert accent_file.is_file() and accent_file.name == ".sfx_chapter_riser_subbass_v1.wav"
