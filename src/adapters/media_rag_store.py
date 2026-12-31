"""Track C zero-VRAM, palette-aware Media RAG store over `ArtifactStorePort`.

Provides deterministic stopword/style-filtered concept tokenization, hard
partitioning by `(palette_mood, modality, slot_mode, width, height)`, weighted
Jaccard + `broll_preset_id` similarity scoring, strict SHA-256 & magic-byte
integrity verification, symlink/traversal-safe materialization, and atomic
`media_rag_audit.json` telemetry receipts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, ValidationError

from src.adapters.ffmpeg_media_finalizer import atomic_write_text
from src.curation.content_normalizer import normalize_unicode_nfc
from src.ports.media_worker_port import VideoClipResult, VisualAssetResult
from src.ports.studio_port import ArtifactStorePort
from src.studio.exceptions import StudioError

_logger = logging.getLogger(__name__)
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

# Shared cross-episode namespace & catalog key compliant with AdkArtifactStoreAdapter regexes.
MEDIA_RAG_SESSION_ID = "media_rag_library"
MEDIA_RAG_CATALOG_FILENAME = "media/rag_catalog_v1.json"
DEFAULT_MEDIA_RAG_MIN_SIMILARITY = 0.55

# Defensive memory & DoS ceilings well below ADK's 250 MiB artifact cap.
_MAX_CATALOG_BYTES = 2 * 1024 * 1024
_MAX_CATALOG_ENTRIES = 5000
_MAX_RAG_BLOB_BYTES = 50 * 1024 * 1024
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_SAFE_BEAT_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"


# Build compact frozensets of lowercase words without multi-hundred-line literals.
def _word_set(raw: str) -> frozenset[str]:
    """Split whitespace-delimited lowercase tokens into an immutable frozenset."""
    return frozenset(raw.split())


# Common English stopwords plus shared art_direction_seed style boilerplate excluded from matching.
_STOP_AND_STYLE_WORDS: frozenset[str] = _word_set(
    "about across after against all aluminum and any are backdrop background beat between "
    "bright brushed but card center ceramic clean composition crisp dark deep editorial every "
    "for from frosted glass glow highlight illustration ink into isometric its ivory layout "
    "light lit minimalist modern not obsidian off one only open over palette paper porcelain "
    "render scene shadow show slate soft space studio subtle surface technical that the their "
    "them then these this through two under using visual warm white wide with without zero"
)

type RagPaletteMood = Literal["editorial_light", "studio_dark"]
type RagModality = Literal["keyframe", "broll"]
type RagSlotMode = Literal["backdrop", "pip_card"]


# Immutable JSON-persisted catalog record partitioned by palette_mood & dimensions.
class MediaRagEntry(BaseModel):
    """Single content-addressed asset entry inside `media/rag_catalog_v1.json`."""

    model_config = _STRICT_CONFIG

    asset_id: str = Field(min_length=8, max_length=64)
    artifact_filename: str = Field(min_length=5, max_length=128)
    sha256: str = Field(min_length=64, max_length=64)
    palette_mood: RagPaletteMood
    modality: RagModality
    slot_mode: RagSlotMode
    width: StrictInt = Field(ge=64, le=4096)
    height: StrictInt = Field(ge=64, le=4096)
    broll_preset_id: str | None = None
    concept_tokens: tuple[str, ...] = ()
    source_brief_id: str = ""
    created_at_utc: str = ""
    reuse_count: StrictInt = Field(default=0, ge=0)


# Per-beat Media RAG lookup outcome written inside work_dir/media_rag_audit.json.
class MediaRagBeatAudit(BaseModel):
    """Per-beat Media RAG hit, miss, or skipped record."""

    model_config = _STRICT_CONFIG

    beat_id: str = Field(min_length=1)
    status: Literal["hit", "miss", "skipped"]
    matched_asset_id: str | None = None
    similarity_score: StrictFloat = Field(default=0.0, ge=0.0, le=1.0)


# Scene-level Media RAG audit summary persisted atomically as media_rag_audit.json.
class MediaRagAuditReceipt(BaseModel):
    """Atomic per-scene Media RAG telemetry receipt (`work_dir/media_rag_audit.json`)."""

    model_config = _STRICT_CONFIG

    enabled: bool
    palette_mood: RagPaletteMood
    queries_total: StrictInt = Field(default=0, ge=0)
    hits: StrictInt = Field(default=0, ge=0)
    misses: StrictInt = Field(default=0, ge=0)
    indexed_new: StrictInt = Field(default=0, ge=0)
    cross_palette_filtered: StrictInt = Field(default=0, ge=0)
    beats: tuple[MediaRagBeatAudit, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain JSON-safe dictionary."""
        return self.model_dump(mode="json")


