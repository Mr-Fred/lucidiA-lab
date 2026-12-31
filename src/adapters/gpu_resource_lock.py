"""Cross-process GPU VRAM mutex, concurrency resolver, and audit telemetry.

Combines a process-local non-blocking `threading.Lock` (keyed by resolved lock
path) with OS-backed `fcntl.flock(LOCK_EX | LOCK_NB)` so concurrent threads,
asyncio coroutines, and OS processes (e.g., `colab_media_worker_server.py`
FLUX worker + isolated Chatterbox/Ollama/Remotion-GPU) never contend on CUDA
VRAM simultaneously.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import math
import os
import stat
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.adapters.ffmpeg_media_finalizer import atomic_write_text
from src.studio.exceptions import GpuLockTimeoutError

_logger = logging.getLogger(__name__)
GPU_LOCK_ENV_VAR = "LUCIDIA_GPU_LOCK_PATH"
DEFAULT_GPU_LOCK_FILENAME = "lucidia_gpu_vram.lock"
DEFAULT_GPU_LOCK_TIMEOUT_S = 660.0
DEFAULT_GPU_POLL_INTERVAL_S = 0.05
_DRIVE_FUSE_ROOT = Path("/content/drive")
_MAX_OWNER_BYTES = 4096
_MAX_EVENTS_FILE_BYTES = 4 * 1024 * 1024
_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

# Process-local mutex registry keyed by canonical lock path to serialize threads & coroutines.
_REGISTRY_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


# Emit canonical Z-suffixed UTC timestamps for lock owner and event logs.
def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 string."""
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")


# Maintain one process-wide threading.Lock per canonical lock file path.
def _get_thread_lock(resolved_path: Path) -> threading.Lock:
    """Return the process-wide `threading.Lock` bound to `resolved_path`."""
    with _REGISTRY_GUARD:
        lock = _THREAD_LOCKS.get(resolved_path)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[resolved_path] = lock
        return lock


