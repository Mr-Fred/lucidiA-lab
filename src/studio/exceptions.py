"""Custom exception hierarchy for Phase 2 Studio Core (`src.studio`).

All pure studio validation, routing, static guard, audio QA, pixel QA, and
rendering errors inherit from `StudioError(LucidiaError)` so pipelines enforce
explicit exception chaining without bare catches.
"""

from __future__ import annotations

from collections.abc import Sequence

from src.curation.exceptions import LucidiaError


# Base Studio domain exception inheriting from `LucidiaError` for unified boundaries.
class StudioError(LucidiaError):
    """Base exception for all Lucidia Lab Studio domain and QA failures."""


# Static AST/regex guard errors raised before rendering untrusted scene scripts.
class StaticGuardError(StudioError):
    """Raised when generated Manim or JS scene source violates static security rules."""

    def __init__(self, message: str, *, candidate_source: str | None = None) -> None:
        """Initialize static guard error with optional last candidate source draft.

        Args:
            message: Diagnostic summary of static guard or lint violations.
            candidate_source: Optional latest unverified scene script for retry context.
        """
        self.candidate_source = candidate_source
        super().__init__(message)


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


# Cross-process GPU VRAM mutex acquisition timeout error.
class GpuLockTimeoutError(StudioError):
    """Raised when acquiring the cross-process GPU VRAM lock exceeds `timeout_s`."""


# Micro-agent clarification request surfaced cleanly to ADK Workflow hitl_clarify.
class ClarificationRequestedError(StudioError):
    """Raised when a Stage A agent requests clarification before proceeding."""

    def __init__(self, questions: Sequence[str], blocking_reason: str = "") -> None:
        """Initialize clarification request metadata.

        Args:
            questions: Human clarification questions returned by the agent.
            blocking_reason: Summary describing why synthesis cannot continue safely.
        """
        self.questions = tuple(str(q) for q in questions)
        self.blocking_reason = blocking_reason
        super().__init__(blocking_reason or "Clarification requested: " + "; ".join(self.questions))


# Micro-agent voluntary escalation routed immediately to ADK Workflow hitl_rescue.
class HumanEscalationError(StudioError):
    """Raised when an agent voluntarily escalates an unrecoverable failure to a human."""

    def __init__(
        self,
        reason: str,
        attempted_fixes: Sequence[str] = (),
        *,
        candidate_source: str | None = None,
    ) -> None:
        """Initialize human escalation diagnostics.

        Args:
            reason: Concise explanation of the blocking failure.
            attempted_fixes: Diagnostic summary of approaches already tried by the agent.
            candidate_source: Optional latest unverified scene script for rescue retries.
        """
        self.reason = reason
        # Guard against bare string inputs so characters are never split individually.
        if isinstance(attempted_fixes, str):
            self.attempted_fixes: tuple[str, ...] = (
                (attempted_fixes,) if attempted_fixes.strip() else ()
            )
        else:
            self.attempted_fixes = tuple(str(f) for f in attempted_fixes)
        self.candidate_source = candidate_source
        super().__init__(f"Human escalation requested: {reason}")


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "AudioQaError",
    "ClarificationRequestedError",
    "GpuLockTimeoutError",
    "HumanEscalationError",
    "ModelRoutingError",
    "PixelQaError",
    "RenderError",
    "StaticGuardError",
    "StudioError",
]
