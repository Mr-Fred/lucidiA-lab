"""Unattended Desktop Context A nightly runner with overlap lock and Drive sync.

Executes `discover -> triage -> digest` via `lucidia_tool.py` (`shell=False`),
prevents concurrent DB contention via `fcntl.flock`, scrubs secret tokens from
status output, archives `APPROVED` briefs into `approved_briefs/completed/`,
auto-drips evergreen `backlog_briefs/`, and atomically mirrors `inbox/`.
"""

from __future__ import annotations

import argparse
import errno
import hmac
import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from src.adapters._batch_manifest import BatchManifest, read_regular_json_text, utc_now_iso
from src.adapters._os_compat import (
    open_regular_fd,
    popen_isolation_kwargs,
    terminate_process_group,
    try_lock_file_nb,
    unlock_file,
)
from src.adapters.gpu_resource_lock import validate_gpu_lock_path
from src.curation.synthesis_brief import SynthesisBrief, verify_brief_integrity

_logger = logging.getLogger("context_a_nightly")
_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_LOCK_FILENAME = "lucidia_context_a_nightly.lock"
_MAX_ERROR_CHARS = 4096
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# Compiled secret patterns redacted before logging or persisting status JSON.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:AIza[0-9A-Za-z_-]{10,}|ghp_[0-9A-Za-z]{10,}|github_pat_[0-9A-Za-z_]{10,}"
            r"|hf_[0-9A-Za-z_-]{8,}|ya29\.[0-9A-Za-z._-]{10,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}"
            r"|xox[bpars]-[0-9A-Za-z-]{10,})"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (
        re.compile(
            r"(?i)((?:GOOGLE_API_KEY|GEMINI_API_KEY|HF_TOKEN|HUGGINGFACE_HUB_TOKEN|OPENAI_API_KEY|ANTHROPIC_API_KEY"
            r"|api_key|api-key|token|secret)[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}{]{6,})"
        ),
        r"\1[REDACTED]",
    ),
)

type StageRunner = Callable[[Sequence[str], Path, float], subprocess.CompletedProcess[str]]


# Build the CLI parser for Desktop Context A nightly scheduling.
def build_parser() -> argparse.ArgumentParser:
    """Return the configured `ArgumentParser` for `context_a_nightly.py`."""
    p = argparse.ArgumentParser(prog="context_a_nightly", description="Desktop Context A nightly.")
    p.add_argument("--db", default="data/lucidia.db")
    p.add_argument("--drive-root", default=None)
    p.add_argument("--sources", default="")
    p.add_argument("--llm-backend", choices=("auto", "agy", "ollama", "gemini"), default="auto")
    p.add_argument("--batch-size", type=int, default=2)
    p.add_argument("--digest-limit", type=int, default=50)
    p.add_argument("--dry-run-llm", action="store_true")
    p.add_argument("--archive-completed", action="store_true")
    p.add_argument("--backlog-dir", default=None)
    p.add_argument("--target-queue-size", type=int, default=0)
    p.add_argument("--lock-path", default=None)
    p.add_argument("--timeout-seconds", type=float, default=900.0)
    return p


