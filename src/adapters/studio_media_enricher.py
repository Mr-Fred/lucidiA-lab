"""Opt-in multi-modal enrichment coordinator for Phase 3 Track B.

Orchestrates visual/video/SFX worker ports behind an in-memory master asset
cache, persists verified blobs into `ArtifactStorePort` (`media/*`) for Track C
Media RAG, and composites timed overlays and mixed SFX onto Manim or Remotion
renders via sandboxed FFmpeg.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from src.adapters._media_enrichment_planner import (
    MediaEnrichmentConfig,
    MediaEnrichmentPlan,
    PlannedVisualJob,
    plan_media_enrichment,
)
from src.adapters.ffmpeg_broll_compositor import (
    compose_media_overlays,
    merge_sfx_into_postprod_config,
)
from src.adapters.ffmpeg_postprod import AudioPostProdConfig, PostProdRunner, postprocess_audio
from src.adapters.manim_renderer_adapter import DefaultSubprocessRunner, build_scrubbed_env
from src.ports.media_worker_port import (
    MediaOverlayCue,
    SfxAssetResult,
    SfxGeneratorPort,
    VideoClipResult,
    VideoGeneratorPort,
    VisualAssetPort,
    VisualAssetResult,
)
from src.ports.media_worker_profiles import (
    MediaModality,
    MediaWorkerEndpointSpec,
    get_media_worker_profile,
)
from src.ports.studio_port import (
    ArtifactRef,
    ArtifactStorePort,
    RendererPort,
    RenderResult,
    StudioBudgetGuardPort,
)
from src.studio.exceptions import RenderError
from src.studio.locale_pack import LocalizedScriptPack
from src.studio.models import AlignmentTrack, AspectProfile, SceneBlueprint, VisualStyle

_logger = logging.getLogger(__name__)
# Map verified image MIME types to canonical artifact filename extensions.
_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


# Immutable outcome returned after generation, artifact persistence, and compositing.
@dataclass(frozen=True)
class MediaEnrichmentResult:
    """Complete output of one `StudioMediaEnricher` enrichment pass."""

    composited_video_path: str
    visual_results: tuple[VisualAssetResult, ...]
    video_results: tuple[VideoClipResult, ...]
    sfx_results: tuple[SfxAssetResult, ...]
    overlay_cues: tuple[MediaOverlayCue, ...]
    postprod_config: AudioPostProdConfig
    artifact_refs: tuple[ArtifactRef, ...]


# Build standardized Track C Media RAG metadata dictionary for persisted blobs.
def _artifact_meta(
    plan: MediaEnrichmentPlan,
    aspect: AspectProfile,
    beat_id: str,
    modality: MediaModality,
    seed: int,
    model_name: str,
    sha256: str,
) -> dict[str, str]:
    """Assemble flat string metadata stored alongside `media/*` artifacts."""
    # Map flat string fields expected by Track C Media RAG indexing.
    return {
        "brief_id": plan.brief_id,
        "scene_id": plan.scene_id,
        "beat_id": beat_id,
        "modality": modality,
        "seed": str(seed),
        "model_name": model_name,
        "sha256": sha256,
        "aspect_profile": aspect.value,
    }


# Mix SFX cues over narration and stream-copy video onto a new MP4 inside work_dir.
async def _mix_and_mux_sfx(
    *,
    video_path: str,
    audio_path: str,
    work_dir: Path,
    postprod_config: AudioPostProdConfig,
    runner: PostProdRunner,
    ffmpeg_bin: str,
) -> str:
    """Mix generated SFX into narration WAV and mux cleanly onto `video_path`."""
    # Mix narration + SFX cues to an intermediate WAV inside work_dir first.
    env = build_scrubbed_env()
    sfx_wav = work_dir / f"{Path(video_path).stem}_sfx_mix.wav"
    mixed_wav = await postprocess_audio(
        audio_path,
        sfx_wav,
        work_dir=work_dir,
        config=postprod_config,
        runner=runner,
        env=env,
        ffmpeg_bin=ffmpeg_bin,
    )
    muxed_out = work_dir / f"{Path(video_path).stem}_sfx.mp4"
    # Stream-copy video and map mixed audio explicitly so silent tracks never win.
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        video_path,
        "-i",
        str(mixed_wav),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        str(muxed_out),
    ]
    # Execute FFmpeg with scrubbed env and strict 60s timeout cap.
    res = await runner.run(cmd, cwd=work_dir.resolve(), env=env, timeout_seconds=60.0)
    if res.returncode != 0:
        _logger.warning("FFmpeg SFX mux failed (rc=%d)", res.returncode)
        raise RenderError(f"FFmpeg SFX mux failed (rc={res.returncode}): {res.stderr[-300:]}")
    # Fail closed if FFmpeg exited 0 without creating a non-empty MP4 output.
    if not muxed_out.is_file() or muxed_out.stat().st_size == 0:
        raise RenderError(f"FFmpeg SFX mux produced empty output: {muxed_out}")
    return str(muxed_out)


# Pure Python enrichment coordinator with master asset cache and ArtifactStore persistence.
class StudioMediaEnricher:
    """Coordinates Track B worker ports, caching, artifact storage, and FFmpeg compositing."""

    def __init__(
        self,
        config: MediaEnrichmentConfig,
        *,
        visual_port: VisualAssetPort | None = None,
        video_port: VideoGeneratorPort | None = None,
        sfx_port: SfxGeneratorPort | None = None,
        artifact_store: ArtifactStorePort | None = None,
        compositor_runner: PostProdRunner | None = None,
        ffmpeg_bin: str = "ffmpeg",
        session_id: str = "studio-enrichment",
        http_client: Any | None = None,
    ) -> None:
        """Bind worker ports, optional artifact store, and FFmpeg runner seam.

        Args:
            config: Validated `MediaEnrichmentConfig`.
            visual_port: Optional `VisualAssetPort` for keyframe generation.
            video_port: Optional `VideoGeneratorPort` for short B-roll generation.
            sfx_port: Optional `SfxGeneratorPort` for transition SFX generation.
            artifact_store: Optional `ArtifactStorePort` persisting `media/*` blobs.
            compositor_runner: Optional `PostProdRunner` seam for hermetic FFmpeg tests.
            ffmpeg_bin: FFmpeg executable path or name.
            session_id: Default session identifier used for artifact persistence.
            http_client: Optional shared HTTP client closed via `aclose()`.
        """
        self._config = config
        self._visual_port = visual_port
        self._video_port = video_port
        self._sfx_port = sfx_port
        self._artifact_store = artifact_store
        self._compositor_runner = compositor_runner
        self._ffmpeg_bin = ffmpeg_bin
        self._session_id = session_id
        self._http_client = http_client
        # Master caches prevent duplicate paid/GPU calls across retries and locales.
        self._visual_cache: dict[tuple[Any, ...], VisualAssetResult] = {}
        self._video_cache: dict[tuple[Any, ...], VideoClipResult] = {}
        self._sfx_cache: dict[tuple[Any, ...], SfxAssetResult] = {}
        self._persisted_keys: set[tuple[str, str]] = set()
        self._persisted_refs: dict[tuple[str, str], ArtifactRef] = {}

    @property
    def config(self) -> MediaEnrichmentConfig:
        """Return immutable `MediaEnrichmentConfig`."""
        return self._config

    # Release pooled HTTP client sockets when the enricher or decorator shuts down.
    async def aclose(self) -> None:
        """Close underlying pooled HTTP worker client if present."""
        if self._http_client is not None and hasattr(self._http_client, "aclose"):
            await self._http_client.aclose()

    # Resolve profile endpoint while honoring an optional loopback URL override.
    def _resolve_endpoint(self, modality: MediaModality) -> MediaWorkerEndpointSpec:
        """Return modality endpoint spec honoring optional `worker_base_url_override`."""
        profile = get_media_worker_profile(self._config.worker_profile_id)
        ep = (
            profile.image_endpoint
            if modality == "image"
            else profile.video_endpoint
            if modality == "video"
            else profile.sfx_endpoint
        )
        # Apply optional loopback URL override without mutating the profile registry.
        override = (self._config.worker_base_url_override or "").strip()
        return replace(ep, base_url=override) if override else ep

    # Persist each generated asset blob exactly once per `(session_id, filename)`.
    async def _persist_once(
        self,
        *,
        session_id: str,
        filename: str,
        file_path: str,
        mime_type: str,
        metadata: dict[str, str],
    ) -> ArtifactRef | None:
        """Persist generated asset bytes once per `(session_id, filename)` for Track C."""
        if self._artifact_store is None:
            return None
        # Skip duplicate disk reads and store uploads for already-persisted keys.
        key = (session_id, filename)
        if key in self._persisted_keys:
            return self._persisted_refs.get(key)
        # Read generated binary bytes and persist with flat Track C metadata tags.
        raw = Path(file_path).read_bytes()
        ref = await self._artifact_store.save_bytes(
            session_id=session_id,
            filename=filename,
            data=raw,
            mime_type=mime_type,
            metadata=metadata,
        )
        self._persisted_keys.add(key)
        self._persisted_refs[key] = ref
        return ref

    # Resolve one visual job (keyframe or B-roll) with caching and artifact persistence.
    async def _run_visual_job(
        self,
        job: PlannedVisualJob,
        plan: MediaEnrichmentPlan,
        aspect: AspectProfile,
        session_id: str,
    ) -> tuple[
        VisualAssetResult | None, VideoClipResult | None, MediaOverlayCue, ArtifactRef | None
    ]:
        """Execute or reuse one planned keyframe/B-roll job and build its overlay cue."""
        if job.visual_request is not None:
            # Keyframe cache key includes resolution and deterministic article seed.
            req = job.visual_request
            ck = (
                plan.brief_id,
                plan.scene_id,
                req.beat_id,
                "keyframe",
                req.width,
                req.height,
                req.seed,
            )
            cached_v = self._visual_cache.get(ck)
            # Reuse cached keyframe only while the backing file remains on disk.
            if cached_v is not None and Path(cached_v.image_path).is_file():
                res_v = cached_v
            else:
                if self._visual_port is None:
                    raise RenderError("Keyframes enabled but no VisualAssetPort is configured.")
                res_v = await self._visual_port.generate_visual(
                    req, self._resolve_endpoint("image")
                )
                self._visual_cache[ck] = res_v
            # Bind the resolved image path to the active locale's beat timing window.
            cue = MediaOverlayCue(
                job.beat_id,
                "keyframe",
                res_v.image_path,
                job.start_seconds,
                job.end_seconds,
                job.mode,
                job.ken_burns,
                job.opacity,
            )
            ext = _EXT_BY_MIME.get(res_v.mime_type, ".png")
            # Record SHA-256 and provenance metadata for Track C Media RAG reuse.
            meta = _artifact_meta(
                plan, aspect, job.beat_id, "image", res_v.seed, res_v.model_name, res_v.sha256
            )
            ref = await self._persist_once(
                session_id=session_id,
                filename=f"media/keyframe_{job.beat_id}{ext}",
                file_path=res_v.image_path,
                mime_type=res_v.mime_type,
                metadata=meta,
            )
            return res_v, None, cue, ref

        # Fail closed if a B-roll job is missing its typed VideoClipRequest.
        if job.video_request is None:
            raise RenderError(f"Missing video_request for B-roll beat {job.beat_id!r}.")
        req_b = job.video_request
        # B-roll cache key matches resolution and article-scoped seed identically.
        ck_b = (
            plan.brief_id,
            plan.scene_id,
            req_b.beat_id,
            "broll",
            req_b.width,
            req_b.height,
            req_b.seed,
        )
        cached_b = self._video_cache.get(ck_b)
        # Reuse cached MP4 clip only while the backing file remains on disk.
        if cached_b is not None and Path(cached_b.video_path).is_file():
            res_b = cached_b
        else:
            if self._video_port is None:
                raise RenderError("B-roll enabled but no VideoGeneratorPort is configured.")
            res_b = await self._video_port.generate_video_clip(
                req_b, self._resolve_endpoint("video")
            )
            self._video_cache[ck_b] = res_b
        # Re-anchor B-roll overlay timing to the active locale's BeatSpan window.
        cue_b = MediaOverlayCue(
            job.beat_id,
            "broll",
            res_b.video_path,
            job.start_seconds,
            job.end_seconds,
            job.mode,
            job.ken_burns,
            job.opacity,
        )
        # Record provenance tags for Track C Media RAG cataloging.
        meta_b = _artifact_meta(
            plan, aspect, job.beat_id, "video", res_b.seed, res_b.model_name, res_b.sha256
        )
        ref_b = await self._persist_once(
            session_id=session_id,
            filename=f"media/broll_{job.beat_id}.mp4",
            file_path=res_b.video_path,
            mime_type=res_b.mime_type,
            metadata=meta_b,
        )
        return None, res_b, cue_b, ref_b

    async def prepare_assets(
        self,
        blueprint: SceneBlueprint,
        alignment: AlignmentTrack,
        *,
        output_dir: str | None = None,
        session_id: str | None = None,
        base_postprod_config: AudioPostProdConfig | None = None,
    ) -> MediaEnrichmentResult:
        """Generate or reuse cached Track B assets and time cues to `alignment`.

        Args:
            blueprint: Language-neutral scene blueprint.
            alignment: Active locale's alignment track supplying timing spans.
            output_dir: Optional directory for generated media asset files.
            session_id: Optional `ArtifactStorePort` session identifier override.
            base_postprod_config: Optional existing audio post-prod config.

        Returns:
            `MediaEnrichmentResult` holding assets, timed overlay cues, and SFX config.

        Raises:
            RenderError: If an enabled modality lacks a bound worker port.
        """
        # Derive deterministic plan without touching network or filesystem.
        plan = plan_media_enrichment(blueprint, alignment, self._config, output_dir=output_dir)
        active_sid = session_id or self._session_id
        vis_res: list[VisualAssetResult] = []
        vid_res: list[VideoClipResult] = []
        sfx_res: list[SfxAssetResult] = []
        cues: list[MediaOverlayCue] = []
        refs: list[ArtifactRef] = []

        # Run visual/video jobs, reusing cached master files across locales and retries.
        for job in plan.visual_jobs:
            v_item, b_item, cue, ref = await self._run_visual_job(
                job, plan, blueprint.aspect_profile, active_sid
            )
            if v_item is not None:
                vis_res.append(v_item)
            if b_item is not None:
                vid_res.append(b_item)
            cues.append(cue)
            if ref is not None:
                refs.append(ref)

        # Reuse cached SFX WAV while updating cue offset for the active locale.
        for req_s in plan.sfx_requests:
            ck_s = (plan.brief_id, plan.scene_id, req_s.beat_id, "sfx", req_s.seed)
            cached_s = self._sfx_cache.get(ck_s)
            if cached_s is not None and Path(cached_s.audio_path).is_file():
                res_s = replace(cached_s, cue_time_seconds=req_s.cue_time_seconds)
            else:
                if self._sfx_port is None:
                    raise RenderError("SFX enabled but no SfxGeneratorPort is configured.")
                res_s = await self._sfx_port.generate_sfx(req_s, self._resolve_endpoint("sfx"))
                self._sfx_cache[ck_s] = res_s
            sfx_res.append(res_s)
            # Attach provenance metadata so Track C can freely reuse neutral SFX.
            meta_s = _artifact_meta(
                plan,
                blueprint.aspect_profile,
                req_s.beat_id,
                "sfx",
                res_s.seed,
                res_s.model_name,
                res_s.sha256,
            )
            if ref_s := await self._persist_once(
                session_id=active_sid,
                filename=f"media/sfx_{req_s.beat_id}.wav",
                file_path=res_s.audio_path,
                mime_type=res_s.mime_type,
                metadata=meta_s,
            ):
                refs.append(ref_s)

        # Merge generated SFX events onto any pre-existing BGM/loudnorm config.
        merged_cfg = merge_sfx_into_postprod_config(base_postprod_config, sfx_res)
        return MediaEnrichmentResult(
            "", tuple(vis_res), tuple(vid_res), tuple(sfx_res), tuple(cues), merged_cfg, tuple(refs)
        )

    async def enrich_rendered_video(
        self,
        base_video_path: str,
        blueprint: SceneBlueprint,
        alignment: AlignmentTrack,
        *,
        work_dir: Path,
        output_video_path: str | None = None,
        audio_path: str | None = None,
        session_id: str | None = None,
        base_postprod_config: AudioPostProdConfig | None = None,
        fps: int = 60,
        canvas_size: tuple[int, int] | None = None,
        compose_video: bool = True,
    ) -> MediaEnrichmentResult:
        """Prepare Track B assets and optionally composite overlays + SFX onto a video.

        Args:
            base_video_path: Rendered Manim or Remotion MP4 path.
            blueprint: Language-neutral scene blueprint.
            alignment: Active locale's alignment track supplying timing spans.
            work_dir: Bounded workspace directory for generated assets and mux outputs.
            output_video_path: Optional explicit output MP4 path inside `work_dir`.
            audio_path: Optional narration WAV path used when mixing generated SFX.
            session_id: Optional `ArtifactStorePort` session identifier.
            base_postprod_config: Optional existing audio post-prod config.
            fps: Target FPS for Ken Burns `zoompan` overlays.
            canvas_size: Optional `(width, height)` override for preview renders.
            compose_video: Whether to invoke FFmpeg overlay/SFX muxing steps.

        Returns:
            Updated `MediaEnrichmentResult` pointing to `composited_video_path`.
        """
        # Stage generated worker media inside `<work_dir>/media/` for containment.
        prep = await self.prepare_assets(
            blueprint,
            alignment,
            output_dir=str((work_dir / "media").resolve()),
            session_id=session_id,
            base_postprod_config=base_postprod_config,
        )
        current_path = base_video_path
        # Composite timed keyframes and muted B-roll overlays when video exists.
        if compose_video and prep.overlay_cues:
            target = output_video_path or str(
                work_dir / f"{Path(base_video_path).stem}_enriched.mp4"
            )
            current_path = await compose_media_overlays(
                base_video_path,
                target,
                prep.overlay_cues,
                aspect_profile=blueprint.aspect_profile,
                work_dir=work_dir,
                runner=self._compositor_runner,
                ffmpeg_bin=self._ffmpeg_bin,
                fps=fps,
                canvas_size=canvas_size,
            )
        # Mix SFX over narration WAV and stream-copy onto MP4 when audio exists.
        if compose_video and prep.sfx_results and audio_path and Path(audio_path).is_file():
            active_runner: PostProdRunner = self._compositor_runner or DefaultSubprocessRunner()
            current_path = await _mix_and_mux_sfx(
                video_path=current_path,
                audio_path=audio_path,
                work_dir=work_dir,
                postprod_config=prep.postprod_config,
                runner=active_runner,
                ffmpeg_bin=self._ffmpeg_bin,
            )
        return replace(prep, composited_video_path=current_path)


# Decorating RendererPort applying opt-in Track B enrichment strictly post-render.
class EnrichingRendererAdapter:
    """Wrap any `RendererPort` with post-render `StudioMediaEnricher` execution."""

    def __init__(
        self,
        *,
        inner: RendererPort,
        enricher: StudioMediaEnricher,
        base_postprod_config: AudioPostProdConfig | None = None,
        skip_compositing_on_dry_run: bool = False,
    ) -> None:
        """Initialize the enriching renderer decorator.

        Args:
            inner: Underlying `RendererPort` (Manim, Remotion, dispatch, or fake).
            enricher: Configured `StudioMediaEnricher` instance.
            base_postprod_config: Optional existing BGM/loudnorm config.
            skip_compositing_on_dry_run: When True, generate assets without FFmpeg.
        """
        self._inner = inner
        self._enricher = enricher
        self._base_postprod_config = base_postprod_config
        self._skip_compositing_on_dry_run = skip_compositing_on_dry_run
        self.last_enrichment: MediaEnrichmentResult | None = None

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
        """Render base scene first, then enrich with Track B assets and overlays.

        Args:
            source_code: Statically validated scene script.
            blueprint: Storyboard blueprint matching `source_code`.
            script_pack: Localized script pack for the target locale.
            alignment: Monotonic word/beat alignment track.
            audio_path: Narration WAV path.
            output_dir: Optional bounded render workspace root.
            preview_quality: Optional quality toggle (`True` preview, `False` final).

        Returns:
            `RenderResult` updated with the composited MP4 path when enriched.
        """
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
        # Resolve effective preview quality when caller leaves preview_quality=None.
        if preview_quality is None:
            delegate = getattr(
                self._inner,
                "remotion" if blueprint.visual_style == VisualStyle.REMOTION_MOTION else "manim",
                self._inner,
            )
            use_preview = bool(getattr(delegate, "_preview_quality", False))
        else:
            use_preview = preview_quality
        is_manim = blueprint.visual_style == VisualStyle.MANIM_TECHNICAL
        is_qm = is_manim and use_preview and getattr(self._inner, "_preview_flag", "-ql") == "-qm"
        fps = 30 if is_qm else (15 if use_preview else 60)
        canvas_size: tuple[int, int] | None = None
        # Match preview canvas dimensions to engine defaults for accurate PiP scaling.
        if use_preview:
            is_portrait = blueprint.aspect_profile == AspectProfile.PORTRAIT_9X16
            if blueprint.visual_style == VisualStyle.REMOTION_MOTION:
                canvas_size = (540, 960) if is_portrait else (960, 540)
            elif is_qm:
                canvas_size = (720, 1280) if is_portrait else (1280, 720)
            else:
                canvas_size = (480, 854) if is_portrait else (854, 480)
        # Run asset prep, ArtifactStore persistence, and optional FFmpeg compositing.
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
        # Preserve original Gate A telemetry and durations on the enriched result.
        return RenderResult(
            artifact=base.artifact.model_copy(
                update={"final_mp4_path": enrichment.composited_video_path}
            ),
            frame_telemetry=base.frame_telemetry,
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

    Returns:
        Original `inner` when disabled, else wrapped `EnrichingRendererAdapter`.
    """
    # Return inner untouched when no Track B flags are enabled (zero overhead).
    enable_kf = bool(getattr(args, "enable_keyframes", False))
    enable_br = bool(getattr(args, "enable_broll", False))
    enable_sfx = bool(getattr(args, "enable_sfx", False))
    if not (enable_kf or enable_br or enable_sfx):
        return inner
    # Build validated enrichment config honoring optional profile and URL overrides.
    profile_id = str(getattr(args, "media_worker_profile", "local_l4_v2") or "local_l4_v2")
    raw_url = getattr(args, "media_worker_url", None)
    cfg = MediaEnrichmentConfig(
        enabled=True,
        worker_profile_id=profile_id,
        enable_keyframes=enable_kf,
        enable_broll=enable_br,
        enable_sfx=enable_sfx,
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
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "EnrichingRendererAdapter",
    "MediaEnrichmentConfig",
    "MediaEnrichmentPlan",
    "MediaEnrichmentResult",
    "PlannedVisualJob",
    "StudioMediaEnricher",
    "build_enriching_renderer_from_cli",
    "plan_media_enrichment",
]
