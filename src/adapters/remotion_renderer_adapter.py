"""Sandboxed Remotion & FFmpeg media renderer adapter (`VisualStyle.REMOTION_MOTION`).

Implements `RendererPort` (`src.ports.studio_port`) for clean-room Remotion
TSX motion-graphics scenes with pre-execution `static_guard.validate_scene_source`,
isolated per-scene staging (never mutating `lucidia_remotion_kit/src/`), scrubbed
`shell=False` execution preferring the local `remotion` binary and defaulting to
`--gl=swangle`, Ubuntu 24.04 Chromium shared-library diagnostics, and shared FFmpeg
finalization via `src.adapters.ffmpeg_media_finalizer`.
"""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
from collections.abc import Mapping
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from lucidia_manim_kit.layout import srt_from_alignment
from src.adapters.agents.remotion_coder.motion_audit import extract_motion_audit
from src.adapters.ffmpeg_media_finalizer import (
    atomic_write_text,
    finalize_rendered_media,
    probe_wav_duration_seconds,
)
from src.adapters.ffmpeg_postprod import AudioPostProdConfig, VideoDeliveryConfig
from src.adapters.gpu_resource_lock import GpuResourceLock
from src.adapters.manim_renderer_adapter import (
    DefaultSubprocessRunner,
    ManimRendererAdapter,
    SubprocessRunner,
    build_scrubbed_env,
)
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.studio_port import RenderResult
from src.studio import static_guard
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import AlignmentTrack, AspectProfile, SceneBlueprint, VisualStyle

_logger = logging.getLogger(__name__)
_MAX_SUBPROCESS_TIMEOUT_SECONDS = 60.0
_MAX_PROMOTION_TIMEOUT_SECONDS = 600.0
_DEFAULT_PROMOTION_TIMEOUT_SECONDS = 480.0
# GPU-backed Chromium GL backends requiring cross-process VRAM serialization.
_GPU_GL_BACKENDS: frozenset[str] = frozenset({"angle", "angle-egl", "egl", "vulkan"})
_ALLOWED_GL_BACKENDS: frozenset[str] = frozenset(
    {"", "angle", "angle-egl", "egl", "swangle", "swiftshader", "vulkan"}
)


# Resolve `--remotion-gl auto` to hardware `egl` on Linux NVIDIA GPUs, else `swangle`.
def resolve_remotion_gl(
    requested: str | None,
    *,
    egl_gpu_available: bool | None = None,
    prefer_cpu_for_concurrency: bool = False,
) -> str:
    """Normalize `--remotion-gl` CLI value into a concrete Remotion GL backend.

    Args:
        requested: Raw CLI value (`"auto"`, blank, or an explicit Remotion GL backend).
        egl_gpu_available: Optional bool override for hermetic testing (probes NVIDIA
            device node and GLVND EGL vendor directory when `None`).

    Returns:
        Concrete Remotion `--gl` backend string (e.g. `"egl"` or `"swangle"`).

    Raises:
        RenderError: If an explicit backend token is not in `_ALLOWED_GL_BACKENDS`.
    """
    cleaned = str(requested or "").strip().lower()
    if not cleaned or cleaned == "auto":
        # Prefer lock-free CPU swangle when concurrent workers share the GPU mutex.
        if prefer_cpu_for_concurrency:
            _logger.info(
                "Remotion --remotion-gl=auto resolved to swangle (lock-free concurrent overlap)"
            )
            return "swangle"
        gpu_ok = (
            egl_gpu_available
            if egl_gpu_available is not None
            else (Path("/dev/nvidia0").exists() and Path("/usr/share/glvnd/egl_vendor.d").is_dir())
        )
        resolved = "egl" if gpu_ok else "swangle"
        _logger.info("Remotion --remotion-gl=auto resolved to %s", resolved)
        return resolved
    if cleaned not in _ALLOWED_GL_BACKENDS:
        valid = sorted(b for b in _ALLOWED_GL_BACKENDS if b)
        raise RenderError(
            f"Unsupported --remotion-gl value {requested!r}; expected auto or one of {valid}."
        )
    return cleaned


