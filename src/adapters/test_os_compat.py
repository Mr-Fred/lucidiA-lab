"""Hermetic tests for cross-platform OS primitives in `src.adapters._os_compat`."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.adapters._os_compat import (
    is_drive_fuse_path,
    open_regular_fd,
    popen_isolation_kwargs,
    pread_bounded,
    terminate_process_group,
    try_lock_file_nb,
    unlock_file,
)
from src.adapters.manim_renderer_adapter import _resolve_venv_bin


def test_open_regular_fd_read_write_and_symlink_rejection(tmp_path: Path) -> None:
    """Open regular files in binary mode and reject leaf symlinks with `ELOOP`."""
    target = tmp_path / "payload.bin"
    payload = b"line1\r\n\x1aline2\x00end"
    wfd = open_regular_fd(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        assert os.write(wfd, payload) == len(payload)
    finally:
        os.close(wfd)
    rfd = open_regular_fd(target, os.O_RDONLY, nonblock=True)
    try:
        assert os.read(rfd, 128) == payload
    finally:
        os.close(rfd)
    # Leaf symlinks must fail closed with ELOOP on both POSIX and Windows.
    sym = tmp_path / "link.bin"
    sym.symlink_to(target)
    with pytest.raises(OSError) as exc_info:
        open_regular_fd(sym, os.O_RDONLY, nonblock=True)
    assert exc_info.value.errno == errno.ELOOP


def test_file_locking_dual_fd_concurrent_read_multiprocess_and_reacquire(tmp_path: Path) -> None:
    """Enforce exclusive locking across FDs and processes without blocking offset-0 reads."""
    lock_file = tmp_path / "shared.lock"
    owner_bytes = b'{"holder":"owner1"}'
    probe_code = (
        "import os, sys; from pathlib import Path; "
        "from src.adapters._os_compat import open_regular_fd, try_lock_file_nb, unlock_file; "
        "fd = open_regular_fd(Path(sys.argv[1]), os.O_RDWR | os.O_CREAT, 0o600)\n"
        "try:\n    ok = try_lock_file_nb(fd)\n    if ok: unlock_file(fd)\n"
        "    sys.exit(0 if ok else 42)\nfinally:\n    os.close(fd)\n"
    )

    def _run_probe() -> int:
        cmd = [sys.executable, "-c", probe_code, str(lock_file)]
        return subprocess.run(cmd, capture_output=True, timeout=10.0, shell=False).returncode

    fd1 = open_regular_fd(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    fd2 = open_regular_fd(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert try_lock_file_nb(fd1) is True
        os.ftruncate(fd1, 0)
        os.lseek(fd1, 0, os.SEEK_SET)
        assert os.write(fd1, owner_bytes) == len(owner_bytes)
        # Second open descriptor in the same process must observe contention immediately.
        assert try_lock_file_nb(fd2) is False
        # Offset-0 metadata remains readable while the exclusive sentinel lock is held.
        rfd = open_regular_fd(lock_file, os.O_RDONLY, nonblock=True)
        try:
            assert pread_bounded(rfd, 128, 0) == owner_bytes
        finally:
            os.close(rfd)
        assert lock_file.read_bytes() == owner_bytes
        # Real child OS process must also fail non-blocking acquisition while locked.
        assert _run_probe() == 42
        # Releasing fd1 allows fd2 to re-acquire immediately, then child succeeds after unlock.
        unlock_file(fd1)
        assert try_lock_file_nb(fd2) is True
        unlock_file(fd2)
        assert _run_probe() == 0
    finally:
        os.close(fd1)
        os.close(fd2)


def test_pread_bounded_offsets_and_eof(tmp_path: Path) -> None:
    """Read bounded slices at arbitrary offsets and return empty bytes past EOF."""
    data_file = tmp_path / "chunk.bin"
    data_file.write_bytes(b"0123456789abcdef")
    fd = open_regular_fd(data_file, os.O_RDONLY, nonblock=True)
    try:
        assert pread_bounded(fd, 4, 0) == b"0123"
        assert pread_bounded(fd, 6, 4) == b"456789"
        assert pread_bounded(fd, 100, 12) == b"cdef"
        assert pread_bounded(fd, 8, 999) == b""
    finally:
        os.close(fd)


def test_is_drive_fuse_path_detection_and_sibling_preservation(tmp_path: Path) -> None:
    """Detect `/content/drive` paths/symlinks while preserving `/content/drive_other`."""
    # Direct, nested, double-slash, drive-letter, and dotdot-normalized Drive paths return True.
    assert is_drive_fuse_path("/content/drive") is True
    assert is_drive_fuse_path("/content/drive/") is True
    assert is_drive_fuse_path("/content/drive/MyDrive/LucidiaLab/gpu.lock") is True
    assert is_drive_fuse_path("//content/drive/MyDrive/x.lock") is True
    assert is_drive_fuse_path("C:\\content\\drive\\MyDrive\\gpu.lock") is True
    assert is_drive_fuse_path("/content/foo/../drive/gpu.lock") is True
    if sys.platform == "win32":
        # Windows paths are case-insensitive and may include extended-length `\\?\` prefixes.
        assert is_drive_fuse_path(r"C:\Content\Drive\MyDrive\x.lock") is True
        assert is_drive_fuse_path(r"\\?\C:\Content\Drive\MyDrive\x.lock") is True
    # Sibling prefix `/content/drive_other`, local paths, blanks, and NUL paths return False.
    assert is_drive_fuse_path("/content/drive_other/lucidia.lock") is False
    assert is_drive_fuse_path("//content/drive_other/x.lock") is False
    assert is_drive_fuse_path("C:\\content\\drive_other\\lucidia.lock") is False
    assert is_drive_fuse_path(tmp_path / "local.lock") is False
    assert is_drive_fuse_path("") is False
    assert is_drive_fuse_path("/tmp/a\x00b") is False
    # Symlink into `/content/drive` fails closed; symlink into `/content/drive_other` stays False.
    link_drive = tmp_path / "drive_alias.lock"
    link_drive.symlink_to("/content/drive/MyDrive/secret.lock")
    assert is_drive_fuse_path(link_drive) is True
    link_other = tmp_path / "other_alias.lock"
    link_other.symlink_to("/content/drive_other/safe.lock")
    assert is_drive_fuse_path(link_other) is False


def test_popen_isolation_kwargs_and_terminate_process_group() -> None:
    """Isolate a real sleeping child process and reap it cleanly via `terminate_process_group`."""
    kwargs = popen_isolation_kwargs()
    if sys.platform == "win32":
        assert kwargs == {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        assert kwargs == {"start_new_session": True}
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    dn = subprocess.DEVNULL
    proc = subprocess.Popen(cmd, shell=False, stdout=dn, stderr=dn, **kwargs)
    try:
        assert proc.poll() is None
        terminate_process_group(proc)
        assert proc.wait(timeout=5.0) != 0
        assert proc.poll() is not None
        # Repeated teardown on an already-exited handle must remain a safe no-op.
        terminate_process_group(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_resolve_venv_bin_windows_exe_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prefer exact sibling binary first, then fall back to `<name>.exe` on Windows."""
    scripts_dir = tmp_path / "Scripts"
    scripts_dir.mkdir()
    for name in ("python.exe", "manim", "ffprobe.exe", "tool.bat.exe"):
        (scripts_dir / name).write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(scripts_dir / "python.exe"))
    assert _resolve_venv_bin("manim") == str(scripts_dir / "manim")
    # Probe `.exe` only on Windows and only when executable has no explicit suffix.
    monkeypatch.setattr(sys, "platform", "win32")
    assert _resolve_venv_bin("ffprobe") == str(scripts_dir / "ffprobe.exe")
    assert _resolve_venv_bin("tool.bat") == "tool.bat"
    assert _resolve_venv_bin("missing_bin") == "missing_bin"
