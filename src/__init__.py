"""Lucidia Lab top-level source package.

Separates pure curation logic (`src.curation`), hexagonal port protocols
(`src.ports`), imperative shell adapters (`src.adapters`), and use-case
application pipelines (`src.application`).
"""

from __future__ import annotations

# Package marker kept side-effect-free for hermetic test imports.