_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Markers identifying missing Chromium ATK/X11 shared libraries on Ubuntu 24.04.
_CHROMIUM_LIB_MARKERS = (
    "libatk",
    "libatspi",
    "libxcomposite",
    "libxdamage",
    "cannot open shared object file",
    "chrome-headless-shell",
)
_UBUNTU_CHROMIUM_HINT = (
    "Hint (Colab/Ubuntu 24.04): install missing Chromium libraries via "
    "`apt-get install -y libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0 "
    "libxcomposite1 libxdamage1 libgbm1 libnss3 libxfixes3 libxrandr2 fonts-noto-core` "
    "and run `npx remotion browser ensure` inside `lucidia_remotion_kit/`."
)
# Minimal fallback entry stubs when staging against an isolated test kit directory.
_FALLBACK_INDEX_TS = (
    "import { registerRoot } from 'remotion';\n"
    "import { LucidiaRoot } from './Root';\n"
    "registerRoot(LucidiaRoot);\n"
)
_FALLBACK_ROOT_TSX = (
    "import React from 'react';\n"
    "import { Composition } from 'remotion';\n"
    "import { GeneratedScene } from './GeneratedScene';\n"
    "export const LucidiaRoot: React.FC = () => (\n"
    "  <Composition id='LucidiaScene' component={GeneratedScene as unknown as "
    "React.FC<Record<string, unknown>>} fps={60} width={1920} height={1080} "
    "durationInFrames={480} />\n"
    ");\n"
)


# Compact Remotion stderr and attach actionable Ubuntu 24.04 Chromium library hints.
def _summarize_remotion_stderr(stderr: str) -> str:
    """Compact Remotion/Chromium stderr tail and append missing-library remediation.

    Args:
        stderr: Raw decoded stderr (or stdout fallback) from `npx remotion render`.

    Returns:
        Compact single-line diagnostic summary with optional apt install hint.
    """
    cleaned = _ANSI_ESCAPE_RE.sub("", stderr or "").strip()
    # Keep non-stack diagnostic lines so TypeError/ReferenceError headlines never truncate.
    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    non_stack = [ln for ln in raw_lines if not (ln.startswith("at ") and "bundle.js" in ln)]
    lines = non_stack if non_stack else raw_lines
    tail = " | ".join(lines[-8:])[:600] if lines else "no stderr output"
    low = cleaned.lower()
    # Append Ubuntu 24.04 Chromium library install hint when dlopen errors appear.
    if any(marker in low for marker in _CHROMIUM_LIB_MARKERS):
        return f"{tail} — {_UBUNTU_CHROMIUM_HINT}"
    return tail


