"""Isolated Layer 2 Remotion TSX Scene Coder specialist slice."""

from __future__ import annotations

from src.adapters.agents.remotion_coder.agent import run_remotion_coder

# Explicit sorted exports required by Ruff RUF022.
# Re-export only the public slice entrypoint so siblings cannot couple to internals.
__all__ = ["run_remotion_coder"]
