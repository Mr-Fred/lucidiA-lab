"""Custom exception hierarchy for Lucidia Lab.

All pure curation, port, and adapter errors inherit from `LucidiaError` so
callers can enforce explicit exception chaining (`raise ... from err`) without
bare `except:` or silent fallback catches.
"""

from __future__ import annotations


# Base domain exception caught at CLI and pipeline boundaries.
class LucidiaError(Exception):
    """Base exception for all Lucidia Lab curation and port failures."""


# Pure policy, validation, and guard failures raised inside `src.curation`.
class UrlPolicyError(LucidiaError):
    """Raised when a URL fails HTTPS, host allowlist, prefix, hop, or IP checks."""


class PayloadTooLargeError(LucidiaError):
    """Raised when a fetched HTTP payload exceeds the configured byte cap."""


class ContentStateError(LucidiaError):
    """Raised when an illegal content lifecycle state transition is attempted."""


class LocaleError(LucidiaError):
    """Raised when a BCP-47 locale identifier or audience profile is invalid."""


class BudgetExceededError(LucidiaError):
    """Raised when projected or recorded monthly spend crosses the budget guard."""


class SchemaValidationError(LucidiaError):
    """Raised when untrusted JSON or structured payloads fail strict validation."""


# Port-level I/O failures raised by concrete adapters behind `src.ports`.
class StorageError(LucidiaError):
    """Raised when persistence operations behind `StoragePort` fail."""


class FetchError(LucidiaError):
    """Raised when remote retrieval behind `FetcherPort` or browser port fails."""


class LlmError(LucidiaError):
    """Raised when batched LLM evaluation behind `BatchTriageLlmPort` fails."""


# Export every public error class explicitly to prevent accidental re-exports.
__all__ = [
    "BudgetExceededError",
    "ContentStateError",
    "FetchError",
    "LlmError",
    "LocaleError",
    "LucidiaError",
    "PayloadTooLargeError",
    "SchemaValidationError",
    "StorageError",
    "UrlPolicyError",
]
