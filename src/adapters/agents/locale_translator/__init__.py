"""Locale Translator vertical-slice agent (`src.adapters.agents.locale_translator`)."""

from __future__ import annotations

from src.adapters.agents.locale_translator.agent import run_locale_translator

# Explicit sorted exports required by Ruff RUF022.
__all__ = ["run_locale_translator"]
