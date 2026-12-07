"""Hexagonal fetcher protocols isolating pooled HTTP and browser rendering I/O.

Separates Tier 1/2 batched conditional HTTP retrieval (`FetcherPort`) from
Tier 3 XHR-first Playwright browser escalation (`BrowserFetcherPort`) using
pure transport value objects (`FetchRequest`, `FetchResponse`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


# Transport DTOs keep HTTP headers and XHR payloads decoupled from domain models.
@dataclass(frozen=True)
class FetchRequest:
    """Conditional HTTP fetch request supporting ETag and If-Modified-Since."""

    url: str
    etag: str | None = None
    last_modified: str | None = None


@dataclass(frozen=True)
class FetchResponse:
    """Normalized HTTP or rendered browser response returned across fetcher ports."""

    url: str
    status_code: int
    body: str
    content_type: str = "text/html"
    etag: str | None = None
    last_modified: str | None = None
    intercepted_json: str | None = None


# Adapters enforce pooled httpx.AsyncClient + asyncio.Semaphore(4) + 5 MB cap.
@runtime_checkable
class FetcherPort(Protocol):
    """Structural protocol for pooled async HTTP batch fetching (`Semaphore(4)`)."""

    async def fetch_batch(
        self, requests: Sequence[FetchRequest], *, max_bytes: int = 5_242_880
    ) -> list[FetchResponse]:
        """Fetch a batch of conditional HTTP requests concurrently.

        Args:
            requests: Sequence of `FetchRequest` items with optional cache validators.
            max_bytes: Hard per-response body cap in bytes (default `5 MB`).

        Returns:
            Ordered list of `FetchResponse` objects matching `requests`.
        """
        ...


@runtime_checkable
class BrowserFetcherPort(Protocol):
    """Structural protocol for Tier 3 Playwright XHR interception & DOM fallback."""

    async def fetch_rendered(self, url: str, *, timeout_seconds: float = 15.0) -> FetchResponse:
        """Render a JS-gated URL with media route blocking and guaranteed cleanup.

        Args:
            url: Validated HTTPS target URL.
            timeout_seconds: Hard navigation timeout in seconds (`<= 15s`).

        Returns:
            `FetchResponse` containing intercepted XHR JSON and/or rendered DOM.
        """
        ...
