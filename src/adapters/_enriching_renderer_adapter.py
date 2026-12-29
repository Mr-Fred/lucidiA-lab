"""Decorating `RendererPort` and CLI factory for Phase 3 Track B enrichment.

Hosts `EnrichingRendererAdapter` (with post-overlay contact-sheet and Gate A
luma telemetry refresh so Gate A/B inspect the actual enriched frames) and
`build_enriching_renderer_from_cli`, re-exported publicly through
`src.adapters.studio_media_enricher`.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import inspect
import logging
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from src.adapters._media_enrichment_planner import MediaEnrichmentConfig
from src.adapters.ffmpeg_frame_telemetry import (
    append_blackdetect_telemetry,
    collect_gate_a_telemetry,
    compute_contact_sheet_plan,
)
from src.adapters.ffmpeg_media_finalizer import build_contact_sheet_cmd
from src.adapters.ffmpeg_postprod import AudioPostProdConfig, PostProdRunner
from src.adapters.manim_renderer_adapter import DefaultSubprocessRunner, build_scrubbed_env
from src.adapters.remotion_renderer_adapter import RemotionRendererAdapter
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.media_worker_port import MediaOverlayCue
from src.ports.studio_port import (
    ArtifactStorePort,
    RendererPort,
    RenderResult,
    StudioBudgetGuardPort,
)
from src.studio import static_guard
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import AlignmentTrack, AspectProfile, SceneBlueprint, VisualStyle
from src.studio.pixel_qa import FrameTelemetry

_logger = logging.getLogger(__name__)
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_SAFE_MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ALLOWED_PUBLIC_MEDIA_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".webp", ".mp4"})


# Regenerate contact sheet PNG and Gate A luma telemetry from the enriched MP4.
async def _refresh_enriched_qa(
    *,
    composited_mp4: str,
    work_dir: Path,
    blueprint: SceneBlueprint,
    locale: str,
    alignment: AlignmentTrack,
    effective_dur: float,
    runner: PostProdRunner,
    ffmpeg_bin: str,
) -> tuple[str, tuple[FrameTelemetry, ...]]:
    """Rebuild contact sheet PNG and Gate A telemetry after overlay compositing.

    Args:
        composited_mp4: Path to the enriched MP4 produced by FFmpeg.
        work_dir: Bounded scene workspace root containing optional mobject boxes.
        blueprint: Language-neutral scene blueprint.
        locale: Canonical BCP-47 locale tag for the rendered artifact.
        alignment: Active locale's monotonic alignment track.
        effective_dur: Effective duration of the rendered scene in seconds.
        runner: Sandboxed subprocess runner executing `shell=False` FFmpeg.
        ffmpeg_bin: FFmpeg executable name or path.

    Returns:
        Tuple of `(enriched_sheet_png_path, refreshed_frame_telemetry)`.

    Raises:
        RenderError: If FFmpeg fails to extract contact sheet or luma telemetry.
    """
    # Resolve portrait vs landscape luma frame size matching ffmpeg_media_finalizer.
    is_portrait = blueprint.aspect_profile == AspectProfile.PORTRAIT_9X16
    luma_w, luma_h = (90, 160) if is_portrait else (160, 90)
    plan = compute_contact_sheet_plan(alignment, effective_dur, blueprint.aspect_profile)
    sheet_png = work_dir / f"{blueprint.scene_id}_{locale}_enriched_sheet.png"
    telemetry_gray = work_dir / "telemetry.gray"
    # Drop stale grayscale telemetry while preserving any existing mobject_telemetry.json.
    telemetry_gray.unlink(missing_ok=True)
    env = build_scrubbed_env()
    cmd = build_contact_sheet_cmd(
        ffmpeg_bin=ffmpeg_bin,
        final_mp4=Path(composited_mp4),
        sheet_png=sheet_png,
        telemetry_gray=telemetry_gray,
        plan=plan,
        effective_dur=effective_dur,
        luma_w=luma_w,
        luma_h=luma_h,
        include_drawtext=True,
    )
    # Execute contact sheet extraction inside bounded work_dir with scrubbed env.
    res = await runner.run(cmd, cwd=work_dir.resolve(), env=env, timeout_seconds=60.0)
    # Retry without drawtext labels when FFmpeg lacks libfreetype support.
    if (
        res.returncode != 0
        and not plan.use_uniform_fps
        and "drawtext" in (res.stderr or "").lower()
    ):
        _logger.warning(
            "FFmpeg drawtext unavailable (%s); retrying enriched %s sheet without labels.",
            (res.stderr or "").strip()[:160],
            plan.tile_layout,
        )
        telemetry_gray.unlink(missing_ok=True)
        cmd = build_contact_sheet_cmd(
            ffmpeg_bin=ffmpeg_bin,
            final_mp4=Path(composited_mp4),
            sheet_png=sheet_png,
            telemetry_gray=telemetry_gray,
            plan=plan,
            effective_dur=effective_dur,
            luma_w=luma_w,
            luma_h=luma_h,
            include_drawtext=False,
        )
        # Execute contact sheet extraction inside bounded work_dir with scrubbed env.
        res = await runner.run(cmd, cwd=work_dir.resolve(), env=env, timeout_seconds=60.0)
    # Fail closed if both labeled and label-free contact sheet runs failed.
    if res.returncode != 0:
        telemetry_gray.unlink(missing_ok=True)
        raise RenderError(f"Enriched contact sheet failed (rc={res.returncode}): {res.stderr}")
    # Merge refreshed luma/freeze hashes with pre-existing mobject boxes and blackdetect hits.
    frames = collect_gate_a_telemetry(
        work_dir=work_dir,
        scene_id=blueprint.scene_id,
        locale=locale,
        luma_w=luma_w,
        luma_h=luma_h,
        duration_seconds=effective_dur,
        sample_times=None if plan.use_uniform_fps else plan.sample_times,
    )
    frames = append_blackdetect_telemetry(frames, res.stderr or "")
    return str(sheet_png), frames


# Validate Remotion inputs and resolve bounded workspace before calling media workers.
def _prepare_remotion_context(
    source_code: str,
    blueprint: SceneBlueprint,
    script_pack: LocalizedScriptPack,
    audio_path: str,
    output_dir: str | None,
    remotion_target: Any,
) -> tuple[Path, tempfile.TemporaryDirectory[str] | None]:
    """Fast-fail Remotion inputs and resolve a traversal-safe `work_dir`.

    Args:
        source_code: Candidate Remotion TSX scene source.
        blueprint: Storyboard blueprint matching `source_code`.
        script_pack: Localized script pack supplying the target locale.
        audio_path: Path to synthesized narration audio.
        output_dir: Optional bounded render root directory override.
        remotion_target: Unwrapped Remotion renderer or fake double.

    Returns:
        Tuple of `(resolved_work_dir, optional_temp_dir_handle)`.

    Raises:
        StaticGuardError: If `source_code` fails Remotion static validation.
        RenderError: If `audio_path`/`output_dir`/`scene_id` is invalid or escapes bounds.
    """
    # Enforce static JS/TS guard and input validation prior to worker invocation.
    static_guard.validate_scene_source(source_code, VisualStyle.REMOTION_MOTION)
    if not audio_path.strip():
        raise RenderError("audio_path must not be blank.")
    if _SAFE_SLUG_RE.fullmatch(blueprint.scene_id) is None or ".." in blueprint.scene_id:
        raise RenderError(f"Unsafe scene_id for render workspace: {blueprint.scene_id!r}")
    locale = validate_bcp47_locale(script_pack.locale)

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if output_dir is not None:
        cleaned_out = output_dir.strip()
        if not cleaned_out:
            raise RenderError("output_dir must not be blank.")
        root_dir = Path(cleaned_out).resolve()
    elif default_out := getattr(remotion_target, "_default_output_dir", None):
        root_dir = Path(str(default_out).strip()).resolve()
    else:
        # Use an isolated temp workspace for FakeRendererPort dry-runs without default_output_dir.
        tmp_ctx = tempfile.TemporaryDirectory(prefix="lucidia_remotion_dry_")
        root_dir = Path(tmp_ctx.name).resolve()

    work_dir = (root_dir / blueprint.scene_id / locale).resolve()
    if not work_dir.is_relative_to(root_dir):
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
        raise RenderError(f"Render workspace {work_dir} escapes root {root_dir}.")
    return work_dir, tmp_ctx


# Detect whether a Manim scene consumes Track B workspace media natively via AST inspection.
_NATIVE_MANIM_MEDIA_CALLS = frozenset(
    {
        "ImageMobject",
        "framed_media_card",
        "load_workspace_media_assets",
        "media_backdrop_layer",
        "present_with_media",
    }
)
_NATIVE_MANIM_MEDIA_IMPORTS = frozenset(
    {"framed_media_card", "load_workspace_media_assets", "media_backdrop_layer"}
)


def _scene_uses_native_manim_media(source_code: str) -> bool:
    """Return True when Manim `source_code` invokes/imports native Track B media APIs."""
    if not source_code or not source_code.strip():
        return False
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return False
    # Inspect executable AST nodes only so comments and docstrings never bypass FFmpeg PiP.
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in _NATIVE_MANIM_MEDIA_CALLS:
                return True
            if isinstance(fn, ast.Attribute) and fn.attr in _NATIVE_MANIM_MEDIA_CALLS:
                return True
        elif (isinstance(node, ast.Attribute) and node.attr == "media_assets") or (
            isinstance(node, ast.ImportFrom)
            and any(alias.name in _NATIVE_MANIM_MEDIA_IMPORTS for alias in node.names)
        ):
            return True
    return False


# Copy verified Track B images into `work_dir/track_b_media` without following symlinks.
def _stage_manim_workspace_media(
    work_dir: Path,
    overlay_cues: Sequence[Any],
) -> dict[str, dict[str, Any]]:
    """Stage Track B keyframe images inside `work_dir/track_b_media` without symlinks."""
    work_resolved = work_dir.resolve()
    raw_media_root = work_resolved / "track_b_media"
    if raw_media_root.is_symlink():
        raise RenderError(f"Manim media staging directory must not be a symlink: {raw_media_root}")
    media_root = raw_media_root.resolve()
    if not media_root.is_relative_to(work_resolved):
        raise RenderError(f"Manim media staging path escapes workspace: {media_root}")
    staged: dict[str, dict[str, Any]] = {}
    for cue in overlay_cues:
        raw_asset = str(cue.asset_path)
        if "\x00" in raw_asset:
            continue
        raw_src = Path(raw_asset)
        # Check symlink BEFORE `.resolve()` so dereferencing never hides symlink attacks.
        if raw_src.is_symlink():
            continue
        try:
            src_p = raw_src.resolve()
        except (OSError, ValueError):
            continue
        if not src_p.is_file():
            continue
        # Only image keyframes mount natively via ImageMobject; skip video b-roll here.
        ext = src_p.suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            continue
        raw_beat = str(cue.beat_id)
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_beat).strip("_") or "beat"
        if safe_id != raw_beat:
            digest = hashlib.sha256(raw_beat.encode("utf-8")).hexdigest()[:6]
            safe_id = f"{safe_id}_{digest}"
        media_root.mkdir(parents=True, exist_ok=True)
        raw_dest = media_root / f"{safe_id}{ext}"
        if raw_dest.is_symlink():
            continue
        dest_p = raw_dest.resolve()
        if not dest_p.is_relative_to(media_root):
            continue
        shutil.copy2(src_p, dest_p)
        rel_src = dest_p.relative_to(work_resolved).as_posix()
        staged[raw_beat] = {
            "kind": "keyframe",
            "src": rel_src,
            "mode": str(cue.mode),
        }
    return staged


def _stage_remotion_public_media(
    work_dir: Path, overlay_cues: tuple[MediaOverlayCue, ...]
) -> tuple[Path | None, dict[str, dict[str, Any]]]:
    """Stage verified Track B visual assets for Remotion `staticFile()` serving.

    Args:
        work_dir: Traversal-safe per-scene workspace directory.
        overlay_cues: Timed visual cues produced by `StudioMediaEnricher.prepare_assets`.

    Returns:
        Tuple of `(public_dir_or_none, media_assets_manifest_by_beat_id)`.

    Raises:
        RenderError: If any asset is a symlink, missing, unsafe, or escapes `work_dir`.
    """
    resolved_work = work_dir.resolve()
    raw_public_dir = resolved_work / "remotion_public"
    if raw_public_dir.is_symlink():
        raise RenderError("Remotion public media directory must not be a symlink.")
    public_dir = raw_public_dir.resolve()
    if not public_dir.is_relative_to(resolved_work):
        raise RenderError(f"Remotion public media directory escapes workspace {resolved_work}.")
    raw_media_pub_dir = public_dir / "media"
    if raw_media_pub_dir.is_symlink():
        raise RenderError("Remotion public media directory must not be a symlink.")
    media_pub_dir = raw_media_pub_dir.resolve()
    if not media_pub_dir.is_relative_to(public_dir):
        raise RenderError(f"Remotion public media directory escapes workspace {resolved_work}.")
    # Clear stale staged files before copying current run cues (even for SFX-only runs).
    if media_pub_dir.is_dir():
        shutil.rmtree(media_pub_dir)
    if not overlay_cues:
        return None, {}

    media_pub_dir.mkdir(parents=True, exist_ok=True)
    media_assets: dict[str, dict[str, Any]] = {}
    for cue in overlay_cues:
        src_path = Path(cue.asset_path)
        if src_path.is_symlink() or not src_path.is_file():
            raise RenderError(
                f"Remotion media cue asset must be a regular non-symlink file: {cue.asset_path!r}"
            )
        fname = src_path.name
        if (
            _SAFE_MEDIA_NAME_RE.fullmatch(fname) is None
            or ".." in fname
            or src_path.suffix.lower() not in _ALLOWED_PUBLIC_MEDIA_EXTS
        ):
            raise RenderError(f"Unsafe Remotion media filename or extension: {fname!r}")
        staged_name = fname
        dst_path = (media_pub_dir / staged_name).resolve()
        # Disambiguate colliding basenames across cues using sanitized beat_id + counter.
        if dst_path.exists():
            safe_beat = re.sub(r"[^A-Za-z0-9._-]+", "_", cue.beat_id)
            if _SAFE_MEDIA_NAME_RE.fullmatch(safe_beat) is None or ".." in safe_beat:
                raise RenderError(f"Unsafe beat_id for Remotion media staging: {cue.beat_id!r}")
            staged_name = f"{safe_beat}_{fname}"
            if _SAFE_MEDIA_NAME_RE.fullmatch(staged_name) is None or len(staged_name) > 255:
                raise RenderError(f"Unsafe staged Remotion media filename: {staged_name!r}")
            dst_path = (media_pub_dir / staged_name).resolve()
            counter = 2
            while dst_path.exists():
                staged_name = f"{safe_beat}_{counter}_{fname}"
                if _SAFE_MEDIA_NAME_RE.fullmatch(staged_name) is None or len(staged_name) > 255:
                    raise RenderError(f"Unsafe staged Remotion media filename: {staged_name!r}")
                dst_path = (media_pub_dir / staged_name).resolve()
                counter += 1
        if not dst_path.is_relative_to(media_pub_dir):
            raise RenderError(f"Staged Remotion media path {dst_path} escapes {media_pub_dir}.")
        # Always copy bytes rather than symlinking so Chromium stays strictly sandboxed.
        shutil.copyfile(src_path, dst_path)
        media_assets[cue.beat_id] = {
            "kind": cue.asset_kind,
            "src": f"media/{staged_name}",
            "mode": cue.mode,
            "kenBurns": cue.ken_burns,
            "opacity": cue.opacity,
        }
    return public_dir, media_assets


# Decorating RendererPort applying opt-in Track B enrichment strictly post-render.
class EnrichingRendererAdapter:
    """Wrap any `RendererPort` with post-render `StudioMediaEnricher` execution."""

    def __init__(
        self,
        *,
        inner: RendererPort,
        enricher: Any,
        base_postprod_config: AudioPostProdConfig | None = None,
        skip_compositing_on_dry_run: bool = False,
        pre_enrichment_hook: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Initialize the enriching renderer decorator.

        Args:
            inner: Underlying `RendererPort` (Manim, Remotion, dispatch, or fake).
            enricher: Configured `StudioMediaEnricher` instance.
            base_postprod_config: Optional existing BGM/loudnorm config.
            skip_compositing_on_dry_run: When True, generate assets without FFmpeg.
            pre_enrichment_hook: Optional async hook unloading LLM VRAM before diffusion.
        """
        self._inner = inner
        self._enricher = enricher
        self._base_postprod_config = base_postprod_config
        self._skip_compositing_on_dry_run = skip_compositing_on_dry_run
        self._pre_enrichment_hook = pre_enrichment_hook
        self.last_enrichment: Any = None

    # Forward private inspection hooks used by CLI configuration tests.
    @property
    def _preview_flag(self) -> Any:
        """Forward inner renderer's preview flag for CLI inspection parity."""
        return getattr(self._inner, "_preview_flag", None)

    @property
    def _postprod_config(self) -> Any:
        """Forward inner renderer's audio postprod config for CLI inspection parity."""
        return getattr(self._inner, "_postprod_config", self._base_postprod_config)

    @property
    def _delivery_config(self) -> Any:
        """Forward inner renderer's delivery config for CLI inspection parity."""
        return getattr(self._inner, "_delivery_config", None)

    # Release pooled HTTP client sockets when the enricher or decorator shuts down.
    async def aclose(self) -> None:
        """Close underlying enricher resources (e.g. pooled HTTP client)."""
        await self._enricher.aclose()

    def _resolve_preview_geometry(
        self, blueprint: SceneBlueprint, preview_quality: bool | None
    ) -> tuple[int, tuple[int, int] | None]:
        """Resolve `(fps, canvas_size)` matching inner engine preview/final settings."""
        # Fall back to inner renderer/delegate `_preview_quality` when caller passes None.
        if preview_quality is None:
            delegate = getattr(
                self._inner,
                "remotion" if blueprint.visual_style == VisualStyle.REMOTION_MOTION else "manim",
                self._inner,
            )
            use_preview = bool(getattr(delegate, "_preview_quality", False))
        else:
            use_preview = preview_quality
        # Map Manim `-qm` preview to 30fps, standard preview to 15fps, final to 60fps.
        is_manim = blueprint.visual_style == VisualStyle.MANIM_TECHNICAL
        is_qm = is_manim and use_preview and getattr(self._inner, "_preview_flag", "-ql") == "-qm"
        fps = 30 if is_qm else (15 if use_preview else 60)
        if not use_preview:
            return fps, None
        # Match engine preview canvas sizes so proportional PiP scaling aligns accurately.
        is_portrait = blueprint.aspect_profile == AspectProfile.PORTRAIT_9X16
        if blueprint.visual_style == VisualStyle.REMOTION_MOTION:
            return fps, (540, 960) if is_portrait else (960, 540)
        if is_qm:
            return fps, (720, 1280) if is_portrait else (1280, 720)
        return fps, (480, 854) if is_portrait else (854, 480)

    async def _render_remotion_enriched(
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
        """Prepare Track B assets, stage public media, and render natively via Remotion.

        Args:
            source_code: Statically validated Remotion TSX scene script.
            blueprint: Storyboard blueprint matching `source_code`.
            script_pack: Localized script pack for the target locale.
            alignment: Monotonic word/beat alignment track.
            audio_path: Narration WAV path.
            output_dir: Optional bounded render workspace root.
            preview_quality: Optional quality toggle (`True` preview, `False` final).

        Returns:
            `RenderResult` produced natively by Remotion and shared FFmpeg finalizer.
        """
        # Unwrap StyleDispatchRendererAdapter so native Remotion props can be forwarded directly.
        remotion_target: Any = getattr(self._inner, "remotion", self._inner)
        work_dir, tmp_ctx = _prepare_remotion_context(
            source_code, blueprint, script_pack, audio_path, output_dir, remotion_target
        )
        try:
            base_cfg = self._base_postprod_config or getattr(
                remotion_target, "_postprod_config", None
            )
            if self._pre_enrichment_hook is not None:
                await self._pre_enrichment_hook()
            prep = await self._enricher.prepare_assets(
                blueprint,
                alignment,
                output_dir=str((work_dir / "media").resolve()),
                base_postprod_config=base_cfg,
            )
            public_dir, media_assets = _stage_remotion_public_media(work_dir, prep.overlay_cues)
            postprod_override = (
                prep.postprod_config if (prep.sfx_results or base_cfg is not None) else None
            )
            # Fall back to standard inner RendererPort for dry-run doubles lacking native kwargs.
            supports_native = isinstance(remotion_target, RemotionRendererAdapter) or (
                "media_assets" in inspect.signature(remotion_target.render_scene).parameters
            )
            if supports_native:
                rendered: RenderResult = await remotion_target.render_scene(
                    source_code,
                    blueprint,
                    script_pack,
                    alignment,
                    audio_path,
                    output_dir=output_dir,
                    preview_quality=preview_quality,
                    media_assets=media_assets or None,
                    public_dir=public_dir if media_assets else None,
                    postprod_config_override=postprod_override,
                )
            else:
                rendered = await self._inner.render_scene(
                    source_code,
                    blueprint,
                    script_pack,
                    alignment,
                    audio_path,
                    output_dir=output_dir,
                    preview_quality=preview_quality,
                )
            self.last_enrichment = replace(
                prep, composited_video_path=rendered.artifact.final_mp4_path or ""
            )
            return rendered
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()

    async def _render_manim_enriched(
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
        """Prepare Track B assets, write Manim `scene_workspace.json`, and bypass FFmpeg PiP."""
        manim_target: Any = getattr(self._inner, "manim", self._inner)
        if _SAFE_SLUG_RE.fullmatch(blueprint.scene_id) is None or ".." in blueprint.scene_id:
            raise RenderError(f"Unsafe scene_id for Manim workspace: {blueprint.scene_id!r}")
        locale = validate_bcp47_locale(script_pack.locale)
        raw_root = (
            output_dir
            if output_dir is not None
            else str(getattr(manim_target, "_default_output_dir", "data/studio/renders"))
        ).strip()
        if not raw_root:
            raise RenderError("output_dir must not be blank.")
        root_dir = Path(raw_root).resolve()
        work_dir = (root_dir / blueprint.scene_id / locale).resolve()
        if not work_dir.is_relative_to(root_dir):
            raise RenderError(f"Manim render workspace {work_dir} escapes root {root_dir}.")
        work_dir.mkdir(parents=True, exist_ok=True)
        base_cfg = self._base_postprod_config or getattr(manim_target, "_postprod_config", None)
        if self._pre_enrichment_hook is not None:
            await self._pre_enrichment_hook()
        prep = await self._enricher.prepare_assets(
            blueprint,
            alignment,
            output_dir=str((work_dir / "track_b_raw").resolve()),
            base_postprod_config=base_cfg,
        )
        media_assets = _stage_manim_workspace_media(work_dir, prep.overlay_cues)
        postprod_override = (
            prep.postprod_config if (prep.sfx_results or base_cfg is not None) else None
        )
        supports_native = "media_assets" in inspect.signature(manim_target.render_scene).parameters
        if supports_native:
            rendered: RenderResult = await manim_target.render_scene(
                source_code,
                blueprint,
                script_pack,
                alignment,
                audio_path,
                output_dir=output_dir,
                preview_quality=preview_quality,
                media_assets=media_assets or None,
                postprod_config_override=postprod_override,
            )
        else:
            rendered = await self._inner.render_scene(
                source_code,
                blueprint,
                script_pack,
                alignment,
                audio_path,
                output_dir=output_dir,
                preview_quality=preview_quality,
            )
        self.last_enrichment = replace(
            prep, composited_video_path=rendered.artifact.final_mp4_path or ""
        )
        return rendered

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
        """Render base scene first, enrich assets, and refresh QA sheet on overlays.

        Args:
            source_code: Statically validated scene script.
            blueprint: Storyboard blueprint matching `source_code`.
            script_pack: Localized script pack for the target locale.
            alignment: Monotonic word/beat alignment track.
            audio_path: Narration WAV path.
            output_dir: Optional bounded render workspace root.
            preview_quality: Optional quality toggle (`True` preview, `False` final).

        Returns:
            `RenderResult` updated with enriched MP4 path and refreshed QA artifacts.
        """
        # Route active Remotion Track B enrichment natively into Remotion props + public dir.
        if (
            blueprint.visual_style == VisualStyle.REMOTION_MOTION
            and self._enricher.config.has_active_modalities
        ):
            return await self._render_remotion_enriched(
                source_code,
                blueprint,
                script_pack,
                alignment,
                audio_path,
                output_dir=output_dir,
                preview_quality=preview_quality,
            )
        # Bypass legacy FFmpeg top-right PiP when a Manim scene renders ImageMobject natively.
        if (
            blueprint.visual_style == VisualStyle.MANIM_TECHNICAL
            and self._enricher.config.has_active_modalities
            and _scene_uses_native_manim_media(source_code)
        ):
            return await self._render_manim_enriched(
                source_code,
                blueprint,
                script_pack,
                alignment,
                audio_path,
                output_dir=output_dir,
                preview_quality=preview_quality,
            )

        # Fast-fail on invalid scene code before invoking any diffusion worker.
        base = await self._inner.render_scene(
            source_code,
            blueprint,
            script_pack,
            alignment,
            audio_path,
            output_dir=output_dir,
            preview_quality=preview_quality,
        )
        # Short-circuit cleanly when disabled or when inner returned no final MP4.
        final_str = base.artifact.final_mp4_path
        if not self._enricher.config.has_active_modalities or final_str is None:
            return base
        final_p = Path(final_str)
        work_dir = (
            (Path(output_dir).resolve() / blueprint.scene_id / script_pack.locale)
            if output_dir
            else final_p.parent
        )
        work_dir.mkdir(parents=True, exist_ok=True)
        # Skip FFmpeg compositing during dry-run smoke checks lacking real MP4 bytes.
        compose = (not self._skip_compositing_on_dry_run) and final_p.is_file()
        fps, canvas_size = self._resolve_preview_geometry(blueprint, preview_quality)
        if self._pre_enrichment_hook is not None:
            await self._pre_enrichment_hook()
        enrichment = await self._enricher.enrich_rendered_video(
            final_str,
            blueprint,
            alignment,
            work_dir=work_dir,
            audio_path=audio_path,
            base_postprod_config=self._base_postprod_config,
            fps=fps,
            canvas_size=canvas_size,
            compose_video=compose,
        )
        self.last_enrichment = enrichment
        if enrichment.composited_video_path == final_str:
            return base
        updates: dict[str, Any] = {"final_mp4_path": enrichment.composited_video_path}
        refreshed_frames = base.frame_telemetry
        # Refresh Gate A/B contact sheet and luma telemetry whenever overlays modified frames.
        if compose and enrichment.overlay_cues:
            runner: PostProdRunner = self._enricher.compositor_runner or DefaultSubprocessRunner()
            sheet_path, refreshed_frames = await _refresh_enriched_qa(
                composited_mp4=enrichment.composited_video_path,
                work_dir=work_dir,
                blueprint=blueprint,
                locale=script_pack.locale,
                alignment=alignment,
                effective_dur=float(base.scene_duration_seconds),
                runner=runner,
                ffmpeg_bin=self._enricher.ffmpeg_bin,
            )
            updates["contact_sheet_path"] = sheet_path
        return RenderResult(
            artifact=base.artifact.model_copy(update=updates),
            frame_telemetry=refreshed_frames,
            scene_duration_seconds=base.scene_duration_seconds,
            raw_duration_seconds=base.raw_duration_seconds,
        )


# Wrap CLI-constructed RendererPort only when at least one Track B flag is enabled.
def build_enriching_renderer_from_cli(
    args: argparse.Namespace,
    inner: RendererPort,
    *,
    dry_run: bool,
    artifact_store: ArtifactStorePort | None = None,
    base_postprod_config: AudioPostProdConfig | None = None,
    storage: Any | None = None,
    budget_guard: StudioBudgetGuardPort | None = None,
    billing_month_fn: Callable[[], str] | None = None,
    allow_soft_override: bool = False,
    palette_mood: Literal["editorial_light", "studio_dark"] = "editorial_light",
    pre_enrichment_hook: Callable[[], Awaitable[None]] | None = None,
) -> RendererPort:
    """Optionally decorate `inner` with `EnrichingRendererAdapter` from CLI flags.

    Args:
        args: Parsed CLI namespace carrying Track B flags.
        inner: Base `RendererPort` returned unchanged when all flags are off.
        dry_run: When True, binds hermetic fakes and skips FFmpeg compositing.
        artifact_store: Optional `ArtifactStorePort` persisting `media/*` blobs.
        base_postprod_config: Optional existing audio post-production config.
        storage: Optional `StoragePort` for HTTP adapter budget ledger logging.
        budget_guard: Optional `StudioBudgetGuardPort` enforcing monthly caps.
        billing_month_fn: Optional callable returning active `YYYY-MM` period.
        allow_soft_override: Whether paid requests may exceed the soft USD stop.
        palette_mood: Active visual palette forwarded to the media planner.
        pre_enrichment_hook: Optional async hook unloading LLM VRAM before diffusion.

    Returns:
        Original `inner` when disabled, else wrapped `EnrichingRendererAdapter`.
    """
    # Lazy import avoids circular dependency with studio_media_enricher re-exports.
    from src.adapters.studio_media_enricher import StudioMediaEnricher

    # Return inner untouched when no Track B flags are enabled (zero overhead).
    enable_kf = bool(getattr(args, "enable_keyframes", False))
    enable_br = bool(getattr(args, "enable_broll", False))
    enable_sfx = bool(getattr(args, "enable_sfx", False))
    if not (enable_kf or enable_br or enable_sfx):
        return inner
    profile_id = str(getattr(args, "media_worker_profile", "local_l4_v2") or "local_l4_v2")
    raw_url = getattr(args, "media_worker_url", None)
    cfg = MediaEnrichmentConfig(
        enabled=True,
        worker_profile_id=profile_id,
        enable_keyframes=enable_kf,
        enable_broll=enable_br,
        enable_sfx=enable_sfx,
        palette_mood=palette_mood,
        worker_base_url_override=str(raw_url).strip() if raw_url else None,
    )
    if dry_run:
        # Use hermetic fakes with zero sockets or FFmpeg during dry-run smoke checks.
        from src.adapters.fakes.fake_media_worker_ports import (
            FakeSfxGeneratorPort,
            FakeVideoGeneratorPort,
            FakeVisualAssetPort,
        )

        enricher = StudioMediaEnricher(
            cfg,
            visual_port=FakeVisualAssetPort(),
            video_port=FakeVideoGeneratorPort(),
            sfx_port=FakeSfxGeneratorPort(),
            artifact_store=artifact_store,
        )
        return EnrichingRendererAdapter(
            inner=inner,
            enricher=enricher,
            base_postprod_config=base_postprod_config,
            skip_compositing_on_dry_run=True,
            pre_enrichment_hook=pre_enrichment_hook,
        )
    # Bind one pooled SSRF/budget-guarded HTTP client closed via `aclose()`.
    from src.adapters.media_worker_http_adapter import (
        HttpSfxGeneratorAdapter,
        HttpVideoGeneratorAdapter,
        HttpVisualAssetAdapter,
        MediaWorkerHttpClient,
    )

    client = MediaWorkerHttpClient(
        storage=storage,
        budget_guard=budget_guard,
        billing_month_fn=billing_month_fn,
        allow_soft_override=allow_soft_override,
    )
    enricher = StudioMediaEnricher(
        cfg,
        visual_port=HttpVisualAssetAdapter(client),
        video_port=HttpVideoGeneratorAdapter(client),
        sfx_port=HttpSfxGeneratorAdapter(client),
        artifact_store=artifact_store,
        http_client=client,
    )
    return EnrichingRendererAdapter(
        inner=inner,
        enricher=enricher,
        base_postprod_config=base_postprod_config,
        pre_enrichment_hook=pre_enrichment_hook,
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "EnrichingRendererAdapter",
    "build_enriching_renderer_from_cli",
]
