"""Stateful in-memory fakes for hermetic Lucidia Lab adapter and pipeline tests.

All doubles structurally implement `src.ports` protocols without opening
real network sockets, browsers, SQLite files, or external LLM connections.
"""

from __future__ import annotations

# Stateful fakes record call metrics (batch, commit, render, RPC counts).
# Concrete fake implementations live in `src.adapters.fakes.fake_ports`.