# Internal query parameters matching hard partition filters and similarity inputs.
@dataclass(frozen=True, slots=True)
class MediaRagQuery:
    """Deterministic query against `MediaRagStore` hard partitions & concept tokens."""

    palette_mood: RagPaletteMood
    modality: RagModality
    slot_mode: RagSlotMode
    width: int
    height: int
    broll_preset_id: str | None
    concept_tokens: tuple[str, ...]


# Internal scored candidate selected by deterministic tie-breaking.
@dataclass(frozen=True, slots=True)
class MediaRagMatch:
    """Winning `MediaRagEntry` paired with its similarity score and preset match flag."""

    entry: MediaRagEntry
    similarity_score: float
    exact_preset_match: bool


# Normalize singular/plural English technical nouns without mangling -e stems (cache/node).
_SINGULAR_S_WORDS: frozenset[str] = _word_set(
    "axis basis bias bonus canvas corpus focus macos minus plus radius series status this thus"
)


def _normalize_token(tok: str) -> str:
    """Apply conservative plural normalization (`ies->y`, safe trailing `-s`)."""
    if len(tok) >= 6 and tok.endswith("ies"):
        return f"{tok[:-3]}y"
    if (
        len(tok) >= 4
        and tok.endswith("s")
        and not tok.endswith(("ss", "is", "js", "ts"))
        and tok not in _SINGULAR_S_WORDS
    ):
        return tok[:-1]
    return tok


# Extract normalized, stopword/style-filtered concept tokens from visual intent & prompt.
def extract_concept_tokens(*texts: str) -> tuple[str, ...]:
    """Derive sorted unique technical concept tokens from one or more prompt texts.

    Args:
        *texts: Raw `visual_intent` and/or cue prompt strings.

    Returns:
        Sorted deduplicated tuple of normalized lowercase concept tokens.
    """
    tokens: set[str] = set()
    for raw in texts:
        if not raw:
            continue
        cleaned = normalize_unicode_nfc(raw).lower()
        for match in _WORD_RE.finditer(cleaned):
            tok = _normalize_token(match.group(0))
            if len(tok) >= 2 and tok not in _STOP_AND_STYLE_WORDS:
                tokens.add(tok)
    return tuple(sorted(tokens))


# Verify strict image/MP4 magic bytes and derive canonical `(mime_type, ext)`.
def validate_rag_blob_bytes(data: bytes, modality: RagModality) -> tuple[str, str]:
    """Validate binary payload magic bytes against `modality` and return `(mime, ext)`.

    Args:
        data: Raw binary image or MP4 bytes.
        modality: Expected asset modality (`"keyframe"` or `"broll"`).

    Returns:
        Two-tuple `(mime_type, file_extension)` derived strictly from verified bytes.

    Raises:
        ValueError: If payload is empty, oversized, truncated, or mismatches `modality`.
    """
    if not data or len(data) > _MAX_RAG_BLOB_BYTES:
        raise ValueError(f"RAG blob size {len(data)} outside (0, {_MAX_RAG_BLOB_BYTES}].")
    if modality == "keyframe":
        if len(data) >= 24 and data[:8] == _PNG_SIG:
            return "image/png", ".png"
        if len(data) >= 4 and data[:3] == b"\xff\xd8\xff":
            return "image/jpeg", ".jpg"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp", ".webp"
        raise ValueError("Invalid or truncated keyframe image magic bytes.")
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4", ".mp4"
    raise ValueError("Invalid or truncated B-roll MP4 magic bytes.")


