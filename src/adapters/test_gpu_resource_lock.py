"""Hermetic unit tests for cross-process `GpuResourceLock` and concurrency telemetry."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.adapters.gpu_resource_lock import (
    GPU_LOCK_ENV_VAR,
    GpuLockEvent,
    GpuLockRecorder,
    GpuResourceLock,
    build_concurrency_audit,
    compute_gpu_overlap_violations,
    read_gpu_lock_events,
    resolve_concurrency,
    resolve_gpu_lock_path,
    validate_gpu_lock_path,
    write_concurrency_audit,
)
from src.studio.exceptions import GpuLockTimeoutError


# 1. Path policy, Drive FUSE guard, env var resolution, and concurrency caps.
def test_gpu_lock_drive_fuse_path_policy_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject `/content/drive` paths/symlinks while allowing `/content/drive_other`."""
    # Exact Drive root and nested paths fail closed.
    for bad in ("/content/drive", "/content/drive/MyDrive/gpu.lock", "", "   ", "/tmp/a\x00b"):
        with pytest.raises(ValueError):
            validate_gpu_lock_path(bad)

    # Sibling prefix `/content/drive_other` is NOT Drive FUSE and must remain valid.
    ok_other = validate_gpu_lock_path("/content/drive_other/lucidia.lock")
    assert ok_other.name == "lucidia.lock"

    # Symlink pointing inside `/content/drive` fails closed via resolved-path check.
    evil_link = tmp_path / "sneaky_drive.lock"
    evil_link.symlink_to("/content/drive/MyDrive/bad.lock")
    with pytest.raises(ValueError, match="Drive FUSE"):
        validate_gpu_lock_path(evil_link)

    # Environment variable overrides default tempdir and rejects blank/Drive values.
    custom = tmp_path / "env_gpu.lock"
    monkeypatch.setenv(GPU_LOCK_ENV_VAR, str(custom))
    assert resolve_gpu_lock_path() == custom.resolve()
    monkeypatch.setenv(GPU_LOCK_ENV_VAR, "   ")
    with pytest.raises(ValueError):
        resolve_gpu_lock_path()

    # Invalid timeout/poll_interval/concurrency parameters fail closed.
    with pytest.raises(ValueError):
        GpuResourceLock(custom, poll_interval_s=0.0)
    with pytest.raises(ValueError):
        GpuResourceLock(custom, poll_interval_s=True)
    assert resolve_concurrency("auto", dry_run=True, cpu_count=8) == 1
    assert resolve_concurrency("auto", dry_run=False, cpu_count=1) == 1
    assert resolve_concurrency("auto", dry_run=False, cpu_count=4) == 2
    assert resolve_concurrency("1", dry_run=False, cpu_count=8) == 1
    assert resolve_concurrency("2", dry_run=True, cpu_count=1) == 2
    for bad_conc in ("0", "3", "invalid", True):
        with pytest.raises(ValueError):
            resolve_concurrency(bad_conc)


# 2. POSIX O_NOFOLLOW symlink rejection and non-regular FIFO rejection.
def test_gpu_lock_rejects_symlink_and_fifo_targets_fail_closed(tmp_path: Path) -> None:
    """Reject symlink lock targets (`O_NOFOLLOW`) and non-regular FIFOs without hanging."""
    real_target = tmp_path / "real.lock"
    real_target.write_text("", encoding="utf-8")
    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(real_target)
    # Bypass resolve() at init by creating symlink AFTER init to simulate `/tmp` race.
    raced = tmp_path / "raced.lock"
    lock = GpuResourceLock(raced, poll_interval_s=0.01)
    raced.symlink_to(real_target)
    with pytest.raises(OSError), lock.acquire_sync("tester", timeout_s=0.2):
        pass

    # Named FIFO (POSIX) or directory (Windows) must fail closed without hanging.
    if sys.platform != "win32" and hasattr(os, "mkfifo"):
        fifo_path = tmp_path / "pipe.lock"
        os.mkfifo(fifo_path)
        fifo_lock = GpuResourceLock(fifo_path, poll_interval_s=0.01)
        # O_RDWR on FIFO opens immediately then fails S_ISREG without blocking.
        with (
            pytest.raises(ValueError, match="not a regular file"),
            fifo_lock.acquire_sync("tester", timeout_s=0.2),
        ):
            pass
    else:
        dir_path = tmp_path / "dir.lock"
        dir_path.mkdir()
        dir_lock = GpuResourceLock(dir_path, poll_interval_s=0.01)
        with pytest.raises((OSError, ValueError)), dir_lock.acquire_sync("tester", timeout_s=0.2):
            pass


