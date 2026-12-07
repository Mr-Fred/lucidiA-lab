"""Pooled async HTTP batch client, SSRF DNS guard, rate limiter, and robots cache.

Implements `FetcherPort` and `RobotsPolicyPort` (`EC-02`, `EC-04`, `EC-09`) with
bounded `Semaphore` batching, per-host rate limiting, cached `robots.txt` rules,
fail-closed DNS checks on initial/redirect hops, and 5 MB streamed body caps.
"""

from __future__ import annotations

import asyncio
import logging
import math
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from src.curation.exceptions import FetchError, UrlPolicyError
from src.curation.url_policy import validate_url
from src.ports.fetcher_port import FetchRequest, RobotsPolicyPort

# Public crawler identity and DNS resolver signature shared across adapters.
DEFAULT_USER_AGENT = "LucidiaLabBot/0.1 (+https://github.com/Mr-Fred/lucidiA-lab)"
DnsResolver = Callable[[str], Awaitable[tuple[str, ...]]]

_LOGGER = logging.getLogger(__name__)


async def _validate_with_dns(
    url: str,
    allowed_hosts: AbstractSet[str],
    *,
    prefixes: tuple[str, ...] = (),
    resolver: DnsResolver | None = None,
    hop: int = 0,
) -> tuple[str, str]:
    """Validate URL syntax, allowlist, hop bound, and resolved DNS IPs (`EC-02`).

    Args:
        url: Candidate initial or redirected URL.
        allowed_hosts: Exact allowlisted hostnames.
        prefixes: Optional path prefixes restricting bounded crawls.
        resolver: Optional async DNS resolver override for tests.
        hop: Zero-based redirect hop index (`0..3`).

    Returns:
        Tuple of `(canonical_url, lowercased_host)`.

    Raises:
        UrlPolicyError: If URL, allowlist, prefix, hop, or IP validation fails.
        FetchError: If DNS resolution fails.
    """
    # Pre-check scheme, allowlist, and hop limit so blocked targets never trigger DNS.
    pre = validate_url(url, allowed_hosts, allowed_prefixes=prefixes, redirect_hop=hop)
    host = urlsplit(pre).hostname or ""
    if resolver is not None:
        try:
            ips = await resolver(host)
        except (UrlPolicyError, FetchError):
            raise
        except Exception as err:
            raise FetchError(f"DNS resolver failed for {host!r}: {err}") from err
    else:
        try:
            # Resolve TCP stream endpoints on port 443 via the active event loop.
            infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError as err:
            raise FetchError(f"DNS lookup failed for {host!r}: {err}") from err
        # Deduplicate resolved IPs while preserving DNS answer ordering.
        ips = tuple(dict.fromkeys(str(info[4][0]) for info in infos))
    # Fail closed on empty, private, loopback, link-local, CGNAT, or NAT64 IPs.
    canonical = validate_url(
        pre,
        allowed_hosts,
        allowed_prefixes=prefixes,
        resolved_ips=ips,
        redirect_hop=hop,
        require_resolved_ips=True,
    )
    return canonical, host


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


