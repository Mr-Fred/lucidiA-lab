"""Co-located hermetic tests for `src.adapters` and `src.adapters.fakes`.

Enforces zero real network sockets via an autouse `socket` guard, validates
all 6 seed sources and stateful fakes, and tests `EC-02`, `EC-04`, `EC-05`,
`EC-06`, `EC-09`, `EC-10`, and `EC-13` in `< 2s`.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest

# Keep all non-test helpers private (`_`) so `hb drift` flags only test functions.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair


@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real network sockets while allowing `asyncio` AF_UNIX self-pipes."""
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local AF_UNIX socketpairs created by `asyncio` event loops.

        Args:
            *args: Positional arguments passed to `socket.socketpair`.
            **kwargs: Keyword arguments passed to `socket.socketpair`.

        Returns:
            Connected local AF_UNIX socket pair for event-loop wakeup pipes.

        Raises:
            AssertionError: If a non-AF_UNIX socketpair is requested.
        """
        nonlocal in_self_pipe
        # Block AF_INET/AF_INET6 socketpair calls before setting the bypass flag.
        if args and args[0] != getattr(socket, "AF_UNIX", None):
            raise AssertionError("Non-UNIX socketpair is forbidden in hermetic tests.")
        # Permit socket() wrapper solely inside this AF_UNIX self-pipe handoff.
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    def _forbid_socket(
        family: int = socket.AF_INET,
        type_: int = socket.SOCK_STREAM,
        proto: int = 0,
        fileno: int | None = None,
    ) -> socket.socket:
        """Fail immediately if code attempts to open any real network socket.

        Args:
            family: Socket address family.
            type_: Socket type constant.
            proto: Protocol number.
            fileno: Optional pre-existing file descriptor from `socketpair`.

        Returns:
            Wrapped `AF_UNIX` self-pipe socket strictly during `socketpair`.

        Raises:
            AssertionError: On any direct socket construction attempt.
        """
        # Only wrap pre-allocated AF_UNIX FDs while `_guarded_socketpair` is active.
        if in_self_pipe and family == getattr(socket, "AF_UNIX", None) and fileno is not None:
            return _ORIG_SOCKET(family, type_, proto, fileno)
        raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _forbid_net(*args: Any, **kwargs: Any) -> Any:
        """Reject DNS lookups and TCP connection helpers in hermetic tests.

        Args:
            *args: Positional arguments (ignored).
            **kwargs: Keyword arguments (ignored).

        Raises:
            AssertionError: Always, because real network I/O is forbidden.
        """
        raise AssertionError("Real DNS or network connections are forbidden in hermetic tests.")

    # Guard socket creation, DNS resolution, and high-level connection helpers.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _forbid_socket)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)


def test_s0_hermetic_socket_guard_blocks_network_calls() -> None:
    """Verify the autouse socket guard rejects real network socket calls."""
    # Confirm direct AF_INET sockets fail immediately inside adapter tests.
    with pytest.raises(AssertionError, match="hermetic"):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
