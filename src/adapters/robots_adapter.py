"""SSRF-safe cached `robots.txt` policy guard and request filter (`EC-04`).

Implements `RobotsPolicyPort` with per-host caching under double-checked async
locks, fail-closed DNS IP validation prior to retrieval, and streaming body-cap
enforcement (`<= 512 KB` default) without `.get()` calls.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from src.curation.exceptions import FetchError, PayloadTooLargeError, UrlPolicyError
from src.curation.url_policy import validate_url
from src.ports.fetcher_port import FetchRequest, RobotsPolicyPort

# Public crawler identity and DNS resolver signature shared with HttpBatchClient.
DEFAULT_USER_AGENT = "LucidiaLabBot/0.1 (+https://github.com/Mr-Fred/lucidiA-lab)"
DnsResolver = Callable[[str], Awaitable[tuple[str, ...]]]
_DEFAULT_MAX_ROBOTS_BYTES = 524_288
_REDIRECT_STATUSES = frozenset({301, 302, 307, 308})
_LOGGER = logging.getLogger(__name__)


# Canonicalization drops trailing "/", so wire URLs must restore it or 301 -> ".../" loops.
def _preserve_trailing_slash(raw_url: str, canonical_url: str) -> str:
    """Re-append a trailing `/` on the path of `canonical_url` when `raw_url` had one.

    Args:
        raw_url: Validated URL as requested or redirected by the origin.
        canonical_url: Slashless canonical form returned by `validate_url`.

    Returns:
        `canonical_url`, with `/` appended to its path (before any query) if needed.
    """
    raw, can = urlsplit(raw_url), urlsplit(canonical_url)
    if raw.path.endswith("/") and not can.path.endswith("/"):
        return can._replace(path=can.path + "/").geturl()
    return canonical_url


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


async def _read_bounded_body(resp: httpx.Response, *, url: str, max_bytes: int) -> str:
    """Stream response chunks while enforcing `max_bytes` on header and body (`EC-04`).

    Args:
        resp: Open streaming `httpx.Response`.
        url: Canonical target URL for error reporting.
        max_bytes: Hard maximum byte size permitted.

    Returns:
        Decoded response text.

    Raises:
        PayloadTooLargeError: If `Content-Length` or streamed bytes exceed `max_bytes`.
    """
    raw_len = resp.headers.get("content-length")
    # Reject oversized payloads upfront when an honest numeric Content-Length is sent.
    if raw_len is not None and raw_len.strip().isdigit() and int(raw_len.strip()) > max_bytes:
        raise PayloadTooLargeError(f"Content-Length {raw_len.strip()} > {max_bytes} for {url}.")
    chunks: list[bytes] = []
    total = 0
    # Abort chunked/unbounded responses mid-stream as soon as byte count crosses cap.
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(f"Response body exceeded {max_bytes} bytes for {url}.")
        chunks.append(chunk)
    raw = b"".join(chunks)
    # Fall back to UTF-8 if the origin advertises an unrecognized charset label.
    try:
        return raw.decode(resp.encoding or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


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
        max_robots_bytes: int = _DEFAULT_MAX_ROBOTS_BYTES,
    ) -> None:
        """Initialize the per-host cached robots evaluator.

        Args:
            robots_fetcher: Optional async hook taking `https://{host}/robots.txt`.
            allowed_hosts: Optional host allowlist enforced prior to fetching.
            transport: Optional `httpx.AsyncBaseTransport` override for tests.
            dns_resolver: Optional async DNS resolver override for SSRF checks.
            user_agent: Default User-Agent header sent for `robots.txt` fetches.
            max_robots_bytes: Streaming byte cap for fetched `robots.txt` bodies.

        Raises:
            ValueError: If `max_robots_bytes <= 0`.
        """
        if max_robots_bytes <= 0:
            raise ValueError("max_robots_bytes must be > 0.")
        self._robots_fetcher = robots_fetcher
        self._allowed_hosts = (
            frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
            if allowed_hosts is not None
            else None
        )
        self._transport, self._dns_resolver, self._user_agent = transport, dns_resolver, user_agent
        self._max_robots_bytes = max_robots_bytes
        self._cache: dict[str, RobotFileParser] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def _fetch_robots_hop(
        self,
        client: httpx.AsyncClient,
        candidate_url: str,
        allowed: AbstractSet[str],
        hop: int,
    ) -> tuple[int, str]:
        """Validate one `/robots.txt` hop via DNS and stream its response safely.

        Args:
            client: Open non-redirecting `httpx.AsyncClient` session.
            candidate_url: Candidate initial or redirected `robots.txt` URL.
            allowed: Exact allowlisted hostnames for this policy lookup.
            hop: Zero-based redirect hop index (`0..3`).

        Returns:
            Tuple of `(status_code, decoded_body)`.

        Raises:
            UrlPolicyError: If hop bounds, allowlists, scheme, or DNS IP checks fail.
            PayloadTooLargeError: If streamed body exceeds `max_robots_bytes`.
            FetchError: If redirect `Location` is missing or transport fails.
        """
        validated_url, _ = await _validate_with_dns(
            candidate_url, allowed, resolver=self._dns_resolver, hop=hop
        )
        # Send the slash-preserved URL on the wire; keep validated_url for logs/results.
        wire_url = _preserve_trailing_slash(candidate_url, validated_url)
        http_req = client.build_request("GET", wire_url, headers={"User-Agent": self._user_agent})
        resp: httpx.Response | None = None
        redirect_target: str | None = None
        # Close each streamed response inside the open client pool before recursing or exiting.
        try:
            resp = await client.send(http_req, stream=True)
            if resp.status_code in _REDIRECT_STATUSES:
                loc = resp.headers.get("location")
                if not loc:
                    raise FetchError(
                        f"Redirect {resp.status_code} missing Location for {validated_url}."
                    )
                redirect_target = urljoin(wire_url, loc)
            else:
                body = await _read_bounded_body(
                    resp, url=validated_url, max_bytes=self._max_robots_bytes
                )
                return resp.status_code, body
        except httpx.HTTPError as err:
            _LOGGER.warning("Failed to fetch robots.txt at %s: %s", validated_url, err)
            raise FetchError(f"Failed to fetch {validated_url}: {err}") from err
        finally:
            if resp is not None:
                await resp.aclose()
        assert redirect_target is not None
        return await self._fetch_robots_hop(client, redirect_target, allowed, hop + 1)

    async def _stream_robots(self, initial_url: str, allowed: AbstractSet[str]) -> tuple[int, str]:
        """Open a non-redirecting client and stream `/robots.txt` with validated redirects.

        Args:
            initial_url: Initial HTTPS `https://{host}/robots.txt` URL.
            allowed: Exact allowlisted hostnames for redirect validation.

        Returns:
            Tuple of `(status_code, decoded_body)`.

        Raises:
            UrlPolicyError: If initial URL, redirects, or resolved DNS IPs fail policy.
            PayloadTooLargeError: If streamed body exceeds `max_robots_bytes`.
            FetchError: If redirect headers are invalid or HTTP transport fails.
        """
        # Open client outside _fetch_robots_hop so streamed responses close before pool exit.
        try:
            async with httpx.AsyncClient(
                follow_redirects=False, timeout=15.0, transport=self._transport
            ) as client:
                return await self._fetch_robots_hop(client, initial_url, allowed, 0)
        except httpx.HTTPError as err:
            _LOGGER.warning("Failed to fetch robots.txt at %s: %s", initial_url, err)
            raise FetchError(f"Failed to fetch {initial_url}: {err}") from err

    async def _get_parser(self, host: str) -> RobotFileParser:
        """Return cached `RobotFileParser` for `host` under double-checked locking.

        Args:
            host: Lowercased ASCII hostname.

        Returns:
            Parsed `RobotFileParser` instance cached for `host`.

        Raises:
            UrlPolicyError: If the `robots.txt` URL or resolved IPs violate policy.
            PayloadTooLargeError: If `/robots.txt` exceeds `max_robots_bytes`.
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
                except (UrlPolicyError, FetchError, PayloadTooLargeError):
                    raise
                except Exception as err:
                    raise FetchError(f"Robots fetcher failed for {host!r}: {err}") from err
            else:
                status, body = await self._stream_robots(robots_url, allowed)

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
            PayloadTooLargeError: If `/robots.txt` exceeds `max_robots_bytes`.
            FetchError: If retrieving `robots.txt` fails.
        """
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            raise UrlPolicyError(f"Missing hostname in URL: {url!r}")
        # Validate target URL against allowlist before evaluating host robots directives.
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
            PayloadTooLargeError: If `/robots.txt` exceeds `max_robots_bytes`.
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
