"""Pure functional core for Lucidia Lab (`deps = []`).

All modules inside `src.domain` must remain 100% free of network, filesystem,
database, subprocess, and browser I/O. External dependencies are inverted
behind `typing.Protocol` interfaces in `src.ports`.
"""

from __future__ import annotations

# Domain package marker; concrete exports live in dedicated domain modules.
