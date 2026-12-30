"""SSRF- and budget-guarded HTTP adapters for Phase 3 Track B media workers.

Implements `VisualAssetPort`, `VideoGeneratorPort`, and `SfxGeneratorPort`
behind a genuinely pooled `httpx.AsyncClient` with pre-DNS allowlisting,
`zero_cost_local` loopback parity, DNS IP validation across `<= 3` manual
redirects, cross-origin `Authorization` stripping, bounded error/body streaming,
magic-byte checks, `MonthlyBudgetGuard` checks, and atomic workspace writes.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import tempfile
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx

from src.adapters.agent_runtime._openai_compat_chat import (
    _default_dns_resolve,
    _scrub_auth,
    validate_openai_compat_base_url,
)
from src.adapters.ollama_transport import validate_loopback_base_url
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
_MAX_ERROR_BODY_BYTES = 4096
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
    """Validate `model_name` before joining it onto a remote inference URL.

    Args:
        model_name: Candidate Hugging Face or local worker model identifier.

    Returns:
        Stripped safe model identifier.

    Raises:
        UrlPolicyError: If `model_name` contains traversal or unsafe URL characters.
    """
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
    """Return canonical `(scheme, hostname, effective_port)` for `url`.

    Args:
        url: Absolute HTTP(S) URL string.

    Returns:
        Normalized `(scheme, hostname, port)` tuple.
    """
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


# Read at most `limit` bytes from a streaming response to cap memory on error bodies.
async def _read_bounded(resp: httpx.Response, limit: int) -> bytes:
    """Stream up to `limit` bytes from `resp`, stopping immediately once reached.

    Args:
        resp: Active streaming `httpx.Response`.
        limit: Maximum number of bytes to buffer.

    Returns:
        At most `limit` raw bytes read from the stream.
    """
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        remaining = limit - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= limit:
            break
    return bytes(buf)


# Write verified bytes atomically inside `target_dir` and return `(path_str, sha256)`.
def _atomic_write_media(target_dir: Path, filename: str, data: bytes) -> tuple[str, str]:
    """Atomically persist verified media bytes inside `target_dir`.

    Args:
        target_dir: Destination directory root.
        filename: Single-segment filename written inside `target_dir`.
        data: Verified binary payload bytes.

    Returns:
        Two-tuple `(absolute_path_str, sha256_hex)`.

    Raises:
        RenderError: If destination escapes `target_dir` or filesystem write fails.
    """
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


# Resolve provider-specific target URL and request JSON envelope fail-closed.
def _route_provider_request(
    endpoint: MediaWorkerEndpointSpec,
    expected_modality: MediaModality,
    norm_base: str,
    model: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Build target endpoint URL and JSON envelope for supported worker providers.

    Args:
        endpoint: Target worker endpoint spec.
        expected_modality: Modality enforced by the calling adapter.
        norm_base: Validated normalized base URL.
        model: Validated model name string.
        payload: Flat generation parameters dictionary.

    Returns:
        Two-tuple `(target_url, request_json)`.

    Raises:
        RenderError: If `endpoint.provider` is `"comfyui"` or otherwise unsupported.
    """
    if endpoint.provider == "local_http":
        return f"{norm_base}/generate/{expected_modality}", dict(payload)
    if endpoint.provider == "hf_inference":
        # Wrap Hugging Face Router payloads in the standard `{inputs, parameters}` envelope.
        params = {k: v for k, v in payload.items() if k != "prompt"}
        return f"{norm_base}/{model}", {
            "inputs": str(payload.get("prompt", "")),
            "parameters": params,
        }
    raise RenderError(
        f"Unsupported media worker provider {endpoint.provider!r}; "
        "only 'local_http' and 'hf_inference' are implemented."
    )