# Redact token-like credentials and cap diagnostic text written to status JSON.
def scrub_secrets(text: str, *, max_chars: int = _MAX_ERROR_CHARS) -> str:
    """Scrub secret tokens from `text` and bound the output to `max_chars`."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = cleaned.strip()
    if max_chars > 3 and len(cleaned) > max_chars:
        return cleaned[: max_chars - 3] + "..."
    return cleaned[:max_chars]


# Enforce local-disk locality for SQLite DB and fcntl.flock paths fail-closed.
def validate_local_runtime_path(
    raw_path: str | Path, *, label: str, drive_root: Path | None = None
) -> Path:
    """Reject `/content/drive`, Desktop Drive mounts, and paths inside `drive_root`."""
    # Reuse validate_gpu_lock_path for blank/NUL and /content/drive symlink checks.
    resolved = validate_gpu_lock_path(raw_path)
    abs_raw = Path(os.path.abspath(str(raw_path).strip()))
    # Reject leaf symlinks before returning so callers never strip symlinks ahead of O_NOFOLLOW.
    if abs_raw.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {raw_path}")
    resolved_drive = drive_root.resolve() if drive_root is not None else None
    for cand in (abs_raw, resolved):
        parts = cand.parts
        is_mac_drive = (
            len(parts) >= 3
            and parts[0] == "/"
            and parts[1] == "Volumes"
            and parts[2].startswith("GoogleDrive")
        ) or any(
            parts[i] == "Library"
            and parts[i + 1] == "CloudStorage"
            and parts[i + 2].startswith("GoogleDrive")
            for i in range(len(parts) - 2)
        )
        if is_mac_drive:
            raise ValueError(f"{label} must stay on local disk, not Google Drive: {raw_path}")
        if resolved_drive is not None and cand.is_relative_to(resolved_drive):
            raise ValueError(f"{label} must not reside inside --drive-root ({resolved_drive}).")
    return abs_raw


# Atomically write UTF-8 text via sibling temp file, fsync, and os.replace.
def atomic_write_safe(dest: Path, content: str) -> Path:
    """Atomically write UTF-8 text to `dest`, rejecting symlink destinations."""
    # Never follow symlinks inside synced Drive directories.
    if dest.is_symlink():
        raise ValueError(f"Refusing to write through symlink destination: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dest.parent),
            prefix=f".{dest.name}.tmp-",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        # Clean up orphaned temp file if fsync or replace failed.
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()
    return dest


# Non-blocking OS file lock preventing concurrent nightly runs on data/lucidia.db.
@contextmanager
def nightly_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire non-blocking exclusive OS lock without unlinking on release."""
    safe_path = validate_local_runtime_path(lock_path, label="nightly lock")
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Reject leaf symlinks and FIFO hangs via cross-platform non-blocking open.
        fd = open_regular_fd(safe_path, os.O_RDWR | os.O_CREAT, 0o600, nonblock=True)
    except OSError as err:
        raise ValueError(f"Cannot open nightly lock {safe_path}: {err}") from err
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Nightly lock path must be a regular file: {safe_path}")
        try:
            acquired = try_lock_file_nb(fd)
        except OSError as err:
            raise ValueError(f"Nightly lock failed on {safe_path}: {err}") from err
        if not acquired:
            yield False
            return
        # Persist owner diagnostics only after acquiring the exclusive lock.
        owner = json.dumps({"pid": os.getpid(), "started_at_utc": utc_now_iso()}) + "\n"
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, owner.encode("utf-8"))
        yield True
    finally:
        if acquired:
            with suppress(OSError):
                unlock_file(fd)
        # Keep the inode intact so concurrent waiters serialize on the same file.
        with suppress(OSError):
            os.close(fd)


# Execute one CLI stage with shell=False and process-group kill on timeout.
def _default_stage_runner(
    argv: Sequence[str], cwd: Path, timeout_s: float
) -> subprocess.CompletedProcess[str]:
    """Run one explicit `argv` command safely and reap its process group on timeout."""
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **popen_isolation_kwargs(),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return subprocess.CompletedProcess(list(argv), int(proc.returncode or 0), stdout, stderr)
    except subprocess.TimeoutExpired:
        # Kill entire session so Playwright/agy children cannot linger on SQLite.
        terminate_process_group(proc)
        out_t, err_t = proc.communicate()
        msg = f"Stage timed out after {timeout_s:.1f}s"
        return subprocess.CompletedProcess(
            list(argv), 124, out_t or "", f"{msg}\n{err_t}" if err_t else msg
        )


# Scan non-recursive *.json SynthesisBrief files safely, skipping corrupt entries.
def _iter_verified_briefs(directory: Path) -> list[tuple[Path, SynthesisBrief]]:
    """Return sorted `(path, brief)` pairs for SHA-verified briefs inside `directory`."""
    if not os.path.lexists(directory):
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"Brief queue directory must be a non-symlink dir: {directory}")
    verified: list[tuple[Path, SynthesisBrief]] = []
    for cand in sorted(
        (p for p in directory.iterdir() if p.suffix == ".json"), key=lambda p: p.name
    ):
        try:
            raw = read_regular_json_text(cand, label="brief JSON")
            brief = SynthesisBrief.model_validate_json(raw)
        except (OSError, ValueError, ValidationError) as err:
            _logger.warning("Skipping invalid brief JSON %s: %s", cand.name, err)
            continue
        if not verify_brief_integrity(brief):
            _logger.warning("Skipping brief with SHA-256 mismatch: %s", cand.name)
            continue
        verified.append((cand, brief))
    return verified


