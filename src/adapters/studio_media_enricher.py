"""Opt-in multi-modal enrichment coordinator for Phase 3 Track B.

Orchestrates visual/video/SFX worker ports behind an in-memory master asset
cache, persists verified blobs into `ArtifactStorePort` (`media/*`) for Track C
Media RAG, and composites timed overlays and mixed SFX onto Manim or Remotion
renders via sandboxed FFmpeg.
"""

from __future__ import annotations

import argparse
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from src.adapters._enriching_renderer_adapter import EnrichingRendererAdapter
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
from src.adapters.media_rag_store import (
    MediaRagAuditReceipt,
    MediaRagBeatAudit,
    MediaRagEntry,
    MediaRagStore,
    extract_concept_tokens,
    resolve_media_rag_flag,
    write_media_rag_audit,
)
from src.adapters.media_worker_http_adapter import probe_media_worker_health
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
    StudioBudgetGuardPort,
)
from src.studio.exceptions import RenderError, StudioError
from src.studio.models import AlignmentTrack, AspectProfile, SceneBlueprint

_logger = logging.getLogger(__name__)
# Map verified image MIME types to canonical artifact filename extensions.
_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}
_SAFE_SESSION_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LEADING_NON_ALNUM_RE = re.compile(r"^[^A-Za-z0-9]+")


# Derive an AdkArtifactStoreAdapter-safe scene-scoped session ID (`^[A-Za-z0-9]...{0,127}$`).
def _derive_scene_session_id(brief_id: str, scene_id: str) -> str:
    """Build a sanitized, scene-isolated artifact session identifier (`<= 128` chars)."""
    raw = _SAFE_SESSION_CHARS_RE.sub("_", f"{brief_id}__{scene_id}")
    raw = re.sub(r"\.{2,}", "_", raw)
    cleaned = _LEADING_NON_ALNUM_RE.sub("", raw) or "s"
    return cleaned[:128]


# Reject blank strings, CLI option injection (`-...`), and remote protocol prefixes.
def _validate_local_media_path(raw: str, label: str) -> str:
    """Validate that a local FFmpeg input path cannot inject flags or remote URLs."""
    cleaned = raw.strip()
    if not cleaned:
        raise RenderError(f"{label} must not be blank.")
    if cleaned.startswith("-"):
        raise RenderError(f"{label} must not start with '-': {raw!r}.")
    if "://" in cleaned:
        raise RenderError(f"{label} must be a local path, not a URL/protocol: {raw!r}.")
    return cleaned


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
    # Optional Track C Media RAG audit receipt recorded on every prepare_assets pass.
    media_rag_audit: MediaRagAuditReceipt | None = None

    @property
    def media_rag_hits(self) -> int:
        """Return total Track C Media RAG cache hits for this enrichment pass."""
        return int(self.media_rag_audit.hits) if self.media_rag_audit is not None else 0

    @property
    def media_rag_misses(self) -> int:
        """Return total Track C Media RAG cache misses for this enrichment pass."""
        return int(self.media_rag_audit.misses) if self.media_rag_audit is not None else 0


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


