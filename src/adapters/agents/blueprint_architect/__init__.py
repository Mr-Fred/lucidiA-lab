"""Blueprint Architect vertical-slice agent (`src.adapters.agents.blueprint_architect`)."""

from __future__ import annotations

from src.adapters.agents.blueprint_architect.agent import run_blueprint_architect

# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_blueprint_architect"]
