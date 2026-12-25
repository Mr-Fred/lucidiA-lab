"""SSRF- and budget-guarded HTTP adapters for Phase 3 Track B media workers.

Implements `VisualAssetPort`, `VideoGeneratorPort`, and `SfxGeneratorPort`
behind pooled `httpx.AsyncClient` requests with loopback/HTTPS allowlisting,
DNS IP validation across `<= 3` manual redirects, cross-origin `Authorization`
stripping, streaming byte caps, magic-byte checks, `MonthlyBudgetGuard` checks,
and atomic workspace writes.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import tempfile
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx

from src.adapters.agent_runtime._openai_compat_chat import (
    _default_dns_resolve,
    _scrub_auth,
    validate_openai_compat_base_url,
)
from src.curation.content_models import BudgetUsageEntry
from src.curation.exceptions import UrlPolicyError
from src.curation.url_policy import _check_single_ip, _is_ip_literal
from src.ports.media_worker_port import (
    SfxAssetRequest,
    SfxAssetResult,
    VideoClipRequest,
    VideoClipResult,
    VisualAssetRequest,
    VisualAssetResult,
)
from src.ports.media_worker_profiles import MediaModality, MediaWorkerEndpointSpec
from src.ports.storage_port import StoragePort
from src.ports.studio_port import StudioBudgetGuardPort
from src.studio.exceptions import RenderError

_logger = logging.getLogger(__name__)
_MAX_REDIRECT_HOPS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f\\]")
_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "audio/wav": ".wav",
}


# Inspect binary magic headers before touching disk so HTML/JSON errors never persist.
def validate_media_magic_bytes(
    data: bytes, modality: MediaModality
) -> Literal["image/png", "image/jpeg", "image/webp", "video/mp4", "audio/wav"]:
    """Validate binary magic bytes against the expected `modality`.

    Args:
        data: Raw downloaded payload bytes.
        modality: Expected modality (`"image"`, `"video"`, or `"sfx"`).

    Returns:
        Canonical MIME type matching the verified binary signature.

    Raises:
        RenderError: If `data` is empty or does not match `modality` magic bytes.
    """
    if not data:
        raise RenderError(f"Empty response payload received for {modality} worker.")
    # Check image signatures (PNG, JPEG, WebP).
    if modality == "image":
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        raise RenderError("Invalid image magic bytes (expected PNG, JPEG, or WebP).")
    # Check ISO BMFF MP4 container signature at offset 4.
    if modality == "video":
        if len(data) >= 12 and data[4:8] == b"ftyp":
            return "video/mp4"
        raise RenderError("Invalid video magic bytes (expected MP4 ftyp header).")
    # Check RIFF/WAVE PCM header for SFX audio responses.
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    raise RenderError("Invalid audio magic bytes (expected RIFF/WAVE header).")


# Reject path traversal, schemes, query strings, or control characters in model IDs.
def _validate_model_name(model_name: str) -> str:
    """Validate `model_name` before joining it onto a remote inference URL."""
    cleaned = model_name.strip()
    if (
        not cleaned
        or cleaned.startswith("/")
        or "://" in cleaned
        or ".." in cleaned.split("/")
        or any(ch in cleaned for ch in ("?", "#", "\\"))
        or _CONTROL_OR_SPACE_RE.search(cleaned)
    ):
        raise UrlPolicyError(f"Unsafe media worker model_name: {model_name!r}.")
    return cleaned


# Extract normalized (scheme, host, port) origin tuple for cross-origin Auth stripping.
def _origin_of(url: str) -> tuple[str, str, int]:
    """Return canonical `(scheme, hostname, effective_port)` for `url`."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


# Write verified bytes atomically inside `target_dir` and return `(path_str, sha256)`.
def _atomic_write_media(target_dir: Path, filename: str, data: bytes) -> tuple[str, str]:
    """Atomically persist verified media bytes inside `target_dir`."""
    base = target_dir.resolve()
    base.mkdir(parents=True, exist_ok=True)
    dest = (base / filename).resolve()
    if not dest.is_relative_to(base):
        raise RenderError(f"Output path {dest} escapes directory {base}.")
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=base, prefix=".tmp-media-", delete=False) as tmp:
            tmp_name = tmp.name
            tmp.write(data)
            tmp.flush()
        os.replace(tmp_name, dest)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise RenderError(f"Failed writing media artifact {dest}: {err}") from err
    return str(dest), hashlib.sha256(data).hexdigest()


