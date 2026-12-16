"""Scene Coder vertical-slice agent (`src.adapters.agents.scene_coder`)."""

from __future__ import annotations

from src.adapters.agents.scene_coder.agent import run_scene_coder

# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_scene_coder"]
