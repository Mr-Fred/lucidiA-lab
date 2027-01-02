"""Cross-platform OS primitives for file locking, safe FD opens, and process groups."""

from __future__ import annotations

import errno
import os
import posixpath
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

# Lock 1 byte at 1 MiB past EOF on Windows so concurrent offset-0 reads never block.
_WIN_LOCK_OFFSET = 1_048_576
_DRIVE_FUSE_PREFIX = "/content/drive"


# Open a regular non-symlink file descriptor safely across Windows and POSIX.
def open_regular_fd(path: Path, flags: int, mode: int = 0o600, *, nonblock: bool = False) -> int:
    """Open a non-symlink file descriptor using platform-appropriate safety flags.

    Args:
        path: Candidate path to open without traversing a leaf symlink.
        flags: Portable `os.O_*` access/creation flags.
        mode: File mode bits applied when `os.O_CREAT` creates a file.
        nonblock: Add `os.O_NONBLOCK` on POSIX so FIFOs fail immediately.
    Returns:
        Open integer OS file descriptor (caller closes via `os.close`).
    Raises:
        OSError: `errno.ELOOP` if `path` is a symlink, or any OS open error.
    """
    if sys.platform == "win32":
        # Windows lacks O_NOFOLLOW; fail closed on leaf symlinks and preserve raw bytes.
        if path.is_symlink():
            raise OSError(errno.ELOOP, "Symlink not permitted", str(path))
        return os.open(str(path), flags | os.O_BINARY, mode)
    else:
        open_flags = flags | os.O_NOFOLLOW | (os.O_NONBLOCK if nonblock else 0)
        return os.open(str(path), open_flags, mode)


# Acquire a non-blocking cross-process exclusive file lock on POSIX or Windows.
def try_lock_file_nb(fd: int) -> bool:
    """Attempt a non-blocking exclusive OS lock on open file descriptor `fd`.

    Args:
        fd: Open OS file descriptor referencing a regular lock file.
    Returns:
        `True` if acquired; `False` if already held elsewhere.
    Raises:
        OSError: On non-contention OS errors (such as `EBADF`).
    """
    if sys.platform == "win32":
        import msvcrt

        # Lock a 1-byte sentinel at 1 MiB past EOF so offset-0 metadata stays readable.
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as err:
            if err.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                return False
            raise
        return True
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            if err.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise
        return True


def unlock_file(fd: int) -> None:
    """Release the exclusive OS lock held on open file descriptor `fd`.

    Args:
        fd: Open OS file descriptor previously locked with `try_lock_file_nb`.
    Raises:
        OSError: If the underlying OS unlock operation fails.
    """
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def pread_bounded(fd: int, size: int, offset: int = 0) -> bytes:
    """Read at most `size` bytes from `fd` starting at `offset` (`pread`/`lseek`).

    Args:
        fd: Open readable OS file descriptor.
        size: Maximum number of bytes to read.
        offset: Starting byte offset within the file.
    Returns:
        Bytes read from `fd` (`b""` at or past EOF).
    Raises:
        OSError: If seeking or reading fails.
    """
    if sys.platform == "win32":
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)
    else:
        return os.pread(fd, size, offset)


def popen_isolation_kwargs() -> dict[str, Any]:
    """Return `subprocess.Popen` kwargs isolating the child process group.

    Returns:
        `CREATE_NEW_PROCESS_GROUP` dict on Windows; `start_new_session` on POSIX.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        return {"start_new_session": True}


# Force-terminate an isolated child process and all of its descendant processes.
def terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    """Force-terminate `proc` and its entire descendant process group.

    Args:
        proc: `subprocess.Popen` handle created with `popen_isolation_kwargs()`.
    """
    # Avoid signaling a reused PID if the child process has already exited.
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        # Reap the full Windows process tree (`shell=False`) before direct kill fallback.
        cmd = ["taskkill", "/F", "/T", "/PID", str(proc.pid)]
        dn = subprocess.DEVNULL
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(cmd, shell=False, stdout=dn, stderr=dn, timeout=3.0, check=False)
        with suppress(OSError):
            proc.kill()
    else:
        # Signal the entire POSIX process group before falling back to direct SIGKILL.
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()


# Normalize slashes and optional Windows drive prefix to match `/content/drive`.
def _has_drive_fuse_prefix(raw: str) -> bool:
    """Return True if normalized `raw` equals or lies under `/content/drive`."""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return False
    # Strip Win32 extended-length prefix (`\\?\`) and optional drive letter (`C:`).
    cleaned = cleaned.removeprefix("//?/")
    if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":":
        cleaned = cleaned[2:]
    # Collapse leading double slashes so POSIX `normpath` does not preserve `//` root.
    while cleaned.startswith("//"):
        cleaned = cleaned[1:]
    norm = posixpath.normpath(cleaned)
    candidate = norm.lower() if sys.platform == "win32" else norm
    return candidate == _DRIVE_FUSE_PREFIX or candidate.startswith(f"{_DRIVE_FUSE_PREFIX}/")


# Reject direct or symlinked Google Drive FUSE paths across POSIX and Windows.
def is_drive_fuse_path(raw_path: str | Path) -> bool:
    """Return True if `raw_path` or its symlink/resolved target is under `/content/drive`.

    Args:
        raw_path: Candidate filesystem path string or `Path`.
    Returns:
        `True` if under `/content/drive`; `False` for siblings (`/content/drive_other`) or local.
    """
    text = str(raw_path).strip()
    if not text or "\x00" in text:
        return False
    # Check raw string, lexical abs path, direct symlink target, and resolved path.
    if _has_drive_fuse_prefix(text):
        return True
    abs_raw = Path(os.path.abspath(text))
    if _has_drive_fuse_prefix(str(abs_raw)):
        return True
    if abs_raw.is_symlink():
        with suppress(OSError):
            if _has_drive_fuse_prefix(os.readlink(abs_raw)):
                return True
    with suppress(OSError):
        if _has_drive_fuse_prefix(str(abs_raw.resolve())):
            return True
    return False


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "is_drive_fuse_path",
    "open_regular_fd",
    "popen_isolation_kwargs",
    "pread_bounded",
    "terminate_process_group",
    "try_lock_file_nb",
    "unlock_file",
]
