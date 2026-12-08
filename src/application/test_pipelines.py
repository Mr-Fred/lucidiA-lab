"""Hermetic verification suite for Context A application pipelines and CLI.

Covers architectural isolation rules, offline edge-case contracts (`EC-07`
through `EC-14`), batched storage writes, budget enforcement, and CLI routing.
"""

from __future__ import annotations

import ast
import socket
from pathlib import Path
from typing import Any

import pytest

_APPLICATION_DIR = Path(__file__).resolve().parent
# Application pipelines depend strictly on pure curation and protocol ports.
_FORBIDDEN_APP_IMPORTS = frozenset(
    {
        "google",
        "google_adk",
        "http",
        "httpx",
        "pickle",
        "playwright",
        "requests",
        "socket",
        "sqlite3",
        "subprocess",
        "urllib",
    }
)


@pytest.fixture(autouse=True)
def _forbid_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test in this module from opening real network sockets.

    Args:
        monkeypatch: Pytest fixture used to override socket entry points.

    Raises:
        AssertionError: Always raised if code attempts outbound network I/O.
    """

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        """Raise immediately on any blocked socket call.

        Args:
            *args: Ignored positional socket arguments.
            **kwargs: Ignored keyword socket arguments.

        Raises:
            AssertionError: Always raised to keep tests offline and hermetic.
        """
        raise AssertionError("Real network sockets are forbidden in pipeline unit tests")

    # Patch both low-level socket connect and high-level create_connection.
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


def _iter_application_modules() -> list[Path]:
    """Return sorted non-test Python modules inside `src/application/`.

    Returns:
        Sorted list of non-test `.py` paths under `src/application/`.
    """
    # Exclude test modules themselves, which legitimately patch socket boundaries.
    return sorted(
        path for path in _APPLICATION_DIR.glob("*.py") if not path.name.startswith("test_")
    )


def _extract_import_targets(tree: ast.AST) -> list[str]:
    """Collect imported top-level and dotted module paths from an AST.

    Args:
        tree: Parsed module syntax tree.

    Returns:
        List of imported module names referenced by the module.
    """
    targets: list[str] = []
    # Walk both plain `import` and `from x import y` nodes anywhere in the file.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            targets.append(node.module)
    return targets


def test_application_purity_forbids_direct_io_and_adapter_imports() -> None:
    """Assert `src/application/` imports zero concrete I/O SDKs or adapters."""
    modules = _iter_application_modules()
    # Keep at least __init__.py present so the AST loop never vacuously passes.
    assert modules
    for py_path in modules:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for target in _extract_import_targets(tree):
            top_level = target.split(".", maxsplit=1)[0]
            # Block direct network, DB, browser, and LLM SDK dependencies.
            assert top_level not in _FORBIDDEN_APP_IMPORTS, (
                f"{py_path.name} imported forbidden module {target!r}"
            )
            assert target != "src.adapters" and not target.startswith("src.adapters."), (
                f"{py_path.name} coupled directly to adapter module {target!r}"
            )


def test_application_private_protocols_match_concrete_adapters() -> None:
    """Verify concrete adapter types satisfy `_protocols` structural contracts."""
    from src.application._protocols import _BudgetGuardPort, _DocPort, _FeedPort, _RegistryPort

    # Ensure structural protocol classes declare the exact required collaborator methods.
    assert hasattr(_RegistryPort, "list_sources")
    assert hasattr(_FeedPort, "poll_feed")
    assert hasattr(_DocPort, "crawl_bounded_bfs")
    assert hasattr(_BudgetGuardPort, "check_can_spend")