# Mix SFX cues over narration and stream-copy video/subtitles onto a new MP4 inside work_dir.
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
    # Validate inputs against flag/protocol injection before resolving paths.
    vid_raw = _validate_local_media_path(video_path, "video_path")
    aud_raw = _validate_local_media_path(audio_path, "audio_path")
    root = work_dir.resolve()
    video_abs = Path(vid_raw).resolve()
    audio_abs = Path(aud_raw).resolve()
    sfx_wav = (root / f"{video_abs.stem}_sfx_mix.wav").resolve()
    muxed_out = (root / f"{video_abs.stem}_sfx.mp4").resolve()
    # Enforce workspace containment and prevent in-place input/output collision.
    if not sfx_wav.is_relative_to(root) or not muxed_out.is_relative_to(root):
        raise RenderError(f"SFX mux output escapes work_dir {root}.")
    if muxed_out == video_abs:
        raise RenderError("SFX mux output path must not collide with video_path.")

    # Mix narration + SFX cues to an intermediate WAV inside work_dir first.
    env = build_scrubbed_env()
    mixed_wav = await postprocess_audio(
        str(audio_abs),
        sfx_wav,
        work_dir=root,
        config=postprod_config,
        runner=runner,
        env=env,
        ffmpeg_bin=ffmpeg_bin,
    )
    # Stream-copy video and soft mov_text subtitles while replacing audio with 48 kHz AAC.
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(video_abs),
        "-i",
        str(mixed_wav),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "0:s?",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-c:s",
        "copy",
        "-movflags",
        "+faststart",
        str(muxed_out),
    ]
    # Execute FFmpeg with scrubbed env and strict 60s timeout cap.
    res = await runner.run(cmd, cwd=root, env=env, timeout_seconds=60.0)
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
        session_id: str | None = None,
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
        # Bind Track C Media RAG store whenever an ArtifactStorePort is provided.
        self._rag_store = MediaRagStore(artifact_store) if artifact_store is not None else None
        self._scene_rag_audits: dict[tuple[str, str], MediaRagAuditReceipt] = {}

    @property
    def config(self) -> MediaEnrichmentConfig:
        """Return immutable `MediaEnrichmentConfig`."""
        return self._config

    @property
    def compositor_runner(self) -> PostProdRunner | None:
        """Return configured FFmpeg subprocess runner seam, if any."""
        return self._compositor_runner

    @property
    def ffmpeg_bin(self) -> str:
        """Return configured FFmpeg executable name or path."""
        return self._ffmpeg_bin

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

    # Resolve one visual job with master cache, Track C Media RAG lookup/index, and persistence.
    async def _run_visual_job(
        self,
        job: PlannedVisualJob,
        plan: MediaEnrichmentPlan,
        aspect: AspectProfile,
        session_id: str,
        *,
        rag_entries: list[MediaRagEntry] | None = None,
        rag_work_dir: Path | None = None,
    ) -> tuple[
        VisualAssetResult | None,
        VideoClipResult | None,
        MediaOverlayCue,
        ArtifactRef | None,
        MediaRagBeatAudit,
        int,
        bool,
        bool,
    ]:
        """Execute or reuse one keyframe/B-roll job and report RAG audit counters."""
        is_kf = job.visual_request is not None
        req_any = job.visual_request if job.visual_request is not None else job.video_request
        if req_any is None:
            raise RenderError(f"Missing video_request for B-roll beat {job.beat_id!r}.")
        w, h, seed = req_any.width, req_any.height, req_any.seed
        ck = (plan.brief_id, plan.scene_id, job.beat_id, job.kind, w, h, seed)
        cached_v = self._visual_cache.get(ck) if is_kf else None
        cached_b = self._video_cache.get(ck) if not is_kf else None
        in_mem = (cached_v is not None and Path(cached_v.image_path).is_file()) or (
            cached_b is not None and Path(cached_b.video_path).is_file()
        )
        rag_active = (
            rag_entries is not None
            and self._rag_store is not None
            and self._config.enable_media_rag
            and job.mode in ("backdrop", "pip_card")
        )
        beat_audit = MediaRagBeatAudit(beat_id=job.beat_id, status="skipped")
        cross_pal, rag_dirty, indexed_new = 0, False, False
        res_v: VisualAssetResult | None = cached_v if in_mem else None
        res_b: VideoClipResult | None = cached_b if in_mem else None

        # On cold in-memory cache, attempt zero-VRAM Track C Media RAG reuse before GPU calls.
        if not in_mem:
            tokens = extract_concept_tokens(job.concept_text) if rag_active else ()
            if rag_active and self._rag_store is not None and rag_entries is not None:
                (
                    res_v,
                    res_b,
                    beat_audit,
                    cross_pal,
                    rag_dirty,
                ) = await self._rag_store.try_resolve_visual_hit(
                    palette_mood=self._config.palette_mood,
                    modality=job.kind,
                    slot_mode=cast(Literal["backdrop", "pip_card"], job.mode),
                    width=w,
                    height=h,
                    seed=seed,
                    beat_id=job.beat_id,
                    concept_tokens=tokens,
                    broll_preset_id=job.broll_preset_id,
                    work_dir=rag_work_dir,
                    min_similarity=self._config.media_rag_min_similarity,
                    entries=rag_entries,
                    duration_seconds=job.video_request.duration_seconds
                    if job.video_request is not None
                    else 4.0,
                    fps=job.video_request.fps if job.video_request is not None else 24,
                )
                if res_v is not None:
                    self._visual_cache[ck] = res_v
                elif res_b is not None:
                    self._video_cache[ck] = res_b

            # Invoke worker only on Media RAG miss (or when Media RAG is disabled/unapplicable).
            if res_v is None and res_b is None:
                if is_kf:
                    if self._visual_port is None:
                        raise RenderError("Keyframes enabled but no VisualAssetPort is configured.")
                    assert job.visual_request is not None
                    res_v = await self._visual_port.generate_visual(
                        job.visual_request, self._resolve_endpoint("image")
                    )
                    self._visual_cache[ck] = res_v
                else:
                    if self._video_port is None:
                        raise RenderError("B-roll enabled but no VideoGeneratorPort is configured.")
                    assert job.video_request is not None
                    res_b = await self._video_port.generate_video_clip(
                        job.video_request, self._resolve_endpoint("video")
                    )
                    self._video_cache[ck] = res_b
                # Index newly generated verified asset into the shared Track C RAG catalog.
                if rag_active and self._rag_store is not None and rag_entries is not None:
                    is_new = await self._rag_store.index_generated_visual(
                        res_v=res_v,
                        res_b=res_b,
                        palette_mood=self._config.palette_mood,
                        modality=job.kind,
                        slot_mode=cast(Literal["backdrop", "pip_card"], job.mode),
                        width=w,
                        height=h,
                        broll_preset_id=job.broll_preset_id,
                        concept_tokens=tokens,
                        source_brief_id=plan.brief_id,
                        entries=rag_entries,
                    )
                    if is_new:
                        indexed_new, rag_dirty = True, True

        # Build timed overlay cue and persist scene-scoped media/* blob provenance once.
        mime: str
        if res_v is not None:
            fp, mime = res_v.image_path, res_v.mime_type
            fname = f"media/keyframe_{job.beat_id}{_EXT_BY_MIME.get(mime, '.png')}"
            meta = _artifact_meta(
                plan, aspect, job.beat_id, "image", res_v.seed, res_v.model_name, res_v.sha256
            )
        else:
            assert res_b is not None
            fp, mime = res_b.video_path, res_b.mime_type
            fname = f"media/broll_{job.beat_id}.mp4"
            meta = _artifact_meta(
                plan, aspect, job.beat_id, "video", res_b.seed, res_b.model_name, res_b.sha256
            )
        cue = MediaOverlayCue(
            job.beat_id,
            job.kind,
            fp,
            job.start_seconds,
            job.end_seconds,
            job.mode,
            job.ken_burns,
            job.opacity,
        )
        ref = await self._persist_once(
            session_id=session_id, filename=fname, file_path=fp, mime_type=mime, metadata=meta
        )
        return res_v, res_b, cue, ref, beat_audit, cross_pal, rag_dirty, indexed_new

    async def prepare_assets(
        self,
        blueprint: SceneBlueprint,
        alignment: AlignmentTrack,
        *,
        output_dir: str | None = None,
        session_id: str | None = None,
        base_postprod_config: AudioPostProdConfig | None = None,
        audit_work_dir: Path | None = None,
    ) -> MediaEnrichmentResult:
        """Generate or reuse Track B/C assets, time cues, and write `media_rag_audit.json`.

        Args:
            blueprint: Language-neutral scene blueprint.
            alignment: Active locale's alignment track supplying timing spans.
            output_dir: Optional directory for generated media asset files.
            session_id: Optional `ArtifactStorePort` session identifier override.
            base_postprod_config: Optional existing audio post-prod config.
            audit_work_dir: Optional scene `work_dir` receiving `media_rag_audit.json`
                and materialized `rag_hit_<beat_id>.<ext>` files.

        Returns:
            `MediaEnrichmentResult` holding assets, timed cues, SFX config, and RAG audit.

        Raises:
            RenderError: If an enabled modality lacks a bound worker port.
        """
        plan = plan_media_enrichment(blueprint, alignment, self._config, output_dir=output_dir)
        active_sid = (
            session_id or self._session_id or _derive_scene_session_id(plan.brief_id, plan.scene_id)
        )
        rag_enabled = self._rag_store is not None and self._config.enable_media_rag
        rag_entries = (
            await self._rag_store.load_catalog()
            if (rag_enabled and self._rag_store is not None)
            else None
        )
        rag_work_dir = audit_work_dir or (Path(output_dir) if output_dir else None)
        vis_res: list[VisualAssetResult] = []
        vid_res: list[VideoClipResult] = []
        sfx_res: list[SfxAssetResult] = []
        cues: list[MediaOverlayCue] = []
        refs: list[ArtifactRef] = []
        beat_audits: list[MediaRagBeatAudit] = []
        hits, misses, indexed_new, cross_pal, rag_dirty = 0, 0, 0, 0, False

        # Run visual/video jobs, consulting Track C Media RAG once per cold beat.
        for job in plan.visual_jobs:
            v_item, b_item, cue, ref, b_aud, cp_inc, dirty, is_new = await self._run_visual_job(
                job,
                plan,
                blueprint.aspect_profile,
                active_sid,
                rag_entries=rag_entries,
                rag_work_dir=rag_work_dir,
            )
            if v_item is not None:
                vis_res.append(v_item)
            if b_item is not None:
                vid_res.append(b_item)
            cues.append(cue)
            if ref is not None:
                refs.append(ref)
            beat_audits.append(b_aud)
            cross_pal += cp_inc
            rag_dirty = rag_dirty or dirty
            if b_aud.status == "hit":
                hits += 1
            elif b_aud.status == "miss":
                misses += 1
            if is_new:
                indexed_new += 1

        # Flush updated Track C Media RAG catalog ONCE per scene pass to prevent version sprawl.
        if rag_dirty and self._rag_store is not None and rag_entries is not None:
            await self._rag_store.save_catalog(rag_entries)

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

        receipt = MediaRagAuditReceipt(
            enabled=rag_enabled,
            palette_mood=self._config.palette_mood,
            queries_total=hits + misses,
            hits=hits,
            misses=misses,
            indexed_new=indexed_new,
            cross_palette_filtered=cross_pal,
            beats=tuple(beat_audits),
        )
        # Preserve initial scene RAG counters across retries and -qh promotion renders.
        scene_key = (plan.brief_id, plan.scene_id)
        if receipt.queries_total > 0 or scene_key not in self._scene_rag_audits:
            self._scene_rag_audits[scene_key] = receipt
        else:
            receipt = self._scene_rag_audits[scene_key]
        if audit_work_dir is not None:
            write_media_rag_audit(audit_work_dir, receipt)
        if hits or misses or cross_pal:
            _logger.info(
                "Media RAG (%s): hits=%d misses=%d indexed=%d cross_palette_filtered=%d",
                self._config.palette_mood,
                hits,
                misses,
                indexed_new,
                cross_pal,
            )
        merged_cfg = merge_sfx_into_postprod_config(base_postprod_config, sfx_res)
        return MediaEnrichmentResult(
            "",
            tuple(vis_res),
            tuple(vid_res),
            tuple(sfx_res),
            tuple(cues),
            merged_cfg,
            tuple(refs),
            media_rag_audit=receipt,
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
            audit_work_dir=work_dir,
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


# Resolve `--keyframes auto|on|off` alongside deprecated `--enable-keyframes` alias.
def resolve_keyframes_flag(args: argparse.Namespace) -> Literal["auto", "on", "off"]:
    """Resolve effective keyframes mode from `--keyframes` and deprecated `--enable-keyframes`.

    Args:
        args: Parsed CLI namespace (or legacy test namespace without `keyframes`).

    Returns:
        Canonical mode token: `"auto"`, `"on"`, or `"off"`.

    Raises:
        StudioError: If `--enable-keyframes` conflicts with `--keyframes off` or value is invalid.
    """
    raw_kf = getattr(args, "keyframes", None)
    legacy_on = bool(getattr(args, "enable_keyframes", False))
    # Preserve legacy SimpleNamespace callers that only populate `enable_keyframes`.
    if raw_kf is None:
        return "on" if legacy_on else "off"
    mode = str(raw_kf).strip().lower()
    if mode not in {"auto", "on", "off"}:
        raise StudioError(f"Unsupported --keyframes value: {raw_kf!r}; expected auto, on, or off.")
    if legacy_on and mode == "off":
        raise StudioError("Cannot combine deprecated --enable-keyframes with --keyframes off.")
    if legacy_on:
        return "on"
    return cast(Literal["auto", "on", "off"], mode)


# Wrap CLI-constructed RendererPort when keyframes (auto/on), B-roll, or SFX are active.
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
    health_probe: Callable[[str], bool] | None = None,
) -> RendererPort:
    """Optionally decorate `inner` with `EnrichingRendererAdapter` from CLI flags.

    Args:
        args: Parsed CLI namespace carrying Track B flags (`--keyframes`, `--enable-*`).
        inner: Base `RendererPort` returned unchanged when all enrichment flags are inactive.
        dry_run: When True, skips network probes and binds hermetic fakes when active.
        artifact_store: Optional `ArtifactStorePort` persisting `media/*` blobs.
        base_postprod_config: Optional existing audio post-production config.
        storage: Optional `StoragePort` for HTTP adapter budget ledger logging.
        budget_guard: Optional `StudioBudgetGuardPort` enforcing monthly caps.
        billing_month_fn: Optional callable returning active `YYYY-MM` period.
        allow_soft_override: Whether paid requests may exceed the soft USD stop.
        palette_mood: Active visual palette forwarded to the media planner.
        pre_enrichment_hook: Optional async hook unloading LLM VRAM before diffusion.
        health_probe: Optional loopback health probe callback override for tests.

    Returns:
        Original `inner` when all modalities are off, else wrapped `EnrichingRendererAdapter`.

    Raises:
        StudioError: If `--keyframes=on` requires an unreachable local worker or flags conflict.
        UrlPolicyError: Fail-closed if `--media-worker-url` violates loopback SSRF policy on probe.
    """
    kf_mode = resolve_keyframes_flag(args)
    rag_mode = resolve_media_rag_flag(args)
    # Fail closed when --media-rag=on is requested without an ArtifactStorePort.
    if rag_mode == "on" and artifact_store is None:
        raise StudioError("--media-rag=on requires a configured artifact_store (--artifacts-dir).")
    enable_br = bool(getattr(args, "enable_broll", False))
    enable_sfx = bool(getattr(args, "enable_sfx", False))
    profile_id = str(getattr(args, "media_worker_profile", "local_l4_v2") or "local_l4_v2")
    raw_url = getattr(args, "media_worker_url", None)
    url_override = str(raw_url).strip() if raw_url else None

    enable_kf = False
    if kf_mode == "on":
        enable_kf = True
        if not dry_run:
            profile = get_media_worker_profile(profile_id)
            if profile.image_endpoint.zero_cost_local:
                target = url_override or profile.image_endpoint.base_url
                probe = health_probe or (
                    lambda u: probe_media_worker_health(u, timeout_seconds=1.5)
                )
                if not probe(target):
                    raise StudioError(
                        f"Media worker unreachable at {target}; --keyframes=on requires a "
                        "running local media worker."
                    )
    elif kf_mode == "auto" and not dry_run:
        # Auto-probe strictly for local zero-cost profiles; never auto-enable paid cloud APIs.
        profile = get_media_worker_profile(profile_id)
        if profile.image_endpoint.zero_cost_local:
            target = url_override or profile.image_endpoint.base_url
            probe = health_probe or (lambda u: probe_media_worker_health(u, timeout_seconds=1.5))
            if probe(target):
                enable_kf = True
            else:
                _logger.info(
                    "Media worker unreachable at %s; --keyframes=auto falling back to "
                    "procedural visuals.",
                    target,
                )

    # Return inner untouched only when keyframes, B-roll, and SFX are all inactive.
    if not (enable_kf or enable_br or enable_sfx):
        return inner
    # Honor cross-chapter remaining broll_hero budget in episode mode (<=2 episode, <=1 single).
    raw_rem_broll = getattr(args, "_remaining_broll_hero", None)
    max_broll_hero = (
        max(0, min(4, int(raw_rem_broll)))
        if raw_rem_broll is not None
        else (2 if getattr(args, "mode", "single") == "episode" else 1)
    )
    cfg = MediaEnrichmentConfig(
        enabled=True,
        worker_profile_id=profile_id,
        enable_keyframes=enable_kf,
        enable_broll=enable_br,
        enable_sfx=enable_sfx,
        palette_mood=palette_mood,
        worker_base_url_override=url_override,
        enable_media_rag=(rag_mode != "off" and artifact_store is not None),
        max_broll_hero=max_broll_hero,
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
    "MediaEnrichmentConfig",
    "MediaEnrichmentPlan",
    "MediaEnrichmentResult",
    "PlannedVisualJob",
    "StudioMediaEnricher",
    "build_enriching_renderer_from_cli",
    "plan_media_enrichment",
    "probe_media_worker_health",
    "resolve_keyframes_flag",
]