# Pooled SSRF- and budget-guarded HTTP client shared across all 3 worker adapters.
class MediaWorkerHttpClient:
    """Shared pooled async HTTP transport enforcing SSRF, redirects, caps, and budget."""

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
        """Initialize the shared pooled HTTP media worker client.

        Args:
            http_transport: Optional `httpx.AsyncBaseTransport` seam for hermetic tests.
            api_token: Optional Bearer token (defaults to `HF_TOKEN`/`HUGGINGFACE_HUB_TOKEN`).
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
        # Lazily pooled AsyncClient reused across calls and closed via `aclose()`.
        self._client: httpx.AsyncClient | None = None

    # Return pooled AsyncClient (creating lazily with redirects disabled).
    def _get_client(self) -> httpx.AsyncClient:
        """Return or lazily construct the pooled `httpx.AsyncClient`.

        Returns:
            Reusable `httpx.AsyncClient` with `follow_redirects=False`.
        """
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=self._http_transport, follow_redirects=False)
        return self._client

    # Close the pooled HTTP client cleanly when exiting scope or shutting down.
    async def aclose(self) -> None:
        """Close the pooled `httpx.AsyncClient` if initialized."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def __aenter__(self) -> Self:
        """Enter async context manager and initialize pooled HTTP client.

        Returns:
            Active `MediaWorkerHttpClient` instance.
        """
        self._get_client()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Exit async context manager and close the pooled HTTP client.

        Args:
            exc_type: Exception type raised inside the block, if any.
            exc: Exception instance raised inside the block, if any.
            tb: Exception traceback, if any.
        """
        del exc_type, exc, tb
        await self.aclose()

    # Never send Authorization to loopback; fail closed when non-loopback HF token is absent.
    def _resolve_token(self, is_loopback: bool, provider: str) -> str:
        """Resolve Bearer token with strict loopback isolation and remote fail-closed check.

        Args:
            is_loopback: Whether the target origin is a loopback host.
            provider: Configured worker provider string.

        Returns:
            Bearer token string (always `""` for loopback).

        Raises:
            RenderError: If a non-loopback `hf_inference` request has no API token.
        """
        if is_loopback:
            return ""
        if self._explicit_token is not None:
            tok = self._explicit_token.strip()
        else:
            tok = (
                os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_HUB_TOKEN") or ""
            ).strip()
        if provider == "hf_inference" and not tok:
            raise RenderError(
                "Missing Hugging Face API token for remote hf_inference worker "
                "(set HF_TOKEN or HUGGINGFACE_HUB_TOKEN)."
            )
        return tok

    # Validate redirect target strictly as public port-443 HTTPS with global DNS IPs.
    async def _validate_redirect_url(self, location: str, current_url: str) -> str:
        """Resolve and SSRF-validate a redirect `Location` target.

        Args:
            location: Raw HTTP `Location` header value.
            current_url: URL that emitted the 3xx redirect.

        Returns:
            Validated absolute HTTPS redirect target URL.

        Raises:
            UrlPolicyError: On downgrade, bad port, userinfo, literal/non-ASCII IP, or DNS failure.
        """
        if not location.strip() or _CONTROL_OR_SPACE_RE.search(location.strip()):
            raise UrlPolicyError(f"Invalid redirect Location: {location!r}.")
        next_url = urljoin(current_url, location.strip())
        parsed = urlsplit(next_url)
        try:
            port = parsed.port
        except ValueError as err:
            raise UrlPolicyError(f"Invalid port in redirect URL {next_url!r}: {err}") from err
        # Disallow HTTPS->HTTP downgrade, non-443 ports, and userinfo/`@` confusion.
        if (
            parsed.scheme.lower() != "https"
            or port not in (None, 443)
            or parsed.username
            or parsed.password
            or "@" in parsed.netloc
        ):
            raise UrlPolicyError(f"Blocked unsafe redirect target: {next_url!r}.")
        host = (parsed.hostname or "").lower()
        if not host or not host.isascii() or host.endswith(".") or _is_ip_literal(host):
            raise UrlPolicyError(f"Blocked invalid redirect hostname: {next_url!r}.")
        try:
            ips = await asyncio.to_thread(self._dns_resolver, host)
        except OSError as err:
            raise UrlPolicyError(
                f"DNS resolution failed for redirect host {host!r}: {err}"
            ) from err
        if not ips:
            raise UrlPolicyError(f"No DNS records resolved for redirect host {host!r}.")
        for ip_str in ips:
            _check_single_ip(ip_str)
        return next_url

    # Execute guarded pooled HTTP request with <= 3 manual redirects and bounded reads.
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
            payload: Flat JSON request parameters sent to the worker.
            output_dir: Optional explicit destination directory.

        Returns:
            Three-tuple `(file_path, mime_type, sha256_hex)`.

        Raises:
            RenderError: On modality/provider mismatch, missing token, HTTP/size/magic errors.
            UrlPolicyError: On SSRF, `zero_cost_local` mismatch, DNS error, or unsafe redirects.
            BudgetExceededError: When `budget_guard` blocks a non-local paid request.
        """
        if endpoint.modality != expected_modality:
            raise RenderError(
                f"Expected endpoint modality {expected_modality!r}, got {endpoint.modality!r}."
            )
        model = _validate_model_name(endpoint.model_name)
        # Validate base URL allowlist FIRST before any DNS resolution occurs.
        norm_base, is_loopback = validate_openai_compat_base_url(
            endpoint.base_url, allowed_remote_hosts=self._allowed_remote_hosts
        )
        if endpoint.zero_cost_local and not is_loopback:
            raise UrlPolicyError(
                f"zero_cost_local media endpoint must use loopback URL, got {endpoint.base_url!r}."
            )
        if not is_loopback:
            base_host = (urlsplit(norm_base).hostname or "").lower()
            try:
                resolved_ips = await asyncio.to_thread(self._dns_resolver, base_host)
            except OSError as err:
                raise UrlPolicyError(
                    f"DNS resolution failed for media worker host {base_host!r}: {err}"
                ) from err
            norm_base, is_loopback = validate_openai_compat_base_url(
                endpoint.base_url,
                allowed_remote_hosts=self._allowed_remote_hosts,
                resolved_ips=resolved_ips,
            )

        target_url, req_json = _route_provider_request(
            endpoint, expected_modality, norm_base, model, payload
        )
        token = self._resolve_token(is_loopback, endpoint.provider)
        # Check MonthlyBudgetGuard strictly before making any paid non-local HTTP request.
        billing_month = self._billing_month_fn()
        if not endpoint.zero_cost_local and self._budget_guard is not None:
            self._budget_guard.check_can_spend(
                billing_month,
                estimated_next_usd=endpoint.estimated_cost_usd,
                allow_soft_override=self._allow_soft_override,
            )

        headers: dict[str, str] = {"Authorization": f"Bearer {token}"} if token else {}
        orig_origin = _origin_of(target_url)
        method: str = "POST"
        json_body: dict[str, Any] | None = req_json
        req_timeout = httpx.Timeout(endpoint.timeout_seconds)
        client = self._get_client()
        raw_bytes = b""

        # Keep redirects manual so every hop is DNS/SSRF-checked and Auth stays same-origin.
        for hop in range(_MAX_REDIRECT_HOPS + 1):
            try:
                async with client.stream(
                    method, target_url, json=json_body, headers=headers, timeout=req_timeout
                ) as resp:
                    if resp.status_code in _REDIRECT_STATUSES:
                        if is_loopback:
                            raise UrlPolicyError(
                                "Redirects are forbidden for loopback media workers."
                            )
                        if hop >= _MAX_REDIRECT_HOPS:
                            raise UrlPolicyError("Exceeded maximum redirect hops (3).")
                        loc = resp.headers.get("location", "")
                        next_url = await self._validate_redirect_url(loc, target_url)
                        is_cross_origin = _origin_of(next_url) != orig_origin
                        # Reject cross-origin 307/308 redirects so POST body never leaks.
                        if is_cross_origin and resp.status_code in (307, 308):
                            raise UrlPolicyError(
                                f"Cross-origin HTTP {resp.status_code} redirect is forbidden."
                            )
                        if is_cross_origin:
                            headers.pop("Authorization", None)
                        target_url = next_url
                        if resp.status_code in (301, 302, 303):
                            method, json_body = "GET", None
                        continue
                    if resp.status_code != 200:
                        err_raw = await _read_bounded(resp, _MAX_ERROR_BODY_BYTES)
                        err_body = err_raw.decode("utf-8", errors="replace")[:300]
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
                _logger.warning("Media worker request failed (%s): %s", expected_modality, safe_err)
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

    # Forward muted T2V B-roll payload; fail closed on unsupported I2V reference images.
    async def generate_video_clip(
        self, request: VideoClipRequest, endpoint: MediaWorkerEndpointSpec
    ) -> VideoClipResult:
        """Generate and verify one short muted MP4 B-roll clip via HTTP.

        Args:
            request: Immutable B-roll video request DTO.
            endpoint: Target video worker endpoint spec.

        Returns:
            Verified `VideoClipResult` referencing the written MP4 file.

        Raises:
            RenderError: If `request.reference_image_path` is provided (I2V not yet supported).
        """
        if request.reference_image_path is not None:
            raise RenderError(
                "HttpVideoGeneratorAdapter does not yet support image-to-video "
                "reference_image_path."
            )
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


