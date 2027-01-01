"""Manifest schemas, brief discovery, containment, and resume helpers for `studio-batch`.

Provides strict Pydantic v2 `BatchManifest`/`BatchJobRecord` persistence,
traversal-safe `brief_id` directory slugs, `O_NOFOLLOW` bounded JSON reads,
deterministic flat job planning (`<brief_id>:<kind>`), and Drive mirror I/O.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.adapters._os_compat import open_regular_fd
from src.adapters.ffmpeg_media_finalizer import atomic_write_text
from src.adapters.gpu_resource_lock import ConcurrencyAudit
from src.curation.content_models import VideoFormat
from src.curation.synthesis_brief import SynthesisBrief, verify_brief_integrity

_MAX_JSON_BYTES = 2 * 1024 * 1024
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

BatchFormatMode = Literal["auto", "short", "episode"]
BatchJobKind = Literal["short", "episode"]
BatchJobStatus = Literal["PENDING", "RUNNING", "APPROVED", "AWAITING_GATE2", "FAILED"]

# Pure-data CLI flags imported by `lucidia_tool.py` to keep the entry point lean.
BATCH_CLI_FLAGS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("--briefs-dir", {"default": None}),
    ("--brief", {"action": "append", "default": []}),
    ("--format", {"choices": ("auto", "short", "episode"), "default": "auto"}),
    ("--also-short", {"action": "store_true"}),
    ("--auto-approve-gate2", {"action": "store_true"}),
    ("--max-briefs", {"type": int, "default": None}),
    ("--stop-on-error", {"action": "store_true"}),
    ("--dry-run", {"action": "store_true"}),
    ("--output-dir", {"default": "data/studio/batch_out"}),
    ("--checkpoint-dir", {"default": "data/studio/batch_ckpt"}),
    ("--drive-checkpoint-dir", {"default": None}),
    ("--style", {"default": "REMOTION_MOTION"}),
    ("--profile", {"default": "auto"}),
    ("--target-minutes", {"type": float, "default": 4.0}),
    (
        "--aspect",
        {"choices": ("auto", "16:9", "9:16", "LANDSCAPE_16X9", "PORTRAIT_9X16"), "default": "auto"},
    ),
    ("--artifacts-dir", {"default": "data/studio/artifacts"}),
    ("--draft-audio", {"action": "store_true"}),
)


# Emit canonical UTC ISO-8601 timestamps for persisted batch job transitions.
def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with a `Z` suffix."""
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")


# Sanitize arbitrary brief_id values into traversal-proof collision-free directory slugs.
def safe_brief_slug(brief_id: str, root: Path) -> Path:
    """Build a collision-safe directory path under `root` from `brief_id`.

    Args:
        brief_id: Raw `SynthesisBrief.brief_id` (untrusted for path construction).
        root: Containing base directory that the returned path must stay within.

    Returns:
        Resolved child `Path` strictly contained inside `root`.

    Raises:
        ValueError: If containment verification fails.
    """
    # Strip path separators/dots and append a 12-hex SHA-256 suffix against collisions.
    prefix = _SLUG_RE.sub("_", brief_id.strip()).strip("._-")[:40] or "brief"
    digest = hashlib.sha256(brief_id.encode("utf-8")).hexdigest()[:12]
    resolved_root = root.resolve()
    candidate = (resolved_root / f"{prefix}-{digest}").resolve()
    if not candidate.is_relative_to(resolved_root) or candidate == resolved_root:
        raise ValueError(f"Unsafe brief_id path containment failure for {brief_id!r}.")
    return candidate


