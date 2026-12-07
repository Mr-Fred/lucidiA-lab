"""Pure functional curation core for Lucidia Lab (`deps = []`).

Each module owns a cohesive concept alongside its value objects—avoiding
generic `domain/` or `types.py` god modules—and remains 100% free of network,
filesystem, database, subprocess, and browser I/O.
"""

from __future__ import annotations

# Package marker; concrete APIs live in cohesive sibling modules.