# Enforce finite positive non-bool durations across timeout and poll inputs.
def _validate_positive_float(value: float, name: str) -> float:
    """Reject booleans, non-finite numbers, or non-positive durations."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive float, got {value!r}.")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and > 0.0, got {value!r}.")
    return fval


# Guard against Drive FUSE mounts and NUL/blank lock file paths.
def validate_gpu_lock_path(raw_path: str | Path) -> Path:
    """Validate and canonicalize a local filesystem GPU lock path.

    Args:
        raw_path: Candidate filesystem path for the cross-process lock file.

    Returns:
        Resolved canonical local `Path` safe for `fcntl.flock`.

    Raises:
        ValueError: If the path is blank, contains NUL bytes, or resides under
            Google Drive FUSE (`/content/drive`).
    """
    text = str(raw_path).strip()
    if not text or "\x00" in text:
        raise ValueError(f"Invalid GPU lock path: {raw_path!r}.")
    # Normalize lexical path without following symlinks first to catch raw /content/drive paths.
    abs_raw = Path(os.path.abspath(text))
    if abs_raw.is_relative_to(_DRIVE_FUSE_ROOT):
        raise ValueError(
            f"GPU lock path {raw_path!r} must not reside under Google Drive FUSE "
            f"({_DRIVE_FUSE_ROOT}); flock is unreliable on FUSE mounts."
        )
    # Also resolve symlinks so `/tmp/link -> /content/drive/...` fails closed.
    resolved = abs_raw.resolve()
    if resolved.is_relative_to(_DRIVE_FUSE_ROOT):
        raise ValueError(
            f"GPU lock path {raw_path!r} resolves under Google Drive FUSE "
            f"({resolved}); flock is unreliable on FUSE mounts."
        )
    return resolved


# Resolve explicit override, env var, or local tempdir default lock file.
def resolve_gpu_lock_path(lock_path: str | Path | None = None) -> Path:
    """Resolve the active GPU lock file path from explicit arg, env var, or tempdir.

    Args:
        lock_path: Optional explicit path overriding `LUCIDIA_GPU_LOCK_PATH`.

    Returns:
        Validated local `Path` for the GPU mutex lock file.

    Raises:
        ValueError: If `lock_path` or `LUCIDIA_GPU_LOCK_PATH` is blank or under Drive FUSE.
    """
    if lock_path is not None:
        return validate_gpu_lock_path(lock_path)
    env_val = os.environ.get(GPU_LOCK_ENV_VAR)
    if env_val is not None:
        return validate_gpu_lock_path(env_val)
    return validate_gpu_lock_path(Path(tempfile.gettempdir()) / DEFAULT_GPU_LOCK_FILENAME)


# Resolve CLI concurrency setting to safe Colab L4 cap (1 or 2).
def resolve_concurrency(
    requested: str | int,
    *,
    dry_run: bool = False,
    cpu_count: int | None = None,
) -> int:
    """Resolve `--concurrency auto|1|2` into a safe bounded worker count (`1` or `2`).

    Args:
        requested: CLI setting (`"auto"`, `"1"`, `"2"`, `1`, or `2`).
        dry_run: Whether running in offline dry-run mode (forces `"auto"` -> `1`).
        cpu_count: Optional CPU count override for deterministic testing.

    Returns:
        Bounded integer worker count (`1` or `2`).

    Raises:
        ValueError: If `requested` is outside the allowed values or a boolean.
    """
    if isinstance(requested, bool):
        raise ValueError(f"concurrency must be 'auto', 1, or 2; got {requested!r}.")
    tok = str(requested).strip().lower()
    if tok == "1":
        return 1
    if tok == "2":
        return 2
    if tok == "auto":
        if dry_run:
            return 1
        cores = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
        return 2 if cores >= 2 else 1
    raise ValueError(f"Invalid concurrency value {requested!r}; expected 'auto', '1', or '2'.")


# Immutable Pydantic record persisted to cross-process JSONL event log.
class GpuLockEvent(BaseModel):
    """Immutable telemetry record emitted whenever a GPU lock lease is released."""

    model_config = _STRICT_CONFIG

    holder: str = Field(min_length=1)
    pid: int = Field(ge=0)
    wait_ms: float = Field(ge=0.0)
    hold_ms: float = Field(ge=0.0)
    acquired_mono_ns: int = Field(ge=0)
    released_mono_ns: int = Field(ge=0)
    acquired_at_utc: str = Field(min_length=1)
    released_at_utc: str = Field(min_length=1)


@dataclass(frozen=True, slots=True)
# Lightweight lease object yielded while a caller holds GPU exclusivity.
class GpuLockLease:
    """Active cross-process GPU lock lease yielded to the caller's critical section."""

    holder: str
    pid: int
    lock_path: Path
    acquired_at_utc: str
    acquired_mono_ns: int
    wait_ms: float


# Persisted concurrency_audit.json schema shared by episodes and batches.
class ConcurrencyAudit(BaseModel):
    """Strict persisted receipt written as `concurrency_audit.json`."""

    model_config = _STRICT_CONFIG

    concurrency_mode: str = Field(min_length=1)
    max_workers: int = Field(ge=1, le=2)
    gpu_lock_path: str = Field(min_length=1)
    gpu_lock_acquisitions: int = Field(ge=0)
    gpu_max_wait_ms: float = Field(ge=0.0)
    gpu_total_hold_ms: float = Field(ge=0.0)
    peak_active_workers: int = Field(ge=0)
    sum_worker_wall_seconds: float = Field(ge=0.0)
    total_wall_seconds: float = Field(ge=0.0)
    overlap_speedup_ratio: float = Field(ge=0.0)
    gpu_overlap_violations: int = Field(ge=0)


# Optional in-memory thread-safe collector complementing cross-process JSONL.
class GpuLockRecorder:
    """Thread-safe in-process collector of `GpuLockEvent` telemetry intervals."""

    def __init__(self) -> None:
        """Initialize an empty thread-safe event list."""
        self._guard = threading.Lock()
        self._events: list[GpuLockEvent] = []

    def record(self, event: GpuLockEvent) -> None:
        """Append one completed `GpuLockEvent` safely from any thread."""
        with self._guard:
            self._events.append(event)

    @property
    def events(self) -> tuple[GpuLockEvent, ...]:
        """Return an immutable snapshot of recorded events."""
        with self._guard:
            return tuple(self._events)


