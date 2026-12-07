"""Co-located hermetic unit tests for `src.curation` and `src.ports`.

Enforces zero real sockets via an autouse `socket.socket` guard, verifies AST
hexagonal purity (`deps = []`) across `src/curation/`, checks the `<= 350`
logical-LOC module cap, and validates edge cases `EC-01`, `EC-03`, `EC-11`,
`EC-12`, `EC-15`, and `EC-16`.
"""

from __future__ import annotations

import ast
import io
import socket
import tokenize
from pathlib import Path

import pytest

# Forbidden top-level or dotted import prefixes inside `src/curation/`.
_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "httpx",
        "requests",
        "urllib.request",
        "http",
        "socket",
        "sqlite3",
        "os",
        "pathlib",
        "subprocess",
        "pickle",
        "playwright",
        "google",
        "importlib",
        "src.ports",
        "src.adapters",
        "src.application",
    }
)
_FORBIDDEN_CALLS: frozenset[str] = frozenset({"__import__", "eval", "exec", "open"})
_CURATION_DIR = Path(__file__).resolve().parent
_SRC_DIR = _CURATION_DIR.parent


@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero real network sockets are opened during hermetic tests."""

    def _forbid_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    # Patch socket constructor across the entire test session per test case.
    monkeypatch.setattr(socket, "socket", _forbid_socket)


def _iter_non_test_python_files(directory: Path) -> list[Path]:
    """Return sorted non-test `.py` files recursively under `directory`."""
    return sorted(path for path in directory.rglob("*.py") if not path.name.startswith("test_"))


def _count_logical_executable_lines(source_text: str) -> int:
    """Count executable Python lines excluding blank lines, comments, and docstrings."""
    tree = ast.parse(source_text)
    docstring_lines: set[int] = set()
    # Collect line ranges belonging to module/class/function docstrings.
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
                and first.end_lineno is not None
            ):
                docstring_lines.update(range(first.lineno, first.end_lineno + 1))

    exec_lines: set[int] = set()
    tokens = tokenize.generate_tokens(io.StringIO(source_text).readline)
    ignored = {
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
        tokenize.ENDMARKER,
        tokenize.ENCODING,
    }
    for tok in tokens:
        if tok.type not in ignored and tok.start[0] not in docstring_lines:
            exec_lines.add(tok.start[0])
    return len(exec_lines)


def _is_forbidden_module(module_name: str) -> bool:
    """Return True if `module_name` matches or nests beneath a forbidden prefix."""
    return any(
        module_name == bad or module_name.startswith(f"{bad}.") for bad in _FORBIDDEN_IMPORTS
    )


def test_purity_curation_has_zero_forbidden_imports_or_calls() -> None:
    """Verify every non-test module in `src/curation/` satisfies `deps = []` purity."""
    violations: list[str] = []
    for py_file in _iter_non_test_python_files(_CURATION_DIR):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _is_forbidden_module(alias.name):
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                # Relative imports climbing out of `src.curation` violate isolation.
                if node.level > 1:
                    violations.append(f"{py_file.name}: relative import level {node.level}")
                mod = node.module or ""
                if _is_forbidden_module(mod):
                    violations.append(f"{py_file.name}: from {mod} import ...")
                for alias in node.names:
                    dotted = f"{mod}.{alias.name}" if mod else alias.name
                    if _is_forbidden_module(dotted):
                        violations.append(f"{py_file.name}: from {mod} import {alias.name}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in _FORBIDDEN_CALLS
            ):
                violations.append(f"{py_file.name}: forbidden call {node.func.id}()")
    assert violations == []


def test_purity_non_test_modules_respect_350_logical_loc_cap() -> None:
    """Verify every non-test `.py` file under `src/` stays at or under 350 logical LOC."""
    for py_file in _iter_non_test_python_files(_SRC_DIR):
        count = _count_logical_executable_lines(py_file.read_text(encoding="utf-8"))
        assert count <= 350, f"{py_file.name} has {count} logical LOC (max 350)"


def test_models_exception_hierarchy_and_content_invariants() -> None:
    """Verify exception inheritance, 16 FSM states, and dataclass bounds."""
    from src.curation import exceptions as exc
    from src.curation.content_models import (
        BudgetUsageEntry,
        ContentState,
        SourceSpec,
        SourceTier,
    )

    for err_cls in (
        exc.UrlPolicyError,
        exc.PayloadTooLargeError,
        exc.ContentStateError,
        exc.LocaleError,
        exc.BudgetExceededError,
        exc.SchemaValidationError,
        exc.StorageError,
        exc.FetchError,
        exc.LlmError,
    ):
        assert issubclass(err_cls, exc.LucidiaError)

    assert len(ContentState) == 16
    # SourceSpec rejects unsafe crawl depths (> 2) and non-positive caps.
    with pytest.raises(ValueError, match="max_depth"):
        SourceSpec(
            source_id="android",
            seed_url="https://developer.android.com/ai-in-android",
            source_locale="en-US",
            primary_tier=SourceTier.TIER2_HTML,
            allowed_hosts=frozenset({"developer.android.com"}),
            path_prefixes=("/ai-in-android",),
            license_type="CC-BY-4.0",
            max_depth=3,
        )
    # BudgetUsageEntry rejects negative cost records.
    with pytest.raises(ValueError, match="estimated_usd"):
        BudgetUsageEntry(
            entry_id="e1",
            billing_month="2026-12",
            provider="gemini",
            operation="triage",
            estimated_usd=-0.01,
            recorded_at="2026-12-07T00:00:00Z",
        )