# Pooled SSRF- and budget-guarded HTTP client shared across all 3 worker adapters.
class MediaWorkerHttpClient:
    """Shared async HTTP transport enforcing SSRF, redirects, byte caps, and budget."""

    def __init__(
        self,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        api_token: str | None = None,
        storage: StoragePort | None = None,
        budget_guard: StudioBudgetGuardPort | None = None,
        billing_month_fn: Callable[[], str] | None = None,
        allow_soft_override: bool = False,
        allowed_remote_hosts: AbstractSet[str] | None = None,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
        default_output_dir: Path | None = None,
    ) -> None:
        """Initialize the shared HTTP media worker client.

        Args:
            http_transport: Optional `httpx.AsyncBaseTransport` seam for hermetic tests.
            api_token: Optional Bearer token (defaults to `HF_TOKEN` env var for remote).
            storage: Optional `StoragePort` receiving `API_BUDGET_LEDGER` entries.
            budget_guard: Optional `StudioBudgetGuardPort` checked before paid requests.
            billing_month_fn: Optional callable returning active `YYYY-MM` period.
            allow_soft_override: Permit paid requests above the soft USD cap.
            allowed_remote_hosts: Optional extra allowlisted remote HTTPS hostnames.
            dns_resolver: Optional injectable DNS resolver for deterministic SSRF tests.
            default_output_dir: Optional fallback directory when `request.output_dir` is None.
        """
        self._http_transport = http_transport
        self._explicit_token = api_token
        self._storage = storage
        self._budget_guard = budget_guard
        self._billing_month_fn = billing_month_fn or (lambda: datetime.now(UTC).strftime("%Y-%m"))
        self._allow_soft_override = allow_soft_override
        self._allowed_remote_hosts = allowed_remote_hosts
        self._dns_resolver: Callable[[str], Sequence[str]] = dns_resolver or _default_dns_resolve
        self._default_output_dir = default_output_dir
        self._fallback_dir: Path | None = None

    # Resolve bearer token cleanly without leaking environment variables into logs.
    def _resolve_token(self, is_loopback: bool) -> str:
        """Return explicit token or `HF_TOKEN` env var (empty allowed for loopback)."""
        if self._explicit_token is not None:
            return self._explicit_token.strip()
        return "" if is_loopback else os.environ.get("HF_TOKEN", "").strip()

    # Validate redirect target URL strictly as public HTTPS with global DNS IPs.
    async def _validate_redirect_url(self, location: str, current_url: str) -> str:
        """Resolve and SSRF-validate a redirect `Location` target."""
        if not location.strip() or _CONTROL_OR_SPACE_RE.search(location.strip()):
            raise UrlPolicyError(f"Invalid redirect Location: {location!r}.")
        next_url = urljoin(current_url, location.strip())
        parsed = urlsplit(next_url)
        # Disallow HTTPS->HTTP downgrade, userinfo, and non-HTTP(S) schemes on redirects.
        if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
            raise UrlPolicyError(f"Blocked unsafe redirect target: {next_url!r}.")
        host = (parsed.hostname or "").lower()
        if not host or _is_ip_literal(host):
            raise UrlPolicyError(f"Blocked literal-IP or empty redirect host: {next_url!r}.")
        ips = await asyncio.to_thread(self._dns_resolver, host)
        if not ips:
            raise UrlPolicyError(f"No DNS records resolved for redirect host {host!r}.")
        for ip_str in ips:
            _check_single_ip(ip_str)
        return next_url

    # Execute guarded HTTP request with <= 3 manual redirects and streaming byte cap.
    async def invoke(
        self,
        *,
        endpoint: MediaWorkerEndpointSpec,
        expected_modality: MediaModality,
        beat_id: str,
        seed: int,
        payload: dict[str, Any],
        output_dir: str | None,
    ) -> tuple[str, str, str]:
        """Run one SSRF- and budget-guarded worker call and persist verified bytes.

        Args:
            endpoint: Target `MediaWorkerEndpointSpec`.
            expected_modality: Modality enforced against `endpoint.modality`.
            beat_id: Slug-safe beat identifier for output filenames.
            seed: Deterministic seed included in output filename.
            payload: JSON request body sent to the worker.
            output_dir: Optional explicit destination directory.

        Returns:
            Three-tuple `(file_path, mime_type, sha256_hex)`.

        Raises:
            RenderError: On modality mismatch, HTTP/network failure, oversize body, or bad magic.
            UrlPolicyError: On SSRF, unsafe model name, downgrade, or redirect-hop violations.
            BudgetExceededError: When `budget_guard` blocks a non-local paid request.
        """
        if endpoint.modality != expected_modality:
            raise RenderError(
                f"Expected endpoint modality {expected_modality!r}, got {endpoint.modality!r}."
            )
        model = _validate_model_name(endpoint.model_name)
        parsed_base = urlsplit(endpoint.base_url.strip())
        base_host = (parsed_base.hostname or "").lower()
        resolved_ips: Sequence[str] | None = None
        if parsed_base.scheme.lower() == "https" and base_host and not _is_ip_literal(base_host):
            resolved_ips = await asyncio.to_thread(self._dns_resolver, base_host)
        norm_base, is_loopback = validate_openai_compat_base_url(
            endpoint.base_url,
            allowed_remote_hosts=self._allowed_remote_hosts,
            resolved_ips=resolved_ips,
        )
        # Check MonthlyBudgetGuard strictly before making any paid non-local HTTP request.
        billing_month = self._billing_month_fn()
        if not endpoint.zero_cost_local and self._budget_guard is not None:
            self._budget_guard.check_can_spend(
                billing_month,
                estimated_next_usd=endpoint.estimated_cost_usd,
                allow_soft_override=self._allow_soft_override,
            )
        target_url = (
            f"{norm_base}/generate/{expected_modality}"
            if endpoint.provider == "local_http"
            else f"{norm_base}/{model}"
        )
        token = self._resolve_token(is_loopback)
        headers: dict[str, str] = {"Authorization": f"Bearer {token}"} if token else {}
        orig_origin = _origin_of(target_url)
        method, json_body = "POST", payload
        timeout = httpx.Timeout(endpoint.timeout_seconds)
        raw_bytes = b""
        # Keep redirects manual so every hop is DNS/SSRF-checked and Auth stays same-origin.
        async with httpx.AsyncClient(
            transport=self._http_transport, timeout=timeout, follow_redirects=False
        ) as client:
            for hop in range(_MAX_REDIRECT_HOPS + 1):
                try:
                    async with client.stream(
                        method, target_url, json=json_body, headers=headers
                    ) as resp:
                        if resp.status_code in _REDIRECT_STATUSES:
                            if hop >= _MAX_REDIRECT_HOPS:
                                raise UrlPolicyError("Exceeded maximum redirect hops (3).")
                            loc = resp.headers.get("location", "")
                            target_url = await self._validate_redirect_url(loc, target_url)
                            # Strip Authorization on cross-origin redirects to prevent token leaks.
                            if _origin_of(target_url) != orig_origin:
                                headers.pop("Authorization", None)
                            if resp.status_code in (301, 302, 303):
                                method, json_body = "GET", None  # type: ignore[assignment]
                            continue
                        if resp.status_code != 200:
                            err_body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                            safe_msg = _scrub_auth(err_body, token)
                            raise RenderError(
                                f"Media worker HTTP {resp.status_code} ({expected_modality}): "
                                f"{safe_msg}"
                            )
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > endpoint.max_response_bytes:
                                raise RenderError(
                                    f"Media worker response exceeded {endpoint.max_response_bytes} "
                                    "bytes cap."
                                )
                        raw_bytes = bytes(buf)
                        break
                except httpx.HTTPError as err:
                    safe_err = _scrub_auth(str(err), token)
                    _logger.warning(
                        "Media worker request failed (%s): %s", expected_modality, safe_err
                    )
                    raise RenderError(
                        f"Media worker network error ({expected_modality}): {safe_err}"
                    ) from err

        mime = validate_media_magic_bytes(raw_bytes, expected_modality)
        # Resolve output dir cleanly, caching one fallback tempdir per client instance.
        if output_dir is not None:
            dest_dir = Path(output_dir)
        elif self._default_output_dir is not None:
            dest_dir = self._default_output_dir
        else:
            if self._fallback_dir is None:
                self._fallback_dir = Path(tempfile.mkdtemp(prefix="lucidia_media_http_"))
            dest_dir = self._fallback_dir
        fname = f"{expected_modality}_{beat_id}_{seed}{_EXT_BY_MIME[mime]}"
        out_path, sha256 = _atomic_write_media(dest_dir, fname, raw_bytes)
        # Record per-call usage in API_BUDGET_LEDGER ($0.00 for local loopback workers).
        if self._storage is not None:
            cost = 0.0 if endpoint.zero_cost_local else endpoint.estimated_cost_usd
            self._storage.record_budget_usage(
                BudgetUsageEntry(
                    entry_id=f"media-{uuid4().hex[:12]}",
                    billing_month=billing_month,
                    provider=endpoint.provider,
                    operation=f"media:{expected_modality}:{model}",
                    estimated_usd=cost,
                    recorded_at=datetime.now(UTC).isoformat(),
                )
            )
        return out_path, mime, sha256


