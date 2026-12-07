"""Pure HTTPS allowlist, canonical URL normalizer, and SSRF guards (`EC-01`).

Implements CWE-918 defense-in-depth without sockets or DNS lookups: validates
scheme, host allowlist, port, userinfo, dot-segment path prefixes, redirect
hop bounds, literal IP rejection, and adapter-supplied DNS `resolved_ips`
including CGNAT and NAT64 bypasses.
"""

from __future__ import annotations

import ipaddress
import logging
import posixpath
import re
from collections.abc import Set as AbstractSet
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.curation.exceptions import UrlPolicyError

logger = logging.getLogger(__name__)

_MAX_REDIRECT_HOPS = 3
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f\\]")
_ENCODED_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)
_DROP_QUERY_KEYS: frozenset[str] = frozenset({"hl", "ref", "fbclid", "gclid"})
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


def _check_single_ip(raw_ip: str) -> None:
    """Validate that a resolved IP string is globally routable (default-deny).

    Args:
        raw_ip: IPv4 or IPv6 address literal supplied by an adapter.

    Raises:
        UrlPolicyError: If the address is malformed, zone-scoped, NAT64, or
            non-global (private, loopback, link-local, CGNAT, metadata, etc.).
    """
    if "%" in raw_ip or not raw_ip.strip():
        raise UrlPolicyError(f"Invalid or zone-scoped IP address: {raw_ip!r}")
    try:
        addr = ipaddress.ip_address(raw_ip.strip())
    except ValueError as err:
        raise UrlPolicyError(f"Unparseable IP address {raw_ip!r}: {err}") from err

    # Unwrap IPv4-mapped IPv6 addresses and block deprecated/transition schemes outright.
    if isinstance(addr, ipaddress.IPv6Address):
        if addr in _NAT64_WELL_KNOWN or addr in _NAT64_LOCAL:
            raise UrlPolicyError(f"Blocked NAT64 IPv6 address: {raw_ip!r}")
        if addr.ipv4_mapped is not None:
            _check_single_ip(str(addr.ipv4_mapped))
            return
        if addr.sixtofour is not None or addr.teredo is not None:
            raise UrlPolicyError(f"Blocked IPv6 transition address: {raw_ip!r}")

    # Default-deny: block multicast (is_global=True in Py3.12) and all non-global ranges.
    if (
        addr.is_multicast
        or not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise UrlPolicyError(f"Blocked non-global or multicast IP address: {raw_ip!r}")


def _is_ip_literal(hostname: str) -> bool:
    """Return True if `hostname` parses as an IPv4 or IPv6 address literal.

    Args:
        hostname: Lowercased URL hostname without brackets or port.

    Returns:
        True when `hostname` is an IP literal, False for DNS hostnames.
    """
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def _normalize_path(raw_path: str) -> str:
    """Normalize a URL path while rejecting encoded traversal sequences.

    Args:
        raw_path: Raw URL path component from `urlsplit`.

    Returns:
        Normalized POSIX path beginning with `/`.

    Raises:
        UrlPolicyError: If percent-encoded dot or slash traversal appears.
    """
    if _ENCODED_TRAVERSAL_RE.search(raw_path):
        raise UrlPolicyError(f"Blocked percent-encoded path traversal in {raw_path!r}")
    if not raw_path:
        return "/"
    # Collapse `..` segments before prefix matching so `/a/../b` cannot escape.
    # Repeated slashes are collapsed first because normpath keeps a POSIX leading `//`.
    collapsed = re.sub(r"/+", "/", raw_path)
    norm = posixpath.normpath(collapsed)
    return "/" + norm.lstrip("/")


def _matches_prefix(normalized_path: str, allowed_prefixes: tuple[str, ...]) -> bool:
    """Check segment-boundary prefix membership for bounded evergreen crawls.

    Args:
        normalized_path: Normalized POSIX URL path.
        allowed_prefixes: Source-specific allowed path prefix tuple.

    Returns:
        True if `normalized_path` equals or sits strictly under an allowed prefix.
    """
    for raw_prefix in allowed_prefixes:
        clean = posixpath.normpath(raw_prefix).rstrip("/")
        if not clean:
            return True
        # Require exact segment boundary so `/ai-in-android-evil` never matches.
        if normalized_path == clean or normalized_path.startswith(f"{clean}/"):
            return True
    return False


def canonicalize_url(raw_url: str) -> str:
    """Canonicalize an HTTPS URL by stripping tracking params and fragments.

    Args:
        raw_url: Raw URL string to normalize.

    Returns:
        Canonical HTTPS URL with lowercased host, normalized path, sorted
        non-tracking query parameters, and no fragment.

    Raises:
        UrlPolicyError: If `raw_url` contains control characters, backslashes,
            userinfo, non-HTTPS scheme, invalid port, or missing host.
    """
    cleaned = raw_url.strip()
    # Reject control characters and backslashes that confuse URL/HTTP parsers.
    if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned):
        raise UrlPolicyError(f"URL contains forbidden whitespace or control chars: {raw_url!r}")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise UrlPolicyError(f"Only https:// URLs are permitted, got {parsed.scheme!r}")
    # Block credentialed URLs (`user:pass@host`) used in SSRF authority confusion.
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UrlPolicyError("URL userinfo credentials are forbidden.")
    try:
        port = parsed.port
    except ValueError as err:
        raise UrlPolicyError(f"Invalid URL port in {raw_url!r}: {err}") from err
    if port not in (None, 443):
        raise UrlPolicyError(f"Non-standard HTTPS port {port} is forbidden.")
    host = (parsed.hostname or "").lower()
    # Disallow trailing-dot FQDNs and non-ASCII IDNs to keep allowlist matching exact.
    if not host or host.endswith(".") or not host.isascii():
        raise UrlPolicyError(f"Invalid or non-ASCII hostname in {raw_url!r}")

    norm_path = _normalize_path(parsed.path)
    # Strip marketing tracking parameters so identical articles share one canonical URL.
    kept_query = sorted(
        (key, val)
        for key, val in parse_qsl(parsed.query, keep_blank_values=False)
        if not key.lower().startswith("utm_") and key.lower() not in _DROP_QUERY_KEYS
    )
    query_str = urlencode(kept_query, doseq=True)
    return urlunsplit(("https", host, norm_path, query_str, ""))


