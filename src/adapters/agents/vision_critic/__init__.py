"""Vision Critic vertical-slice agent (`src.adapters.agents.vision_critic`)."""

from __future__ import annotations

from src.adapters.agents.vision_critic.agent import run_vision_critic

# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_vision_critic"]
