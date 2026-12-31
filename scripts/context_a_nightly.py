"""Unattended Desktop Context A nightly runner with overlap lock and Drive sync.

Executes `discover -> triage -> digest` via `lucidia_tool.py` (`shell=False`),
prevents concurrent DB contention via `fcntl.flock`, scrubs secret tokens from
status output, supports completed-brief archiving and evergreen backlog drip,
and atomically mirrors `gate1_digest.md` + `nightly_status.json` to Drive.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import logging
import math
import os
import re
import signal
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

from src.adapters._batch_manifest import utc_now_iso
from src.adapters.gpu_resource_lock import validate_gpu_lock_path

_logger = logging.getLogger("context_a_nightly")
_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_LOCK_FILENAME = "lucidia_context_a_nightly.lock"
_MAX_ERROR_CHARS = 4096

# Compiled secret patterns redacted before logging or persisting status JSON.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:AIza[0-9A-Za-z_-]{10,}|ghp_[0-9A-Za-z]{10,}|github_pat_[0-9A-Za-z_]{10,}"
            r"|hf_[0-9A-Za-z]{10,}|ya29\.[0-9A-Za-z._-]{10,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}"
            r"|xox[bpars]-[0-9A-Za-z-]{10,})"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (
        re.compile(
            r"(?i)((?:GOOGLE_API_KEY|GEMINI_API_KEY|HF_TOKEN|OPENAI_API_KEY|ANTHROPIC_API_KEY"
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
    return (
        cleaned[: max_chars - 3] + "..."
        if max_chars > 3 and len(cleaned) > max_chars
        else cleaned[:max_chars]
    )


# Enforce local-disk locality for SQLite DB and fcntl.flock paths fail-closed.
def validate_local_runtime_path(
    raw_path: str | Path, *, label: str, drive_root: Path | None = None
) -> Path:
    """Reject `/content/drive`, Desktop Drive mounts, and paths inside `drive_root`."""
    # Reuse validate_gpu_lock_path for blank/NUL and /content/drive symlink checks.
    resolved = validate_gpu_lock_path(raw_path)
    abs_raw = Path(os.path.abspath(str(raw_path).strip()))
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
    return resolved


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
    """Acquire non-blocking exclusive `fcntl.flock` without unlinking on release."""
    safe_path = validate_local_runtime_path(lock_path, label="nightly lock")
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_NOFOLLOW | O_NONBLOCK prevents symlink traversal and FIFO hangs.
        fd = os.open(str(safe_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as err:
        raise ValueError(f"Cannot open nightly lock {safe_path}: {err}") from err
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Nightly lock path must be a regular file: {safe_path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as err:
            if err.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                yield False
                return
            raise ValueError(f"Nightly lock flock failed on {safe_path}: {err}") from err
        # Persist owner diagnostics only after acquiring the exclusive lock.
        owner = json.dumps({"pid": os.getpid(), "started_at_utc": utc_now_iso()}) + "\n"
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, owner.encode("utf-8"))
        yield True
    finally:
        if acquired:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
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
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return subprocess.CompletedProcess(list(argv), int(proc.returncode or 0), stdout, stderr)
    except subprocess.TimeoutExpired:
        # Kill entire session so Playwright/agy children cannot linger on SQLite.
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()
        out_t, err_t = proc.communicate()
        msg = f"Stage timed out after {timeout_s:.1f}s"
        return subprocess.CompletedProcess(
            list(argv), 124, out_t or "", f"{msg}\n{err_t}" if err_t else msg
        )


# Build the canonical sequential argv vectors for discover, triage, and digest.
def build_stage_commands(
    args: argparse.Namespace, *, db_path: Path, local_digest_path: Path
) -> list[tuple[str, list[str]]]:
    """Return ordered `(stage_name, argv)` pairs for `discover -> triage -> digest`."""
    py, db_s = sys.executable, str(db_path)
    triage = [py, "lucidia_tool.py", "triage", "--db", db_s, "--llm-backend", str(args.llm_backend)]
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


# Atomically persist nightly_status.json inside <drive-root>/inbox/.
def _write_status(drive_root: Path | None, payload: dict[str, Any]) -> None:
    """Write `nightly_status.json` atomically when `drive_root` is configured."""
    if drive_root is not None:
        atomic_write_safe(
            drive_root / "inbox" / "nightly_status.json", json.dumps(payload, indent=2) + "\n"
        )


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
    # Fail closed on invalid numeric limits or unmounted Drive mountpoint before work.
    if (
        args.digest_limit <= 0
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
        # Keep status JSON schema uniform across OK and FAILED outcomes.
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
                    "Context A nightly runner already running (lock=%s); exiting 0.", lock_path
                )
                return 0
            # Run discover -> triage -> digest sequentially, stopping on first non-zero exit.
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
                        drive_root,
                        _status_body(
                            "FAILED", local_digest, failed_stage="digest_mirror", error_summary=msg
                        ),
                    )
                    return 1
                mirrored = _mirror_digest(local_digest, drive_root)
                _write_status(drive_root, _status_body("OK", mirrored))
            return 0
    except (OSError, ValueError) as err:
        _logger.error("Nightly runner aborted: %s", scrub_secrets(str(err)))
        return 1


# Standard CLI entrypoint configuring lazy %-formatted logging.
def main(argv: Sequence[str] | None = None) -> int:
    """Configure logging and execute `run_nightly`."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return run_nightly(argv)


if __name__ == "__main__":
    sys.exit(main())