# Adapter 1: Keyframe image worker satisfying `VisualAssetPort`.
class HttpVisualAssetAdapter:
    """HTTP adapter implementing `VisualAssetPort` via `MediaWorkerHttpClient`."""

    def __init__(self, client: MediaWorkerHttpClient) -> None:
        """Bind shared `MediaWorkerHttpClient` instance."""
        self._client = client

    # Forward text-free image payload and validate returned image MIME type.
    async def generate_visual(
        self, request: VisualAssetRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VisualAssetResult:
        """Generate and verify one keyframe image via HTTP.

        Args:
            request: Immutable keyframe request DTO.
            endpoint: Target image worker endpoint spec.

        Returns:
            Verified `VisualAssetResult` referencing the written image file.
        """
        payload = {
            "prompt": request.prompt,
            "negative_prompt": request.negative_prompt,
            "width": request.width,
            "height": request.height,
            "seed": request.seed,
            "style_preset": request.style_preset,
        }
        # Delegate SSRF, budget, streaming cap, magic bytes, and atomic write to client.
        path, mime, digest = await self._client.invoke(
            endpoint=endpoint,
            expected_modality="image",
            beat_id=request.beat_id,
            seed=request.seed,
            payload=payload,
            output_dir=request.output_dir,
        )
        cost = 0.0 if endpoint.zero_cost_local else endpoint.estimated_cost_usd
        img_mime = cast(Literal["image/png", "image/jpeg", "image/webp"], mime)
        return VisualAssetResult(
            request.beat_id,
            path,
            img_mime,
            request.width,
            request.height,
            request.seed,
            digest,
            endpoint.model_name,
            cost,
        )


# Adapter 2: Short muted B-roll video worker satisfying `VideoGeneratorPort`.
class HttpVideoGeneratorAdapter:
    """HTTP adapter implementing `VideoGeneratorPort` via `MediaWorkerHttpClient`."""

    def __init__(self, client: MediaWorkerHttpClient) -> None:
        """Bind shared `MediaWorkerHttpClient` instance."""
        self._client = client

    # Forward muted B-roll payload and return verified MP4 metadata.
    async def generate_video_clip(
        self, request: VideoClipRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VideoClipResult:
        """Generate and verify one short muted MP4 B-roll clip via HTTP.

        Args:
            request: Immutable B-roll video request DTO.
            endpoint: Target video worker endpoint spec.

        Returns:
            Verified `VideoClipResult` referencing the written MP4 file.
        """
        payload = {
            "prompt": request.prompt,
            "negative_prompt": request.negative_prompt,
            "width": request.width,
            "height": request.height,
            "duration_seconds": request.duration_seconds,
            "fps": request.fps,
            "seed": request.seed,
        }
        # Delegate SSRF, budget, streaming cap, magic bytes, and atomic write to client.
        path, _, digest = await self._client.invoke(
            endpoint=endpoint,
            expected_modality="video",
            beat_id=request.beat_id,
            seed=request.seed,
            payload=payload,
            output_dir=request.output_dir,
        )
        cost = 0.0 if endpoint.zero_cost_local else endpoint.estimated_cost_usd
        return VideoClipResult(
            request.beat_id,
            path,
            "video/mp4",
            request.width,
            request.height,
            request.duration_seconds,
            request.fps,
            request.seed,
            digest,
            endpoint.model_name,
            cost,
        )


# Adapter 3: Foley/transition SFX worker satisfying `SfxGeneratorPort`.
class HttpSfxGeneratorAdapter:
    """HTTP adapter implementing `SfxGeneratorPort` via `MediaWorkerHttpClient`."""

    def __init__(self, client: MediaWorkerHttpClient) -> None:
        """Bind shared `MediaWorkerHttpClient` instance."""
        self._client = client

    # Forward short Foley/SFX payload and return verified PCM WAV metadata.
    async def generate_sfx(
        self, request: SfxAssetRequest, endpoint: MediaWorkerEndpointSpec
    ) -> SfxAssetResult:
        """Generate and verify one WAV sound effect via HTTP.

        Args:
            request: Immutable SFX generation request DTO.
            endpoint: Target SFX worker endpoint spec.

        Returns:
            Verified `SfxAssetResult` referencing the written WAV file.
        """
        payload = {
            "prompt": request.prompt,
            "duration_seconds": request.duration_seconds,
            "seed": request.seed,
        }
        # Delegate SSRF, budget, streaming cap, magic bytes, and atomic write to client.
        path, _, digest = await self._client.invoke(
            endpoint=endpoint,
            expected_modality="sfx",
            beat_id=request.beat_id,
            seed=request.seed,
            payload=payload,
            output_dir=request.output_dir,
        )
        cost = 0.0 if endpoint.zero_cost_local else endpoint.estimated_cost_usd
        return SfxAssetResult(
            request.beat_id,
            path,
            "audio/wav",
            request.duration_seconds,
            request.cue_time_seconds,
            request.seed,
            digest,
            endpoint.model_name,
            cost,
        )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "HttpSfxGeneratorAdapter",
    "HttpVideoGeneratorAdapter",
    "HttpVisualAssetAdapter",
    "MediaWorkerHttpClient",
    "validate_media_magic_bytes",
]