# Probe a local loopback media worker `/health` endpoint without raising on offline hosts.
def probe_media_worker_health(
    base_url: str,
    *,
    timeout_seconds: float = 1.5,
    transport: httpx.BaseTransport | None = None,
) -> bool:
    """Return True iff loopback media worker responds HTTP 200 to `GET /health`.

    Args:
        base_url: Loopback HTTP origin for the local media worker sidecar.
        timeout_seconds: Positive finite request timeout in seconds (default `1.5`).
        transport: Optional `httpx.BaseTransport` override for hermetic testing.

    Returns:
        True on HTTP 200 from `/health`, else False on non-200 or connection/timeout errors.

    Raises:
        UrlPolicyError: Fail-closed when `base_url` is non-loopback or malformed.
        ValueError: If `timeout_seconds` is boolean, non-finite, or `<= 0.0`.
    """
    # Enforce loopback SSRF boundary fail-closed; never swallow UrlPolicyError as False.
    origin = validate_loopback_base_url(base_url, label="Media worker")
    if (
        isinstance(timeout_seconds, bool)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0.0
    ):
        raise ValueError("timeout_seconds must be finite and > 0.0.")
    try:
        # Disable redirects so loopback probes cannot bounce to remote hosts.
        with httpx.Client(
            transport=transport,
            timeout=timeout_seconds,
            follow_redirects=False,
        ) as client:
            resp = client.get(f"{origin}/health")
            return resp.status_code == 200
    except (httpx.HTTPError, OSError, TimeoutError):
        return False


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "HttpSfxGeneratorAdapter",
    "HttpVideoGeneratorAdapter",
    "HttpVisualAssetAdapter",
    "MediaWorkerHttpClient",
    "probe_media_worker_health",
    "validate_media_magic_bytes",
]
