"""Sandboxed Manim & FFmpeg media renderer adapter (`P2-EC-12`).

Implements `RendererPort` (`src.ports.studio_port`) with pre-execution
`static_guard.validate_manim_source`, traversal-safe per-scene workspaces,
strictly allowlisted scrubbed child environments (`build_scrubbed_env`),
`shell=False` / `timeout <= 60s` subprocess execution, automatic FFmpeg
`tpad=stop_mode=clone` audio-overflow padding, `.srt` muxing, and a single
2x2 contact sheet PNG for Zero-History Gate B visual critique.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from lucidia_manim_kit.layout import srt_from_alignment
from src.adapters.ffmpeg_frame_telemetry import (
    ContactSheetPlan,
    collect_gate_a_telemetry,
    compute_contact_sheet_plan,
    resolve_manim_aspect_args,
    summarize_manim_stderr,
)
from src.adapters.ffmpeg_postprod import (
    AudioPostProdConfig,
    VideoDeliveryConfig,
    build_burn_captions_filter,
    build_loudnorm_filter,
    build_video_encoding_args,
    postprocess_audio,
)
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.studio_port import RenderResult
from src.studio import static_guard
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneArtifact,
    SceneBlueprint,
    VisualStyle,
)

_logger = logging.getLogger(__name__)
# Strictly allowlisted OS environment keys passed to child media processes (`P2-EC-12`).
SAFE_SUBPROCESS_ENV_KEYS: frozenset[str] = frozenset(
    {"PATH", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONPATH"}
)
_MAX_SUBPROCESS_TIMEOUT_SECONDS = 60.0
_MAX_PROMOTION_TIMEOUT_SECONDS = 300.0
_DEFAULT_PROMOTION_TIMEOUT_SECONDS = 180.0
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


# Standard immutable subprocess output container for sandboxed media steps.
@dataclass(frozen=True)
class SubprocessResult:
    """Captured result from a scrubbed `shell=False` subprocess execution."""

    returncode: int
    stdout: str
    stderr: str


# Injectable subprocess seam enabling deterministic hermetic tests without real binaries.
@runtime_checkable
class SubprocessRunner(Protocol):
    """Injectable subprocess seam allowing `< 2s` hermetic tests without real binaries."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Execute one explicit `argv` command without shell interpolation.

        Args:
            argv: Explicit command and arguments sequence.
            cwd: Working directory for the child process.
            env: Allowlisted scrubbed environment mapping.
            timeout_seconds: Bounded execution timeout (`<= 60.0`).
            input_text: Optional UTF-8 stdin payload passed to the process.

        Returns:
            `SubprocessResult` containing exit code and captured output streams.
        """
        ...


# Build strictly allowlisted child environment stripping all host API secrets.
def build_scrubbed_env(extra_pythonpath: str | None = None) -> dict[str, str]:
    """Build a strictly allowlisted child environment stripping all host secrets (`P2-EC-12`).

    Only `PATH`, `TMPDIR`, `TEMP`, `TMP`, `LANG`, `LC_ALL`, and `PYTHONPATH` are
    copied from `os.environ`. API keys and tokens (`GEMINI_API_KEY`,
    `GOOGLE_API_KEY`, `OPENAI_API_KEY`, `GITHUB_TOKEN`, etc.) are never forwarded.

    Args:
        extra_pythonpath: Optional extra module root prepended to `PYTHONPATH`.

    Returns:
        Scrubbed `dict[str, str]` safe to pass to child processes.
    """
    # Keep only safe OS variables so credentials never reach child processes.
    scrubbed = {
        key: val for key in SAFE_SUBPROCESS_ENV_KEYS if (val := os.environ.get(key)) is not None
    }
    # Merge optional repository root into scrubbed PYTHONPATH cleanly.
    if extra_pythonpath is not None and extra_pythonpath.strip():
        existing = scrubbed.get("PYTHONPATH", "")
        cleaned_extra = extra_pythonpath.strip()
        scrubbed["PYTHONPATH"] = (
            f"{cleaned_extra}{os.pathsep}{existing}" if existing else cleaned_extra
        )
    return scrubbed


# Enforce non-empty argv, bounded timeout (<= 60s, or <= 300s for manim -qh), and safe env.
def _validate_subprocess_args(
    argv: Sequence[str], env: Mapping[str, str], timeout_seconds: float
) -> tuple[list[str], dict[str, str], float]:
    """Validate explicit `argv`, scrubbed `env`, and bounded timeout before spawn.

    Args:
        argv: Command argument sequence.
        env: Child environment mapping.
        timeout_seconds: Requested timeout in seconds.

    Returns:
        Tuple of `(argv_list, env_dict, float_timeout)`.

    Raises:
        RenderError: If `argv` is invalid, `timeout_seconds` exceeds the command's
            cap (`60s` general, `300s` for `manim -qh`), or `env` contains disallowed keys.
    """
    if isinstance(argv, (str, bytes)) or not argv or any(not str(a) for a in argv):
        raise RenderError("Subprocess argv must be a non-empty sequence of non-blank strings.")
    # Allow extended timeout strictly for final -qh Manim production renders.
    is_manim_qh = "-qh" in argv[1:] and any("manim" in Path(str(a)).name.lower() for a in argv[:3])
    max_timeout = _MAX_PROMOTION_TIMEOUT_SECONDS if is_manim_qh else _MAX_SUBPROCESS_TIMEOUT_SECONDS
    if (
        isinstance(timeout_seconds, bool)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0.0
        or timeout_seconds > max_timeout
    ):
        raise RenderError(
            f"Subprocess timeout must be in (0, {max_timeout}], got {timeout_seconds!r}."
        )
    disallowed = set(env.keys()) - SAFE_SUBPROCESS_ENV_KEYS
    if disallowed:
        raise RenderError(
            f"Unscrubbed environment keys forbidden in subprocess: {sorted(disallowed)}"
        )
    return [str(a) for a in argv], {str(k): str(v) for k, v in env.items()}, float(timeout_seconds)


# Production SubprocessRunner invoking subprocess.run(..., shell=False).
class DefaultSubprocessRunner:
    """Production `SubprocessRunner` invoking `subprocess.run(..., shell=False)`."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Execute `argv` via `subprocess.run(..., shell=False)` off the event loop.

        Args:
            argv: Explicit command argument sequence.
            cwd: Working directory for the child process.
            env: Allowlisted scrubbed environment mapping.
            timeout_seconds: Timeout strictly bounded by `<= 60.0` seconds.
            input_text: Optional UTF-8 stdin text supplied to the child process.

        Returns:
            `SubprocessResult` with exit status and decoded stdout/stderr.

        Raises:
            RenderError: If pre-spawn checks fail, process times out, or OS error occurs.
        """
        cmd, clean_env, timeout = _validate_subprocess_args(argv, env, timeout_seconds)

        # Spawn child process off the event loop with explicit shell=False and timeout.
        def _exec() -> SubprocessResult:
            """Execute the blocking `subprocess.run` call inside a worker thread.

            Returns:
                Captured `SubprocessResult` from the completed process.
            """
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                env=clean_env,
                input=input_text,
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return SubprocessResult(proc.returncode, proc.stdout, proc.stderr)

        try:
            return await asyncio.to_thread(_exec)
        except (subprocess.TimeoutExpired, OSError) as err:
            _logger.warning("Subprocess %s failed: %s", cmd[0], err)
            raise RenderError(f"Subprocess {cmd[0]!r} failed: {err}") from err


# Atomic UTF-8 writer verifying containment inside the per-scene workspace root.
def _atomic_write_text(path: Path, root: Path, content: str) -> Path:
    """Atomically write UTF-8 text inside `root`, verifying traversal containment.

    Args:
        path: Target file path inside `root`.
        root: Bounded directory root that `path` must remain inside.
        content: UTF-8 string content to write.

    Returns:
        Resolved written `Path`.

    Raises:
        RenderError: If `path` escapes `root` or filesystem write fails.
    """
    base = root.resolve()
    target = path.resolve()
    if not target.is_relative_to(base):
        raise RenderError(f"Artifact path {target} escapes working directory {base}.")
    # Write to same-directory temp file and close before os.replace (Windows-safe).
    tmp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=target.parent, prefix=".tmp-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(content)
            tmp.flush()
        os.replace(tmp_name, target)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise RenderError(f"Failed writing artifact {target}: {err}") from err
    return target


# Escape colons, apostrophes, backslashes, and percents for FFmpeg drawtext labels.
def _escape_drawtext_label(label: str) -> str:
    """Escape `drawtext` control characters (`\\`, `:`, `'`, `%`) safely."""
    return label.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")


# Construct FFmpeg argv for either legacy 2x2 uniform sheets or multi-beat Nx2 sheets.
def _build_contact_sheet_cmd(
    *,
    ffmpeg_bin: str,
    final_mp4: Path,
    sheet_png: Path,
    telemetry_gray: Path,
    plan: ContactSheetPlan,
    effective_dur: float,
    luma_w: int,
    luma_h: int,
    include_drawtext: bool,
) -> list[str]:
    """Build FFmpeg args for contact sheet PNG and raw grayscale luma telemetry."""
    if plan.use_uniform_fps:
        sample_fps = round(4.0 / effective_dur, 6)
        return [
            ffmpeg_bin,
            "-y",
            "-i",
            str(final_mp4),
            "-vf",
            f"fps={sample_fps:.6f},scale={plan.tile_scale},"
            f"tile={plan.tile_layout}:padding=8:margin=8:color=0x334155",
            "-frames:v",
            "1",
            str(sheet_png),
            "-vf",
            f"fps={sample_fps:.6f},scale={luma_w}:{luma_h},format=gray",
            "-frames:v",
            "4",
            "-f",
            "rawvideo",
            str(telemetry_gray),
        ]

    # Select one frame at each beat midpoint timestamp using non-repeating edge triggers.
    select_terms = [
        f"(isnan(prev_t)+lt(prev_t,{ts:.3f}))*gte(t,{ts:.3f})" for ts in plan.sample_times
    ]
    select_vf = f"select='{'+'.join(select_terms)}'"
    sheet_chain: list[str] = [select_vf, f"scale={plan.tile_scale}"]
    if include_drawtext:
        for idx, label in enumerate(plan.beat_labels):
            escaped = _escape_drawtext_label(label)
            sheet_chain.append(
                f"drawtext=text='{escaped}':enable='eq(n,{idx})'"
                ":fontcolor=white:fontsize=11:box=1:boxcolor=black@0.72:boxborderw=2:x=4:y=2"
            )
    sheet_chain.append(f"tile={plan.tile_layout}:padding=8:margin=8:color=0x334155")
    frame_count = str(len(plan.sample_times))
    return [
        ffmpeg_bin,
        "-y",
        "-i",
        str(final_mp4),
        "-vf",
        ",".join(sheet_chain),
        "-vsync",
        "vfr",
        "-frames:v",
        "1",
        str(sheet_png),
        "-vf",
        f"{select_vf},scale={luma_w}:{luma_h},format=gray",
        "-vsync",
        "vfr",
        "-frames:v",
        frame_count,
        "-f",
        "rawvideo",
        str(telemetry_gray),
    ]


# Resolve primary Scene class name via AST without executing untrusted source.
def _extract_scene_class_name(source_code: str) -> str:
    """Extract the primary Manim `Scene` subclass name from validated Python AST.

    Args:
        source_code: Statically validated Manim Python scene script.

    Returns:
        First class name defined in `source_code`, defaulting to `"GeneratedScene"`.
    """
    tree = ast.parse(source_code)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            return node.name
    return "GeneratedScene"


# Sandboxed Manim + FFmpeg RendererPort implementation (`P2-EC-12`).
class ManimRendererAdapter:
    """Concrete sandboxed `RendererPort` adapter for `VisualStyle.MANIM_TECHNICAL`."""

    def __init__(
        self,
        *,
        runner: SubprocessRunner | None = None,
        default_output_dir: str = "data/studio/renders",
        preview_quality: bool = True,
        preview_flag: Literal["-ql", "-qm"] = "-ql",
        timeout_seconds: float = 60.0,
        promotion_timeout_seconds: float = _DEFAULT_PROMOTION_TIMEOUT_SECONDS,
        manim_bin: str = "manim",
        ffprobe_bin: str = "ffprobe",
        ffmpeg_bin: str = "ffmpeg",
        repo_root: Path | None = None,
        postprod_config: AudioPostProdConfig | None = None,
        delivery_config: VideoDeliveryConfig | None = None,
    ) -> None:
        """Initialize the sandboxed Manim + FFmpeg renderer adapter.

        Args:
            runner: Optional injectable `SubprocessRunner` for hermetic testing.
            default_output_dir: Fallback root directory when `output_dir` is omitted.
            preview_quality: When True, render preview (`preview_flag`); else `-qh` (`1080p`).
            preview_flag: Preview quality flag (`"-ql"` for 480p15 or `"-qm"` for 720p30).
            timeout_seconds: Per-subprocess timeout cap for `-ql`/`ffprobe`/`ffmpeg` (`<= 60.0`).
            promotion_timeout_seconds: Timeout cap used solely for final `-qh` Manim renders
                (`(0.0, 300.0]`, default `180.0`).
            manim_bin: Executable name/path for Manim CE.
            ffprobe_bin: Executable name/path for FFprobe.
            ffmpeg_bin: Executable name/path for FFmpeg.
            repo_root: Optional repository root added to scrubbed `PYTHONPATH`.
            postprod_config: Optional FFmpeg audio post-production configuration.
            delivery_config: Optional FFmpeg burned-in captions and mobile encoding settings.

        Raises:
            RenderError: If `preview_flag` is invalid, `timeout_seconds` is outside `(0.0, 60.0]`,
                or `promotion_timeout_seconds` is outside `(0.0, 300.0]`.
        """
        if preview_flag not in {"-ql", "-qm"}:
            raise RenderError(f"preview_flag must be '-ql' or '-qm', got {preview_flag!r}.")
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
                f"promotion_timeout_seconds must be in (0, 300], got {promotion_timeout_seconds!r}."
            )
        self._runner: SubprocessRunner = runner or DefaultSubprocessRunner()
        self._default_output_dir = default_output_dir
        self._preview_quality = preview_quality
        self._preview_flag: Literal["-ql", "-qm"] = preview_flag
        self._timeout_seconds = float(timeout_seconds)
        self._promotion_timeout_seconds = float(promotion_timeout_seconds)
        self._manim_bin = manim_bin
        self._ffprobe_bin = ffprobe_bin
        self._ffmpeg_bin = ffmpeg_bin
        self._repo_root = repo_root or Path(__file__).resolve().parents[2]
        self._postprod_config = postprod_config or AudioPostProdConfig()
        self._delivery_config = delivery_config or VideoDeliveryConfig()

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
        """Validate, render, probe, `tpad`-mux, and contact-sheet a Manim scene (`P2-EC-12`).

        Args:
            source_code: Candidate Manim Python scene script.
            blueprint: Storyboard blueprint matching `source_code`.
            script_pack: Locale bundle supplying strings and typography metadata.
            alignment: Monotonic `AlignmentTrack` synchronized with `audio_path`.
            audio_path: Path to the synthesized narration audio file.
            output_dir: Optional bounded root directory for scene artifacts.
            preview_quality: Optional per-call quality override (`True` `-ql`, `False` `-qh`).

        Returns:
            `RenderResult` containing `SceneArtifact`, sampled Gate A `FrameTelemetry`
            snapshots, and effective `scene_duration_seconds`.

        Raises:
            StaticGuardError: If `source_code` fails AST sandbox verification.
            RenderError: If style is non-Manim, slugs escape bounds, or any
                scrubbed subprocess (`manim`, `ffprobe`, `ffmpeg`) fails.
        """
        if blueprint.visual_style != VisualStyle.MANIM_TECHNICAL:
            raise RenderError(
                f"ManimRendererAdapter supports MANIM_TECHNICAL only, got {blueprint.visual_style}."
            )
        # Run AST static guard fail-closed BEFORE writing files or spawning subprocesses.
        static_guard.validate_manim_source(source_code)
        # Reject invalid or unsafe scene identifiers before touching the filesystem.
        if not audio_path.strip():
            raise RenderError("audio_path must not be blank.")
        if _SAFE_SLUG_RE.fullmatch(blueprint.scene_id) is None or ".." in blueprint.scene_id:
            raise RenderError(f"Unsafe scene_id for render workspace: {blueprint.scene_id!r}")

        # Resolve per-scene working directory and verify containment inside root_dir.
        locale = validate_bcp47_locale(script_pack.locale)
        root_dir = Path((output_dir or self._default_output_dir).strip()).resolve()
        work_dir = (root_dir / blueprint.scene_id / locale).resolve()
        if not work_dir.is_relative_to(root_dir):
            raise RenderError(f"Render workspace {work_dir} escapes root {root_dir}.")

        # Persist scene script, externalized locale JSON, alignment, and SRT captions safely.
        scene_py = _atomic_write_text(work_dir / "scene.py", work_dir, source_code)
        _atomic_write_text(
            work_dir / "locales" / f"{locale}.json",
            work_dir,
            json.dumps({"locale": locale, "strings": script_pack.strings}, ensure_ascii=False),
        )
        _atomic_write_text(work_dir / "alignment.json", work_dir, alignment.model_dump_json())
        # Use tighter Shorts caption cues on 9:16 portrait renders.
        is_portrait = blueprint.aspect_profile == AspectProfile.PORTRAIT_9X16
        srt_text = (
            srt_from_alignment(alignment, words_per_cue=4, max_chars_per_cue=28)
            if is_portrait
            else srt_from_alignment(alignment)
        )
        srt_path = _atomic_write_text(work_dir / "captions.srt", work_dir, srt_text)

        env = build_scrubbed_env(str(self._repo_root))
        scene_cls = _extract_scene_class_name(source_code)
        media_dir = work_dir / "media"
        # Resolve per-call preview (-ql/-qm) vs -qh production quality and aspect geometry.
        use_preview = self._preview_quality if preview_quality is None else preview_quality
        quality_flag = self._preview_flag if use_preview else "-qh"
        res_flags, quality_sub, _, (luma_w, luma_h) = resolve_manim_aspect_args(
            blueprint.aspect_profile,
            preview_quality=use_preview,
            preview_flag=self._preview_flag,
        )

        # 1. Write portrait manim.cfg (4.5 x 8.0) so Manim matches CanvasLayout, then render.
        manim_cfg = work_dir / "manim.cfg"
        if is_portrait:
            _atomic_write_text(
                manim_cfg,
                work_dir,
                "[CLI]\nframe_width = 4.5\nframe_height = 8.0\n",
            )
        else:
            manim_cfg.unlink(missing_ok=True)
        manim_timeout = self._timeout_seconds if use_preview else self._promotion_timeout_seconds
        (work_dir / "mobject_telemetry.json").unlink(missing_ok=True)
        manim_res = await self._runner.run(
            [
                self._manim_bin,
                quality_flag,
                *res_flags,
                "--media_dir",
                str(media_dir),
                str(scene_py),
                scene_cls,
            ],
            cwd=work_dir,
            env=env,
            timeout_seconds=manim_timeout,
        )
        if manim_res.returncode != 0:
            detail = summarize_manim_stderr(manim_res.stderr or manim_res.stdout)
            raise RenderError(f"Manim render failed (rc={manim_res.returncode}): {detail}")
        # Select quality-specific MP4 first so -ql and -qh artifacts never collide.
        expected_mp4 = media_dir / "videos" / "scene" / quality_sub / f"{scene_cls}.mp4"
        quality_dir = expected_mp4.parent
        # Prefer exact quality-subdir MP4, falling back to non-partial MP4s cleanly.
        if expected_mp4.is_file():
            raw_mp4 = expected_mp4
        elif quality_dir.exists():
            q_mp4s = sorted(
                p for p in quality_dir.rglob("*.mp4") if "partial_movie_files" not in p.parts
            )
            raw_mp4 = q_mp4s[0] if q_mp4s else expected_mp4
        else:
            found_mp4 = (
                sorted(p for p in media_dir.rglob("*.mp4") if "partial_movie_files" not in p.parts)
                if media_dir.exists()
                else []
            )
            raw_mp4 = found_mp4[0] if found_mp4 else expected_mp4

        # 2. Probe rendered video duration via ffprobe.
        probe_res = await self._runner.run(
            [
                self._ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(raw_mp4),
            ],
            cwd=work_dir,
            env=env,
            timeout_seconds=self._timeout_seconds,
        )
        if probe_res.returncode != 0:
            raise RenderError(f"ffprobe failed (rc={probe_res.returncode}): {probe_res.stderr}")
        try:
            video_dur = float(probe_res.stdout.strip())
        except ValueError as err:
            raise RenderError(f"Invalid ffprobe duration output: {probe_res.stdout!r}") from err
        if not math.isfinite(video_dur) or video_dur <= 0.0:
            raise RenderError(f"ffprobe duration must be finite and > 0.0, got {video_dur!r}.")

        # 3. Run optional BGM/SFX post-prod, then mux video + audio (with loudnorm) + .srt.
        needs_mix = self._postprod_config.bgm_path is not None or bool(
            self._postprod_config.sfx_events
        )
        # Run dedicated BGM/SFX mix pass when configured; otherwise apply inline loudnorm.
        if needs_mix:
            postprod_wav = work_dir / f"{blueprint.scene_id}_{locale}_postprod.wav"
            mux_audio_path = str(
                await postprocess_audio(
                    audio_path.strip(),
                    postprod_wav,
                    work_dir=work_dir,
                    config=self._postprod_config,
                    runner=self._runner,
                    env=env,
                    timeout_seconds=self._timeout_seconds,
                    ffmpeg_bin=self._ffmpeg_bin,
                )
            )
        else:
            mux_audio_path = audio_path.strip()

        final_mp4 = work_dir / f"{blueprint.scene_id}_{locale}.mp4"
        mux_cmd: list[str] = [self._ffmpeg_bin, "-y", "-i", str(raw_mp4), "-i", mux_audio_path]
        if srt_text.strip():
            mux_cmd.extend(["-i", str(srt_path)])
        target_dur = float(alignment.total_duration_seconds)
        pad_delta = round(target_dur - video_dur, 6)
        fitted_overshoot = False
        vf_filters: list[str] = []
        # Extend final frame via tpad clone if audio overflows; setpts-fit moderate video overshoot.
        if pad_delta > 1e-6:
            vf_filters.append(f"tpad=stop_mode=clone:stop_duration={pad_delta:.6f}")
        elif pad_delta < -1e-6 and video_dur <= target_dur * 2.0:
            pts_factor = round(target_dur / video_dur, 6)
            vf_filters.append(f"setpts={pts_factor:.6f}*PTS")
            fitted_overshoot = True
        # Optionally burn high-contrast SRT captions after timing pad/scale adjustments.
        if self._delivery_config.burn_captions and srt_text.strip():
            vf_filters.append(
                build_burn_captions_filter(
                    srt_path,
                    aspect_profile=blueprint.aspect_profile,
                    font_family=script_pack.font_family,
                    work_dir=work_dir,
                )
            )
        if vf_filters:
            mux_cmd.extend(["-vf", ",".join(vf_filters)])
        # Apply EBU R128 loudness normalization inline when no BGM/SFX mix ran.
        if not needs_mix:
            mux_cmd.extend(["-af", build_loudnorm_filter(self._postprod_config)])
        mux_cmd.extend(build_video_encoding_args(self._delivery_config))
        if srt_text.strip():
            mux_cmd.extend(["-c:s", "mov_text"])
        mux_cmd.append(str(final_mp4))
        mux_res = await self._runner.run(
            mux_cmd, cwd=work_dir, env=env, timeout_seconds=self._timeout_seconds
        )
        if mux_res.returncode != 0:
            raise RenderError(f"ffmpeg mux failed (rc={mux_res.returncode}): {mux_res.stderr}")

        # 4. Generate 2x2 or multi-beat Nx2 contact sheet PNG + grayscale frames for Gate A.
        effective_dur = round(target_dur if fitted_overshoot else max(video_dur, target_dur), 6)
        plan = compute_contact_sheet_plan(alignment, effective_dur, blueprint.aspect_profile)
        sheet_png = work_dir / f"{blueprint.scene_id}_{locale}_sheet.png"
        telemetry_gray = work_dir / "telemetry.gray"
        telemetry_gray.unlink(missing_ok=True)
        sheet_cmd = _build_contact_sheet_cmd(
            ffmpeg_bin=self._ffmpeg_bin,
            final_mp4=final_mp4,
            sheet_png=sheet_png,
            telemetry_gray=telemetry_gray,
            plan=plan,
            effective_dur=effective_dur,
            luma_w=luma_w,
            luma_h=luma_h,
            include_drawtext=True,
        )
        sheet_res = await self._runner.run(
            sheet_cmd, cwd=work_dir, env=env, timeout_seconds=self._timeout_seconds
        )
        # Retry cleanly without drawtext if FFmpeg was compiled without libfreetype.
        if (
            sheet_res.returncode != 0
            and not plan.use_uniform_fps
            and "drawtext" in (sheet_res.stderr or "").lower()
        ):
            _logger.warning(
                "FFmpeg drawtext unavailable (%s); retrying %s contact sheet without labels.",
                (sheet_res.stderr or "").strip()[:160],
                plan.tile_layout,
            )
            telemetry_gray.unlink(missing_ok=True)
            sheet_cmd = _build_contact_sheet_cmd(
                ffmpeg_bin=self._ffmpeg_bin,
                final_mp4=final_mp4,
                sheet_png=sheet_png,
                telemetry_gray=telemetry_gray,
                plan=plan,
                effective_dur=effective_dur,
                luma_w=luma_w,
                luma_h=luma_h,
                include_drawtext=False,
            )
            sheet_res = await self._runner.run(
                sheet_cmd, cwd=work_dir, env=env, timeout_seconds=self._timeout_seconds
            )
        if sheet_res.returncode != 0:
            telemetry_gray.unlink(missing_ok=True)
            raise RenderError(
                f"ffmpeg sheet failed (rc={sheet_res.returncode}): {sheet_res.stderr}"
            )

        # Merge FFmpeg luma/freeze hashes with timestamp-aligned Manim mobject boxes.
        frames = collect_gate_a_telemetry(
            work_dir=work_dir,
            scene_id=blueprint.scene_id,
            locale=locale,
            luma_w=luma_w,
            luma_h=luma_h,
            duration_seconds=float(effective_dur),
            sample_times=None if plan.use_uniform_fps else plan.sample_times,
        )

        # Build final SceneArtifact descriptor for downstream Gate B and storage.
        artifact = SceneArtifact(
            scene_id=blueprint.scene_id,
            locale=locale,
            visual_style=blueprint.visual_style,
            source_code=source_code,
            preview_path=str(raw_mp4),
            contact_sheet_path=str(sheet_png),
            final_mp4_path=str(final_mp4),
        )
        return RenderResult(
            artifact=artifact,
            frame_telemetry=frames,
            scene_duration_seconds=float(effective_dur),
            raw_duration_seconds=float(video_dur),
        )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "SAFE_SUBPROCESS_ENV_KEYS",
    "DefaultSubprocessRunner",
    "ManimRendererAdapter",
    "SubprocessResult",
    "SubprocessRunner",
    "build_scrubbed_env",
]
