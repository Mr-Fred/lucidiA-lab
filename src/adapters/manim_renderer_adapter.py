"""Sandboxed Manim & FFmpeg media renderer adapter (`P2-EC-12`).

Implements `RendererPort` (`src.ports.studio_port`) with pre-execution
`static_guard.validate_manim_source`, traversal-safe per-scene workspaces,
strictly allowlisted scrubbed child environments (`build_scrubbed_env`),
`shell=False` / `timeout <= 60s` subprocess execution, and delegation of
`ffprobe` -> `tpad` -> `loudnorm`/BGM -> `.srt` -> `Nx2` contact-sheet
finalization to `src.adapters.ffmpeg_media_finalizer`.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import math
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from lucidia_manim_kit.layout import srt_from_alignment
from src.adapters._os_compat import popen_isolation_kwargs, terminate_process_group
from src.adapters.ffmpeg_frame_telemetry import resolve_manim_aspect_args, summarize_manim_stderr
from src.adapters.ffmpeg_media_finalizer import (
    atomic_write_text as _atomic_write_text,
)
from src.adapters.ffmpeg_media_finalizer import (
    finalize_rendered_media,
)
from src.adapters.ffmpeg_postprod import AudioPostProdConfig, VideoDeliveryConfig
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.studio_port import RenderResult
from src.studio import static_guard
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import AlignmentTrack, AspectProfile, SceneBlueprint, VisualStyle

_logger = logging.getLogger(__name__)
# Strictly allowlisted OS environment keys passed to child media processes (`P2-EC-12`).
SAFE_SUBPROCESS_ENV_KEYS: frozenset[str] = frozenset(
    {"PATH", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONPATH"}
)
_MAX_SUBPROCESS_TIMEOUT_SECONDS = 60.0
_MAX_PROMOTION_TIMEOUT_SECONDS = 300.0
_MAX_REMOTION_PROMOTION_TIMEOUT_SECONDS = 600.0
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


# Enforce non-empty argv, bounded timeout (<= 60s, or <= 300s for final renders), and safe env.
def _validate_subprocess_args(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout_seconds: float,
    *,
    allowed_env_keys: frozenset[str] = SAFE_SUBPROCESS_ENV_KEYS,
    max_timeout_override: float | None = None,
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
            cap (`60s` general, `300s` for `manim -qh`, `600s` for final Remotion renders),
            or `env` contains disallowed keys.
    """
    if isinstance(argv, (str, bytes)) or not argv or any(not str(a) for a in argv):
        raise RenderError("Subprocess argv must be a non-empty sequence of non-blank strings.")
    # Allow extended timeout strictly for final -qh Manim and full-res Remotion renders.
    is_manim_qh = "-qh" in argv[1:] and any("manim" in Path(str(a)).name.lower() for a in argv[:3])
    is_remotion_final = (
        "render" in argv[1:4]
        and any("remotion" in Path(str(a)).name.lower() for a in argv[:3])
        and not any(str(a).startswith("--scale") for a in argv[1:])
    )
    # Honor explicit bounded timeout overrides (<= 600s) for specialized workers.
    if max_timeout_override is not None:
        if (
            isinstance(max_timeout_override, bool)
            or not math.isfinite(max_timeout_override)
            or not (0.0 < max_timeout_override <= _MAX_REMOTION_PROMOTION_TIMEOUT_SECONDS)
        ):
            raise RenderError(
                f"max_timeout_seconds must be in (0, 600], got {max_timeout_override!r}."
            )
        max_timeout = float(max_timeout_override)
    else:
        max_timeout = (
            _MAX_REMOTION_PROMOTION_TIMEOUT_SECONDS
            if is_remotion_final
            else _MAX_PROMOTION_TIMEOUT_SECONDS
            if is_manim_qh
            else _MAX_SUBPROCESS_TIMEOUT_SECONDS
        )
    # Guard against bool, NaN/inf, and out-of-range timeouts before spawning.
    if (
        isinstance(timeout_seconds, bool)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0.0
        or timeout_seconds > max_timeout
    ):
        raise RenderError(
            f"Subprocess timeout must be in (0, {max_timeout}], got {timeout_seconds!r}."
        )
    # Reject any non-allowlisted environment variable before launching child processes.
    disallowed = set(env.keys()) - allowed_env_keys
    if disallowed:
        raise RenderError(
            f"Unscrubbed environment keys forbidden in subprocess: {sorted(disallowed)}"
        )
    return [str(a) for a in argv], {str(k): str(v) for k, v in env.items()}, float(timeout_seconds)