# Move one verified brief file collision-safely with cross-device EXDEV fallback.
def _move_brief_safe(src: Path, dest_dir: Path, brief_sha256: str) -> Path:
    """Move `src` into `dest_dir` without clobbering existing files or following symlinks."""
    if dest_dir.is_symlink():
        raise ValueError(f"Refusing to move brief into symlink directory: {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    # Disambiguate colliding filenames using the brief's immutable SHA prefix.
    if os.path.lexists(dest):
        dest = dest_dir / f"{src.stem}_{brief_sha256[:8]}{src.suffix}"
    if dest.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink destination: {dest}")
    try:
        os.replace(src, dest)
    except OSError as err:
        if err.errno != errno.EXDEV:
            raise
        # Cross-device fallback: atomic write + fsync at destination before unlinking source.
        raw_text = read_regular_json_text(src, label="brief JSON")
        atomic_write_safe(dest, raw_text)
        src.unlink()
    return dest


# Archive verified APPROVED briefs from approved_briefs/ into approved_briefs/completed/.
def archive_completed_briefs(drive_root: Path) -> int:
    """Move briefs marked `APPROVED` (with matching SHA, non-dry-run) to `completed/`."""
    manifest_path = drive_root / "batch_checkpoints" / "batch_manifest.json"
    if not os.path.lexists(manifest_path):
        return 0
    try:
        manifest = BatchManifest.model_validate_json(
            read_regular_json_text(manifest_path, label="batch_manifest.json")
        )
    except (OSError, ValueError, ValidationError) as err:
        _logger.warning("Ignoring corrupt/invalid batch_manifest.json (%s): %s", manifest_path, err)
        return 0
    # Never archive real briefs based on a dry-run batch manifest.
    if manifest.dry_run:
        _logger.warning("Skipping archive-completed: batch_manifest.json has dry_run=True.")
        return 0

    grouped: dict[str, list[Any]] = {}
    for job in manifest.jobs:
        grouped.setdefault(job.brief_id, []).append(job)
    approved_sha_by_id: dict[str, str] = {}
    for brief_id, jobs in grouped.items():
        # Require >= 1 job and every sibling job (e.g. episode + short) APPROVED with same SHA.
        first_sha = jobs[0].brief_sha256
        if _SHA256_RE.fullmatch(first_sha) and all(
            j.status == "APPROVED"
            and bool(j.output_paths)
            and all(str(p).strip() for p in j.output_paths)
            and hmac.compare_digest(j.brief_sha256, first_sha)
            for j in jobs
        ):
            approved_sha_by_id[brief_id] = first_sha
    if not approved_sha_by_id:
        return 0

    approved_dir = drive_root / "approved_briefs"
    completed_dir = approved_dir / "completed"
    archived = 0
    for path, brief in _iter_verified_briefs(approved_dir):
        expected_sha = approved_sha_by_id.get(brief.brief_id)
        if expected_sha is not None and hmac.compare_digest(expected_sha, brief.brief_sha256):
            _move_brief_safe(path, completed_dir, brief.brief_sha256)
            archived += 1
    return archived


# Auto-drip sorted evergreen briefs from backlog_briefs/ into approved_briefs/.
def promote_backlog_briefs(
    drive_root: Path, backlog_dir: Path, target_queue_size: int
) -> tuple[int, int]:
    """Promote sorted non-duplicate evergreen briefs up to `target_queue_size`."""
    if target_queue_size < 0:
        raise ValueError(f"target_queue_size must be >= 0, got {target_queue_size}")
    approved_dir = drive_root / "approved_briefs"
    completed_dir = approved_dir / "completed"
    pending_entries = _iter_verified_briefs(approved_dir)
    pending = len(pending_entries)
    if target_queue_size == 0 or pending >= target_queue_size or not os.path.lexists(backlog_dir):
        return 0, pending

    # Track brief_ids across approved_briefs/, completed/, and newly promoted entries.
    seen_ids = {b.brief_id for _, b in pending_entries}
    seen_ids.update(b.brief_id for _, b in _iter_verified_briefs(completed_dir))
    promoted = 0
    for cand_path, brief in _iter_verified_briefs(backlog_dir):
        if pending >= target_queue_size:
            break
        if brief.brief_id in seen_ids:
            _logger.info("Skipping duplicate backlog brief %s (%s)", brief.brief_id, cand_path.name)
            continue
        _move_brief_safe(cand_path, approved_dir, brief.brief_sha256)
        seen_ids.add(brief.brief_id)
        promoted += 1
        pending += 1
    return promoted, pending


# Build the canonical sequential argv vectors for discover, triage, and digest.
def build_stage_commands(
    args: argparse.Namespace, *, db_path: Path, local_digest_path: Path
) -> list[tuple[str, list[str]]]:
    """Return ordered `(stage_name, argv)` pairs for `discover -> triage -> digest`."""
    batch_size = getattr(args, "batch_size", 2)
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or not (1 <= batch_size <= 10)
    ):
        raise ValueError(f"--batch-size must be an integer in [1, 10], got {batch_size!r}.")
    py, db_s = sys.executable, str(db_path)
    triage = [
        py,
        "lucidia_tool.py",
        "triage",
        "--db",
        db_s,
        "--llm-backend",
        str(args.llm_backend),
        "--batch-size",
        str(batch_size),
    ]
    if args.dry_run_llm:
        triage.append("--dry-run-llm")
    return [
        ("discover", [py, "lucidia_tool.py", "discover", "--db", db_s, "--sources", args.sources]),
        ("triage", triage),
        (
            "digest",
            [
                py,
                "lucidia_tool.py",
                "digest",
                "--db",
                db_s,
                "--out",
                str(local_digest_path),
                "--limit",
                str(args.digest_limit),
            ],
        ),
    ]