# Open regular non-symlink JSON files bounded to 2 MiB via O_NOFOLLOW.
def read_regular_json_text(path: Path, *, label: str) -> str:
    """Read a regular non-symlink file capped at `_MAX_JSON_BYTES`."""
    try:
        fd = open_regular_fd(path, os.O_RDONLY, nonblock=True)
    except OSError as err:
        raise ValueError(f"Rejected {label} {path}: {err}") from err
    try:
        # Reject FIFOs, directories, and files larger than 2 MiB before allocating memory.
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Rejected non-regular {label}: {path}")
        if st.st_size > _MAX_JSON_BYTES:
            raise ValueError(f"Rejected oversized {label} ({st.st_size} bytes > 2 MiB): {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > _MAX_JSON_BYTES:
                raise ValueError(f"Rejected oversized {label} (> 2 MiB): {path}")
            chunks.append(buf)
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"Invalid UTF-8 in {label} {path}: {err}") from err
    finally:
        os.close(fd)


# Strict persisted record for one flat `brief_id:kind` job in batch_manifest.json.
class BatchJobRecord(BaseModel):
    """Immutable state record for one `short` or `episode` job in a batch run."""

    model_config = _STRICT_CONFIG

    job_id: str = Field(min_length=1)
    brief_id: str = Field(min_length=1)
    brief_sha256: str = Field(min_length=1)
    kind: BatchJobKind
    status: BatchJobStatus
    output_paths: tuple[str, ...] = ()
    session_id: str | None = None
    interrupt_id: str | None = None
    error: str | None = None
    resumed: bool = False
    wall_seconds: float = Field(default=0.0, ge=0.0)
    updated_at_utc: str = Field(min_length=1)


# Strict persisted top-level batch_manifest.json schema validated on Drive hydration.
class BatchManifest(BaseModel):
    """Crash-safe persisted batch manifest mirrored across checkpoint, output, and Drive."""

    model_config = _STRICT_CONFIG

    schema_version: Literal["1.0"] = "1.0"
    format_mode: BatchFormatMode
    concurrency_mode: str = Field(min_length=1)
    max_workers: int = Field(ge=1, le=2)
    auto_approve_gate2: bool
    dry_run: bool
    total_jobs: int = Field(ge=0)
    approved_count: int = Field(ge=0)
    awaiting_gate2_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    skipped_resumed: int = Field(ge=0)
    updated_at_utc: str = Field(min_length=1)
    jobs: tuple[BatchJobRecord, ...]


@dataclass(frozen=True, slots=True)
# Verified brief paired with its resolved source JSON file path.
class DiscoveredBrief:
    """Integrity-verified `SynthesisBrief` loaded from a regular local JSON file."""

    source_path: Path
    brief: SynthesisBrief


@dataclass(frozen=True, slots=True)
# Flat executable job unit scheduled independently for crash-resume.
class BatchJobSpec:
    """Flat executable job (`job_id = '<brief_id>:<kind>'`) scheduled by `StudioBatchRunner`."""

    job_id: str
    kind: BatchJobKind
    source_path: Path
    brief: SynthesisBrief


@dataclass(frozen=True, slots=True)
# Outcome payload returned by an injected or live short/episode executor.
class JobExecutionOutcome:
    """Result returned by a single injected or live short/episode job executor."""

    status: Literal["APPROVED", "AWAITING_GATE2"]
    output_paths: tuple[str, ...] = ()
    session_id: str | None = None
    interrupt_id: str | None = None
    worker_peak: int = 1
    worker_wall_seconds: float | None = None


@dataclass(frozen=True, slots=True)
# Aggregate result returned by StudioBatchRunner.run().
class BatchRunResult:
    """Aggregate return payload from `StudioBatchRunner.run()` including CLI exit code."""

    exit_code: int
    manifest: BatchManifest
    audit: ConcurrencyAudit


BatchJobFn = Callable[[BatchJobSpec, Path, Path], Awaitable[JobExecutionOutcome]]


