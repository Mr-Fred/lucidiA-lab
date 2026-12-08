"""Pooled async HTTP batch client, SSRF DNS guard, and per-host rate limiter.

Implements `FetcherPort` (`EC-02`, `EC-04`, `EC-09`) with bounded `Semaphore`
batching, per-host rate limiting, optional `RobotsPolicyPort` checks, fail-closed
DNS checks on initial/redirect hops, and 5 MB streamed body caps.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from types import TracebackType
from typing import Self
from urllib.parse import urljoin

import httpx

from src.adapters.robots_adapter import (
    DEFAULT_USER_AGENT as DEFAULT_USER_AGENT,
)
from src.adapters.robots_adapter import (
    CachedRobotsGuard as CachedRobotsGuard,
)
from src.adapters.robots_adapter import (
    DnsResolver as DnsResolver,
)
from src.adapters.robots_adapter import (
    _preserve_trailing_slash,
    _read_bounded_body,
    _validate_with_dns,
)
from src.adapters.robots_adapter import (
    filter_allowed_requests as filter_allowed_requests,
)
from src.curation.exceptions import FetchError
from src.ports.fetcher_port import FetchRequest, FetchResponse, RobotsPolicyPort

# Explicit redirect status codes validated hop-by-hop instead of auto-followed.
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_LOGGER = logging.getLogger(__name__)


# Per-host pacing avoids bursting documentation origins during concurrent batches.
class HostRateLimiter:
    """Per-host async rate limiter enforcing >= 1.0s spacing and `Crawl-delay`."""

    def __init__(
        self,
        *,
        min_interval_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Initialize the per-host rate limiter.

        Args:
            min_interval_seconds: Minimum interval between requests to one host.
            clock: Monotonic clock callable returning seconds.
            sleep_fn: Async sleep callable accepting delay seconds.

        Raises:
            ValueError: If `min_interval_seconds` is negative or non-finite.
        """
        if not math.isfinite(min_interval_seconds) or min_interval_seconds < 0.0:
            raise ValueError("min_interval_seconds must be finite and >= 0.0.")
        self._min_interval, self._clock, self._sleep_fn = min_interval_seconds, clock, sleep_fn
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_request_at: dict[str, float] = {}

    async def acquire(self, host: str, *, crawl_delay_seconds: float | None = None) -> float:
        """Wait until `host` rate-limit window elapses and return slept seconds.

        Args:
            host: Target hostname serialized case-insensitively.
            crawl_delay_seconds: Optional `Crawl-delay` directive from `robots.txt`.

        Returns:
            Seconds slept before permitting the request (`0.0` if no wait needed).
        """
        key = host.strip().lower()
        # Serialize per-host acquires so concurrent tasks cannot burst a single host.
        async with self._locks.setdefault(key, asyncio.Lock()):
            # Respect whichever spacing is stricter: default floor or Crawl-delay.
            delay = max(self._min_interval, crawl_delay_seconds or 0.0)
            last = self._last_request_at.get(key)
            slept = 0.0
            if last is not None and (remaining := delay - (self._clock() - last)) > 0.0:
                await self._sleep_fn(remaining)
                slept = remaining
            # Record completion timestamp after sleeping so next caller waits full delay.
            self._last_request_at[key] = self._clock()
            return slept