# Stage isolated Remotion entrypoint inside `work_dir` without mutating `kit_dir/src/`.
def _stage_remotion_workspace(work_dir: Path, kit_dir: Path, source_code: str) -> Path:
    """Stage `GeneratedScene.tsx`, entry files, and `kit` link strictly inside `work_dir`.

    Args:
        work_dir: Contained per-scene workspace directory.
        kit_dir: Read-only `lucidia_remotion_kit/` package root.
        source_code: Statically verified Remotion TSX scene source.

    Returns:
        Resolved path to `work_dir/remotion_src/index.ts`.

    Raises:
        RenderError: If workspace staging fails due to filesystem errors.
    """
    stage_dir = (work_dir / "remotion_src").resolve()
    if not stage_dir.is_relative_to(work_dir.resolve()):
        raise RenderError(f"Remotion stage dir {stage_dir} escapes workspace {work_dir}.")
    stage_dir.mkdir(parents=True, exist_ok=True)
    # Write candidate scene inside per-run staging dir so shared kit remains pristine.
    atomic_write_text(stage_dir / "GeneratedScene.tsx", stage_dir, source_code)

    # Copy Root.tsx, index.ts, and tsconfig.json from the kit package when present.
    kit_src = kit_dir / "src"
    root_src = kit_src / "Root.tsx"
    idx_src = kit_src / "index.ts"
    tsconfig_src = kit_dir / "tsconfig.json"
    try:
        root_text = root_src.read_text(encoding="utf-8") if root_src.is_file() else None
        idx_text = idx_src.read_text(encoding="utf-8") if idx_src.is_file() else None
        tsconfig_text = tsconfig_src.read_text(encoding="utf-8") if tsconfig_src.is_file() else None
    except OSError as err:
        raise RenderError(f"Failed reading Remotion kit entry files from {kit_src}: {err}") from err
    atomic_write_text(stage_dir / "Root.tsx", stage_dir, root_text or _FALLBACK_ROOT_TSX)
    entry_ts = atomic_write_text(stage_dir / "index.ts", stage_dir, idx_text or _FALLBACK_INDEX_TS)
    if tsconfig_text is not None:
        atomic_write_text(stage_dir / "tsconfig.json", stage_dir, tsconfig_text)

    # Symlink (or copy fallback) `kit_dir/src/kit` -> `stage_dir/kit` when present.
    kit_components = kit_src / "kit"
    kit_link = stage_dir / "kit"
    if kit_components.is_dir():
        if kit_link.is_symlink():
            kit_link.unlink()
        elif kit_link.is_dir():
            shutil.rmtree(kit_link)
        # Prefer symlink for zero-copy kit access; fall back to copytree on Windows/restrictive FS.
        try:
            kit_link.symlink_to(kit_components.resolve(), target_is_directory=True)
        except OSError:
            try:
                shutil.copytree(kit_components, kit_link)
            except OSError as err:
                raise RenderError(f"Failed staging Remotion kit components: {err}") from err
    return entry_ts