def validate_url(
    raw_url: str,
    allowed_hosts: AbstractSet[str],
    *,
    allowed_prefixes: tuple[str, ...] = (),
    resolved_ips: tuple[str, ...] = (),
    redirect_hop: int = 0,
    require_resolved_ips: bool = False,
) -> str:
    """Validate and canonicalize a URL against SSRF, host, prefix, and hop rules.

    Args:
        raw_url: Candidate initial or redirected URL.
        allowed_hosts: Exact allowlisted hostnames for the target source.
        allowed_prefixes: Optional path prefixes restricting bounded BFS crawls.
        resolved_ips: Optional DNS-resolved IP literals supplied by adapters.
        redirect_hop: Zero-based redirect hop count (`0..3` permitted).
        require_resolved_ips: When True, reject empty `resolved_ips` fail-closed.

    Returns:
        Validated canonical HTTPS URL string.

    Raises:
        UrlPolicyError: If any SSRF, allowlist, prefix, or redirect guard fails.
    """
    if redirect_hop < 0 or redirect_hop > _MAX_REDIRECT_HOPS:
        logger.warning("Blocked URL exceeding redirect limit (%d hops): %s", redirect_hop, raw_url)
        raise UrlPolicyError(f"Redirect hop {redirect_hop} exceeds limit {_MAX_REDIRECT_HOPS}.")

    canonical = canonicalize_url(raw_url)
    parsed = urlsplit(canonical)
    host = parsed.hostname or ""
    if _is_ip_literal(host):
        raise UrlPolicyError(f"Literal IP hostnames are forbidden: {host!r}")

    normalized_hosts = {item.strip().lower() for item in allowed_hosts if item.strip()}
    if host not in normalized_hosts:
        raise UrlPolicyError(f"Host {host!r} is not in source allowlist.")

    if allowed_prefixes and not _matches_prefix(parsed.path, allowed_prefixes):
        raise UrlPolicyError(f"Path {parsed.path!r} escapes allowed prefixes {allowed_prefixes!r}.")

    # Fail closed on missing DNS answers when invoked from outbound HTTP adapters.
    if require_resolved_ips and not resolved_ips:
        raise UrlPolicyError(f"Missing DNS resolved IPs for fail-closed check on {host!r}.")
    for ip_str in resolved_ips:
        _check_single_ip(ip_str)
    return canonical
