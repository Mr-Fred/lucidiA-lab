"""Co-located hermetic tests for `src.adapters` and `src.adapters.fakes`.

Enforces zero real network sockets via an autouse `socket` guard, validates
all 6 seed sources and stateful fakes, and tests `EC-02`, `EC-04`, `EC-05`,
`EC-06`, `EC-09`, `EC-10`, and `EC-13` in `< 2s`.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest

from src.curation.content_models import SourceTier
from src.curation.exceptions import UrlPolicyError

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


# --- SLICE S1 ---


def test_s1_source_registry_seed_sources_allowlists_and_feeds() -> None:
    """S1: Verify 6 seed sources, host allowlists, read-only feed URLs, and bounds."""
    from src.adapters.source_registry import SOURCE_FEED_URLS, SourceRegistry

    # Verify the autouse socket guard raises immediately on direct network calls.
    with pytest.raises(AssertionError, match="hermetic"):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    registry = SourceRegistry()
    sources = registry.list_sources()
    # Confirm exact ordering and metadata for the 6 locked v1 seed sources.
    assert [s.source_id for s in sources] == [
        "chrome_blog",
        "google_developers_blog",
        "chrome_new",
        "android_ai",
        "antigravity_blog",
        "google_solutions_catalog",
    ]
    # Verify aggregated host allowlist across all 6 configured seed domains.
    assert registry.all_allowed_hosts() == frozenset(
        {
            "developer.chrome.com",
            "developers.googleblog.com",
            "developer.android.com",
            "antigravity.google",
            "developers.google.com",
        }
    )
    # Evergreen hub android_ai allows depth 2 and up to 40 pages per run.
    android = registry.get_source("android_ai")
    assert android.primary_tier is SourceTier.TIER2_HTML
    assert android.max_depth == 2 and android.max_items_per_run == 40
    # Solutions catalog requires Tier 3 Playwright XHR interception.
    catalog = registry.get_source("google_solutions_catalog")
    assert catalog.primary_tier is SourceTier.TIER3_BROWSER
    assert catalog.max_items_per_run == 20

    # Tier 1 sources expose HTTPS feed/sitemap endpoints; Tier 2/3 return empty tuples.
    assert registry.get_feed_urls("chrome_blog") == ("https://developer.chrome.com/blog/feed.xml",)
    assert len(registry.get_feed_urls("google_developers_blog")) == 2
    assert len(registry.get_feed_urls("antigravity_blog")) == 2
    assert registry.get_feed_urls("chrome_new") == ()
    # Ensure SOURCE_FEED_URLS is wrapped in MappingProxyType and immutable.
    with pytest.raises(TypeError):
        SOURCE_FEED_URLS["chrome_blog"] = ()  # type: ignore[index]


def test_s1_source_registry_unknown_source_and_attribution_formatting() -> None:
    """S1: Reject unknown sources/escaping URLs with `UrlPolicyError`; format attribution."""
    from src.adapters.source_registry import SourceRegistry

    registry = SourceRegistry()
    # Unknown source IDs must fail closed with UrlPolicyError.
    with pytest.raises(UrlPolicyError):
        registry.get_source("unknown_source")
    with pytest.raises(UrlPolicyError):
        registry.get_feed_urls("unknown_source")

    # Canonicalization strips tracking queries/fragments prior to attribution formatting.
    attr = registry.format_attribution(
        "chrome_blog", "https://Developer.Chrome.com/blog/webgpu?utm_source=x#top"
    )
    assert attr == "chrome_blog (CC-BY-4.0) \u2014 https://developer.chrome.com/blog/webgpu"
    # Off-host and off-prefix URLs must not receive valid attribution strings.
    with pytest.raises(UrlPolicyError):
        registry.format_attribution("chrome_blog", "https://evil.example.com/blog/post")
    with pytest.raises(UrlPolicyError):
        registry.format_attribution("chrome_blog", "https://developer.chrome.com/docs/other")

    # Registry rejects duplicate source IDs fail-closed at startup.
    dup = registry.get_source("chrome_blog")
    with pytest.raises(UrlPolicyError):
        SourceRegistry([dup, dup])