# Sandboxed Remotion + FFmpeg RendererPort implementation (`VisualStyle.REMOTION_MOTION`).
class RemotionRendererAdapter:
    """Concrete sandboxed `RendererPort` adapter for `VisualStyle.REMOTION_MOTION`."""

    def __init__(
        self,
        *,
        runner: SubprocessRunner | None = None,
        default_output_dir: str = "data/studio/renders",
        preview_quality: bool = True,
        timeout_seconds: float = 60.0,
        promotion_timeout_seconds: float = _DEFAULT_PROMOTION_TIMEOUT_SECONDS,
        npx_bin: str = "npx",
        ffprobe_bin: str = "ffprobe",
        ffmpeg_bin: str = "ffmpeg",
        kit_dir: Path | None = None,
        gl_backend: str = "swangle",
        palette: str = "editorial_light",
        postprod_config: AudioPostProdConfig | None = None,
        delivery_config: VideoDeliveryConfig | None = None,
        skip_final_master: bool = False,
        episode_progress_range: tuple[float, float] | None = None,
        gpu_lock: GpuResourceLock | None = None,
    ) -> None:
        """Initialize the sandboxed Remotion + FFmpeg renderer adapter.

        Args:
            runner: Optional injectable `SubprocessRunner` for hermetic testing.
            default_output_dir: Fallback root directory when `output_dir` is omitted.
            preview_quality: When True, render preview (`fps=15`, `--scale=0.5`); else `fps=60`.
            timeout_seconds: Timeout cap for preview renders and FFmpeg/FFprobe (`(0, 60]`).
            promotion_timeout_seconds: Timeout cap for final `1080p60` Remotion renders
                (`(0, 600]`).
            npx_bin: Executable name/path for `npx`.
            ffprobe_bin: Executable name/path for FFprobe.
            ffmpeg_bin: Executable name/path for FFmpeg.
            kit_dir: Optional path to `lucidia_remotion_kit/` (defaults to repo root sibling).
            gl_backend: Remotion `--gl` backend (`"swangle"` default for headless Linux).
            palette: Default palette identifier passed via `input_props.json`.
            postprod_config: Optional FFmpeg audio post-production configuration.
            delivery_config: Optional FFmpeg H.264 encoding and burned-in caption settings.

        Raises:
            RenderError: If `timeout_seconds` or `promotion_timeout_seconds` is invalid.
        """
        # Guard preview and production promotion timeouts separately (<= 60s vs <= 600s).
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or not (0.0 < timeout_seconds <= _MAX_SUBPROCESS_TIMEOUT_SECONDS)
        ):
            raise RenderError(f"timeout_seconds must be in (0, 60], got {timeout_seconds!r}.")
        if (
            isinstance(promotion_timeout_seconds, bool)
            or not math.isfinite(promotion_timeout_seconds)
            or not (0.0 < promotion_timeout_seconds <= _MAX_PROMOTION_TIMEOUT_SECONDS)
        ):
            raise RenderError(
                f"promotion_timeout_seconds must be in (0, 600], got {promotion_timeout_seconds!r}."
            )
        # Reject unrecognized `--gl` backend names before saving configuration.
        cleaned_gl = gl_backend.strip()
        if cleaned_gl not in _ALLOWED_GL_BACKENDS:
            raise RenderError(
                f"Unsupported gl_backend {gl_backend!r}; expected one of "
                f"{sorted(_ALLOWED_GL_BACKENDS)}."
            )
        self._runner: SubprocessRunner = runner or DefaultSubprocessRunner()
        self._gpu_lock = gpu_lock
        self._default_output_dir = default_output_dir
        self._preview_quality = preview_quality
        self._timeout_seconds = float(timeout_seconds)
        self._promotion_timeout_seconds = float(promotion_timeout_seconds)
        self._npx_bin = npx_bin
        self._ffprobe_bin = ffprobe_bin
        self._ffmpeg_bin = ffmpeg_bin
        self._kit_dir = kit_dir or (Path(__file__).resolve().parents[2] / "lucidia_remotion_kit")
        self._gl_backend = cleaned_gl
        self._palette = palette.strip() or "editorial_light"
        self._postprod_config = postprod_config or AudioPostProdConfig()
        self._delivery_config = delivery_config or VideoDeliveryConfig()
        self._skip_final_master = bool(skip_final_master)
        # Validate optional episode-wide [start, end] progress bar range strictly inside [0, 1].
        self._episode_progress_range: tuple[float, float] | None = None
        if episode_progress_range is not None:
            lo, hi = episode_progress_range
            if (
                isinstance(lo, bool)
                or isinstance(hi, bool)
                or not (math.isfinite(lo) and math.isfinite(hi))
                or not (0.0 <= float(lo) < float(hi) <= 1.0)
            ):
                raise RenderError(
                    "episode_progress_range must satisfy 0 <= start < end <= 1, "
                    f"got {episode_progress_range!r}."
                )
            self._episode_progress_range = (round(float(lo), 6), round(float(hi), 6))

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
        media_assets: Mapping[str, Mapping[str, Any]] | None = None,
        public_dir: Path | None = None,
        postprod_config_override: AudioPostProdConfig | None = None,
    ) -> RenderResult:
        """Validate, render via Remotion CLI, and finalize via shared FFmpeg pipeline.

        Args:
            source_code: Candidate Remotion TSX scene script.
            blueprint: Storyboard blueprint matching `source_code`.
            script_pack: Locale bundle supplying strings and typography metadata.
            alignment: Monotonic `AlignmentTrack` synchronized with `audio_path`.
            audio_path: Path to the synthesized narration audio file.
            output_dir: Optional bounded root directory for scene artifacts.
            preview_quality: Optional override (`True` preview `15fps`/`--scale=0.5`, else `60fps`).
            media_assets: Optional per-beat Track B asset manifest injected via `input_props.json`.
            public_dir: Optional Remotion `--public-dir` directory strictly inside `work_dir`.
            postprod_config_override: Optional per-run audio post-production override.

        Returns:
            `RenderResult` carrying `SceneArtifact`, Gate A telemetry, and durations.

        Raises:
            StaticGuardError: If `source_code` fails JS/TS static security verification.
            RenderError: If style is non-Remotion, paths escape bounds, or subprocesses fail.
        """
        # Reject non-Remotion blueprints before running JS static guards.
        if blueprint.visual_style != VisualStyle.REMOTION_MOTION:
            raise RenderError(
                "RemotionRendererAdapter supports REMOTION_MOTION only, "
                f"got {blueprint.visual_style}."
            )
        # Enforce P2-EC-02 JS/TS guard and Remotion import allowlist BEFORE any disk write.
        static_guard.validate_scene_source(source_code, VisualStyle.REMOTION_MOTION)
        if not audio_path.strip():
            raise RenderError("audio_path must not be blank.")
        if _SAFE_SLUG_RE.fullmatch(blueprint.scene_id) is None or ".." in blueprint.scene_id:
            raise RenderError(f"Unsafe scene_id for render workspace: {blueprint.scene_id!r}")

        # Enforce canonical BCP-47 locale and traversal-safe workspace containment.
        locale = validate_bcp47_locale(script_pack.locale)
        root_dir = Path((output_dir or self._default_output_dir).strip()).resolve()
        work_dir = (root_dir / blueprint.scene_id / locale).resolve()
        if not work_dir.is_relative_to(root_dir):
            raise RenderError(f"Render workspace {work_dir} escapes root {root_dir}.")
        # Validate optional --public-dir containment inside work_dir before staging.
        resolved_pub: Path | None = None
        if public_dir is not None:
            resolved_pub = public_dir.resolve()
            if not resolved_pub.is_relative_to(work_dir):
                raise RenderError(
                    f"Remotion public_dir {resolved_pub} escapes workspace {work_dir}."
                )

        # Render preview at 15fps half-scale and final promoted output at 60fps full-res.
        use_preview = self._preview_quality if preview_quality is None else preview_quality
        fps = 15 if use_preview else 60
        is_portrait = blueprint.aspect_profile == AspectProfile.PORTRAIT_9X16
        luma_size = (90, 160) if is_portrait else (160, 90)

        # Persist TSX source, locale JSON, alignment, captions, and SceneInputProps JSON.
        atomic_write_text(work_dir / "scene.tsx", work_dir, source_code)
        atomic_write_text(
            work_dir / "locales" / f"{locale}.json",
            work_dir,
            json.dumps({"locale": locale, "strings": script_pack.strings}, ensure_ascii=False),
        )
        atomic_write_text(work_dir / "alignment.json", work_dir, alignment.model_dump_json())
        srt_text = (
            srt_from_alignment(alignment, words_per_cue=4, max_chars_per_cue=28)
            if is_portrait
            else srt_from_alignment(alignment)
        )
        srt_path = atomic_write_text(work_dir / "captions.srt", work_dir, srt_text)
        alignment_payload = alignment.model_dump(mode="json")
        # Extend Remotion metadata duration when actual WAV audio exceeds alignment end time.
        wav_dur = probe_wav_duration_seconds(audio_path.strip())
        if wav_dur is not None and wav_dur > float(alignment_payload["total_duration_seconds"]):
            alignment_payload["total_duration_seconds"] = wav_dur
        props_payload: dict[str, Any] = {
            "sceneId": blueprint.scene_id,
            "locale": locale,
            "direction": script_pack.script_direction,
            "fontFamily": script_pack.font_family,
            "codeFontFamily": script_pack.code_font_family,
            "aspectProfile": blueprint.aspect_profile.value,
            "palette": self._palette,
            "attributionFooter": script_pack.cc_by_attribution_footer,
            "strings": dict(script_pack.strings),
            "alignment": alignment_payload,
            "fps": fps,
        }
        # Inject native Track B media asset descriptors only when present.
        if media_assets:
            props_payload["mediaAssets"] = {str(k): dict(v) for k, v in media_assets.items()}
        if self._episode_progress_range is not None:
            props_payload["episodeProgressRange"] = list(self._episode_progress_range)
        props_path = atomic_write_text(
            work_dir / "input_props.json",
            work_dir,
            json.dumps(props_payload, ensure_ascii=False),
        )

        # Unlink stale audit receipts & persist verified PR #49 motion_audit.json atomically.
        (work_dir / "mobject_telemetry.json").unlink(missing_ok=True)
        (work_dir / "motion_audit.json").unlink(missing_ok=True)
        motion_audit = extract_motion_audit(source_code, blueprint=blueprint)
        atomic_write_text(
            work_dir / "motion_audit.json",
            work_dir,
            json.dumps(motion_audit.to_dict(), indent=2, ensure_ascii=False) + "\n",
        )
        # Stage isolated TSX entry files and prefer local Remotion bin (avoiding npx cache/net).
        entry_ts = _stage_remotion_workspace(work_dir, self._kit_dir, source_code)
        raw_mp4 = work_dir / f"{blueprint.scene_id}_{locale}_raw.mp4"
        local_bin = self._kit_dir / "node_modules" / ".bin" / "remotion"
        if self._npx_bin == "npx" and local_bin.is_file():
            base_cmd = [str(local_bin), "render"]
        else:
            base_cmd = [self._npx_bin, "--no-install", "remotion", "render"]
        argv: list[str] = [
            *base_cmd,
            str(entry_ts),
            "LucidiaScene",
            str(raw_mp4),
            f"--props={props_path}",
            "--overwrite",
            "--muted",
        ]
        # Pass --gl=swangle by default so headless Linux renders without a display server.
        if self._gl_backend:
            argv.append(f"--gl={self._gl_backend}")
        if use_preview:
            argv.append("--scale=0.5")
        if resolved_pub is not None and resolved_pub.is_dir():
            argv.append(f"--public-dir={resolved_pub}")

        # Run Remotion inside kit_dir so node_modules resolves deterministically.
        render_cwd = self._kit_dir if self._kit_dir.is_dir() else work_dir
        render_timeout = self._timeout_seconds if use_preview else self._promotion_timeout_seconds
        env = build_scrubbed_env()
        # Acquire GPU lock ONLY for hardware GL backends; CPU swangle/swiftshader run lock-free.
        async with AsyncExitStack() as stack:
            if self._gpu_lock is not None and self._gl_backend in _GPU_GL_BACKENDS:
                await stack.enter_async_context(self._gpu_lock.acquire_async("remotion_gl"))
            render_res = await self._runner.run(
                argv, cwd=render_cwd, env=env, timeout_seconds=render_timeout
            )
        if render_res.returncode != 0:
            detail = _summarize_remotion_stderr(render_res.stderr or render_res.stdout)
            raise RenderError(f"Remotion render failed (rc={render_res.returncode}): {detail}")

        # Identify full-bleed backdrop beat indices so Gate A skips their outer-4% luma box.
        backdrop_beat_ids = {
            str(k)
            for k, v in (media_assets or {}).items()
            if isinstance(v, Mapping) and v.get("mode") == "backdrop"
        }
        if backdrop_beat_ids and alignment.beat_spans:
            backdrop_beat_indices = frozenset(
                idx
                for idx, span in enumerate(alignment.beat_spans)
                if span.beat_id in backdrop_beat_ids
            )
        elif backdrop_beat_ids and blueprint.beats:
            num_beats = len(blueprint.beats)
            backdrop_beat_indices = frozenset(
                idx
                for idx in range(4)
                if blueprint.beats[min(num_beats - 1, (idx * num_beats) // 4)].beat_id
                in backdrop_beat_ids
            )
        else:
            backdrop_beat_indices = frozenset()

        # Share ffprobe, tpad/setpts, loudnorm/BGM, captions, and Gate A sheet finalization.
        return await finalize_rendered_media(
            raw_mp4=raw_mp4,
            work_dir=work_dir,
            source_code=source_code,
            blueprint=blueprint,
            script_pack=script_pack,
            locale=locale,
            alignment=alignment,
            audio_path=audio_path,
            srt_path=srt_path,
            srt_text=srt_text,
            luma_size=luma_size,
            postprod_config=postprod_config_override or self._postprod_config,
            delivery_config=self._delivery_config,
            runner=self._runner,
            env=env,
            timeout_seconds=self._timeout_seconds,
            ffprobe_bin=self._ffprobe_bin,
            ffmpeg_bin=self._ffmpeg_bin,
            backdrop_beat_indices=backdrop_beat_indices,
            skip_final_master=self._skip_final_master,
        )


# Composite RendererPort dispatching each VisualStyle to its concrete sandboxed adapter.
class StyleDispatchRendererAdapter:
    """Route `RendererPort.render_scene` deterministically by `blueprint.visual_style`."""

    def __init__(
        self,
        *,
        manim: ManimRendererAdapter,
        remotion: RemotionRendererAdapter,
    ) -> None:
        """Initialize the composite style-routing renderer adapter.

        Args:
            manim: Concrete `ManimRendererAdapter` for `VisualStyle.MANIM_TECHNICAL`.
            remotion: Concrete `RemotionRendererAdapter` for `VisualStyle.REMOTION_MOTION`.
        """
        self._manim = manim
        self._remotion = remotion

    @property
    def manim(self) -> ManimRendererAdapter:
        """Return the underlying `ManimRendererAdapter` instance."""
        return self._manim

    @property
    def remotion(self) -> RemotionRendererAdapter:
        """Return the underlying `RemotionRendererAdapter` instance."""
        return self._remotion

    @property
    def _preview_flag(self) -> str:
        """Expose Manim's configured preview flag for CLI inspection parity."""
        return self._manim._preview_flag

    @property
    def _postprod_config(self) -> AudioPostProdConfig:
        """Expose shared audio post-production configuration for CLI inspection."""
        return self._manim._postprod_config

    @property
    def _delivery_config(self) -> VideoDeliveryConfig:
        """Expose shared video delivery configuration for CLI inspection."""
        return self._manim._delivery_config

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
        """Dispatch `render_scene` to Manim or Remotion based on `blueprint.visual_style`.

        Args:
            source_code: Validated Python or TSX scene source.
            blueprint: Storyboard blueprint specifying `visual_style`.
            script_pack: Localized strings and typography profile.
            alignment: Synchronized narration alignment track.
            audio_path: Synthesized narration audio file path.
            output_dir: Optional bounded output root directory.
            preview_quality: Optional quality override forwarded to the target renderer.

        Returns:
            `RenderResult` produced by the selected engine adapter.

        Raises:
            RenderError: If `blueprint.visual_style` has no registered concrete renderer.
        """
        # Route strictly by VisualStyle and fail closed for unregistered backends.
        if blueprint.visual_style == VisualStyle.MANIM_TECHNICAL:
            return await self._manim.render_scene(
                source_code,
                blueprint,
                script_pack,
                alignment,
                audio_path,
                output_dir=output_dir,
                preview_quality=preview_quality,
            )
        if blueprint.visual_style == VisualStyle.REMOTION_MOTION:
            return await self._remotion.render_scene(
                source_code,
                blueprint,
                script_pack,
                alignment,
                audio_path,
                output_dir=output_dir,
                preview_quality=preview_quality,
            )
        raise RenderError(f"No renderer registered for VisualStyle {blueprint.visual_style!r}.")


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "RemotionRendererAdapter",
    "StyleDispatchRendererAdapter",
    "resolve_remotion_gl",
]