# Verify mutual exclusion over sorted half-open monotonic intervals.
def compute_gpu_overlap_violations(events: Sequence[GpuLockEvent]) -> int:
    """Count overlapping half-open `[acquired_mono_ns, released_mono_ns)` intervals.

    Args:
        events: Recorded `GpuLockEvent` intervals (may span multiple OS processes
            on the same Linux host sharing `CLOCK_MONOTONIC`).

    Returns:
        Number of intervals that began strictly before a prior interval released.
    """
    if len(events) < 2:
        return 0
    ordered = sorted(events, key=lambda ev: (ev.acquired_mono_ns, ev.released_mono_ns))
    violations = 0
    max_released = ordered[0].released_mono_ns
    # Back-to-back intervals (acquired == prev released) are non-overlapping (0 violations).
    for ev in ordered[1:]:
        if ev.acquired_mono_ns < max_released:
            violations += 1
        if ev.released_mono_ns > max_released:
            max_released = ev.released_mono_ns
    return violations


def events_log_path_for(lock_path: Path) -> Path:
    """Return the sibling cross-process JSONL event log path for `lock_path`."""
    return Path(f"{lock_path}.events.jsonl")


# Read bounded cross-process JSONL lock telemetry safely via O_NOFOLLOW.
def read_gpu_lock_events(lock_path: Path, *, since_mono_ns: int = 0) -> tuple[GpuLockEvent, ...]:
    """Read cross-process `GpuLockEvent` lines recorded since `since_mono_ns`.

    Args:
        lock_path: Canonical lock file path whose sibling `.events.jsonl` is inspected.
        since_mono_ns: Minimum `released_mono_ns` cutoff (monotonic clock nanoseconds).

    Returns:
        Immutable tuple of validated `GpuLockEvent` records matching the cutoff.
    """
    log_path = events_log_path_for(lock_path)
    try:
        fd = os.open(str(log_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ()
        # Tail-read the newest 4 MiB window so long-lived logs never drop recent events.
        trimmed = st.st_size > _MAX_EVENTS_FILE_BYTES
        if trimmed:
            os.lseek(fd, st.st_size - _MAX_EVENTS_FILE_BYTES, os.SEEK_SET)
        chunks: list[bytes] = []
        total = 0
        while total < _MAX_EVENTS_FILE_BYTES:
            buf = os.read(fd, min(65536, _MAX_EVENTS_FILE_BYTES - total))
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
    finally:
        os.close(fd)
    events: list[GpuLockEvent] = []
    raw_lines = b"".join(chunks).decode("utf-8", errors="replace").splitlines()
    for raw_line in raw_lines[1:] if trimmed and raw_lines else raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = GpuLockEvent.model_validate_json(line)
        except (ValidationError, ValueError):
            continue
        if ev.released_mono_ns >= since_mono_ns:
            events.append(ev)
    return tuple(events)


# Merge cross-process JSONL and in-memory events into one ConcurrencyAudit.
def build_concurrency_audit(
    *,
    concurrency_mode: str,
    max_workers: int,
    gpu_lock: GpuResourceLock | None,
    since_mono_ns: int,
    peak_active_workers: int,
    sum_worker_wall_seconds: float,
    total_wall_seconds: float,
) -> ConcurrencyAudit:
    """Aggregate cross-process + in-memory GPU lock telemetry into `ConcurrencyAudit`.

    Args:
        concurrency_mode: Requested concurrency mode (`"auto"`, `"1"`, or `"2"`).
        max_workers: Resolved active worker cap (`1` or `2`).
        gpu_lock: Optional shared `GpuResourceLock` supplying lock path and events.
        since_mono_ns: Monotonic start timestamp filtering cross-process events to this run.
        peak_active_workers: Maximum concurrent chapter/brief workers observed.
        sum_worker_wall_seconds: Sum of individual worker wall durations.
        total_wall_seconds: End-to-end wall clock duration of the run.

    Returns:
        Validated immutable `ConcurrencyAudit` receipt.
    """
    seen: dict[tuple[int, int, str], GpuLockEvent] = {}
    if gpu_lock is not None:
        for ev in read_gpu_lock_events(gpu_lock.lock_path, since_mono_ns=since_mono_ns):
            seen[(ev.pid, ev.acquired_mono_ns, ev.holder)] = ev
        if gpu_lock.recorder is not None:
            for ev in gpu_lock.recorder.events:
                if ev.released_mono_ns >= since_mono_ns:
                    seen[(ev.pid, ev.acquired_mono_ns, ev.holder)] = ev
    merged = tuple(sorted(seen.values(), key=lambda e: (e.acquired_mono_ns, e.released_mono_ns)))
    max_wait = max((e.wait_ms for e in merged), default=0.0)
    total_hold = sum(e.hold_ms for e in merged)
    safe_sum = max(0.0, float(sum_worker_wall_seconds))
    safe_wall = max(0.0, float(total_wall_seconds))
    speedup = round(safe_sum / safe_wall, 3) if safe_wall > 1e-6 and safe_sum > 0.0 else 1.0
    return ConcurrencyAudit(
        concurrency_mode=concurrency_mode,
        max_workers=max_workers,
        gpu_lock_path=str(gpu_lock.lock_path) if gpu_lock is not None else "disabled",
        gpu_lock_acquisitions=len(merged),
        gpu_max_wait_ms=round(max_wait, 2),
        gpu_total_hold_ms=round(total_hold, 2),
        peak_active_workers=max(0, int(peak_active_workers)),
        sum_worker_wall_seconds=round(safe_sum, 3),
        total_wall_seconds=round(safe_wall, 3),
        overlap_speedup_ratio=speedup,
        gpu_overlap_violations=compute_gpu_overlap_violations(merged),
    )


def write_concurrency_audit(path: Path, audit: ConcurrencyAudit) -> Path:
    """Persist `audit` atomically as formatted JSON to `path`."""
    # Atomically persist formatted audit JSON confined to its parent directory.
    return atomic_write_text(path, path.parent, audit.model_dump_json(indent=2) + "\n")


# Handle short POSIX writes when persisting owner JSON or JSONL lines.
def _write_all(fd: int, data: bytes) -> None:
    """Write every byte in `data` to `fd`, looping across partial POSIX writes."""
    view = memoryview(data)
    written = 0
    while written < len(data):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError("Short write of 0 bytes to GPU lock file.")
        written += step


# Two-tier non-blocking threading.Lock + POSIX fcntl.flock GPU VRAM mutex.
class GpuResourceLock:
    """Two-tier thread + OS `fcntl.flock` cross-process GPU VRAM mutex."""

    def __init__(
        self,
        lock_path: str | Path | None = None,
        *,
        poll_interval_s: float = DEFAULT_GPU_POLL_INTERVAL_S,
        recorder: GpuLockRecorder | None = None,
        record_events_file: bool = True,
    ) -> None:
        """Initialize the GPU mutex without acquiring the lock yet.

        Args:
            lock_path: Optional explicit lock path (defaults to env var or tempdir).
            poll_interval_s: Non-blocking retry sleep interval in seconds.
            recorder: Optional thread-safe in-memory telemetry collector.
            record_events_file: When True, appends compact `GpuLockEvent` JSONL lines
                to `<lock_path>.events.jsonl` while holding `flock`.
        """
        self._lock_path = resolve_gpu_lock_path(lock_path)
        self._poll_interval_s = _validate_positive_float(poll_interval_s, "poll_interval_s")
        self._thread_lock = _get_thread_lock(self._lock_path)
        self._recorder = recorder
        self._record_events_file = bool(record_events_file)

    @classmethod
    def from_env(
        cls,
        *,
        lock_path: str | Path | None = None,
        recorder: GpuLockRecorder | None = None,
    ) -> GpuResourceLock:
        """Build a `GpuResourceLock` from explicit `lock_path` or `LUCIDIA_GPU_LOCK_PATH`."""
        return cls(lock_path=lock_path, recorder=recorder)

    @property
    def lock_path(self) -> Path:
        """Return canonical local filesystem path of the lock file."""
        return self._lock_path

    @property
    def recorder(self) -> GpuLockRecorder | None:
        """Return optional attached `GpuLockRecorder`."""
        return self._recorder

    def _try_acquire_once(self, holder: str, wait_start_ns: int) -> tuple[int, GpuLockLease] | None:
        """Attempt one non-blocking thread + OS `flock` acquisition without blocking."""
        # Non-blocking thread lock guarantees acquire_async never stalls the event loop thread.
        if not self._thread_lock.acquire(blocking=False):
            return None
        fd: int | None = None
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            # Open with O_NOFOLLOW (never O_TRUNC before flock) to prevent symlink & owner clobber.
            fd = os.open(
                str(self._lock_path),
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"GPU lock path is not a regular file: {self._lock_path}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                fd = None
                self._thread_lock.release()
                return None
            # Truncate and write active owner JSON strictly AFTER flock succeeds.
            acq_ns = time.monotonic_ns()
            acq_utc = _utc_now_iso()
            owner_bytes = json.dumps(
                {"holder": holder, "pid": os.getpid(), "acquired_at": acq_utc},
                separators=(",", ":"),
            ).encode("utf-8")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            _write_all(fd, owner_bytes)
            lease = GpuLockLease(
                holder=holder,
                pid=os.getpid(),
                lock_path=self._lock_path,
                acquired_at_utc=acq_utc,
                acquired_mono_ns=acq_ns,
                wait_ms=max(0.0, (acq_ns - wait_start_ns) / 1_000_000.0),
            )
            return fd, lease
        except BaseException:
            if fd is not None:
                with suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            self._thread_lock.release()
            raise

    # Inspect active lock owner JSON via bounded pread without clobbering.
    def _read_owner_metadata(self) -> str:
        """Read active owner JSON bounded to `_MAX_OWNER_BYTES` without mutating the lock."""
        try:
            fd = os.open(str(self._lock_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return "unknown"
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "unknown"
            raw = os.pread(fd, _MAX_OWNER_BYTES, 0).decode("utf-8", errors="replace").strip()
            if not raw:
                return "unknown"
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return json.dumps(parsed, sort_keys=True, separators=(",", ":"))
            return "unknown"
        except (OSError, ValueError):
            return "unreadable"
        finally:
            os.close(fd)

    # Append JSONL telemetry while holding flock so cross-process writes stay atomic.
    def _append_event_locked(self, event: GpuLockEvent) -> None:
        """Append one JSONL telemetry event while still holding OS `flock`."""
        log_path = events_log_path_for(self._lock_path)
        line = (event.model_dump_json() + "\n").encode("utf-8")
        try:
            efd = os.open(
                str(log_path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
            )
            try:
                if stat.S_ISREG(os.fstat(efd).st_mode):
                    _write_all(efd, line)
            finally:
                os.close(efd)
        except OSError as err:
            _logger.warning("Failed to append GPU lock event to %s: %s", log_path, err)

    # Emit telemetry then unlock, close FD (never unlink), and release thread lock.
    def _release(self, fd: int, lease: GpuLockLease) -> None:
        """Emit telemetry, unlock `flock`, close FD (never unlink), and release thread lock."""
        rel_ns = time.monotonic_ns()
        event = GpuLockEvent(
            holder=lease.holder,
            pid=lease.pid,
            wait_ms=round(lease.wait_ms, 3),
            hold_ms=round(max(0.0, (rel_ns - lease.acquired_mono_ns) / 1_000_000.0), 3),
            acquired_mono_ns=lease.acquired_mono_ns,
            released_mono_ns=rel_ns,
            acquired_at_utc=lease.acquired_at_utc,
            released_at_utc=_utc_now_iso(),
        )
        try:
            if self._record_events_file:
                self._append_event_locked(event)
            if self._recorder is not None:
                self._recorder.record(event)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError as err:
                _logger.warning("GPU lock unlock failed for %s: %s", lease.holder, err)
            finally:
                os.close(fd)
                self._thread_lock.release()

    def _timeout_error(self, holder: str, timeout_s: float) -> GpuLockTimeoutError:
        """Build a diagnostic `GpuLockTimeoutError` reporting the current active owner."""
        owner = self._read_owner_metadata()
        return GpuLockTimeoutError(
            f"Timed out after {timeout_s:.2f}s waiting for GPU lock at {self._lock_path} "
            f"(requester={holder!r}, active_owner={owner})."
        )

    # Synchronous non-blocking poll loop for worker threads and HTTP server.
    @contextmanager
    def acquire_sync(
        self,
        holder: str,
        timeout_s: float = DEFAULT_GPU_LOCK_TIMEOUT_S,
    ) -> Iterator[GpuLockLease]:
        """Synchronously acquire the cross-process GPU VRAM mutex.

        Args:
            holder: Non-blank label identifying the GPU consumer (e.g., `"flux_worker"`).
            timeout_s: Maximum combined thread + OS `flock` wait duration in seconds.

        Yields:
            Active `GpuLockLease` held for the duration of the `with` block.

        Raises:
            ValueError: If `holder` is blank or `timeout_s` is non-positive/non-finite.
            GpuLockTimeoutError: If the lock is not acquired within `timeout_s`.
        """
        clean_holder = holder.strip()
        if not clean_holder:
            raise ValueError("GPU lock holder label must be non-blank.")
        budget_s = _validate_positive_float(timeout_s, "timeout_s")
        start_ns = time.monotonic_ns()
        deadline_ns = start_ns + int(budget_s * 1_000_000_000)
        acquired: tuple[int, GpuLockLease] | None = None
        while True:
            acquired = self._try_acquire_once(clean_holder, start_ns)
            if acquired is not None:
                break
            rem_s = (deadline_ns - time.monotonic_ns()) / 1_000_000_000.0
            if rem_s <= 0.0:
                raise self._timeout_error(clean_holder, budget_s)
            time.sleep(min(self._poll_interval_s, rem_s))
        fd, lease = acquired
        try:
            yield lease
        finally:
            self._release(fd, lease)

    # Async poll loop yielding cleanly to the event loop between attempts.
    @asynccontextmanager
    async def acquire_async(
        self,
        holder: str,
        timeout_s: float = DEFAULT_GPU_LOCK_TIMEOUT_S,
    ) -> AsyncIterator[GpuLockLease]:
        """Asynchronously acquire the cross-process GPU VRAM mutex without blocking the loop.

        Args:
            holder: Non-blank label identifying the GPU consumer (e.g., `"ollama_llm"`).
            timeout_s: Maximum combined thread + OS `flock` wait duration in seconds.

        Yields:
            Active `GpuLockLease` held for the duration of the `async with` block.

        Raises:
            ValueError: If `holder` is blank or `timeout_s` is non-positive/non-finite.
            GpuLockTimeoutError: If the lock is not acquired within `timeout_s`.
        """
        clean_holder = holder.strip()
        if not clean_holder:
            raise ValueError("GPU lock holder label must be non-blank.")
        budget_s = _validate_positive_float(timeout_s, "timeout_s")
        start_ns = time.monotonic_ns()
        deadline_ns = start_ns + int(budget_s * 1_000_000_000)
        acquired: tuple[int, GpuLockLease] | None = None
        while True:
            acquired = self._try_acquire_once(clean_holder, start_ns)
            if acquired is not None:
                break
            rem_s = (deadline_ns - time.monotonic_ns()) / 1_000_000_000.0
            if rem_s <= 0.0:
                raise self._timeout_error(clean_holder, budget_s)
            await asyncio.sleep(min(self._poll_interval_s, rem_s))
        fd, lease = acquired
        try:
            yield lease
        finally:
            self._release(fd, lease)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_GPU_LOCK_FILENAME",
    "DEFAULT_GPU_LOCK_TIMEOUT_S",
    "DEFAULT_GPU_POLL_INTERVAL_S",
    "GPU_LOCK_ENV_VAR",
    "ConcurrencyAudit",
    "GpuLockEvent",
    "GpuLockLease",
    "GpuLockRecorder",
    "GpuResourceLock",
    "build_concurrency_audit",
    "compute_gpu_overlap_violations",
    "events_log_path_for",
    "read_gpu_lock_events",
    "resolve_concurrency",
    "resolve_gpu_lock_path",
    "validate_gpu_lock_path",
    "write_concurrency_audit",
]
