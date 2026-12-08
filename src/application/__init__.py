"""Application orchestration pipelines for Lucidia Lab Context A.

Coordinates pure `src.curation` domain logic with injected `src.ports`
protocols using plain Python `asyncio` and zero direct I/O SDK imports.
"""

from __future__ import annotations

# Exports populate incrementally as discovery and curation modules land.
# Keep this package strictly decoupled from concrete adapter implementations.
from src.application.curation_pipeline import CurationPipeline, TriageRunReport
from src.application.discovery_pipeline import DiscoveryPipeline, DiscoveryRunReport

__all__: tuple[str, ...] = (
    "CurationPipeline",
    "DiscoveryPipeline",
    "DiscoveryRunReport",
    "TriageRunReport",
)