# Discover, verify, and deduplicate approved SynthesisBrief JSON files deterministically.
def discover_batch_briefs(
    *,
    briefs_dir: Path | None = None,
    brief_paths: Sequence[Path] = (),
) -> tuple[DiscoveredBrief, ...]:
    """Scan non-recursive `--briefs-dir` and explicit `--brief` files safely.

    Args:
        briefs_dir: Optional directory containing `*.json` `SynthesisBrief` files.
        brief_paths: Optional explicit `SynthesisBrief` JSON paths.

    Returns:
        Sorted tuple of integrity-verified, deduplicated `DiscoveredBrief` entries.

    Raises:
        ValueError: If no briefs are found, any candidate is a symlink/oversized/corrupt,
            or duplicate `brief_id` entries have conflicting `brief_sha256` digests.
    """
    candidates: list[Path] = []
    if briefs_dir is not None:
        if briefs_dir.is_symlink() or not briefs_dir.is_dir():
            raise ValueError(f"--briefs-dir must be a non-symlink directory: {briefs_dir}")
        candidates.extend(sorted(p for p in briefs_dir.iterdir() if p.suffix == ".json"))
    candidates.extend(Path(p) for p in brief_paths)
    if not candidates:
        raise ValueError("No brief JSON files found; supply --briefs-dir and/or --brief.")

    # Verify checksum integrity and reject duplicate brief_ids with differing payloads.
    by_id: dict[str, DiscoveredBrief] = {}
    for cand in candidates:
        raw_text = read_regular_json_text(cand, label="brief JSON")
        try:
            brief = SynthesisBrief.model_validate_json(raw_text)
        except (ValidationError, ValueError) as err:
            raise ValueError(f"Invalid SynthesisBrief JSON {cand}: {err}") from err
        verify_brief_integrity(brief)
        existing = by_id.get(brief.brief_id)
        if existing is not None:
            if existing.brief.brief_sha256 != brief.brief_sha256:
                raise ValueError(
                    f"Duplicate brief_id {brief.brief_id!r} with mismatched brief_sha256: "
                    f"{existing.source_path} vs {cand}."
                )
            continue
        by_id[brief.brief_id] = DiscoveredBrief(source_path=cand.resolve(), brief=brief)
    return tuple(by_id[k] for k in sorted(by_id))


# Expand discovered briefs into deterministic flat `brief_id:kind` job specs.
def plan_batch_jobs(
    briefs: Sequence[DiscoveredBrief],
    *,
    format_mode: BatchFormatMode = "auto",
    also_short: bool = False,
) -> tuple[BatchJobSpec, ...]:
    """Map discovered briefs into flat `short` and/or `episode` job specifications.

    Args:
        briefs: Sorted sequence of integrity-verified `DiscoveredBrief` objects.
        format_mode: Routing mode (`"auto"`, `"short"`, or `"episode"`).
        also_short: When True, append a companion `short` job for every `episode` job.

    Returns:
        Deterministic tuple of `BatchJobSpec` entries keyed by `f"{brief_id}:{kind}"`.
    """
    jobs: list[BatchJobSpec] = []
    for item in briefs:
        b = item.brief
        # Route auto mode by VideoFormat while honoring explicit --format overrides.
        kinds: list[BatchJobKind] = []
        if format_mode == "short":
            kinds.append("short")
        elif format_mode == "episode":
            kinds.append("episode")
        elif b.target_format == VideoFormat.SHORT_ONLY:
            kinds.append("short")
        else:
            kinds.append("episode")
        if also_short and "episode" in kinds and "short" not in kinds:
            kinds.append("short")
        for kind in kinds:
            jobs.append(
                BatchJobSpec(
                    job_id=f"{b.brief_id}:{kind}",
                    kind=kind,
                    source_path=item.source_path,
                    brief=b,
                )
            )
    return tuple(jobs)