# 3. Multi-thread and same-loop async coroutine mutual exclusion (0 deadlock).
def test_gpu_lock_multithread_and_same_loop_async_zero_overlap(tmp_path: Path) -> None:
    """Verify zero overlapping intervals across threads AND same-event-loop async coroutines."""
    lock_path = tmp_path / "contention.lock"
    rec = GpuLockRecorder()
    lock = GpuResourceLock(lock_path, poll_interval_s=0.005, recorder=rec)
    active = 0
    peak = 0
    guard = threading.Lock()

    def _thread_worker(idx: int) -> None:
        nonlocal active, peak
        with lock.acquire_sync(f"thread_{idx}", timeout_s=5.0):
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with guard:
                active -= 1

    # 1. Multi-thread contention inside a single process must serialize cleanly.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_thread_worker, i) for i in range(6)]
        for fut in futures:
            fut.result()
    assert peak == 1
    assert len(rec.events) == 6
    assert compute_gpu_overlap_violations(rec.events) == 0

    # 2. Same-event-loop async contention must NEVER self-deadlock on thread_lock.
    async_active = 0
    async_peak = 0

    async def _async_worker(idx: int) -> None:
        nonlocal async_active, async_peak
        async with lock.acquire_async(f"coro_{idx}", timeout_s=5.0):
            async_active += 1
            async_peak = max(async_peak, async_active)
            await asyncio.sleep(0.02)
            async_active -= 1

    async def _run_all() -> None:
        await asyncio.gather(*[_async_worker(i) for i in range(5)])

    asyncio.run(_run_all())
    assert async_peak == 1
    assert len(rec.events) == 11
    assert compute_gpu_overlap_violations(rec.events) == 0