# Compute deterministic weighted Jaccard + exact broll_preset_id bonus after hard filters.
def score_media_rag_match(entry: MediaRagEntry, query: MediaRagQuery) -> float | None:
    """Return `[0.0, 1.0]` similarity score when hard partition filters match, else `None`.

    Args:
        entry: Indexed `MediaRagEntry` candidate.
        query: Active `MediaRagQuery`.

    Returns:
        Deterministic float score in `[0.0, 1.0]`, or `None` if any hard partition mismatches.
    """
    # Enforce all four mandatory hard partitions before computing concept overlap.
    if (
        entry.palette_mood != query.palette_mood
        or entry.modality != query.modality
        or entry.slot_mode != query.slot_mode
        or entry.width != query.width
        or entry.height != query.height
    ):
        return None
    set_e = frozenset(entry.concept_tokens)
    set_q = frozenset(query.concept_tokens)
    union_len = len(set_e | set_q)
    jaccard = (len(set_e & set_q) / union_len) if union_len > 0 else 0.0
    preset_bonus = (
        0.25 if (entry.broll_preset_id and entry.broll_preset_id == query.broll_preset_id) else 0.0
    )
    return round(min(1.0, 0.75 * jaccard + preset_bonus), 6)


# Pick deterministic highest-scoring match and count cross-palette partition rejections.
def select_best_rag_match(
    entries: Sequence[MediaRagEntry],
    query: MediaRagQuery,
    *,
    min_similarity: float = DEFAULT_MEDIA_RAG_MIN_SIMILARITY,
) -> tuple[MediaRagMatch | None, int]:
    """Select the highest-scoring eligible entry and count cross-palette rejections.

    Args:
        entries: Candidate catalog entries.
        query: Target `MediaRagQuery`.
        min_similarity: Minimum similarity score required for a hit (`(0.0, 1.0]`).

    Returns:
        Pair `(winning_match_or_none, cross_palette_filtered_count)`.
    """
    cross_palette = 0
    candidates: list[MediaRagMatch] = []
    for entry in entries:
        # Count entries matching modality/slot/dimensions that were blocked strictly by palette.
        if (
            entry.palette_mood != query.palette_mood
            and entry.modality == query.modality
            and entry.slot_mode == query.slot_mode
            and entry.width == query.width
            and entry.height == query.height
        ):
            cross_palette += 1
            continue
        score = score_media_rag_match(entry, query)
        if score is None or score < min_similarity:
            continue
        exact_preset = bool(
            entry.broll_preset_id and entry.broll_preset_id == query.broll_preset_id
        )
        candidates.append(MediaRagMatch(entry, score, exact_preset))
    if not candidates:
        return None, cross_palette
    # Deterministic tie-breaking: highest score -> exact preset match -> lexical asset_id.
    candidates.sort(
        key=lambda m: (-round(m.similarity_score, 6), not m.exact_preset_match, m.entry.asset_id)
    )
    return candidates[0], cross_palette


# Sanitize beat_id into a traversal-free, collision-safe stem for `rag_hit_<stem><ext>`.
def _safe_beat_stem(beat_id: str) -> str:
    """Sanitize `beat_id` with a 6-char SHA-256 suffix whenever normalization modifies it."""
    cleaned = _SAFE_BEAT_CHARS_RE.sub("_", beat_id.strip()).replace("..", "_").strip("._-")
    if not cleaned:
        cleaned = "beat"
    if cleaned != beat_id or len(cleaned) > 64:
        suffix = hashlib.sha256(beat_id.encode("utf-8")).hexdigest()[:6]
        cleaned = f"{cleaned[:57]}_{suffix}"
    return cleaned