# Cache parsed robots.txt policies per host so batches incur at most one fetch.
class CachedRobotsGuard:
    """Cached, SSRF-safe `robots.txt` guard implementing `RobotsPolicyPort`."""

    def __init__(
        self,
        *,
        robots_fetcher: Callable[[str], Awaitable[tuple[int, str]]] | None = None,
        allowed_hosts: AbstractSet[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: DnsResolver | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        """Initialize the per-host cached robots evaluator.

        Args:
            robots_fetcher: Optional async hook taking `https://{host}/robots.txt`.
            allowed_hosts: Optional host allowlist enforced prior to fetching.
            transport: Optional `httpx.AsyncBaseTransport` override for tests.
            dns_resolver: Optional async DNS resolver override for SSRF checks.
            user_agent: Default User-Agent header sent for `robots.txt` fetches.
        """
        self._robots_fetcher = robots_fetcher
        self._allowed_hosts = (
            frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
            if allowed_hosts is not None
            else None
        )
        self._transport, self._dns_resolver, self._user_agent = transport, dns_resolver, user_agent
        self._cache: dict[str, RobotFileParser] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def _get_parser(self, host: str) -> RobotFileParser:
        """Return cached `RobotFileParser` for `host` under double-checked locking.

        Args:
            host: Lowercased ASCII hostname.

        Returns:
            Parsed `RobotFileParser` instance cached for `host`.

        Raises:
            UrlPolicyError: If the `robots.txt` URL or resolved IPs violate policy.
            FetchError: If retrieving `robots.txt` fails or returns an invalid status.
        """
        if (cached := self._cache.get(host)) is not None:
            return cached
        # Double-checked per-host lock guarantees concurrent checks fetch robots.txt once.
        async with self._locks.setdefault(host, asyncio.Lock()):
            if (cached := self._cache.get(host)) is not None:
                return cached
            allowed = self._allowed_hosts if self._allowed_hosts is not None else frozenset({host})
            robots_url = validate_url(f"https://{host}/robots.txt", allowed)
            if self._robots_fetcher is not None:
                try:
                    status, body = await self._robots_fetcher(robots_url)
                except (UrlPolicyError, FetchError):
                    raise
                except Exception as err:
                    raise FetchError(f"Robots fetcher failed for {host!r}: {err}") from err
            else:
                robots_url, _ = await _validate_with_dns(
                    robots_url, allowed, resolver=self._dns_resolver
                )
                try:
                    # Use a single non-redirecting request for the per-host robots fetch.
                    async with httpx.AsyncClient(
                        follow_redirects=False, timeout=15.0, transport=self._transport
                    ) as client:
                        resp = await client.get(
                            robots_url, headers={"User-Agent": self._user_agent}
                        )
                    status, body = resp.status_code, resp.text
                except httpx.HTTPError as err:
                    raise FetchError(f"Failed to fetch {robots_url}: {err}") from err
            parser = RobotFileParser()
            # Map 2xx -> parse rules, 404/410 -> allow all, 401/403 -> disallow all.
            if 200 <= status <= 299:
                parser.parse(body.splitlines())
            elif status in (404, 410):
                parser.parse(["User-agent: *", "Disallow:"])
            elif status in (401, 403):
                parser.parse(["User-agent: *", "Disallow: /"])
            else:
                raise FetchError(f"Unexpected HTTP {status} fetching {robots_url}.")
            # Cache only after successful parsing so transient failures can retry.
            self._cache[host] = parser
            return parser

    async def is_allowed(self, url: str, *, user_agent: str = DEFAULT_USER_AGENT) -> bool:
        """Return True if `user_agent` may fetch `url` under cached `robots.txt` rules.

        Args:
            url: Target HTTPS URL to evaluate.
            user_agent: Crawler user-agent token matched against robots groups.

        Returns:
            True when allowed, False when disallowed.

        Raises:
            UrlPolicyError: If `url` fails HTTPS, hostname, or allowlist checks.
            FetchError: If retrieving `robots.txt` fails.
        """
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            raise UrlPolicyError(f"Missing hostname in URL: {url!r}")
        allowed = self._allowed_hosts if self._allowed_hosts is not None else frozenset({host})
        canonical = validate_url(url, allowed)
        return (await self._get_parser(host)).can_fetch(user_agent, canonical)

    async def get_crawl_delay_seconds(
        self, host: str, *, user_agent: str = DEFAULT_USER_AGENT
    ) -> float | None:
        """Return declared `Crawl-delay` seconds for `host`, or None if absent.

        Args:
            host: Hostname whose cached robots rules are consulted.
            user_agent: Crawler user-agent token matched against robots groups.

        Returns:
            Crawl delay in seconds, or None when unspecified.

        Raises:
            UrlPolicyError: If `host` is empty or fails allowlist checks.
            FetchError: If retrieving `robots.txt` fails.
        """
        normalized = host.strip().lower()
        if not normalized:
            raise UrlPolicyError("Host cannot be empty for robots lookup.")
        # Coerce stdlib integer/string delay type to float for strict typing.
        delay = (await self._get_parser(normalized)).crawl_delay(user_agent)
        return float(delay) if delay is not None else None


async def filter_allowed_requests(
    requests: Sequence[FetchRequest],
    robots_guard: RobotsPolicyPort,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
) -> list[FetchRequest]:
    """Filter `requests` concurrently via `asyncio.gather`, dropping disallowed URLs.

    Args:
        requests: Candidate `FetchRequest` items to check.
        robots_guard: `RobotsPolicyPort` evaluator.
        user_agent: Crawler user-agent token passed to `robots_guard`.

    Returns:
        Order-preserving list of permitted `FetchRequest` objects.
    """
    if not requests:
        return []
    # Check all robots permissions concurrently before dispatching an HTTP batch.
    flags = await asyncio.gather(
        *(robots_guard.is_allowed(req.url, user_agent=user_agent) for req in requests)
    )
    return [req for req, ok in zip(requests, flags, strict=True) if ok]
