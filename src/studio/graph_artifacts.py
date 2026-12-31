"""Pure ADK-free Studio artifact snapshot helpers (`src.studio.graph_artifacts`).

Encapsulates versioned `ArtifactStorePort` persistence for Stage A blueprints
and locale packs, Stage B narration alignments and WAV files, Stage C candidate
scene scripts, preview renders, and promoted `-qh` outputs.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from src.ports import studio_port
from src.studio import exceptions, locale_pack, models
from src.studio import graph_state as gs

logger = logging.getLogger(__name__)
# Match adapter-side 250 MiB ceiling before reading local files into memory.
_MAX_ARTIFACT_FILE_BYTES = 250 * 1024 * 1024


async def save_artifact_bytes(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    refs: list[gs.ArtifactVersionRef],
    *,
    filename: str,
    data: bytes,
    mime_type: str,
    metadata: Mapping[str, str] | None = None,
) -> None:
    """Persist raw bytes via `store` and record a compact ref when `store` is enabled.

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState` providing `session_id`.
        refs: Mutable list receiving the appended `ArtifactVersionRef`.
        filename: Logical artifact key relative to the session namespace.
        data: Raw artifact bytes to persist.
        mime_type: MIME type of `data`.
        metadata: Optional string metadata attached to the artifact version.
    """
    if store is None:
        return
    # Persist bytes into ArtifactStorePort and mirror metadata into a compact run ref.
    ref = await store.save_bytes(
        session_id=run.session_id,
        filename=filename,
        data=data,
        mime_type=mime_type,
        metadata=metadata,
    )
    # Store only lightweight version metadata in ADK session state, never raw blobs.
    refs.append(
        gs.ArtifactVersionRef(
            filename=ref.filename,
            version=ref.version,
            mime_type=ref.mime_type,
            size_bytes=ref.size_bytes,
            sha256=ref.sha256,
            metadata=dict(ref.metadata),
        )
    )


async def save_artifact_file(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    refs: list[gs.ArtifactVersionRef],
    *,
    filename: str,
    raw_path: str | None,
    mime_type: str,
    metadata: Mapping[str, str] | None = None,
) -> None:
    """Snapshot an existing local file into `store`; skip absent fake paths.

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState` providing `session_id`.
        refs: Mutable list receiving the appended `ArtifactVersionRef`.
        filename: Logical artifact key relative to the session namespace.
        raw_path: Optional local filesystem path to read via `Path.read_bytes()`.
        mime_type: MIME type of the file payload.
        metadata: Optional string metadata attached to the artifact version.

    Raises:
        StudioError: If reading an existing local file fails with `OSError`.
    """
    if store is None or not (raw_path or "").strip():
        return
    # Fake or dry-run ports may emit synthetic paths not backed by files on disk.
    path = Path(raw_path or "")
    if not path.is_file():
        return
    try:
        size = path.stat().st_size
        # Skip oversized blobs gracefully rather than exhausting worker RAM.
        if size > _MAX_ARTIFACT_FILE_BYTES:
            logger.warning("Skipping artifact %s (%d bytes > limit).", filename, size)
            return
        # Read via Path.read_bytes() exclusively to satisfy pure-module AST rules.
        data = path.read_bytes()
    except OSError as err:
        raise exceptions.StudioError(f"Failed reading artifact file {path}: {err}") from err
    await save_artifact_bytes(
        store, run, refs, filename=filename, data=data, mime_type=mime_type, metadata=metadata
    )


# Write French-first Gate 2 Markdown review sheets for all localized packs.
def write_stage_a_review_sheets(
    run: gs.StudioRunState,
    blueprint: models.SceneBlueprint,
    packs: Mapping[str, locale_pack.LocalizedScriptPack],
) -> dict[str, str]:
    """Persist Gate 2 review Markdown sheets atomically in French-first order.

    Args:
        run: Active `StudioRunState` providing `reviews_dir`, `revision`, and notes.
        blueprint: Synthesized `SceneBlueprint`.
        packs: Mapping of BCP-47 locale to `LocalizedScriptPack`.

    Returns:
        Mapping of BCP-47 locale to written review sheet file path.
    """
    notes_md = gs.render_review_notes(run.revision, run.human_notes)
    reviews_dir = Path(run.reviews_dir)
    paths: dict[str, str] = {}
    for loc, pack in packs.items():
        md = locale_pack.render_hitl_gate2_review_markdown(pack, blueprint) + notes_md
        paths[loc] = str(gs.write_gate2_review_sheet(reviews_dir, run.brief.brief_id, loc, md))
    return paths


async def snapshot_stage_a(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    blueprint: models.SceneBlueprint,
    packs: Mapping[str, locale_pack.LocalizedScriptPack],
) -> None:
    """Persist versioned Stage A `blueprint.json` and per-locale packs.

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState` storing `stage_a_artifacts`.
        blueprint: Synthesized `SceneBlueprint`.
        packs: Mapping of BCP-47 locale to `LocalizedScriptPack`.
    """
    # Tag artifacts with the active Stage A revision so Gate 2 revise loops keep history.
    meta_a = {"stage": "stage_a", "revision": str(run.revision)}
    await save_artifact_bytes(
        store,
        run,
        run.stage_a_artifacts,
        filename="blueprint.json",
        data=blueprint.model_dump_json(indent=2).encode("utf-8"),
        mime_type="application/json",
        metadata=meta_a,
    )
    # Snapshot each localized script pack in French-first insertion order.
    for loc, pack in packs.items():
        await save_artifact_bytes(
            store,
            run,
            run.stage_a_artifacts,
            filename=f"{loc}/locale_pack.json",
            data=pack.model_dump_json(indent=2).encode("utf-8"),
            mime_type="application/json",
            metadata=meta_a,
        )


async def snapshot_stage_b(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    buf: gs.LocaleBuffer,
    alignment: models.AlignmentTrack,
) -> None:
    """Persist Stage B `alignment.json` and `narration.wav` for a passing locale.

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState`.
        buf: Locale buffer receiving appended `artifact_refs`.
        alignment: Projected `AlignmentTrack` for `buf.locale`.
    """
    # Record the passing Stage B alignment track and synthesized narration audio.
    meta_b = {"stage": "stage_b", "attempt": str(buf.audio_tries)}
    await save_artifact_bytes(
        store,
        run,
        buf.artifact_refs,
        filename=f"{buf.locale}/alignment.json",
        data=alignment.model_dump_json(indent=2).encode("utf-8"),
        mime_type="application/json",
        metadata=meta_b,
    )
    # WAV persistence skips cleanly when fake TTS ports emit in-memory paths.
    await save_artifact_file(
        store,
        run,
        buf.artifact_refs,
        filename=f"{buf.locale}/narration.wav",
        raw_path=buf.audio_path,
        mime_type="audio/wav",
        metadata=meta_b,
    )


# Map VisualStyle to canonical scene artifact filename and MIME type.
def _scene_artifact_spec(visual_style: models.VisualStyle) -> tuple[str, str]:
    """Return `(filename, mime_type)` for a generated scene source artifact.

    Args:
        visual_style: Target `VisualStyle` engine for the active run.

    Returns:
        Two-tuple of `(filename, mime_type)` such as `("scene.tsx", "text/tsx")`.
    """
    if visual_style == models.VisualStyle.REMOTION_MOTION:
        return ("scene.tsx", "text/tsx")
    if visual_style == models.VisualStyle.CANVAS_THEATER:
        return ("scene.js", "text/javascript")
    return ("scene.py", "text/x-python")


async def snapshot_scene_coder(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    active: gs.LocaleBuffer,
    *,
    source: str,
    attempt: int,
    status: Literal["generated", "rejected"],
) -> None:
    """Persist a Stage C candidate scene snapshot (`scene.py`/`scene.tsx`/`scene.js`).

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState`.
        active: Active `LocaleBuffer` receiving appended `artifact_refs`.
        source: Python or JS/TSX scene source text to snapshot.
        attempt: 1-based SceneCoder attempt number.
        status: Snapshot status tag (`"generated"` or `"rejected"`).
    """
    # Preserve both accepted and static-guard-rejected drafts with style-aware extension.
    ext, mime = _scene_artifact_spec(run.visual_style)
    await save_artifact_bytes(
        store,
        run,
        active.artifact_refs,
        filename=f"{active.locale}/{ext}",
        data=source.encode("utf-8"),
        mime_type=mime,
        metadata={"stage": "scene_coder", "attempt": str(attempt), "status": status},
    )


async def snapshot_render(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    active: gs.LocaleBuffer,
    artifact: models.SceneArtifact,
    *,
    promote_final: bool,
) -> None:
    """Persist rendered contact sheet, captions, and preview/final MP4 when present.

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState`.
        active: Active `LocaleBuffer` receiving appended `artifact_refs`.
        artifact: Rendered `SceneArtifact` produced by `RendererPort`.
        promote_final: When True, snapshot MP4 as `preview.mp4`; else `final.mp4`.
    """
    # Derive sibling captions.srt path and distinguish -ql preview from direct final MP4.
    mp4_path = artifact.final_mp4_path or ""
    srt_path = str(Path(mp4_path).parent / "captions.srt") if mp4_path else None
    mp4_key = f"{active.locale}/preview.mp4" if promote_final else f"{active.locale}/final.mp4"
    meta_r = {"stage": "render"}
    # Snapshot contact sheet, sibling SRT captions, and MP4 output in order.
    await save_artifact_file(
        store,
        run,
        active.artifact_refs,
        filename=f"{active.locale}/contact_sheet.png",
        raw_path=artifact.contact_sheet_path,
        mime_type="image/png",
        metadata=meta_r,
    )
    # Persist captions alongside the contact sheet so rescue reviews have full context.
    await save_artifact_file(
        store,
        run,
        active.artifact_refs,
        filename=f"{active.locale}/captions.srt",
        raw_path=srt_path,
        mime_type="application/x-subrip",
        metadata=meta_r,
    )
    await save_artifact_file(
        store,
        run,
        active.artifact_refs,
        filename=mp4_key,
        raw_path=artifact.final_mp4_path,
        mime_type="video/mp4",
        metadata=meta_r,
    )


async def snapshot_promoted(
    store: studio_port.ArtifactStorePort | None,
    run: gs.StudioRunState,
    active: gs.LocaleBuffer,
    *,
    mp4_path: str | None,
    quality: Literal["qh", "ql_fallback"],
) -> None:
    """Persist promoted `-qh` MP4 + captions, or `-ql` fallback MP4 on promotion error.

    Args:
        store: Optional versioned `ArtifactStorePort`.
        run: Active `StudioRunState`.
        active: Active `LocaleBuffer` receiving appended `artifact_refs`.
        mp4_path: Final or fallback MP4 path.
        quality: Promotion quality tag (`"qh"` or `"ql_fallback"`).
    """
    # Always publish the final.mp4 artifact, marking -ql fallback clearly in metadata.
    meta_p = {"stage": "promote_final", "quality": quality}
    await save_artifact_file(
        store,
        run,
        active.artifact_refs,
        filename=f"{active.locale}/final.mp4",
        raw_path=mp4_path,
        mime_type="video/mp4",
        metadata=meta_p,
    )
    # Only re-snapshot captions when -qh promotion itself produced a fresh render tree.
    if quality == "qh":
        p_mp4 = mp4_path or ""
        p_srt = str(Path(p_mp4).parent / "captions.srt") if p_mp4 else None
        await save_artifact_file(
            store,
            run,
            active.artifact_refs,
            filename=f"{active.locale}/captions.srt",
            raw_path=p_srt,
            mime_type="application/x-subrip",
            metadata=meta_p,
        )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "save_artifact_bytes",
    "save_artifact_file",
    "snapshot_promoted",
    "snapshot_render",
    "snapshot_scene_coder",
    "snapshot_stage_a",
    "snapshot_stage_b",
    "write_stage_a_review_sheets",
]
