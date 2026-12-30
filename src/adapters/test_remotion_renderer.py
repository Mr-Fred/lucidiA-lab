"""Co-located hermetic unit tests for `RemotionRendererAdapter` and style dispatch."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

import lucidia_tool
from src.adapters.fakes.fake_ports import FakeStorage
from src.adapters.fakes.fake_studio_ports import FakeSceneCoderPort
from src.adapters.ffmpeg_postprod import AudioPostProdConfig, VideoDeliveryConfig
from src.adapters.manim_renderer_adapter import (
    SAFE_SUBPROCESS_ENV_KEYS,
    ManimRendererAdapter,
    SubprocessResult,
    _validate_subprocess_args,
    build_scrubbed_env,
)
from src.adapters.remotion_renderer_adapter import (
    RemotionRendererAdapter,
    StyleDispatchRendererAdapter,
)
from src.adapters.studio_cli_runner import _build_studio_orchestrator
from src.curation.locale_policy import resolve_locale_font_profile
from src.ports.studio_port import RendererPort
from src.studio.exceptions import RenderError, StaticGuardError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.model_routing import get_model_routing_profile
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    BeatSpan,
    SceneBeatSpec,
    SceneBlueprint,
    VisualStyle,
    WordTiming,
)
from src.studio.scene_linter import lint_scene_candidate

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VALID_TSX = (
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
    "  const b1 = clock.beatWindow('b1_intro');\n"
    "  return (\n"
    "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
    "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
    "direction={props.direction} fontFamily={props.fontFamily} "
    "progress={clock.progressAtFrame(frame)} attributionFooter={props.attributionFooter}>\n"
    "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
    "icon='cpu' title={t('b1_title')} />\n"
    "      </StageFrame>\n"
    "    </Sequence>\n"
    "  );\n"
    "};\n"
)


# Build consistent blueprint, script pack, and alignment fixtures for renderer tests.
def _make_fixtures(
    *,
    style: VisualStyle = VisualStyle.REMOTION_MOTION,
    aspect: AspectProfile = AspectProfile.LANDSCAPE_16X9,
    scene_id: str = "rem-demo-01",
    locale: str = "fr-FR",
) -> tuple[SceneBlueprint, LocalizedScriptPack, AlignmentTrack]:
    """Create minimal valid Remotion/Manim fixtures with `beat_spans`."""
    prof = resolve_locale_font_profile(locale)
    bp = SceneBlueprint(
        brief_id="brief-rem-01",
        scene_id=scene_id,
        visual_style=style,
        aspect_profile=aspect,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro",
                string_keys=("b1_title",),
                visual_intent="Show HeroCallout intro",
            ),
        ),
        target_duration_seconds=4.0,
    )
    pack = LocalizedScriptPack(
        brief_id="brief-rem-01",
        locale=prof.locale,
        script_direction=prof.direction,
        font_family=prof.font_family,
        code_font_family=prof.code_font_family,
        visual_qa_supported=prof.visual_qa_supported,
        strings={"b1_title": "Lucidia Motion"},
        narration_beats={"b1_intro": "Bonjour Lucidia Motion."},
        phonetic_glossary=(),
        title="Lucidia Motion",
        description="Remotion motion graphics demo.",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="Lucidia Lab • CC-BY-4.0",
    )
    track = AlignmentTrack(
        locale=prof.locale,
        words=(
            WordTiming(word="Bonjour", start=0.0, end=0.5),
            WordTiming(word="Lucidia", start=0.5, end=1.0),
        ),
        total_duration_seconds=4.0,
        beat_spans=(BeatSpan(beat_id="b1_intro", start_seconds=0.0, end_seconds=4.0),),
    )
    return bp, pack, track


# Fake subprocess runner recording argv, cwd, env, timeout, and creating dummy telemetry.
class _FakeRemotionRunner:
    """Hermetic `SubprocessRunner` simulating Remotion, FFprobe, and FFmpeg."""

    def __init__(
        self,
        *,
        fail_remotion_stderr: str | None = None,
        probed_duration: str = "3.2",
    ) -> None:
        """Initialize the fake runner with optional stderr failure and probed duration."""
        self.calls: list[tuple[list[str], Path, dict[str, str], float]] = []
        self._fail_stderr = fail_remotion_stderr
        self._probed_duration = probed_duration

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Record call metadata and emit stub outputs for probe/telemetry steps."""
        del input_text
        cmd = list(argv)
        self.calls.append((cmd, cwd, dict(env), float(timeout_seconds)))
        is_remotion = (
            any("remotion" in Path(a).name.lower() for a in cmd[:3]) and "render" in cmd[1:4]
        )
        if is_remotion:
            if self._fail_stderr is not None:
                return SubprocessResult(1, "", self._fail_stderr)
            out_mp4 = Path(cmd[cmd.index("render") + 3])
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            out_mp4.write_bytes(b"raw-mp4")
            return SubprocessResult(0, "rendered", "")
        if "ffprobe" in Path(cmd[0]).name:
            # Return configurable probed duration so tpad=stop_mode=clone activates.
            return SubprocessResult(0, f"{self._probed_duration}\n", "")
        if "ffmpeg" in Path(cmd[0]).name and "rawvideo" in cmd:
            # Write 2 non-blank grayscale frames to the explicit rawvideo output path.
            gray_path = Path(cmd[cmd.index("rawvideo") + 1])
            scale_tok = next(tok for tok in cmd if "scale=" in tok and "format=gray" in tok)
            dims = scale_tok.split("scale=")[1].split(",")[0].split(":")
            w, h = int(dims[0]), int(dims[1])
            gray_path.write_bytes(bytes([48] * (w * h * 2)))
            return SubprocessResult(0, "", "")
        return SubprocessResult(0, "", "")


