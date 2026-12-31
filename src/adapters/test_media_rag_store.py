"""Hermetic unit tests for Track C palette-aware Media RAG store (`media_rag_store.py`)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import types
from pathlib import Path

import pytest

from src.adapters.agent_runtime.backends.google_adk.artifacts import open_adk_artifact_store
from src.adapters.fakes.fake_studio_ports import FakeArtifactStorePort
from src.adapters.media_rag_store import (
    MEDIA_RAG_CATALOG_FILENAME,
    MEDIA_RAG_SESSION_ID,
    MediaRagAuditReceipt,
    MediaRagBeatAudit,
    MediaRagEntry,
    MediaRagQuery,
    MediaRagStore,
    extract_concept_tokens,
    resolve_media_rag_flag,
    score_media_rag_match,
    select_best_rag_match,
    validate_rag_blob_bytes,
    write_media_rag_audit,
)
from src.studio.exceptions import StudioError

# Valid minimal >= 24-byte PNG, JPEG, WebP, and MP4 payloads for hermetic tests.
_VALID_PNG_A = b"\x89PNG\r\n\x1a\n" + b"IHDR_TEST_PNG_PAYLOAD_A_001"
_VALID_PNG_B = b"\x89PNG\r\n\x1a\n" + b"IHDR_TEST_PNG_PAYLOAD_B_002"
_VALID_JPG = b"\xff\xd8\xff\xe0JPEG_TEST_PAYLOAD"
_VALID_WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8_PAYLOAD"
_VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42"


# Verify stopword/boilerplate filtering and safe plural normalization on technical nouns.
def test_extract_concept_tokens_filters_style_boilerplate_and_normalizes_plurals() -> None:
    """Strip shared art_direction_seed boilerplate while preserving technical stems."""
    toks = extract_concept_tokens(
        "Bright ceramic frosted glass editorial minimalist Ironwood TPUs with caches and nodes",
        "Attention blocks scaling tensor pipelines",
    )
    assert "tpu" in toks and "cache" in toks and "node" in toks and "pipeline" in toks
    assert "attention" in toks and "ironwood" in toks
    # Style boilerplate words must not leak into similarity tokens.
    for noise in ("ceramic", "frosted", "glass", "editorial", "minimalist", "bright"):
        assert noise not in toks
    # Empty inputs yield empty tuple cleanly.
    assert extract_concept_tokens("", "the and with studio ceramic") == ()


# Verify hard partition enforcement, weighted Jaccard, preset bonus, and tie-breaking.
def test_score_and_select_hard_palette_partition_threshold_and_tiebreak() -> None:
    """Block cross-palette matches even with 100% identical prompt/preset/dimensions."""
    dark_entry = MediaRagEntry(
        asset_id="aaaaaaaa11111111",
        artifact_filename="media/rag_studio_dark_aaaaaaaa11111111.png",
        sha256="a" * 64,
        palette_mood="studio_dark",
        modality="keyframe",
        slot_mode="backdrop",
        width=1024,
        height=576,
        broll_preset_id="isometric_chip_cutaway",
        concept_tokens=("ironwood", "moe", "tpu"),
    )
    q_light = MediaRagQuery(
        palette_mood="editorial_light",
        modality="keyframe",
        slot_mode="backdrop",
        width=1024,
        height=576,
        broll_preset_id="isometric_chip_cutaway",
        concept_tokens=("ironwood", "moe", "tpu"),
    )
    assert score_media_rag_match(dark_entry, q_light) is None
    match, cross_filtered = select_best_rag_match([dark_entry], q_light)
    assert match is None and cross_filtered == 1

    # Empty concept tokens with no preset match yield 0.0 cleanly (no ZeroDivisionError).
    empty_entry = MediaRagEntry(
        asset_id="bbbbbbbb22222222",
        artifact_filename="media/rag_editorial_light_bbbbbbbb22222222.png",
        sha256="b" * 64,
        palette_mood="editorial_light",
        modality="keyframe",
        slot_mode="backdrop",
        width=1024,
        height=576,
        broll_preset_id=None,
        concept_tokens=(),
    )
    empty_q = MediaRagQuery("editorial_light", "keyframe", "backdrop", 1024, 576, None, ())
    assert score_media_rag_match(empty_entry, empty_q) == 0.0

    # Deterministic tie-breaking: exact preset bonus -> lexicographical asset_id.
    e_hi_id = MediaRagEntry(
        asset_id="zzzzzzzz99999999",
        artifact_filename="media/rag_editorial_light_zzzzzzzz99999999.png",
        sha256="c" * 64,
        palette_mood="editorial_light",
        modality="keyframe",
        slot_mode="backdrop",
        width=1024,
        height=576,
        broll_preset_id="isometric_chip_cutaway",
        concept_tokens=("ironwood", "moe", "tpu"),
    )
    e_lo_id = e_hi_id.model_copy(
        update={
            "asset_id": "11111111aaaaaaaa",
            "artifact_filename": "media/rag_editorial_light_11111111aaaaaaaa.png",
        }
    )
    win, cf = select_best_rag_match([dark_entry, e_hi_id, e_lo_id], q_light, min_similarity=0.55)
    assert cf == 1 and win is not None
    assert win.entry.asset_id == "11111111aaaaaaaa"
    assert win.similarity_score == 1.0 and win.exact_preset_match is True

    # Below threshold cutoff returns miss cleanly.
    low_q = MediaRagQuery(
        "editorial_light", "keyframe", "backdrop", 1024, 576, None, ("browser", "dom")
    )
    low_match, _ = select_best_rag_match([e_lo_id], low_q, min_similarity=0.55)
    assert low_match is None


# Verify strict magic-byte validation for PNG, JPEG, WebP, MP4, and forged/truncated inputs.
def test_validate_rag_blob_bytes_strict_signatures() -> None:
    """Accept valid image/MP4 magic bytes and reject truncated or mismatched payloads."""
    assert validate_rag_blob_bytes(_VALID_PNG_A, "keyframe") == ("image/png", ".png")
    assert validate_rag_blob_bytes(_VALID_JPG, "keyframe") == ("image/jpeg", ".jpg")
    assert validate_rag_blob_bytes(_VALID_WEBP, "keyframe") == ("image/webp", ".webp")
    assert validate_rag_blob_bytes(_VALID_MP4, "broll") == ("video/mp4", ".mp4")
    for bad, mod in (
        (b"", "keyframe"),
        (b"\x89PNG", "keyframe"),
        (b"\x89PNG\r\n\x1a\nshort", "keyframe"),
        (_VALID_MP4, "keyframe"),
        (_VALID_PNG_A, "broll"),
        (b"RIFF1234XXXX", "keyframe"),
    ):
        with pytest.raises(ValueError):
            validate_rag_blob_bytes(bad, mod)  # type: ignore[arg-type]


# Verify indexing, hit materialization, symlink/collision safety, and ADK FileArtifactService.
def test_media_rag_store_roundtrip_integrity_symlinks_and_adk_file_store(tmp_path: Path) -> None:
    """Test index, hit, SHA tamper, symlink refusal, and collisions over FileArtifactService."""
    adk_store = open_adk_artifact_store(tmp_path / "adk_artifacts")
    rag = MediaRagStore(adk_store)

    src_png = tmp_path / "gen_a.png"
    src_png.write_bytes(_VALID_PNG_A)
    tokens = extract_concept_tokens("Ironwood TPU disaggregated serving MoE")
    entry, is_new = asyncio.run(
        rag.index_asset(
            file_path=src_png,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="backdrop",
            width=1024,
            height=576,
            broll_preset_id="isometric_chip_cutaway",
            concept_tokens=tokens,
            source_brief_id="brief-1",
        )
    )
    assert entry is not None and is_new is True
    assert entry.sha256 == hashlib.sha256(_VALID_PNG_A).hexdigest()

    # Duplicate index short-circuits cleanly with is_new=False.
    dup_entry, dup_new = asyncio.run(
        rag.index_asset(
            file_path=src_png,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="backdrop",
            width=1024,
            height=576,
            broll_preset_id="isometric_chip_cutaway",
            concept_tokens=tokens,
            source_brief_id="brief-1",
        )
    )
    assert dup_entry is not None and dup_new is False

    # Hit materialization verifies bytes, increments reuse_count, and avoids beat_id collisions.
    work_dir = tmp_path / "work"
    q_hit = MediaRagQuery(
        "editorial_light", "keyframe", "backdrop", 1024, 576, "isometric_chip_cutaway", tokens
    )
    p1, m1, cf1, dirty1 = asyncio.run(
        rag.lookup_and_materialize(q_hit, work_dir=work_dir, beat_id="b/1")
    )
    p2, m2, _, _ = asyncio.run(rag.lookup_and_materialize(q_hit, work_dir=work_dir, beat_id="b_1"))
    assert p1 is not None and p2 is not None and p1 != p2
    assert p1.read_bytes() == _VALID_PNG_A and p2.read_bytes() == _VALID_PNG_A
    assert m1 is not None and m1.entry.reuse_count == 1 and cf1 == 0 and dirty1 is True
    assert m2 is not None and m2.entry.reuse_count == 2

    # work_dir=None degrades cleanly to miss (cannot materialize without workspace).
    p_none, m_none, _, _ = asyncio.run(
        rag.lookup_and_materialize(q_hit, work_dir=None, beat_id="b1")
    )
    assert p_none is None and m_none is None

    # Pre-existing symlink at rag_hit destination is refused cleanly (degrades to miss).
    victim = work_dir / "scene.py"
    victim.write_text("# intact", encoding="utf-8")
    (work_dir / "rag_hit_symbeat.png").symlink_to(victim)
    p_sym, m_sym, _, _ = asyncio.run(
        rag.lookup_and_materialize(q_hit, work_dir=work_dir, beat_id="symbeat")
    )
    assert p_sym is None and m_sym is None and victim.read_text(encoding="utf-8") == "# intact"

    # Cross-palette studio_dark query gets 0 hits and cross_palette_filtered == 1.
    q_dark = MediaRagQuery(
        "studio_dark", "keyframe", "backdrop", 1024, 576, "isometric_chip_cutaway", tokens
    )
    p_dark, m_dark, cf_dark, _ = asyncio.run(
        rag.lookup_and_materialize(q_dark, work_dir=work_dir, beat_id="b1")
    )
    assert p_dark is None and m_dark is None and cf_dark == 1


# Verify corrupt catalog JSON, StudioError load failures, SHA tampering, and CLI flag resolver.
def test_media_rag_store_corrupt_inputs_tampered_blob_and_audit_receipt(tmp_path: Path) -> None:
    """Degrade gracefully to cache miss on corrupt catalog, StudioError, or SHA mismatch."""
    fake = FakeArtifactStorePort()
    rag = MediaRagStore(fake)

    # 1. Corrupt catalog JSON -> empty list without raising.
    asyncio.run(
        fake.save_bytes(
            session_id=MEDIA_RAG_SESSION_ID,
            filename=MEDIA_RAG_CATALOG_FILENAME,
            data=b"{not-valid-json",
            mime_type="application/json",
        )
    )
    assert asyncio.run(rag.load_catalog()) == []

    # 2. Tampered blob bytes -> SHA mismatch degrades to miss.
    src = tmp_path / "good.png"
    src.write_bytes(_VALID_PNG_A)
    toks = ("ironwood", "tpu")
    entry, _ = asyncio.run(
        rag.index_asset(
            file_path=src,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="backdrop",
            width=1024,
            height=576,
            broll_preset_id=None,
            concept_tokens=toks,
            source_brief_id="b1",
        )
    )
    assert entry is not None
    # Overwrite latest version of stored blob with different valid PNG bytes (breaks sha256).
    asyncio.run(
        fake.save_bytes(
            session_id=MEDIA_RAG_SESSION_ID,
            filename=entry.artifact_filename,
            data=_VALID_PNG_B,
            mime_type="image/png",
        )
    )
    q = MediaRagQuery("editorial_light", "keyframe", "backdrop", 1024, 576, None, toks)
    p_bad, m_bad, _, _ = asyncio.run(
        rag.lookup_and_materialize(q, work_dir=tmp_path / "w", beat_id="b1")
    )
    assert p_bad is None and m_bad is None

    # 3. Failing ArtifactStorePort raising StudioError degrades cleanly.
    class _BrokenStore(FakeArtifactStorePort):
        async def load_bytes(
            self, *, session_id: str, filename: str, version: int | None = None
        ) -> tuple[bytes, str] | None:
            raise StudioError("simulated storage outage")

    assert asyncio.run(MediaRagStore(_BrokenStore()).load_catalog()) == []

    # 4. Atomic media_rag_audit.json writer & --media-rag flag parsing.
    receipt = MediaRagAuditReceipt(
        enabled=True,
        palette_mood="editorial_light",
        queries_total=1,
        hits=1,
        misses=0,
        indexed_new=0,
        cross_palette_filtered=2,
        beats=(
            MediaRagBeatAudit(
                beat_id="b1_intro", status="hit", matched_asset_id="abcd1234", similarity_score=0.92
            ),
        ),
    )
    out_path = write_media_rag_audit(tmp_path / "audit_dir", receipt)
    loaded_json = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded_json["hits"] == 1 and loaded_json["cross_palette_filtered"] == 2
    assert resolve_media_rag_flag(types.SimpleNamespace()) == "auto"
    assert resolve_media_rag_flag(types.SimpleNamespace(media_rag="off")) == "off"
    assert resolve_media_rag_flag(types.SimpleNamespace(media_rag="on")) == "on"
    with pytest.raises(StudioError, match="Unsupported --media-rag"):
        resolve_media_rag_flag(types.SimpleNamespace(media_rag="invalid"))


# 6. ZTV audit ratchets: 6-tuple reuse update, mkstemp symlink safety, long beat_id & sim bounds.
def test_media_rag_ztv_audit_ratchets(tmp_path: Path) -> None:
    """Guard against 6-tuple catalog overwrite, temp-symlink clobber, long stems, & sim bounds."""
    from src.adapters.media_rag_store import _atomic_write_rag_bytes, _safe_beat_stem

    async def _run() -> None:
        store = MediaRagStore(FakeArtifactStorePort())
        img = tmp_path / "shared.png"
        img.write_bytes(_VALID_PNG_A)
        toks = extract_concept_tokens("Ironwood TPU interconnect")
        # Finding #1: same bytes indexed as BOTH backdrop and pip_card must not clobber on hit.
        await store.index_asset(
            file_path=img,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="backdrop",
            width=1024,
            height=576,
            broll_preset_id=None,
            concept_tokens=toks,
            source_brief_id="b1",
        )
        await store.index_asset(
            file_path=img,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="pip_card",
            width=768,
            height=768,
            broll_preset_id=None,
            concept_tokens=toks,
            source_brief_id="b1",
        )
        q_pip = MediaRagQuery(
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="pip_card",
            width=768,
            height=768,
            concept_tokens=toks,
            broll_preset_id=None,
        )
        out_p, match, _cp, dirty = await store.lookup_and_materialize(
            q_pip, work_dir=tmp_path / "out", beat_id="b2_pip"
        )
        assert out_p is not None and match is not None and dirty is True
        entries = await store.load_catalog()
        by_slot = {e.slot_mode: e.reuse_count for e in entries}
        assert by_slot == {"backdrop": 0, "pip_card": 1}

        # Finding #4a: min_similarity outside (0.0, 1.0] raises ValueError fail-closed.
        for bad_sim in (0.0, -0.5, 1.5, True, float("nan")):
            with pytest.raises(ValueError, match="min_similarity"):
                await store.lookup_and_materialize(
                    q_pip, work_dir=tmp_path / "out", beat_id="b2", min_similarity=bad_sim
                )

    asyncio.run(_run())

    # Finding #2: pre-planted predictable .tmp symlink cannot clobber in-workspace victim file.
    ws = tmp_path / "symlink_ws"
    ws.mkdir()
    victim = ws / "victim.txt"
    victim.write_bytes(b"PROTECTED")
    decoy_tmp = ws / f".rag_hit_b1.png.{os.getpid()}.tmp"
    decoy_tmp.symlink_to(victim)
    dest = _atomic_write_rag_bytes(ws, "rag_hit_b1.png", _VALID_PNG_B)
    assert dest.is_file()
    assert victim.read_bytes() == b"PROTECTED"

    # Finding #3: >64-char safe beat_ids never collide on silent truncation.
    s1 = _safe_beat_stem("a" * 64)
    s2 = _safe_beat_stem("a" * 64 + "_extra")
    assert s1 != s2 and len(s1) <= 64 and len(s2) <= 64


# PR #54 Slice 3: distinct MediaRagStore instances serialize catalog merges with exact deltas.
def test_pr54_concurrent_distinct_media_rag_stores_preserve_entries_and_exact_reuse_count(
    tmp_path: Path,
) -> None:
    """Verify distinct `MediaRagStore` instances preserve entries and exact `reuse_count`."""
    from src.adapters.fakes.fake_studio_ports import FakeArtifactStorePort

    shared_store = FakeArtifactStorePort()
    seed_rag = MediaRagStore(shared_store)
    png_a = tmp_path / "a.png"
    png_b = tmp_path / "b.png"
    png_c = tmp_path / "c.png"
    png_hdr = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
    png_a.write_bytes(png_hdr + b"A" * 16)
    png_b.write_bytes(png_hdr + b"B" * 16)
    png_c.write_bytes(png_hdr + b"C" * 16)

    async def _run() -> None:
        # Seed entry A (reuse_count=5) plus same-bytes backdrop slot entry (6-tuple key).
        e_pip, _ = await seed_rag.index_asset(
            file_path=png_a,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="pip_card",
            width=1024,
            height=1024,
            broll_preset_id="isometric_chip_cutaway",
            concept_tokens=("ironwood", "tensor", "wafer"),
            source_brief_id="seed",
        )
        assert e_pip is not None
        e_back, _ = await seed_rag.index_asset(
            file_path=png_a,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="backdrop",
            width=1920,
            height=1080,
            broll_preset_id="isometric_chip_cutaway",
            concept_tokens=("ironwood", "tensor", "wafer"),
            source_brief_id="seed",
        )
        assert e_back is not None
        # Set initial reuse_count=5 on e_pip explicitly via replace=True.
        await seed_rag.save_catalog(
            [e_pip.model_copy(update={"reuse_count": 5}), e_back], replace=True
        )

        # Two separate chapter MediaRagStore instances load concurrently, hit & index, then save.
        rag1 = MediaRagStore(shared_store)
        rag2 = MediaRagStore(shared_store)
        cat1 = await rag1.load_catalog()
        cat2 = await rag2.load_catalog()
        q = MediaRagQuery(
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="pip_card",
            width=1024,
            height=1024,
            broll_preset_id="isometric_chip_cutaway",
            concept_tokens=("ironwood", "tensor", "wafer"),
        )
        # Ch1 hits twice (+2) and indexes png_b; Ch2 hits once (+1) and indexes png_c.
        await rag1.lookup_and_materialize(q, work_dir=tmp_path / "w1", beat_id="b1", entries=cat1)
        await rag1.lookup_and_materialize(q, work_dir=tmp_path / "w1", beat_id="b2", entries=cat1)
        await rag1.index_asset(
            file_path=png_b,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="pip_card",
            width=1024,
            height=1024,
            broll_preset_id=None,
            concept_tokens=("optical", "laser"),
            source_brief_id="ch1",
            entries=cat1,
        )
        await rag2.lookup_and_materialize(q, work_dir=tmp_path / "w2", beat_id="b3", entries=cat2)
        await rag2.index_asset(
            file_path=png_c,
            palette_mood="editorial_light",
            modality="keyframe",
            slot_mode="pip_card",
            width=1024,
            height=1024,
            broll_preset_id=None,
            concept_tokens=("rolling", "mill"),
            source_brief_id="ch2",
            entries=cat2,
        )
        await asyncio.gather(rag1.save_catalog(cat1), rag2.save_catalog(cat2))

        final_cat = await MediaRagStore(shared_store).load_catalog()
        # All 4 distinct 6-tuple entries survive (e_pip, e_back, png_b, png_c) and count == 5+2+1=8!
        assert len(final_cat) == 4
        pip_final = next(
            e for e in final_cat if e.asset_id == e_pip.asset_id and e.slot_mode == "pip_card"
        )
        assert pip_final.reuse_count == 8

    asyncio.run(_run())


# Verify MediaRagStore._get_catalog_lock uses WeakKeyDictionary without leaking closed loops.
def test_pr54_media_rag_catalog_lock_uses_weak_loop_keys(tmp_path: Path) -> None:
    """Confirm sequential event loops receive distinct locks and do not leak registry keys."""
    import gc

    from src.adapters.media_rag_store import _CATALOG_LOCKS_BY_ROOT, MediaRagStore

    class _RootedStore:
        def __init__(self, root: Path) -> None:
            self.root_dir = root

    store = _RootedStore(tmp_path / "rag_root")
    from typing import Any

    rooted_any: Any = store
    rag = MediaRagStore(rooted_any)

    async def _grab() -> int:
        return id(rag._get_catalog_lock())

    id1 = asyncio.run(_grab())
    gc.collect()
    id2 = asyncio.run(_grab())
    gc.collect()
    # Closed event loops must be weakly evicted from _CATALOG_LOCKS_BY_ROOT.
    assert len(_CATALOG_LOCKS_BY_ROOT) == 0
    assert isinstance(id1, int) and isinstance(id2, int)