# Write binary bytes atomically inside work_dir while rejecting symlinks & escapes.
def _atomic_write_rag_bytes(work_dir: Path, filename: str, data: bytes) -> Path:
    """Atomically materialize verified RAG bytes into `work_dir / filename`."""
    root = work_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    dest_raw = root / filename
    # Reject pre-existing symlinks before resolve() so in-workspace targets cannot be clobbered.
    if dest_raw.is_symlink():
        raise StudioError(f"Refusing to overwrite symlink at RAG destination: {dest_raw}")
    dest = dest_raw.resolve()
    if not dest.is_relative_to(root):
        raise StudioError(f"RAG destination {dest} escapes workspace {root}.")
    # Allocate an unpredictable O_EXCL temp file inside root to defeat temp-symlink clobbering.
    fd, raw_tmp = tempfile.mkstemp(dir=root, prefix=f".{filename}.", suffix=".tmp")
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


# Persist MediaRagAuditReceipt atomically as `work_dir/media_rag_audit.json`.
def write_media_rag_audit(work_dir: Path, receipt: MediaRagAuditReceipt) -> Path:
    """Write `work_dir/media_rag_audit.json` atomically using `atomic_write_text`."""
    payload = json.dumps(receipt.to_dict(), indent=2, ensure_ascii=False) + "\n"
    return atomic_write_text(work_dir / "media_rag_audit.json", work_dir, payload)


# Parse CLI `--media-rag auto|on|off` flag fail-closed while preserving legacy callers.
def resolve_media_rag_flag(args: Any) -> Literal["auto", "on", "off"]:
    """Resolve effective `--media-rag` mode from CLI args (defaults to `"auto"`).

    Args:
        args: Parsed CLI namespace (or legacy `SimpleNamespace` without `media_rag`).

    Returns:
        Canonical token: `"auto"`, `"on"`, or `"off"`.

    Raises:
        StudioError: If `--media-rag` holds an unsupported value.
    """
    raw = getattr(args, "media_rag", None)
    if raw is None:
        return "auto"
    mode = str(raw).strip().lower()
    if mode not in {"auto", "on", "off"}:
        raise StudioError(f"Unsupported --media-rag value: {raw!r}; expected auto, on, or off.")
    return cast(Literal["auto", "on", "off"], mode)


_RagEntryKey = tuple[str, RagPaletteMood, RagModality, RagSlotMode, int, int]
# Loop-aware lock registries shared across distinct MediaRagStore instances on one store.
_CATALOG_LOCKS_BY_ROOT: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()
_CATALOG_LOCKS_BY_OBJ: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakKeyDictionary[object, asyncio.Lock]
] = weakref.WeakKeyDictionary()


# Canonical 6-tuple uniqueness key preventing slot/dimension collisions in catalog merges.
def _entry_key(entry: MediaRagEntry) -> _RagEntryKey:
    """Return full 6-tuple partition key for `entry`."""
    return (
        entry.asset_id,
        entry.palette_mood,
        entry.modality,
        entry.slot_mode,
        entry.width,
        entry.height,
    )


# Resolve canonical root_dir if backed by FileArtifactService so separate handles share one lock.
def _store_root_key(store: ArtifactStorePort) -> str | None:
    """Return resolved filesystem root path string for file-backed stores, else None."""
    svc = getattr(store, "_service", None)
    root = getattr(svc, "root_dir", None) or getattr(store, "root_dir", None)
    if root is None:
        return None
    try:
        return str(Path(root).resolve())
    except OSError:
        return str(root)