# Confirm protocol conformance, static-guard fail-closed, and timeout validation.
def test_remotion_protocol_guard_and_timeout_bounds(tmp_path: Path) -> None:
    """Reject unsafe JS before writes, bad styles/slugs, and invalid subprocess timeouts."""
    manim = ManimRendererAdapter()
    remotion = RemotionRendererAdapter()
    dispatcher = StyleDispatchRendererAdapter(manim=manim, remotion=remotion)
    assert isinstance(remotion, RendererPort)
    assert isinstance(dispatcher, RendererPort)

    # Validate subprocess timeout bounds for both local bin and npx --no-install forms.
    scrubbed = build_scrubbed_env()
    for final_argv in (
        ["npx", "--no-install", "remotion", "render", "index.ts", "LucidiaScene", "out.mp4"],
        ["/tmp/kit/node_modules/.bin/remotion", "render", "index.ts", "LucidiaScene", "out.mp4"],
    ):
        _, _, final_to = _validate_subprocess_args(final_argv, scrubbed, 180.0)
        assert final_to == 180.0
    for bad_cmd, bad_to in (
        (["npx", "--no-install", "remotion", "render", "a", "b", "c", "--scale=0.5"], 61.0),
        (["/tmp/kit/node_modules/.bin/remotion", "render", "a", "b", "c", "--scale=0.5"], 61.0),
        (["npx", "--no-install", "remotion", "render", "a", "b", "c"], 601.0),
    ):
        with pytest.raises(RenderError):
            _validate_subprocess_args(bad_cmd, scrubbed, bad_to)

    # Reject disallowed gl_backend values before any render executes.
    for bad_gl in ("--evil", "opengl"):
        with pytest.raises(RenderError, match="Unsupported gl_backend"):
            RemotionRendererAdapter(gl_backend=bad_gl)

    # Constructor timeout validation rejects invalid ranges, bools, and NaN.
    for bad_val in (0.0, -1.0, 61.0, True, float("nan")):
        with pytest.raises(RenderError):
            RemotionRendererAdapter(timeout_seconds=bad_val)
    for bad_promo in (0.0, -1.0, 601.0, True, float("inf")):
        with pytest.raises(RenderError):
            RemotionRendererAdapter(promotion_timeout_seconds=bad_promo)

    # Static guard blocks unsafe TSX before any workspace directory is created.
    bp, pack, track = _make_fixtures()
    runner = _FakeRemotionRunner()
    adp = RemotionRendererAdapter(runner=runner, kit_dir=_REPO_ROOT / "lucidia_remotion_kit")
    out_root = tmp_path / "renders"
    for bad_src in (
        "import { useCurrentFrame } from 'remotion';\nfetch('https://evil.example');\n",
        'import { renderMedia } from "@remotion/renderer";\n',
        'import secret from "../../../.env";\n',
    ):
        with pytest.raises(StaticGuardError):
            asyncio.run(
                adp.render_scene(
                    bad_src,
                    bp,
                    pack,
                    track,
                    str(tmp_path / "audio.wav"),
                    output_dir=str(out_root),
                )
            )
    assert runner.calls == []
    assert not out_root.exists()

    # Reject wrong VisualStyle, blank audio_path, and traversal scene_id.
    manim_bp, _, _ = _make_fixtures(style=VisualStyle.MANIM_TECHNICAL)
    bad_slug_bp, _, _ = _make_fixtures(scene_id="../escape")
    with pytest.raises(RenderError):
        asyncio.run(adp.render_scene(_VALID_TSX, manim_bp, pack, track, "a.wav"))
    with pytest.raises(RenderError):
        asyncio.run(adp.render_scene(_VALID_TSX, bp, pack, track, "   "))
    with pytest.raises(RenderError):
        asyncio.run(adp.render_scene(_VALID_TSX, bad_slug_bp, pack, track, "a.wav"))