# Validate and hydrate an existing local or Drive-mirrored batch_manifest.json fail-closed.
def load_manifest_safe(
    checkpoint_dir: Path,
    drive_checkpoint_dir: Path | None,
) -> BatchManifest | None:
    """Load `batch_manifest.json` from local checkpoint (or Drive fallback) fail-closed."""
    local_path = checkpoint_dir / "batch_manifest.json"
    source: Path | None = None
    if os.path.lexists(local_path):
        source = local_path
    elif drive_checkpoint_dir is not None:
        drive_path = drive_checkpoint_dir / "batch_manifest.json"
        if os.path.lexists(drive_path):
            source = drive_path
    if source is None:
        return None
    # Enforce O_NOFOLLOW + 2 MiB ceiling + Pydantic extra='forbid' against poisoned manifests.
    raw_text = read_regular_json_text(source, label="batch_manifest.json")
    try:
        return BatchManifest.model_validate_json(raw_text)
    except (ValidationError, ValueError) as err:
        raise ValueError(f"Corrupt or poisoned batch_manifest.json at {source}: {err}") from err


# Verify a single recorded output path stays inside allowed roots and is a non-empty file.
def _is_verified_output_file(
    raw_path: str,
    out_root: Path,
    drive_root: Path | None,
) -> bool:
    """Check containment, regular non-symlink file type, and non-zero size."""
    if not raw_path or "\x00" in raw_path:
        return False
    p = Path(raw_path)
    # Check both raw path and optional mirrored copy under drive_root/outputs.
    candidates: list[tuple[Path, Path]] = [(p, out_root)]
    if drive_root is not None:
        candidates.append((p, drive_root))
        try:
            rel = Path(os.path.abspath(raw_path)).relative_to(out_root)
            candidates.append((drive_root / "outputs" / rel, drive_root))
        except ValueError:
            pass
    for cand, root in candidates:
        if not os.path.lexists(cand) or cand.is_symlink():
            continue
        resolved = cand.resolve()
        if not resolved.is_relative_to(root):
            continue
        try:
            st = os.lstat(resolved)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size > 0:
            return True
    return False


# Decide whether a previously APPROVED job can be skipped safely without re-rendering.
def can_resume_approved_job(
    prev: BatchJobRecord | None,
    job: BatchJobSpec,
    out_root: Path,
    drive_root: Path | None,
) -> bool:
    """Verify prior `APPROVED` status, matching `brief_sha256`, and non-empty outputs."""
    if prev is None or prev.status != "APPROVED":
        return False
    if prev.brief_sha256 != job.brief.brief_sha256 or not prev.output_paths:
        return False
    return all(_is_verified_output_file(p, out_root, drive_root) for p in prev.output_paths)


# Persist atomic batch_manifest.json to checkpoint_dir, output_dir, and Drive mirror.
async def persist_manifest_all(
    manifest: BatchManifest,
    checkpoint_dir: Path,
    output_dir: Path,
    drive_checkpoint_dir: Path | None,
) -> None:
    """Write `batch_manifest.json` atomically to local directories and optional Drive."""
    payload = manifest.model_dump_json(indent=2) + "\n"
    atomic_write_text(checkpoint_dir / "batch_manifest.json", checkpoint_dir, payload)
    atomic_write_text(output_dir / "batch_manifest.json", output_dir, payload)
    if drive_checkpoint_dir is not None:
        # Keep Drive FUSE writes off the asyncio event loop.
        def _mirror_drive() -> None:
            drive_checkpoint_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                drive_checkpoint_dir / "batch_manifest.json",
                drive_checkpoint_dir,
                payload,
            )

        await asyncio.to_thread(_mirror_drive)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "BATCH_CLI_FLAGS",
    "BatchFormatMode",
    "BatchJobFn",
    "BatchJobKind",
    "BatchJobRecord",
    "BatchJobSpec",
    "BatchJobStatus",
    "BatchManifest",
    "BatchRunResult",
    "DiscoveredBrief",
    "JobExecutionOutcome",
    "can_resume_approved_job",
    "discover_batch_briefs",
    "load_manifest_safe",
    "persist_manifest_all",
    "plan_batch_jobs",
    "read_regular_json_text",
    "safe_brief_slug",
    "utc_now_iso",
]