# 4. Real multi-process contention, timeout owner diagnostics, and exception cleanup.
def test_gpu_lock_multiprocess_contention_timeout_and_exception_release(tmp_path: Path) -> None:
    """Verify real multi-process serialization, timeout diagnostics, corrupt owner, and cleanup."""
    lock_path = tmp_path / "mp.lock"
    start_ns = time.monotonic_ns()

    # Spawn 3 real OS child processes contending on the exact same lock file.
    child_code = (
        "import sys, time; from pathlib import Path; "
        "from src.adapters.gpu_resource_lock import GpuResourceLock; "
        "lock = GpuResourceLock(Path(sys.argv[1]), poll_interval_s=0.005)\n"
        "with lock.acquire_sync(sys.argv[2], timeout_s=10.0):\n"
        "    time.sleep(0.05)\n"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", child_code, str(lock_path), f"proc_{i}"],
            cwd=str(Path.cwd()),
        )
        for i in range(3)
    ]
    for proc in procs:
        assert proc.wait(timeout=15) == 0

    # Cross-process JSONL event log must contain all 3 PIDs with 0 overlapping monotonic intervals.
    mp_events = read_gpu_lock_events(lock_path, since_mono_ns=start_ns)
    assert len(mp_events) == 3
    assert len({e.pid for e in mp_events}) == 3
    assert compute_gpu_overlap_violations(mp_events) == 0

    # Timeout reports active holder + PID without clobbering active owner JSON.
    rec = GpuLockRecorder()
    lock = GpuResourceLock(lock_path, poll_interval_s=0.01, recorder=rec)
    holder_ready = threading.Event()
    release_holder = threading.Event()

    def _hold() -> None:
        with lock.acquire_sync("flux_worker", timeout_s=5.0):
            holder_ready.set()
            release_holder.wait(timeout=5.0)

    t = threading.Thread(target=_hold)
    t.start()
    try:
        assert holder_ready.wait(timeout=2.0)
        with (
            pytest.raises(GpuLockTimeoutError) as exc_info,
            lock.acquire_sync("chatterbox_tts", timeout_s=0.06),
        ):
            pass
        msg = str(exc_info.value)
        assert "chatterbox_tts" in msg and "flux_worker" in msg and str(os.getpid()) in msg
        # Active owner JSON must still be intact (never truncated by contending waiter).
        owner_data = json.loads(lock_path.read_text(encoding="utf-8"))
        assert owner_data["holder"] == "flux_worker"
    finally:
        release_holder.set()
        t.join(timeout=5.0)

    # Corrupt owner JSON degrades cleanly to GpuLockTimeoutError (not JSONDecodeError).
    corrupt_path = tmp_path / "corrupt_owner.lock"
    corrupt_path.write_text("{not-json", encoding="utf-8")
    corrupt_lock = GpuResourceLock(corrupt_path, poll_interval_s=0.01)
    corrupt_ready = threading.Event()
    corrupt_done = threading.Event()

    def _hold_corrupt() -> None:
        with corrupt_lock.acquire_sync("holder_a", timeout_s=2.0):
            corrupt_path.write_text("{broken", encoding="utf-8")
            corrupt_ready.set()
            corrupt_done.wait(timeout=2.0)

    tc = threading.Thread(target=_hold_corrupt)
    tc.start()
    try:
        assert corrupt_ready.wait(timeout=2.0)
        with (
            pytest.raises(GpuLockTimeoutError, match="unreadable"),
            corrupt_lock.acquire_sync("waiter_b", timeout_s=0.05),
        ):
            pass
    finally:
        corrupt_done.set()
        tc.join(timeout=5.0)

    # Exception inside sync and async context managers releases lock cleanly for next waiter.
    with pytest.raises(RuntimeError, match="boom"), lock.acquire_sync("err_sync", timeout_s=1.0):
        raise RuntimeError("boom")
    with lock.acquire_sync("after_sync", timeout_s=0.5) as lease:
        assert lease.holder == "after_sync"

    async def _exc_async() -> None:
        with pytest.raises(RuntimeError, match="async_boom"):
            async with lock.acquire_async("err_async", timeout_s=1.0):
                raise RuntimeError("async_boom")
        async with lock.acquire_async("after_async", timeout_s=0.5) as lease_a:
            assert lease_a.holder == "after_async"

    asyncio.run(_exc_async())


# 5. Half-open overlap math and atomic concurrency_audit.json writer.
def test_gpu_overlap_interval_math_and_audit_writer(tmp_path: Path) -> None:
    """Verify half-open back-to-back intervals yield 0 violations and audit writes atomically."""
    ev1 = GpuLockEvent(
        holder="a",
        pid=1,
        wait_ms=0.0,
        hold_ms=10.0,
        acquired_mono_ns=100,
        released_mono_ns=200,
        acquired_at_utc="2026-12-30T00:00:00Z",
        released_at_utc="2026-12-30T00:00:01Z",
    )
    ev2_touch = ev1.model_copy(
        update={"holder": "b", "acquired_mono_ns": 200, "released_mono_ns": 300}
    )
    ev3_overlap = ev1.model_copy(
        update={"holder": "c", "acquired_mono_ns": 199, "released_mono_ns": 250}
    )
    assert compute_gpu_overlap_violations([ev1, ev2_touch]) == 0
    assert compute_gpu_overlap_violations([ev1, ev3_overlap]) == 1

    # Write ConcurrencyAudit receipt and verify zero-division safety when total_wall == 0.
    lock = GpuResourceLock(tmp_path / "audit.lock")
    audit = build_concurrency_audit(
        concurrency_mode="auto",
        max_workers=2,
        gpu_lock=lock,
        since_mono_ns=time.monotonic_ns(),
        peak_active_workers=0,
        sum_worker_wall_seconds=0.0,
        total_wall_seconds=0.0,
    )
    out = write_concurrency_audit(tmp_path / "concurrency_audit.json", audit)
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded["overlap_speedup_ratio"] == 1.0
    assert loaded["gpu_overlap_violations"] == 0