# Confirm preview (`15fps`, `--scale=0.5`) and promoted (`60fps`) renders + portrait muxing.
def test_remotion_preview_final_portrait_and_chromium_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `--gl=swangle`, `input_props.json`, scrubbed env, finalizer, and apt hint."""
    monkeypatch.setenv("GEMINI_API_KEY", "secret-never-leaks")
    kit_dir = _REPO_ROOT / "lucidia_remotion_kit"
    orig_kit_scene = (kit_dir / "src" / "GeneratedScene.tsx").read_text(encoding="utf-8")
    out_root = tmp_path / "out"
    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(b"wav")

    # 1. Preview render (16:9): fps=15, --scale=0.5, --gl=swangle, timeout=60s.
    prev_runner = _FakeRemotionRunner()
    prev_adp = RemotionRendererAdapter(runner=prev_runner, kit_dir=kit_dir, timeout_seconds=60.0)
    bp_land, pack_land, track_land = _make_fixtures()
    # Pre-seed stale Manim telemetry to verify Remotion unlinks it before Gate A.
    work_dir_land = out_root / bp_land.scene_id / "fr-FR"
    work_dir_land.mkdir(parents=True, exist_ok=True)
    stale_telemetry = work_dir_land / "mobject_telemetry.json"
    stale_telemetry.write_text('{"stale": true}', encoding="utf-8")

    res_prev = asyncio.run(
        prev_adp.render_scene(
            _VALID_TSX,
            bp_land,
            pack_land,
            track_land,
            str(audio_file),
            output_dir=str(out_root),
            preview_quality=True,
        )
    )
    assert not stale_telemetry.exists()
    assert (work_dir_land / "remotion_src" / "tsconfig.json").is_file()
    rem_cmd, rem_cwd, rem_env, rem_to = prev_runner.calls[0]
    assert rem_cwd == kit_dir
    assert rem_to == 60.0
    # Match local binary when `npm ci` ran in repo kit; otherwise expect `npx --no-install`.
    repo_local_bin = kit_dir / "node_modules" / ".bin" / "remotion"
    if repo_local_bin.is_file():
        assert rem_cmd[:2] == [str(repo_local_bin), "render"]
    else:
        assert rem_cmd[:4] == ["npx", "--no-install", "remotion", "render"]
    assert "--gl=swangle" in rem_cmd and "--scale=0.5" in rem_cmd and "--muted" in rem_cmd

    # 1b. When local `node_modules/.bin/remotion` exists, invoke it directly without npx.
    temp_kit = tmp_path / "temp_kit"
    local_bin = temp_kit / "node_modules" / ".bin" / "remotion"
    local_bin.parent.mkdir(parents=True, exist_ok=True)
    local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    (temp_kit / "tsconfig.json").write_text('{"compilerOptions":{}}\n', encoding="utf-8")
    local_runner = _FakeRemotionRunner()
    local_adp = RemotionRendererAdapter(runner=local_runner, kit_dir=temp_kit)
    asyncio.run(
        local_adp.render_scene(
            _VALID_TSX,
            bp_land,
            pack_land,
            track_land,
            str(audio_file),
            output_dir=str(out_root),
            preview_quality=True,
        )
    )
    assert local_runner.calls[0][0][:2] == [str(local_bin), "render"]

    # 1c. Isolated kit dir without `node_modules/.bin/remotion` always uses `npx --no-install`.
    bare_kit = tmp_path / "kit_without_node_modules"
    bare_kit.mkdir(parents=True, exist_ok=True)
    (bare_kit / "tsconfig.json").write_text('{"compilerOptions":{}}\n', encoding="utf-8")
    fallback_runner = _FakeRemotionRunner()
    fallback_adp = RemotionRendererAdapter(runner=fallback_runner, kit_dir=bare_kit)
    asyncio.run(
        fallback_adp.render_scene(
            _VALID_TSX,
            bp_land,
            pack_land,
            track_land,
            str(audio_file),
            output_dir=str(out_root),
            preview_quality=True,
        )
    )
    assert fallback_runner.calls[0][0][:4] == ["npx", "--no-install", "remotion", "render"]
    assert set(rem_env.keys()) <= SAFE_SUBPROCESS_ENV_KEYS
    assert "GEMINI_API_KEY" not in rem_env
    props_prev = json.loads(
        (out_root / bp_land.scene_id / "fr-FR" / "input_props.json").read_text(encoding="utf-8")
    )
    assert props_prev["fps"] == 15 and props_prev["aspectProfile"] == "LANDSCAPE_16X9"
    assert res_prev.artifact.visual_style == VisualStyle.REMOTION_MOTION
    assert len(res_prev.frame_telemetry) == 2
    # Confirm mux command maps explicit video/audio/srt streams and applies tpad + loudnorm.
    mux_cmd = prev_runner.calls[2][0]
    mux_pairs = list(itertools.pairwise(mux_cmd))
    assert ("-map", "0:v:0") in mux_pairs
    assert ("-map", "1:a:0") in mux_pairs
    assert ("-map", "2:s:0") in mux_pairs
    assert any("tpad=stop_mode=clone" in tok for tok in mux_cmd)
    assert any("loudnorm=" in tok for tok in mux_cmd)
    # Confirm shared repo GeneratedScene.tsx was never mutated.
    assert (kit_dir / "src" / "GeneratedScene.tsx").read_text(encoding="utf-8") == orig_kit_scene

    # 2. Final promoted render (9:16 + burn_captions + data_saver): fps=60, no --scale, 180s.
    final_runner = _FakeRemotionRunner()
    final_adp = RemotionRendererAdapter(
        runner=final_runner,
        kit_dir=kit_dir,
        promotion_timeout_seconds=180.0,
        delivery_config=VideoDeliveryConfig(burn_captions=True, encoding_profile="data_saver"),
    )
    bp_port, pack_port, track_port = _make_fixtures(
        aspect=AspectProfile.PORTRAIT_9X16, scene_id="rem-short-01"
    )
    asyncio.run(
        final_adp.render_scene(
            _VALID_TSX,
            bp_port,
            pack_port,
            track_port,
            str(audio_file),
            output_dir=str(out_root),
            preview_quality=False,
        )
    )
    fin_cmd, _, _, fin_to = final_runner.calls[0]
    assert fin_to == 180.0 and "--gl=swangle" in fin_cmd and "--muted" in fin_cmd
    assert not any(tok.startswith("--scale") for tok in fin_cmd)
    props_fin = json.loads(
        (out_root / bp_port.scene_id / "fr-FR" / "input_props.json").read_text(encoding="utf-8")
    )
    assert props_fin["fps"] == 60 and props_fin["aspectProfile"] == "PORTRAIT_9X16"
    fin_mux = final_runner.calls[2][0]
    assert any("subtitles=" in tok for tok in fin_mux)

    # 3. Missing ATK/X11 shared-library stderr emits Ubuntu 24.04 apt remediation hint.
    fail_runner = _FakeRemotionRunner(
        fail_remotion_stderr="chrome-headless-shell: libatk-1.0.so.0: cannot open shared object"
    )
    fail_adp = RemotionRendererAdapter(runner=fail_runner, kit_dir=kit_dir)
    with pytest.raises(RenderError, match=r"libatk1\.0-0") as exc_info:
        asyncio.run(
            fail_adp.render_scene(
                _VALID_TSX,
                bp_land,
                pack_land,
                track_land,
                str(audio_file),
                output_dir=str(out_root),
            )
        )
    assert "npx remotion browser ensure" in str(exc_info.value)


# Confirm style dispatcher, CLI wiring, FakeSceneCoderPort TSX, and Colab notebook updates.
def test_style_dispatch_cli_fake_tsx_and_colab_notebook() -> None:
    """Verify `StyleDispatchRendererAdapter`, fake TSX lint pass, and runbook prerequisites."""
    bp_rem, pack_rem, track_rem = _make_fixtures()
    bp_canvas, _, _ = _make_fixtures(style=VisualStyle.CANVAS_THEATER)
    dispatcher = StyleDispatchRendererAdapter(
        manim=ManimRendererAdapter(), remotion=RemotionRendererAdapter()
    )
    with pytest.raises(RenderError, match="No renderer registered"):
        asyncio.run(dispatcher.render_scene("x", bp_canvas, pack_rem, track_rem, "a.wav"))

    # CLI wires StyleDispatchRendererAdapter for live runs cleanly.
    parser = lucidia_tool.build_parser()
    parsed = parser.parse_args(
        [
            "studio-draft",
            "brief.json",
            "--profile",
            "local_l4_v2",
            "--style",
            "REMOTION_MOTION",
            "--keyframes",
            "off",
        ]
    )
    orch = _build_studio_orchestrator(parsed, FakeStorage())  # type: ignore[arg-type]
    assert isinstance(orch._steps._renderer_port, StyleDispatchRendererAdapter)

    # FakeSceneCoderPort emits clean Remotion TSX passing static_guard and remotion_linter.
    coder = FakeSceneCoderPort()
    ep = get_model_routing_profile("local_l4_v2").routes
    any_ep = next(iter(ep.values()))
    tsx = asyncio.run(coder.generate_scene_code(bp_rem, pack_rem, track_rem, any_ep))
    assert lint_scene_candidate(tsx, VisualStyle.REMOTION_MOTION).passed

    # Verify Colab notebook JSON contains Chromium apt packages, git clean -e, and node/npx.
    nb = json.loads((_REPO_ROOT / "notebooks" / "colab_gpu_studio_runbook.ipynb").read_text())
    cells = {c["id"]: "".join(c["source"]) for c in nb["cells"] if "id" in c}
    c2 = cells["cell-02-apt-clone-venv"]
    for pkg in (
        "libatk1.0-0",
        "libatk-bridge2.0-0",
        "libatspi2.0-0",
        "libxcomposite1",
        "libxdamage1",
    ):
        assert pkg in c2, f"Missing {pkg} in Cell 2 APT_PACKAGES"
    assert '"lucidia_remotion_kit/node_modules"' in c2
    assert '"npm", "ci"' in c2 and '"remotion", "browser", "ensure"' in c2
    c5 = cells["cell-05-verification-gate"]
    assert '"node"' in c5 and '"npx"' in c5
    assert '"remotion:typecheck"' in c5
    # Verify GitHub Actions CI runs `npm ci` + `tsc --noEmit` on `lucidia_remotion_kit`.
    ci_yml = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert (
        "npm --prefix lucidia_remotion_kit ci && npm --prefix lucidia_remotion_kit run typecheck"
        in ci_yml
    )
    # Verify StageFrame insets chrome horizontally and lifts bottom chrome for Gate A safety.
    stage_tsx = (_REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "StageFrame.tsx").read_text(
        encoding="utf-8"
    )
    assert "left: 0" not in stage_tsx and "right: 0" not in stage_tsx
    assert "left: safe.paddingX" in stage_tsx and "right: safe.paddingX" in stage_tsx
    assert "Math.max(96," in stage_tsx and ": 60;" in stage_tsx


# Confirm media_assets, bounded public_dir, and postprod_config_override forwarding.
def test_remotion_renderer_media_assets_public_dir_and_postprod_override(tmp_path: Path) -> None:
    """Verify `mediaAssets` JSON serialization, `public_dir` bounds, and postprod override."""
    kit_dir = _REPO_ROOT / "lucidia_remotion_kit"
    out_root = tmp_path / "out"
    audio_file = tmp_path / "narration.wav"
    audio_file.write_bytes(b"wav")
    sfx_wav = tmp_path / "chime.wav"
    sfx_wav.write_bytes(b"sfx-wav")
    bp, pack, track = _make_fixtures(scene_id="rem-media-01")
    work_dir = (out_root / bp.scene_id / pack.locale).resolve()

    # 1. None and empty {} media_assets omit `"mediaAssets"` and `--public-dir`.
    empty_options: tuple[Mapping[str, Mapping[str, object]] | None, ...] = (None, {})
    for empty_media in empty_options:
        runner_empty = _FakeRemotionRunner()
        adp_empty = RemotionRendererAdapter(runner=runner_empty, kit_dir=kit_dir)
        asyncio.run(
            adp_empty.render_scene(
                _VALID_TSX,
                bp,
                pack,
                track,
                str(audio_file),
                output_dir=str(out_root),
                preview_quality=True,
                media_assets=empty_media,
                public_dir=None,
            )
        )
        props = json.loads((work_dir / "input_props.json").read_text(encoding="utf-8"))
        assert "mediaAssets" not in props
        assert not any(tok.startswith("--public-dir") for tok in runner_empty.calls[0][0])

    # 2. Non-empty media_assets + existing public_dir inside work_dir serialize + forward flags.
    pub_dir = work_dir / "remotion_public"
    pub_dir.mkdir(parents=True, exist_ok=True)
    media_assets = {
        "b1_intro": {
            "kind": "keyframe",
            "src": "media/keyframe_b1_intro.png",
            "mode": "backdrop",
            "kenBurns": True,
            "opacity": 0.38,
        }
    }
    runner_ok = _FakeRemotionRunner()
    adp_ok = RemotionRendererAdapter(runner=runner_ok, kit_dir=kit_dir)
    asyncio.run(
        adp_ok.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track,
            str(audio_file),
            output_dir=str(out_root),
            preview_quality=True,
            media_assets=media_assets,
            public_dir=pub_dir,
        )
    )
    props_ok = json.loads((work_dir / "input_props.json").read_text(encoding="utf-8"))
    assert props_ok["mediaAssets"] == media_assets
    assert f"--public-dir={pub_dir.resolve()}" in runner_ok.calls[0][0]

    # 3. public_dir escaping work_dir (sibling or traversal) fails closed with RenderError.
    outside_pub = tmp_path / "outside_pub"
    outside_pub.mkdir(parents=True, exist_ok=True)
    traversal_pub = work_dir / ".." / "outside_pub"
    for bad_pub in (outside_pub, traversal_pub):
        runner_bad = _FakeRemotionRunner()
        adp_bad = RemotionRendererAdapter(runner=runner_bad, kit_dir=kit_dir)
        with pytest.raises(RenderError):
            asyncio.run(
                adp_bad.render_scene(
                    _VALID_TSX,
                    bp,
                    pack,
                    track,
                    str(audio_file),
                    output_dir=str(out_root),
                    preview_quality=True,
                    public_dir=bad_pub,
                )
            )
        assert runner_bad.calls == []

    # 4. postprod_config_override forwards custom SFX/loudnorm config to finalize_rendered_media.
    override_cfg = AudioPostProdConfig(target_lufs=-15.0, sfx_events=((str(sfx_wav), 0.5),))
    runner_ov = _FakeRemotionRunner()
    adp_ov = RemotionRendererAdapter(runner=runner_ov, kit_dir=kit_dir)
    asyncio.run(
        adp_ov.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track,
            str(audio_file),
            output_dir=str(out_root),
            preview_quality=True,
            postprod_config_override=override_cfg,
        )
    )
    # Expect dedicated postprocess_audio FFmpeg step containing the override SFX and -15 LUFS.
    assert any(
        "amix=inputs=2" in " ".join(cmd)
        and str(sfx_wav) in cmd
        and "loudnorm=I=-15" in " ".join(cmd)
        for cmd, _, _, _ in runner_ov.calls
    )


# Verify anti-blackout canvas, motion contrast, WAV duration extension, and blackdetect QA.
def test_remotion_polish_anti_blackout_motion_wav_duration_and_blackdetect(tmp_path: Path) -> None:
    """Confirm persistent canvas, legible cards, WAV duration padding, and blackdetect Gate A."""
    import wave

    from src.adapters.ffmpeg_frame_telemetry import append_blackdetect_telemetry
    from src.studio.pixel_qa import evaluate_gate_a

    # 1. Root.tsx wraps GeneratedScene inside a persistent palette AbsoluteFill backdrop.
    root_tsx = (_REPO_ROOT / "lucidia_remotion_kit" / "src" / "Root.tsx").read_text(
        encoding="utf-8"
    )
    assert "AbsoluteFill style={{ backgroundColor: palette.background }}" in root_tsx
    assert "resolvePalette(props.palette)" in root_tsx

    # 2. tokens.ts bridges inter-beat TTS pauses and keeps final beat through totalFrames.
    tokens_ts = (_REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "tokens.ts").read_text(
        encoding="utf-8"
    )
    assert "spans[matchIdx + 1].start_seconds" in tokens_ts
    assert ": totalFrames;" in tokens_ts

    # 3. components.tsx + motionPresets.ts avoid ghosted 0.22 / 0.25 opacities cleanly.
    comps_ts = (_REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "components.tsx").read_text(
        encoding="utf-8"
    )
    motion_ts = (
        _REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "motionPresets.ts"
    ).read_text(encoding="utf-8")
    assert "[0.22, 1]" not in comps_ts and "[0.25, 1]" not in comps_ts
    assert "[0.22, 1]" not in motion_ts and "[0.25, 1]" not in motion_ts
    assert "interpolate(enter, [0, 1], [0.62, 1])" in motion_ts

    # 4. Longer real PCM WAV extends input_props alignment duration and tpad delta.
    long_wav = tmp_path / "long_narr.wav"
    with wave.open(str(long_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 8000 * 10)  # 10.0s WAV > 8.0s alignment track.

    kit_dir = _REPO_ROOT / "lucidia_remotion_kit"
    out_root = tmp_path / "out_wav"
    bp, pack, track = _make_fixtures(scene_id="rem-wav-pad")
    wav_runner = _FakeRemotionRunner(probed_duration="7.50")
    wav_adp = RemotionRendererAdapter(runner=wav_runner, kit_dir=kit_dir)
    asyncio.run(
        wav_adp.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track,
            str(long_wav),
            output_dir=str(out_root),
            preview_quality=True,
        )
    )
    props = json.loads(
        (out_root / bp.scene_id / "fr-FR" / "input_props.json").read_text(encoding="utf-8")
    )
    assert props["alignment"]["total_duration_seconds"] == pytest.approx(10.0)
    mux_cmd = wav_runner.calls[2][0]
    assert any("tpad=stop_mode=clone:stop_duration=2.500000" in tok for tok in mux_cmd)
    # Contact-sheet command attaches single-pass blackdetect null output.
    sheet_cmd = wav_runner.calls[3][0]
    assert "blackdetect=d=0.05:pix_th=0.10" in sheet_cmd

    # 5. blackdetect stderr appends blank FrameTelemetry that trips Gate A deterministically.
    class _BlackoutRunner(_FakeRemotionRunner):
        """Fake runner emitting an inter-beat blackdetect line from the sheet FFmpeg step."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            """Return normal outputs plus a 0.45s blackdetect hit on contact-sheet step."""
            res = await super().run(
                argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds, input_text=input_text
            )
            if "blackdetect=d=0.05:pix_th=0.10" in argv:
                return SubprocessResult(
                    returncode=0,
                    stdout=res.stdout,
                    stderr=(
                        "[blackdetect @ 0x1] black_start:4.85 black_end:5.30 black_duration:0.45"
                    ),
                )
            return res

    blk_runner = _BlackoutRunner(probed_duration="8.00")
    blk_adp = RemotionRendererAdapter(runner=blk_runner, kit_dir=kit_dir)
    blk_res = asyncio.run(
        blk_adp.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track,
            str(long_wav),
            output_dir=str(tmp_path / "out_blk"),
            preview_quality=True,
        )
    )
    assert any(
        f.is_blank and (f.frame_hash or "").startswith("blackdetect-")
        for f in blk_res.frame_telemetry
    )
    qa = evaluate_gate_a(
        blk_res.frame_telemetry,
        scene_duration_seconds=blk_res.scene_duration_seconds,
        alignment_duration_seconds=10.0,
    )
    assert not qa.passed
    assert any("blank" in v.lower() for v in qa.violations)
    # Clean stderr leaves telemetry untouched.
    assert (
        append_blackdetect_telemetry(blk_res.frame_telemetry[:1], "") == blk_res.frame_telemetry[:1]
    )

    # 6. Full-bleed backdrop beats stay exempt from luma border-clipping while keeping hashes.
    from src.adapters.ffmpeg_frame_telemetry import analyze_raw_luma_frames

    w_g, h_g = 20, 12
    f0 = bytearray([20] * (w_g * h_g))
    f0[0] = 200  # Outer corner active pixel simulating full-bleed backdrop edge art.
    f0[1] = 200
    f0[w_g] = 200
    f1 = bytearray([20] * (w_g * h_g))
    f1[0] = 220  # Non-backdrop beat outer edge clipping MUST still be caught by Gate A.
    f1[1] = 220
    f1[w_g] = 220
    tel = analyze_raw_luma_frames(
        bytes(f0) + bytes(f1),
        width=w_g,
        height=h_g,
        duration_seconds=4.0,
        backdrop_beat_indices=frozenset({0}),
    )
    assert tel[0].boxes == () and tel[0].frame_hash is not None and not tel[0].is_blank
    assert len(tel[1].boxes) == 1 and tel[1].boxes[0].clips_margin(0.04)

    # 7. Remotion promotion timeout defaults to 480s (cap 600s) and expands transition chimes.
    from src.adapters.ffmpeg_postprod import AudioPostProdConfig
    from src.adapters.manim_renderer_adapter import _validate_subprocess_args
    from src.adapters.studio_cli_runner import _build_studio_orchestrator
    from src.studio.models import BeatSpan

    rem_def = RemotionRendererAdapter()
    assert rem_def._promotion_timeout_seconds == 480.0
    with pytest.raises(RenderError, match="600"):
        RemotionRendererAdapter(promotion_timeout_seconds=601.0)
    _, _, ok_rem = _validate_subprocess_args(
        ["remotion", "render", "entry.ts", "LucidiaScene", "out.mp4"],
        build_scrubbed_env(),
        480.0,
    )
    assert ok_rem == 480.0
    # Verify CLI --bgm-path none opts out cleanly and --palette/--remotion-gl forward.
    parser = lucidia_tool.build_parser()
    opt_out_args = parser.parse_args(
        [
            "studio-draft",
            "brief.json",
            "--profile",
            "local_l4_v2",
            "--bgm-path",
            "none",
            "--palette",
            "studio_dark",
            "--remotion-gl",
            "angle-egl",
            "--keyframes",
            "off",
        ]
    )
    orch_off = _build_studio_orchestrator(
        opt_out_args,
        FakeStorage(),  # type: ignore[arg-type]
        enable_default_soundscape=True,
    )
    rem_inst = orch_off._steps._renderer_port.remotion
    assert rem_inst._postprod_config.bgm_path is None
    assert rem_inst._palette == "studio_dark"
    assert rem_inst._gl_backend == "angle-egl"
    # Verify finalize_rendered_media expands transition_sfx_path across beat_spans[1:].
    chime_runner = _FakeRemotionRunner(probed_duration="8.00")
    chime_adp = RemotionRendererAdapter(
        runner=chime_runner,
        kit_dir=kit_dir,
        postprod_config=AudioPostProdConfig(transition_sfx_path="/tmp/chime.wav"),
    )
    track_spans = track.model_copy(
        update={
            "beat_spans": (
                BeatSpan(beat_id="b1", start_seconds=0.0, end_seconds=4.0),
                BeatSpan(beat_id="b2", start_seconds=4.0, end_seconds=8.0),
            )
        }
    )
    asyncio.run(
        chime_adp.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track_spans,
            str(long_wav),
            output_dir=str(tmp_path / "out_chime"),
            preview_quality=True,
        )
    )
    mix_cmds = [c[0] for c in chime_runner.calls if "amix=" in " ".join(c[0])]
    assert mix_cmds and any("adelay=4000|4000" in tok for tok in mix_cmds[-1])


# PR #45 Part A: Verify RemotionRendererAdapter injects episodeProgressRange into input_props.json.
def test_pr45_remotion_renderer_injects_episode_progress_range(tmp_path: Path) -> None:
    """Emit `episodeProgressRange` only when configured and reject out-of-range tuples."""
    from src.studio.exceptions import RenderError

    # Reject inverted or out-of-bounds progress ranges fail-closed at construction time.
    with pytest.raises(RenderError, match="episode_progress_range"):
        RemotionRendererAdapter(episode_progress_range=(0.6, 0.4))
    with pytest.raises(RenderError, match="episode_progress_range"):
        RemotionRendererAdapter(episode_progress_range=(-0.1, 0.5))

    # Confirm valid episode range is normalized cleanly and written to input_props.json.
    runner = _FakeRemotionRunner()
    adapter = RemotionRendererAdapter(
        runner=runner,
        kit_dir=tmp_path / "kit",
        episode_progress_range=(0.25, 0.5),
    )
    bp, pack, track = _make_fixtures()
    audio_wav = tmp_path / "voice.wav"
    audio_wav.write_bytes(b"RIFF")
    asyncio.run(
        adapter.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track,
            str(audio_wav),
            output_dir=str(tmp_path / "renders"),
        )
    )
    props_path = tmp_path / "renders" / bp.scene_id / pack.locale / "input_props.json"
    props_data = json.loads(props_path.read_text(encoding="utf-8"))
    assert props_data["episodeProgressRange"] == [0.25, 0.5]


# PR #45 Part B.3: Verify finalize_rendered_media schedules both camera_whoosh and lock_on_ping.
def test_pr45_finalizer_expands_whoosh_and_lock_on_ping(tmp_path: Path) -> None:
    """Confirm beat boundaries schedule transition SFX and closing beat schedules accent SFX."""
    from src.studio.models import BeatSpan

    runner = _FakeRemotionRunner(probed_duration="12.00")
    adapter = RemotionRendererAdapter(
        runner=runner,
        kit_dir=tmp_path / "kit",
        postprod_config=AudioPostProdConfig(
            transition_sfx_path="/tmp/camera_whoosh.wav",
            accent_sfx_path="/tmp/lock_on_ping.wav",
        ),
    )
    bp, pack, track = _make_fixtures()
    audio_wav = tmp_path / "voice.wav"
    audio_wav.write_bytes(b"RIFF")
    track_3 = track.model_copy(
        update={
            "beat_spans": (
                BeatSpan(beat_id="b1", start_seconds=0.0, end_seconds=4.0),
                BeatSpan(beat_id="b2", start_seconds=4.0, end_seconds=8.0),
                BeatSpan(beat_id="b3", start_seconds=8.0, end_seconds=12.0),
            )
        }
    )
    asyncio.run(
        adapter.render_scene(
            _VALID_TSX,
            bp,
            pack,
            track_3,
            str(audio_wav),
            output_dir=str(tmp_path / "out_sfx"),
            preview_quality=True,
        )
    )
    mix_cmds = [c[0] for c in runner.calls if "amix=" in " ".join(c[0])]
    assert mix_cmds
    joined = " ".join(mix_cmds[-1])
    assert "/tmp/camera_whoosh.wav" in joined
    assert "/tmp/lock_on_ping.wav" in joined
    assert "adelay=4000|4000" in joined and "adelay=8000|8000" in joined


# PR #49 Pillar C: Verify RemotionRendererAdapter writes verified motion_audit.json atomically.
def test_pr49_remotion_renderer_writes_motion_audit_json(tmp_path: Path) -> None:
    """Verify RemotionRendererAdapter writes work_dir/motion_audit.json with broll_preset_id."""
    from src.studio.models import BeatMediaCue

    bp, pack, track = _make_fixtures()
    cue = BeatMediaCue(
        kind="keyframe",
        prompt="ceramic architecture",
        mode="backdrop",
        opacity=0.45,
        broll_preset_id="isometric_chip_cutaway",
    )
    bp_broll = bp.model_copy(
        update={"beats": (bp.beats[0].model_copy(update={"media_cue": cue}), *bp.beats[1:])}
    )
    audio = tmp_path / "narr.wav"
    audio.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    work_dir = tmp_path / "out" / bp_broll.scene_id / pack.locale
    work_dir.mkdir(parents=True, exist_ok=True)
    # Seed stale motion_audit.json to verify it is replaced cleanly.
    (work_dir / "motion_audit.json").write_text('{"stale": true}', encoding="utf-8")

    tsx_src = _VALID_TSX.replace(
        "attributionFooter={props.attributionFooter}>",
        'attributionFooter={props.attributionFooter} cameraMove="whip_slide_transition" '
        'atmosphere="editorial_paper_grain" energyTier="punchy_explainer">',
    )
    runner = _FakeRemotionRunner()
    adapter = RemotionRendererAdapter(runner=runner, default_output_dir=str(tmp_path / "out"))
    asyncio.run(
        adapter.render_scene(
            tsx_src,
            bp_broll,
            pack,
            track,
            str(audio),
            output_dir=str(tmp_path / "out"),
        )
    )

    audit_path = work_dir / "motion_audit.json"
    assert audit_path.is_file()
    payload = json.loads(audit_path.read_text(encoding="utf-8"))
    assert "stale" not in payload
    assert payload["summary"]["beat_count"] == 1
    assert payload["summary"]["distinct_camera_moves"] == 1
    assert payload["beats"][0]["cameraMove"] == "whip_slide_transition"
    assert payload["beats"][0]["atmosphere"] == "editorial_paper_grain"
    assert payload["beats"][0]["broll_preset_id"] == "isometric_chip_cutaway"


# PR #49 ratchet: Verify DefaultSubprocessRunner reaps timed-out process groups cleanly.
def test_pr49_subprocess_runner_reaps_process_group_on_timeout(tmp_path: Path) -> None:
    """Verify DefaultSubprocessRunner kills child process groups on TimeoutExpired."""
    import sys

    from src.adapters.manim_renderer_adapter import DefaultSubprocessRunner

    runner = DefaultSubprocessRunner()
    env = build_scrubbed_env()
    with pytest.raises(RenderError, match="timed out"):
        asyncio.run(
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                cwd=tmp_path,
                env=env,
                timeout_seconds=0.15,
            )
        )


# PR #51 live-E2E ratchet: verify --remotion-gl auto resolves egl on NVIDIA GPU else swangle.
def test_pr51_resolve_remotion_gl_auto_and_explicit() -> None:
    """Resolve `auto` to hardware `egl` on NVIDIA Linux GPUs and `swangle` on CPU hosts."""
    from src.adapters.remotion_renderer_adapter import resolve_remotion_gl

    assert resolve_remotion_gl("auto", egl_gpu_available=True) == "egl"
    assert resolve_remotion_gl("auto", egl_gpu_available=False) == "swangle"
    assert resolve_remotion_gl("", egl_gpu_available=True) == "egl"
    assert resolve_remotion_gl(None, egl_gpu_available=False) == "swangle"
    assert resolve_remotion_gl("swangle", egl_gpu_available=True) == "swangle"
    assert resolve_remotion_gl("angle-egl", egl_gpu_available=False) == "angle-egl"
    with pytest.raises(RenderError, match="Unsupported --remotion-gl"):
        resolve_remotion_gl("invalid-gl")
    # Confirm studio-draft defaults --remotion-gl to "auto".
    parsed = lucidia_tool.build_parser().parse_args(["studio-draft", "brief.json"])
    assert parsed.remotion_gl == "auto"


# PR #54 Slice 2: RemotionRendererAdapter locks GPU GL (angle/egl) and skips CPU swangle + cancel.
def test_pr54_remotion_gpu_lock_gl_policy_and_cancel_killpg(tmp_path: Path) -> None:
    """Verify GPU GL acquires `remotion_gl`, CPU `swangle` skips lock, and cancel reaps child."""
    import sys

    from src.adapters.gpu_resource_lock import GpuLockEvent, GpuLockRecorder, GpuResourceLock
    from src.adapters.manim_renderer_adapter import DefaultSubprocessRunner, SubprocessResult
    from src.adapters.remotion_renderer_adapter import RemotionRendererAdapter
    from src.studio.models import (
        AlignmentTrack,
        AspectProfile,
        SceneBeatSpec,
        SceneBlueprint,
        VisualStyle,
        WordTiming,
    )

    rec = GpuLockRecorder()
    lock = GpuResourceLock(tmp_path / "remotion.lock", poll_interval_s=0.005, recorder=rec)
    bp = SceneBlueprint(
        scene_id="gpu_gl_test",
        brief_id="brief-gl",
        visual_style=VisualStyle.REMOTION_MOTION,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        target_duration_seconds=5.0,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("intro_title", "hook_label"),
                visual_intent="Intro title card.",
                visual_archetype="callout",
                camera_action="focus_zoom",
            ),
        ),
    )
    pack = LocalizedScriptPack(
        brief_id="brief-gl",
        locale="en-US",
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        title="Title",
        description="Desc",
        strings={"intro_title": "Title", "hook_label": "Sub"},
        narration_beats={"b1_intro_hook": "Hello world."},
        phonetic_glossary=(),
        hashtags=("#AI",),
        cc_by_attribution_footer="Source: Example",
    )
    align = AlignmentTrack(
        locale="en-US",
        words=(WordTiming(word="Hello", start=0.0, end=0.5),),
        total_duration_seconds=2.0,
    )
    audio = tmp_path / "narr.wav"
    audio.write_bytes(b"RIFF" + b"\x00" * 40)

    class _FailFastRunner:
        """Minimal stub returning rc=1 right after render starts so only render lock is tested."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del argv, cwd, env, timeout_seconds, input_text
            return SubprocessResult(returncode=1, stdout="", stderr="simulated render stop")

    src = "export const LucidiaScene = () => null;"
    # CPU swangle must NOT acquire gpu_lock.
    adp_cpu = RemotionRendererAdapter(
        runner=_FailFastRunner(),
        default_output_dir=str(tmp_path / "cpu_out"),
        gl_backend="swangle",
        gpu_lock=lock,
    )
    with pytest.raises(RenderError):
        asyncio.run(
            adp_cpu.render_scene(
                source_code=src,
                blueprint=bp,
                script_pack=pack,
                alignment=align,
                audio_path=str(audio),
            )
        )
    assert len(rec.events) == 0

    # GPU angle & egl MUST acquire and release `remotion_gl` cleanly even on error.
    for gl_mode in ("angle", "egl"):
        adp_gpu = RemotionRendererAdapter(
            runner=_FailFastRunner(),
            default_output_dir=str(tmp_path / f"gpu_{gl_mode}"),
            gl_backend=gl_mode,
            gpu_lock=lock,
        )
        with pytest.raises(RenderError):
            asyncio.run(
                adp_gpu.render_scene(
                    source_code=src,
                    blueprint=bp,
                    script_pack=pack,
                    alignment=align,
                    audio_path=str(audio),
                )
            )
    recorded: tuple[GpuLockEvent, ...] = rec.events
    holders = [item.holder for item in recorded]
    assert holders == ["remotion_gl", "remotion_gl"]

    # Cancel safety: cancelling DefaultSubprocessRunner reaps child before exiting.
    async def _test_cancel() -> None:
        runner = DefaultSubprocessRunner()
        task = asyncio.create_task(
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=tmp_path,
                env={},
                timeout_seconds=10.0,
            )
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_test_cancel())


# Verify concurrent auto GL resolves to lock-free swangle while explicit egl stays honored.
def test_pr54_resolve_remotion_gl_prefers_swangle_under_concurrency() -> None:
    """Confirm `--remotion-gl=auto` selects lock-free `swangle` when concurrency > 1."""
    from src.adapters.remotion_renderer_adapter import resolve_remotion_gl

    assert resolve_remotion_gl("auto", egl_gpu_available=True) == "egl"
    assert (
        resolve_remotion_gl("auto", egl_gpu_available=True, prefer_cpu_for_concurrency=True)
        == "swangle"
    )
    # Explicit GPU override is still honored even when concurrency > 1.
    assert (
        resolve_remotion_gl("egl", egl_gpu_available=True, prefer_cpu_for_concurrency=True) == "egl"
    )