# Production SubprocessRunner invoking subprocess.run(..., shell=False).
class DefaultSubprocessRunner:
    """Production `SubprocessRunner` invoking `subprocess.run(..., shell=False)`."""

    def __init__(
        self,
        *,
        allowed_env_keys: frozenset[str] = SAFE_SUBPROCESS_ENV_KEYS,
        max_timeout_seconds: float | None = None,
    ) -> None:
        """Configure optional strict env allowlist and bounded timeout override."""
        # Preserve SAFE_SUBPROCESS_ENV_KEYS by default unless explicitly parameterized.
        self._allowed_env_keys = allowed_env_keys
        self._max_timeout_seconds = max_timeout_seconds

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
            timeout_seconds: Timeout strictly bounded by `<= 60.0` (or `<= 300.0` final).
            input_text: Optional UTF-8 stdin text supplied to the child process.

        Returns:
            `SubprocessResult` with exit status and decoded stdout/stderr.

        Raises:
            RenderError: If pre-spawn checks fail, process times out, or OS error occurs.
        """
        cmd, clean_env, timeout = _validate_subprocess_args(
            argv,
            env,
            timeout_seconds,
            allowed_env_keys=self._allowed_env_keys,
            max_timeout_override=self._max_timeout_seconds,
        )

        proc_holder: list[subprocess.Popen[str]] = []
        cancelled = False

        # Spawn child process off the event loop with explicit shell=False and timeout.
        def _exec() -> SubprocessResult:
            """Execute the blocking `subprocess.Popen` call inside a worker thread.

            Returns:
                Captured `SubprocessResult` from the completed process.
            """
            if cancelled:
                return SubprocessResult(-9, "", "cancelled before spawn")
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=clean_env,
                stdin=subprocess.PIPE if input_text is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                text=True,
                **popen_isolation_kwargs(),
            )
            proc_holder.append(proc)
            if cancelled:
                terminate_process_group(proc)
            try:
                stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
            except subprocess.TimeoutExpired:
                # Reap entire child process group so grandchild browsers never leak CPU/RAM.
                terminate_process_group(proc)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.communicate(timeout=2.0)
                raise
            return SubprocessResult(proc.returncode, stdout, stderr)

        task = asyncio.create_task(asyncio.to_thread(_exec))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Reap child process group before returning so GPU locks never release early.
            cancelled = True
            if proc_holder:
                terminate_process_group(proc_holder[0])
            # Wait up to 5s for killed process group to exit so VRAM lock never leaks.
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except Exception as reap_err:
                _logger.error("Subprocess %s reap incomplete after cancel: %s", cmd[0], reap_err)
            raise
        except (subprocess.TimeoutExpired, OSError) as err:
            _logger.warning("Subprocess %s failed: %s", cmd[0], err)
            raise RenderError(f"Subprocess {cmd[0]!r} failed: {err}") from err


# Prefer active virtualenv sibling binary for bare executable names (e.g. `.venv/bin/manim`).
def _resolve_venv_bin(executable: str) -> str:
    """Resolve a bare executable name against `Path(sys.executable).parent` when present.

    Args:
        executable: Configured binary name or explicit path (e.g. `"manim"`).

    Returns:
        Full path to the active interpreter's sibling binary if present, else `executable`.
    """
    if os.sep not in executable and (os.altsep is None or os.altsep not in executable):
        bin_dir = Path(sys.executable).parent
        sibling = bin_dir / executable
        if sibling.is_file():
            return str(sibling)
        # On Windows virtualenvs, console scripts live in Scripts/<name>.exe.
        if sys.platform == "win32" and not Path(executable).suffix:
            sibling_exe = bin_dir / f"{executable}.exe"
            if sibling_exe.is_file():
                return str(sibling_exe)
    return executable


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
        skip_final_master: bool = False,
        episode_progress_range: tuple[float, float] | None = None,
        palette: Literal["editorial_light", "studio_dark"] = "editorial_light",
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
        # Reject unsupported palettes, preview flags, or invalid timeout ranges fail-closed.
        if palette not in {"editorial_light", "studio_dark"}:
            raise RenderError(
                f"Unsupported Manim palette {palette!r}; "
                "expected 'editorial_light' or 'studio_dark'."
            )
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
        self._skip_final_master = bool(skip_final_master)
        self._palette: Literal["editorial_light", "studio_dark"] = palette
        self._episode_progress_range: tuple[float, float] | None = None
        if episode_progress_range is not None:
            a, b = episode_progress_range
            if (
                any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (a, b))
                or not (math.isfinite(float(a)) and math.isfinite(float(b)))
                or not (0.0 <= float(a) < float(b) <= 1.0)
            ):
                raise RenderError(
                    "episode_progress_range must satisfy 0.0 <= start < end <= 1.0, "
                    f"got {episode_progress_range!r}."
                )
            self._episode_progress_range = (round(float(a), 6), round(float(b), 6))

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
        postprod_config_override: AudioPostProdConfig | None = None,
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
        # Fail closed on non-Manim blueprints before running AST validation.
        if blueprint.visual_style != VisualStyle.MANIM_TECHNICAL:
            raise RenderError(
                f"ManimRendererAdapter supports MANIM_TECHNICAL only, got {blueprint.visual_style}."
            )
        # Run AST static guard fail-closed BEFORE writing files or spawning subprocesses.
        static_guard.validate_manim_source(source_code)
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
        # Persist active palette plus optional Track B media_assets & episode progress range.
        ws_json_path = work_dir / "scene_workspace.json"
        ws_payload: dict[str, Any] = {"palette": self._palette}
        if media_assets:
            ws_payload["media_assets"] = {
                str(k): dict(v) for k, v in media_assets.items() if isinstance(v, Mapping)
            }
        if self._episode_progress_range is not None:
            ws_payload["episode_progress_range"] = [
                self._episode_progress_range[0],
                self._episode_progress_range[1],
            ]
        _atomic_write_text(
            ws_json_path, work_dir, json.dumps(ws_payload, ensure_ascii=False, indent=2)
        )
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
        use_preview = self._preview_quality if preview_quality is None else preview_quality
        quality_flag = self._preview_flag if use_preview else "-qh"
        res_flags, quality_sub, _, luma_size = resolve_manim_aspect_args(
            blueprint.aspect_profile,
            preview_quality=use_preview,
            preview_flag=self._preview_flag,
        )

        # Write portrait manim.cfg (4.5 x 8.0) so Manim matches CanvasLayout, then render.
        manim_cfg = work_dir / "manim.cfg"
        if is_portrait:
            _atomic_write_text(
                manim_cfg, work_dir, "[CLI]\nframe_width = 4.5\nframe_height = 8.0\n"
            )
        else:
            manim_cfg.unlink(missing_ok=True)
        manim_timeout = self._timeout_seconds if use_preview else self._promotion_timeout_seconds
        (work_dir / "mobject_telemetry.json").unlink(missing_ok=True)
        # Resolve bare 'manim' inside active venv so unactivated `.venv/bin/python` runs succeed.
        manim_exe = (
            _resolve_venv_bin(self._manim_bin)
            if isinstance(self._runner, DefaultSubprocessRunner)
            else self._manim_bin
        )
        manim_res = await self._runner.run(
            [
                manim_exe,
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

        # Prefer exact quality-subdir MP4 so -ql and -qh artifacts never collide.
        expected_mp4 = media_dir / "videos" / "scene" / quality_sub / f"{scene_cls}.mp4"
        quality_dir = expected_mp4.parent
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

        # Delegate ffprobe, pad/mux, contact sheet, and Gate A luma telemetry.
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
            backdrop_beat_indices=frozenset(
                idx
                for idx, beat in enumerate(blueprint.beats)
                if isinstance((media_assets or {}).get(beat.beat_id), Mapping)
                and str((media_assets or {})[beat.beat_id].get("mode", "")) == "backdrop"
            ),
            skip_final_master=self._skip_final_master,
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