# Verify FIFO lock/events paths fail or degrade immediately via O_NONBLOCK (no hang).
def test_pr54_fifo_nonblocking_and_events_tail_read(tmp_path: Path) -> None:
    """Confirm non-regular targets fail/degrade non-blocking and tail-read keeps newest events."""
    from src.adapters.gpu_resource_lock import (
        _MAX_EVENTS_FILE_BYTES,
        GpuLockEvent,
        events_log_path_for,
        read_gpu_lock_events,
    )

    if sys.platform != "win32" and hasattr(os, "mkfifo"):
        fifo_lock = tmp_path / "pipe.lock"
        os.mkfifo(fifo_lock)
        lock_fifo = GpuResourceLock(fifo_lock, poll_interval_s=0.005)
        t0 = time.monotonic()
        assert lock_fifo._read_owner_metadata() in {"unknown", "unreadable"}
        assert (time.monotonic() - t0) < 0.5

        reg_lock = tmp_path / "real.lock"
        fifo_ev = events_log_path_for(reg_lock)
        os.mkfifo(fifo_ev)
        t1 = time.monotonic()
        assert read_gpu_lock_events(reg_lock) == ()
        assert (time.monotonic() - t1) < 0.5

        # Append event to readerless FIFO must fail non-blocking (ENXIO) without hanging.
        lock_reg = GpuResourceLock(reg_lock, poll_interval_s=0.005)
        t2 = time.monotonic()
        with lock_reg.acquire_sync("fifo_append_test"):
            pass
        assert (time.monotonic() - t2) < 0.5
    else:
        # On Windows without POSIX FIFOs, directories must fail/degrade without hanging.
        dir_lock_path = tmp_path / "dir_pipe.lock"
        dir_lock_path.mkdir()
        lock_dir = GpuResourceLock(dir_lock_path, poll_interval_s=0.005)
        t0 = time.monotonic()
        assert lock_dir._read_owner_metadata() in {"unknown", "unreadable"}
        assert (time.monotonic() - t0) < 0.5

        reg_lock = tmp_path / "real.lock"
        dir_ev = events_log_path_for(reg_lock)
        dir_ev.mkdir()
        t1 = time.monotonic()
        assert read_gpu_lock_events(reg_lock) == ()
        assert (time.monotonic() - t1) < 0.5

        lock_reg = GpuResourceLock(reg_lock, poll_interval_s=0.005)
        t2 = time.monotonic()
        with lock_reg.acquire_sync("dir_append_test"):
            pass
        assert (time.monotonic() - t2) < 0.5

    # Tail-read retains the newest event even when the JSONL log exceeds 4 MiB.
    big_lock = tmp_path / "big.lock"
    big_log = events_log_path_for(big_lock)
    newest = GpuLockEvent(
        holder="newest_tail",
        pid=42,
        wait_ms=1.0,
        hold_ms=2.0,
        acquired_mono_ns=100,
        released_mono_ns=200,
        acquired_at_utc="2026-12-30T00:00:00Z",
        released_at_utc="2026-12-30T00:00:01Z",
    )
    pad = (b'{"bad":true}\n') * ((_MAX_EVENTS_FILE_BYTES // 13) + 100)
    big_log.write_bytes(pad + (newest.model_dump_json() + "\n").encode("utf-8"))
    tail_events = read_gpu_lock_events(big_lock, since_mono_ns=50)
    assert [e.holder for e in tail_events] == ["newest_tail"]