# Content-addressed, palette-partitioned Media RAG store backed by ArtifactStorePort.
class MediaRagStore:
    """Deterministic zero-VRAM Media RAG index persisted inside `ArtifactStorePort`."""

    def __init__(self, artifact_store: ArtifactStorePort) -> None:
        """Bind `MediaRagStore` to a shared `ArtifactStorePort` instance."""
        self._store = artifact_store
        self._pending_reuse_deltas: dict[_RagEntryKey, int] = {}
        self._fallback_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def _get_catalog_lock(self) -> asyncio.Lock:
        """Return the shared event-loop `asyncio.Lock` serializing catalog writes."""
        loop = asyncio.get_running_loop()
        root_key = _store_root_key(self._store)
        if root_key is not None:
            by_root = _CATALOG_LOCKS_BY_ROOT.get(loop)
            if by_root is None:
                by_root = {}
                _CATALOG_LOCKS_BY_ROOT[loop] = by_root
            lock = by_root.get(root_key)
            if lock is None:
                lock = asyncio.Lock()
                by_root[root_key] = lock
            return lock
        try:
            by_obj = _CATALOG_LOCKS_BY_OBJ.get(loop)
            if by_obj is None:
                by_obj = weakref.WeakKeyDictionary()
                _CATALOG_LOCKS_BY_OBJ[loop] = by_obj
            lock = by_obj.get(self._store)
            if lock is None:
                lock = asyncio.Lock()
                by_obj[self._store] = lock
            return lock
        except TypeError:
            lock = self._fallback_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._fallback_locks[loop] = lock
            return lock

    async def load_catalog(self) -> list[MediaRagEntry]:
        """Load and validate catalog entries, degrading cleanly to `[]` on corruption."""
        try:
            loaded = await self._store.load_bytes(
                session_id=MEDIA_RAG_SESSION_ID,
                filename=MEDIA_RAG_CATALOG_FILENAME,
            )
        except (StudioError, OSError) as err:
            _logger.warning("Media RAG catalog load failed; starting empty: %s", err)
            return []
        if loaded is None:
            return []
        raw_bytes, _mime = loaded
        if len(raw_bytes) > _MAX_CATALOG_BYTES:
            _logger.warning("Media RAG catalog exceeds %d bytes; ignoring.", _MAX_CATALOG_BYTES)
            return []
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            _logger.warning("Corrupt Media RAG catalog JSON; degrading to miss: %s", err)
            return []
        raw_entries = parsed.get("entries") if isinstance(parsed, dict) else None
        if not isinstance(raw_entries, list):
            return []
        out: list[MediaRagEntry] = []
        for item in raw_entries[:_MAX_CATALOG_ENTRIES]:
            try:
                out.append(MediaRagEntry.model_validate(item))
            except ValidationError:
                continue
        return out

    async def save_catalog(
        self, entries: Sequence[MediaRagEntry], *, replace: bool = False
    ) -> None:
        """Merge under shared store lock and persist validated catalog entries atomically."""
        async with self._get_catalog_lock():
            if replace:
                bounded = list(entries)[-_MAX_CATALOG_ENTRIES:]
            else:
                # Reload disk catalog under lock so concurrent chapters never lose updates.
                disk_entries = await self.load_catalog()
                merged: dict[_RagEntryKey, MediaRagEntry] = {_entry_key(e): e for e in disk_entries}
                applied_deltas: set[_RagEntryKey] = set()
                for incoming in entries:
                    key = _entry_key(incoming)
                    delta = self._pending_reuse_deltas.get(key, 0)
                    if key in merged:
                        base = merged[key]
                        next_count = (
                            base.reuse_count + delta
                            if delta > 0
                            else max(base.reuse_count, incoming.reuse_count)
                        )
                        merged[key] = base.model_copy(update={"reuse_count": next_count})
                        applied_deltas.add(key)
                    else:
                        merged[key] = incoming
                        applied_deltas.add(key)
                # Apply any leftover pending deltas whose entries were already on disk.
                for key, delta in self._pending_reuse_deltas.items():
                    if key not in applied_deltas and delta > 0 and key in merged:
                        base = merged[key]
                        merged[key] = base.model_copy(
                            update={"reuse_count": base.reuse_count + delta}
                        )
                bounded = list(merged.values())[-_MAX_CATALOG_ENTRIES:]
            payload = json.dumps(
                {"schema_version": "1.0", "entries": [e.model_dump(mode="json") for e in bounded]},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(payload) > _MAX_CATALOG_BYTES:
                _logger.warning("Media RAG catalog exceeds byte ceiling; skipping catalog save.")
                return
            try:
                await self._store.save_bytes(
                    session_id=MEDIA_RAG_SESSION_ID,
                    filename=MEDIA_RAG_CATALOG_FILENAME,
                    data=payload,
                    mime_type="application/json",
                    metadata={"schema_version": "1.0", "entry_count": str(len(bounded))},
                )
            except (StudioError, OSError) as err:
                _logger.warning("Media RAG catalog save failed cleanly: %s", err)
                return
            # Clear pending deltas strictly after disk persistence succeeds.
            self._pending_reuse_deltas.clear()

    async def lookup_and_materialize(
        self,
        query: MediaRagQuery,
        *,
        work_dir: Path | None,
        beat_id: str,
        min_similarity: float = DEFAULT_MEDIA_RAG_MIN_SIMILARITY,
        entries: list[MediaRagEntry] | None = None,
    ) -> tuple[Path | None, MediaRagMatch | None, int, bool]:
        """Lookup best verified asset and materialize into `work_dir` on cache hit.

        Args:
            query: Partitioned `MediaRagQuery`.
            work_dir: Active scene workspace receiving `rag_hit_<beat_id><ext>` (if `None`,
                skips materialization and degrades cleanly to miss).
            beat_id: Beat identifier sanitized for the output filename.
            min_similarity: Similarity threshold in `(0.0, 1.0]`.
            entries: Optional mutable catalog list shared across a batched `prepare_assets` call.

        Returns:
            Four-tuple `(materialized_path, match, cross_palette_filtered, catalog_dirty)`.
        """
        if (
            isinstance(min_similarity, bool)
            or not isinstance(min_similarity, (int, float))
            or not math.isfinite(min_similarity)
            or not (0.0 < float(min_similarity) <= 1.0)
        ):
            raise ValueError(f"min_similarity must be in (0.0, 1.0], got {min_similarity!r}.")
        batched = entries is not None
        active_entries = entries if entries is not None else await self.load_catalog()
        match, cross_filtered = select_best_rag_match(
            active_entries, query, min_similarity=min_similarity
        )
        if match is None or work_dir is None:
            return None, None, cross_filtered, False
        # Load blob bytes and verify SHA-256 + strict magic bytes before materializing.
        try:
            loaded = await self._store.load_bytes(
                session_id=MEDIA_RAG_SESSION_ID,
                filename=match.entry.artifact_filename,
            )
        except (StudioError, OSError) as err:
            _logger.warning("Media RAG blob load failed for %s: %s", match.entry.asset_id, err)
            return None, None, cross_filtered, False
        if loaded is None:
            return None, None, cross_filtered, False
        blob_bytes, _stored_mime = loaded
        if hashlib.sha256(blob_bytes).hexdigest() != match.entry.sha256:
            _logger.warning(
                "Media RAG SHA-256 mismatch for %s; treating as miss.", match.entry.asset_id
            )
            return None, None, cross_filtered, False
        try:
            _mime, ext = validate_rag_blob_bytes(blob_bytes, query.modality)
            dest = _atomic_write_rag_bytes(
                work_dir, f"rag_hit_{_safe_beat_stem(beat_id)}{ext}", blob_bytes
            )
        except (ValueError, OSError, StudioError) as err:
            _logger.warning("Media RAG materialization rejected for %s: %s", beat_id, err)
            return None, None, cross_filtered, False
        # Track exact reuse_count delta so concurrent saves never lose or double-count hits.
        updated_entry = match.entry.model_copy(update={"reuse_count": match.entry.reuse_count + 1})
        hit_key = _entry_key(updated_entry)
        self._pending_reuse_deltas[hit_key] = self._pending_reuse_deltas.get(hit_key, 0) + 1
        for idx, item in enumerate(active_entries):
            if _entry_key(item) == hit_key:
                active_entries[idx] = updated_entry
                break
        # Persist immediately for standalone calls; prepare_assets flushes once at end.
        if not batched:
            await self.save_catalog(active_entries)
        return (
            dest,
            MediaRagMatch(updated_entry, match.similarity_score, match.exact_preset_match),
            cross_filtered,
            True,
        )

    async def index_asset(
        self,
        *,
        file_path: str | Path,
        palette_mood: RagPaletteMood,
        modality: RagModality,
        slot_mode: RagSlotMode,
        width: int,
        height: int,
        broll_preset_id: str | None,
        concept_tokens: tuple[str, ...],
        source_brief_id: str,
        entries: list[MediaRagEntry] | None = None,
    ) -> tuple[MediaRagEntry | None, bool]:
        """Validate, store, and catalog a newly generated visual asset cleanly.

        Returns:
            Pair `(indexed_entry_or_none, is_new_entry)`.
        """
        src = Path(file_path)
        try:
            if src.stat().st_size > _MAX_RAG_BLOB_BYTES:
                raise ValueError(f"RAG blob exceeds {_MAX_RAG_BLOB_BYTES} bytes.")
            raw = src.read_bytes()
            mime, ext = validate_rag_blob_bytes(raw, modality)
        except (OSError, ValueError) as err:
            _logger.warning("Skipping Media RAG indexing for invalid asset %s: %s", src, err)
            return None, False
        digest = hashlib.sha256(raw).hexdigest()
        asset_id = digest[:16]
        artifact_name = f"media/rag_{palette_mood}_{asset_id}{ext}"
        batched = entries is not None
        active_entries = entries if entries is not None else await self.load_catalog()
        # Deduplicate existing 6-tuple entries sharing digest, palette, modality, slot, and size.
        target_key: _RagEntryKey = (asset_id, palette_mood, modality, slot_mode, width, height)
        for existing in active_entries:
            if _entry_key(existing) == target_key:
                return existing, False
        try:
            existing_blob = await self._store.load_bytes(
                session_id=MEDIA_RAG_SESSION_ID, filename=artifact_name
            )
            if existing_blob is None:
                await self._store.save_bytes(
                    session_id=MEDIA_RAG_SESSION_ID,
                    filename=artifact_name,
                    data=raw,
                    mime_type=mime,
                    metadata={
                        "asset_id": asset_id,
                        "palette_mood": palette_mood,
                        "modality": modality,
                        "slot_mode": slot_mode,
                        "sha256": digest,
                    },
                )
        except (StudioError, OSError) as err:
            _logger.warning("Media RAG blob persist failed for %s: %s", artifact_name, err)
            return None, False
        entry = MediaRagEntry(
            asset_id=asset_id,
            artifact_filename=artifact_name,
            sha256=digest,
            palette_mood=palette_mood,
            modality=modality,
            slot_mode=slot_mode,
            width=width,
            height=height,
            broll_preset_id=broll_preset_id,
            concept_tokens=concept_tokens,
            source_brief_id=source_brief_id,
            created_at_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            reuse_count=0,
        )
        active_entries.append(entry)
        if not batched:
            await self.save_catalog(active_entries)
        return entry, True

    # Query the palette-partitioned catalog and wrap materialized bytes into typed results.
    async def try_resolve_visual_hit(
        self,
        *,
        palette_mood: RagPaletteMood,
        modality: RagModality,
        slot_mode: RagSlotMode,
        width: int,
        height: int,
        seed: int,
        beat_id: str,
        concept_tokens: tuple[str, ...],
        broll_preset_id: str | None,
        work_dir: Path | None,
        min_similarity: float,
        entries: list[MediaRagEntry],
        duration_seconds: float = 4.0,
        fps: int = 24,
    ) -> tuple[
        VisualAssetResult | None,
        VideoClipResult | None,
        MediaRagBeatAudit,
        int,
        bool,
    ]:
        """Query Track C Media RAG and materialize a typed visual/video result on hit."""
        # Build hard-partitioned lookup key matching palette, modality, slot, and geometry.
        query = MediaRagQuery(
            palette_mood=palette_mood,
            modality=modality,
            slot_mode=slot_mode,
            width=width,
            height=height,
            concept_tokens=concept_tokens,
            broll_preset_id=broll_preset_id,
        )
        mat_path, match, cross_pal, hit_dirty = await self.lookup_and_materialize(
            query,
            work_dir=work_dir,
            beat_id=beat_id,
            min_similarity=min_similarity,
            entries=entries,
        )
        # Degrade cleanly to a recorded cache miss whenever no verified asset matches.
        if mat_path is None or match is None:
            return None, None, MediaRagBeatAudit(beat_id=beat_id, status="miss"), cross_pal, False
        audit = MediaRagBeatAudit(
            beat_id=beat_id,
            status="hit",
            matched_asset_id=match.entry.asset_id,
            similarity_score=round(match.similarity_score, 4),
        )
        model_tag = f"media_rag:{match.entry.asset_id}"
        # Derive image MIME strictly from the verified materialized extension.
        if modality == "keyframe":
            mime_map: dict[str, Literal["image/png", "image/jpeg", "image/webp"]] = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }
            mime_img = mime_map.get(mat_path.suffix.lower(), "image/png")
            res_v = VisualAssetResult(
                beat_id,
                str(mat_path),
                mime_img,
                width,
                height,
                seed,
                match.entry.sha256,
                model_tag,
                0.0,
            )
            return res_v, None, audit, cross_pal, hit_dirty
        # Materialized B-roll hits always carry verified MP4 magic bytes and zero cost.
        res_b = VideoClipResult(
            beat_id,
            str(mat_path),
            "video/mp4",
            width,
            height,
            duration_seconds,
            fps,
            seed,
            match.entry.sha256,
            model_tag,
            0.0,
        )
        return None, res_b, audit, cross_pal, hit_dirty

    # Persist and catalog a newly generated visual/video artifact in-memory for batch flush.
    async def index_generated_visual(
        self,
        *,
        res_v: VisualAssetResult | None,
        res_b: VideoClipResult | None,
        palette_mood: RagPaletteMood,
        modality: RagModality,
        slot_mode: RagSlotMode,
        width: int,
        height: int,
        broll_preset_id: str | None,
        concept_tokens: tuple[str, ...],
        source_brief_id: str,
        entries: list[MediaRagEntry],
    ) -> bool:
        """Index a newly generated keyframe or B-roll asset and return `True` if added."""
        # Resolve the generated file path from either image keyframe or B-roll result.
        if res_v is not None:
            fp = res_v.image_path
        elif res_b is not None:
            fp = res_b.video_path
        else:
            return False
        # Delegate magic-byte verification, deduplication, and blob persistence to index_asset.
        _ent, is_new = await self.index_asset(
            file_path=fp,
            palette_mood=palette_mood,
            modality=modality,
            slot_mode=slot_mode,
            width=width,
            height=height,
            broll_preset_id=broll_preset_id,
            concept_tokens=concept_tokens,
            source_brief_id=source_brief_id,
            entries=entries,
        )
        return is_new


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_MEDIA_RAG_MIN_SIMILARITY",
    "MEDIA_RAG_CATALOG_FILENAME",
    "MEDIA_RAG_SESSION_ID",
    "MediaRagAuditReceipt",
    "MediaRagBeatAudit",
    "MediaRagEntry",
    "MediaRagMatch",
    "MediaRagQuery",
    "MediaRagStore",
    "extract_concept_tokens",
    "resolve_media_rag_flag",
    "score_media_rag_match",
    "select_best_rag_match",
    "validate_rag_blob_bytes",
    "write_media_rag_audit",
]
