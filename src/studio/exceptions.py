"""Custom exception hierarchy for Phase 2 Studio Core (`src.studio`).

All pure studio validation, routing, static guard, audio QA, pixel QA, and
rendering errors inherit from `StudioError(LucidiaError)` so pipelines enforce
explicit exception chaining without bare catches.
"""

from __future__ import annotations

from src.curation.exceptions import LucidiaError


# Base Studio domain exception inheriting from `LucidiaError` for unified boundaries.
class StudioError(LucidiaError):
    """Base exception for all Lucidia Lab Studio domain and QA failures."""


# Static AST/regex guard errors raised before rendering untrusted scene scripts.
class StaticGuardError(StudioError):
    """Raised when generated Manim or JS scene source violates static security rules."""


# Audio QA and word-alignment errors raised during narration verification.
class AudioQaError(StudioError):
    """Raised when transcript alignment inputs, thresholds, or word lookups fail."""


# Pixel QA Gate A errors raised on invalid telemetry or evaluation parameters.
class PixelQaError(StudioError):
    """Raised when Gate A frame telemetry validation or parameters are invalid."""


# Model routing errors raised on unknown profiles, missing roles, or bad attempts.
class ModelRoutingError(StudioError):
    """Raised when model routing configuration or role resolution fails."""


# Render lifecycle errors raised when scene rendering contracts fail.
class RenderError(StudioError):
    """Raised when scene compilation or media rendering fails."""


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "AudioQaError",
    "ModelRoutingError",
    "PixelQaError",
    "RenderError",
    "StaticGuardError",
    "StudioError",
]
