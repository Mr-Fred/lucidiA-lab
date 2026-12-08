"""Imperative shell adapters for Lucidia Lab (Context A Phase 1).

Implements the Hexagonal Port contracts defined in `src.ports` for the
6 allowlisted seed sources, pooled SSRF-safe HTTP fetching, adaptive Tier 1-3
extraction, SQLite WAL persistence, and batched Gemini Flash triage.
"""

from __future__ import annotations

# Imperative I/O is isolated in cohesive sibling adapter modules.
# Pure curation policies live exclusively under `src.curation`.