# Pooled HTTP batch client enforces Semaphore concurrency, SSRF hops, and 5 MB caps.
class HttpBatchClient:
    """Pooled async HTTP batch fetcher satisfying `FetcherPort` (`EC-02`/`EC-04`/`EC-09`)."""

    def __init__(
        self,
        *,
        allowed_hosts: AbstractSet[str],
        allowed_prefixes: tuple[str, ...] = (),
        max_concurrency: int = 4,
        timeout_seconds: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
        rate_limiter: HostRateLimiter | None = None,
        robots_guard: RobotsPolicyPort | None = None,
        dns_resolver: DnsResolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Configure the pooled async HTTP batch client.

        Args:
            allowed_hosts: Exact allowlisted origin hostnames.
            allowed_prefixes: Optional path prefixes enforced across all hops.
            max_concurrency: Maximum concurrent requests allowed by `Semaphore`.
            timeout_seconds: Per-request timeout passed to `httpx.AsyncClient`.
            user_agent: Default `User-Agent` header value.
            rate_limiter: Optional `HostRateLimiter` (defaults to 1.0s spacing).
            robots_guard: Optional `RobotsPolicyPort` checked before transport calls.
            dns_resolver: Optional async DNS resolver override for tests.
            transport: Optional `httpx.AsyncBaseTransport` override.

        Raises:
            ValueError: If `max_concurrency <= 0` or `timeout_seconds` is non-positive.
        """
        if max_concurrency <= 0:
            raise ValueError("max_concurrency must be > 0.")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be finite and > 0.0.")
        self._allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        self._allowed_prefixes = allowed_prefixes
        self._max_concurrency, self._timeout_seconds = max_concurrency, timeout_seconds
        self._user_agent = user_agent
        self._rate_limiter = rate_limiter if rate_limiter is not None else HostRateLimiter()
        self._robots_guard = robots_guard
        self._dns_resolver = dns_resolver
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        # Track transport and batch counts so EC-04/EC-09 tests verify zero wasted I/O.
        self.transport_calls: int = 0
        self.batch_calls: int = 0

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily initialize or return the pooled `httpx.AsyncClient`.

        Returns:
            Active pooled `httpx.AsyncClient` with auto-redirects disabled.
        """
        if self._client is None or self._client.is_closed:
            # Never auto-follow redirects so each hop passes SSRF policy first.
            self._client = httpx.AsyncClient(
                follow_redirects=False, timeout=self._timeout_seconds, transport=self._transport
            )
        return self._client

    async def __aenter__(self) -> Self:
        """Open the pooled HTTP client and return `self`.

        Returns:
            This `HttpBatchClient` instance.
        """
        self._get_client()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the pooled HTTP client upon context exit.

        Args:
            exc_type: Exception class raised in the context block, if any.
            exc: Exception instance raised in the context block, if any.
            tb: Traceback for the exception, if any.
        """
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying `httpx.AsyncClient` if currently open."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        # Reset pointer so subsequent calls can lazily reopen a fresh pool if needed.
        self._client = None

    async def fetch_batch(
        self, requests: Sequence[FetchRequest], *, max_bytes: int = 5_242_880
    ) -> list[FetchResponse]:
        """Fetch conditional HTTP requests concurrently under a bounded semaphore.

        Args:
            requests: Sequence of `FetchRequest` items to fetch.
            max_bytes: Hard per-response body cap in bytes (default `5 MB`).

        Returns:
            Ordered list of `FetchResponse` objects matching `requests`.

        Raises:
            ValueError: If `max_bytes <= 0`.
            UrlPolicyError: If any initial or redirect hop fails SSRF checks.
            PayloadTooLargeError: If any response exceeds `max_bytes`.
            FetchError: If any underlying `httpx` transport call fails.
        """
        if max_bytes <= 0:
            raise ValueError("max_bytes must be > 0.")
        self.batch_calls += 1
        if not requests:
            return []
        # Gate concurrent HTTP tasks with a per-batch bounded Semaphore.
        sem = asyncio.Semaphore(self._max_concurrency)

        async def _bounded(req: FetchRequest) -> FetchResponse:
            """Acquire a semaphore slot before executing the hop chain.

            Args:
                req: Conditional HTTP request to execute.

            Returns:
                Resolved `FetchResponse` for `req`.
            """
            async with sem:
                return await self._fetch_hop(req, hop=0, max_bytes=max_bytes)

        # Dispatch all batch requests via asyncio.gather with zero sequential HTTP loops.
        return list(await asyncio.gather(*(_bounded(req) for req in requests)))

    async def _fetch_hop(self, req: FetchRequest, *, hop: int, max_bytes: int) -> FetchResponse:
        """Validate, rate-limit, and stream one hop, recursing on validated redirects.

        Args:
            req: Conditional fetch request for this hop.
            hop: Zero-based redirect hop index (`0..3`).
            max_bytes: Hard per-response body cap in bytes.

        Returns:
            Final `FetchResponse` after safe redirect resolution.

        Raises:
            UrlPolicyError: If URL, allowlist, prefix, hop count, or IP check fails.
            PayloadTooLargeError: If response size exceeds `max_bytes`.
            FetchError: If redirect headers are invalid or `httpx` transport fails.
        """
        hosts, prefixes = self._allowed_hosts, self._allowed_prefixes
        canonical_url, host = await _validate_with_dns(
            req.url, hosts, prefixes=prefixes, resolver=self._dns_resolver, hop=hop
        )
        crawl_delay: float | None = None
        if self._robots_guard is not None:
            if not await self._robots_guard.is_allowed(canonical_url, user_agent=self._user_agent):
                _LOGGER.info("Skipping URL disallowed by robots.txt: %s", canonical_url)
                # Return synthetic 403 skip response with zero HTTP transport calls.
                return FetchResponse(
                    url=canonical_url, status_code=403, body="", content_type="text/plain"
                )
            crawl_delay = await self._robots_guard.get_crawl_delay_seconds(
                host, user_agent=self._user_agent
            )

        await self._rate_limiter.acquire(host, crawl_delay_seconds=crawl_delay)
        headers: dict[str, str] = {"User-Agent": self._user_agent}
        # Propagate conditional validators so unchanged feeds/pages return 304.
        if req.etag:
            headers["If-None-Match"] = req.etag
        if req.last_modified:
            headers["If-Modified-Since"] = req.last_modified

        client = self._get_client()
        # Wire URL keeps the origin's trailing "/" so 301 -> ".../" cannot self-loop.
        wire_url = _preserve_trailing_slash(req.url, canonical_url)
        http_req = client.build_request("GET", wire_url, headers=headers)
        resp: httpx.Response | None = None
        redirect_target: str | None = None
        try:
            self.transport_calls += 1
            resp = await client.send(http_req, stream=True)
            status, hdrs = resp.status_code, resp.headers
            ct = hdrs.get("content-type", "").split(";", 1)[0].strip().lower() or "text/html"
            if status in _REDIRECT_STATUSES:
                loc = hdrs.get("location")
                if not loc:
                    raise FetchError(f"Redirect {status} missing Location for {canonical_url}.")
                # Resolve relative Location headers before hop + 1 policy validation.
                redirect_target = urljoin(wire_url, loc)
            else:
                # Skip body streaming on 304 Not Modified while preserving validators.
                body = (
                    ""
                    if status == 304
                    else await _read_bounded_body(resp, url=canonical_url, max_bytes=max_bytes)
                )
                return FetchResponse(
                    url=canonical_url,
                    status_code=status,
                    body=body,
                    content_type=ct,
                    etag=hdrs.get("etag"),
                    last_modified=hdrs.get("last-modified"),
                )
        except httpx.HTTPError as err:
            raise FetchError(f"HTTP request failed for {canonical_url}: {err}") from err
        finally:
            # Always close streamed response before recursing or propagating errors.
            if resp is not None:
                await resp.aclose()

        # Recurse only after closing resp so pooled connections never stack across hops.
        _LOGGER.debug(
            "Following redirect hop %d from %s to %s", hop + 1, canonical_url, redirect_target
        )
        return await self._fetch_hop(
            FetchRequest(url=redirect_target), hop=hop + 1, max_bytes=max_bytes
        )
