"""Pure `typing.Protocol` Hexagonal Port boundaries for Lucidia Lab.

All imperative I/O adapters (SQLite WAL, pooled HTTP, Playwright browser,
and batched Gemini Flash LLM) implement these structural protocols without
leaking concrete I/O dependencies into `src.curation` or `src.application`.
"""

from __future__ import annotations

# Package marker; concrete Protocol definitions live in dedicated port modules.