# Atomically persist nightly_status.json locally and optionally inside <drive-root>/inbox/.
def _write_status(
    local_digest_path: Path, drive_root: Path | None, payload: dict[str, Any]
) -> None:
    """Write `nightly_status.json` locally and to Drive `inbox/` when configured."""
    raw = json.dumps(payload, indent=2) + "\n"
    atomic_write_safe(local_digest_path.parent / "nightly_status.json", raw)
    if drive_root is not None:
        atomic_write_safe(drive_root / "inbox" / "nightly_status.json", raw)


# Mirror gate1_digest.md atomically to Drive inbox/ and UTC dated archive/.
def _mirror_digest(local_digest_path: Path, drive_root: Path) -> Path:
    """Copy `gate1_digest.md` atomically to Drive `inbox/` and UTC `inbox/archive/`."""
    text = local_digest_path.read_text(encoding="utf-8")
    inbox_digest = atomic_write_safe(drive_root / "inbox" / "gate1_digest.md", text)
    day_utc = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    atomic_write_safe(drive_root / "inbox" / "archive" / f"gate1_digest_{day_utc}.md", text)
    return inbox_digest


# Execute the Desktop Context A nightly workflow with fail-closed diagnostics.
def run_nightly(
    argv: Sequence[str] | None = None,
    *,
    runner: StageRunner | None = None,
    repo_root: Path | None = None,
) -> int:
    """Run Desktop Context A nightly curation, housekeeping, and Drive inbox sync."""
    args = build_parser().parse_args(argv)
    t_start, run_date_utc = time.monotonic(), utc_now_iso()
    if (
        isinstance(args.batch_size, bool)
        or not (1 <= args.batch_size <= 10)
        or args.digest_limit <= 0
        or args.target_queue_size < 0
        or not math.isfinite(args.timeout_seconds)
        or args.timeout_seconds <= 0.0
    ):
        _logger.error("Invalid numeric CLI argument in nightly runner.")
        return 1
    drive_root: Path | None = None
    if args.drive_root is not None:
        cand = Path(args.drive_root)
        if cand.is_symlink() or not cand.is_dir():
            _logger.error("--drive-root must be an existing non-symlink dir: %s", cand)
            return 1
        drive_root = cand.resolve()

    lock_path = (
        Path(args.lock_path)
        if args.lock_path
        else Path(tempfile.gettempdir()) / _DEFAULT_LOCK_FILENAME
    )
    try:
        db_path = validate_local_runtime_path(args.db, label="--db", drive_root=drive_root)
        validate_local_runtime_path(lock_path, label="--lock-path", drive_root=drive_root)
    except ValueError as err:
        _logger.error("Invalid local runtime path: %s", err)
        return 1

    local_digest = db_path.parent / "digests" / "gate1_digest.md"
    stage_runner = runner or _default_stage_runner
    workdir = (repo_root or _REPO_ROOT).resolve()
    exits: dict[str, int | None] = {"discover": None, "triage": None, "digest": None}

    def _status_body(status: str, digest_p: Path, **extra: Any) -> dict[str, Any]:
        # Keep status JSON keys uniform across OK and FAILED outcomes.
        body: dict[str, Any] = {
            "run_date_utc": run_date_utc,
            "status": status,
            "discover_exit": exits["discover"],
            "triage_exit": exits["triage"],
            "digest_exit": exits["digest"],
            "archived_completed_briefs": 0,
            "promoted_from_backlog": 0,
            "pending_approved_briefs": 0,
            "digest_path": str(digest_p),
            "wall_seconds": round(max(0.0, time.monotonic() - t_start), 2),
        }
        body.update(extra)
        return body

    try:
        with nightly_lock(lock_path) as locked:
            if not locked:
                _logger.info(
                    "Context A nightly runner already running (lock=%s); exit 0.", lock_path
                )
                return 0
            # Run discover -> triage -> digest sequentially, halting on first non-zero exit.
            for stage, cmd in build_stage_commands(
                args, db_path=db_path, local_digest_path=local_digest
            ):
                _logger.info("Starting Context A stage: %s", stage)
                proc = stage_runner(cmd, workdir, float(args.timeout_seconds))
                exits[stage] = int(proc.returncode)
                if proc.returncode != 0:
                    err_txt = scrub_secrets(proc.stderr or proc.stdout or "")
                    _logger.error("Stage %s failed (exit=%d): %s", stage, proc.returncode, err_txt)
                    _write_status(
                        local_digest,
                        drive_root,
                        _status_body(
                            "FAILED", local_digest, failed_stage=stage, error_summary=err_txt
                        ),
                    )
                    return 1
            if drive_root is not None:
                if not local_digest.is_file():
                    msg = f"Expected local digest missing: {local_digest}"
                    _logger.error("%s", msg)
                    _write_status(
                        local_digest,
                        drive_root,
                        _status_body(
                            "FAILED", local_digest, failed_stage="digest_mirror", error_summary=msg
                        ),
                    )
                    return 1
                # Archive APPROVED briefs first so freed slots can be topped up from backlog.
                archived = archive_completed_briefs(drive_root) if args.archive_completed else 0
                backlog_dir = (
                    Path(args.backlog_dir) if args.backlog_dir else drive_root / "backlog_briefs"
                )
                promoted, pending = promote_backlog_briefs(
                    drive_root, backlog_dir, args.target_queue_size
                )
                mirrored = _mirror_digest(local_digest, drive_root)
                _write_status(
                    local_digest,
                    drive_root,
                    _status_body(
                        "OK",
                        mirrored,
                        archived_completed_briefs=archived,
                        promoted_from_backlog=promoted,
                        pending_approved_briefs=pending,
                    ),
                )
            else:
                _write_status(local_digest, None, _status_body("OK", local_digest))
            return 0
    except (OSError, ValueError) as err:
        scrubbed_err = scrub_secrets(str(err))
        _logger.error("Nightly runner aborted: %s", scrubbed_err)
        # Best-effort FAILED status write so prior OK status does not remain stale.
        with suppress(OSError, ValueError):
            _write_status(
                local_digest,
                drive_root,
                _status_body(
                    "FAILED", local_digest, failed_stage="housekeeping", error_summary=scrubbed_err
                ),
            )
        return 1


# Standard CLI entrypoint configuring lazy %-formatted logging.
def main(argv: Sequence[str] | None = None) -> int:
    """Configure logging and execute `run_nightly`."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return run_nightly(argv)


if __name__ == "__main__":
    sys.exit(main())
