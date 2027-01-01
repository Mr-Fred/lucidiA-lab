"""Hermetic CI drift-guard tests for `notebooks/colab_gpu_studio_runbook.ipynb`.

Validates nbformat 4.x structure, Python 3.12 AST syntax, security invariants
(zero `shell=True`, zero secrets, zero `google.adk` AST imports, SQLite WAL
locality), exact CLI flags against `lucidia_tool.build_parser()`, SQLite schema
identifiers against `SCHEMA_SQL`, and mandatory Cell 5 preflight gate checks.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest

import lucidia_tool
from src.adapters.sqlite_schema import SCHEMA_SQL
from src.curation.content_models import ContentState, VideoFormat

_NOTEBOOK_PATH = (
    Path(__file__).resolve().parents[2] / "notebooks" / "colab_gpu_studio_runbook.ipynb"
)
_BATCH_NOTEBOOK_PATH = (
    Path(__file__).resolve().parents[2] / "notebooks" / "colab_studio_batch_runner.ipynb"
)
# Subcommands invoked by each notebook that must match `lucidia_tool.build_parser()`.
_EXPECTED_SUBCOMMANDS: frozenset[str] = frozenset(
    {"discover", "triage", "approve", "studio-draft", "studio-resume", "studio-smoke"}
)
_BATCH_EXPECTED_SUBCOMMANDS: frozenset[str] = frozenset({"studio-batch"})
# Secret literal prefixes forbidden inside tracked notebook source cells.
_SECRET_LITERAL_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_-]{10,}|ghp_[0-9A-Za-z]{10,}|github_pat_|hf_[0-9A-Za-z]{10,}"
    r"|ya29\.[0-9A-Za-z._-]{10,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{12,})"
)


# Load and parse the Colab notebook JSON from disk once per helper call.
def _load_notebook(path: Path = _NOTEBOOK_PATH) -> dict[str, Any]:
    """Load a tracked Colab notebook JSON payload from `path`.

    Args:
        path: Path to the `.ipynb` file (defaults to interactive runbook).

    Returns:
        Parsed notebook mapping.
    """
    return dict(json.loads(path.read_text(encoding="utf-8")))


# Extract normalized source text strings for all code cells in notebook order.
def _code_cell_sources(notebook: MappingLike) -> list[str]:
    """Return joined source strings for every code cell in `notebook`.

    Args:
        notebook: Parsed `.ipynb` JSON mapping.

    Returns:
        Ordered list of Python code cell strings.
    """
    cells: list[dict[str, Any]] = notebook["cells"]
    return ["".join(cell["source"]) for cell in cells if cell.get("cell_type") == "code"]


type MappingLike = dict[str, Any]


# Extract Markdown source text strings for all Markdown cells in notebook order.
def _markdown_cell_sources(notebook: MappingLike) -> list[str]:
    """Return joined source strings for every Markdown cell in `notebook`.

    Args:
        notebook: Parsed `.ipynb` JSON mapping.

    Returns:
        Ordered list of Markdown cell strings.
    """
    cells: list[dict[str, Any]] = notebook["cells"]
    return ["".join(cell["source"]) for cell in cells if cell.get("cell_type") == "markdown"]


# Resolve static string constants and `+` string concatenations inside AST calls.
def _eval_str_expr(expr: ast.expr) -> str | None:
    """Evaluate a pure string constant or `+` concatenation AST expression.

    Args:
        expr: AST expression node passed to a dynamic import call.

    Returns:
        Evaluated Python `str` if statically resolvable, else `None`.
    """
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left, right = _eval_str_expr(expr.left), _eval_str_expr(expr.right)
        if left is not None and right is not None:
            return left + right
    return None


# Return the callee name when an `ast.Call` invokes dynamic module loading.
def _dynamic_import_callee(func: ast.expr) -> str | None:
    """Identify dynamic import call targets (`import_module`, `__import__`).

    Args:
        func: Function expression node from an `ast.Call`.

    Returns:
        Normalized callee name if this is a dynamic import call, else `None`.
    """
    if isinstance(func, ast.Name) and func.id in {"import_module", "__import__"}:
        return func.id
    if isinstance(func, ast.Attribute) and func.attr in {"import_module", "__import__"}:
        return func.attr
    return None


# Extract valid `--long-flag` names accepted by each `lucidia_tool.py` subparser.
def _subparser_option_strings(parser: argparse.ArgumentParser) -> dict[str, set[str]]:
    """Collect allowed CLI option flags keyed by subcommand name.

    Args:
        parser: Root parser built by `lucidia_tool.build_parser()`.

    Returns:
        Mapping from subcommand name to accepted `--flag` option strings.
    """
    flags_by_cmd: dict[str, set[str]] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for cmd_name, subparser in action.choices.items():
                flags_by_cmd[cmd_name] = {
                    opt
                    for sub_act in subparser._actions
                    for opt in sub_act.option_strings
                    if opt.startswith("--")
                }
    return flags_by_cmd


# Extract static `lucidia_tool.py` CLI invocations from Python AST list literals.
def _extract_lucidia_cli_calls(trees: list[ast.AST]) -> list[tuple[str, list[str]]]:
    """Extract `(subcommand, flags)` pairs from static `lucidia_tool.py` argv lists.

    Args:
        trees: Parsed Python ASTs from every notebook code cell.

    Returns:
        List of `(subcommand, long_flags)` tuples found in `ast.List` nodes.
    """
    calls: list[tuple[str, list[str]]] = []
    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.List):
                continue
            # Flatten string constants cleanly in element order for CLI inspection.
            str_elems = [
                elt.value
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            if "lucidia_tool.py" not in str_elems:
                continue
            tool_idx = str_elems.index("lucidia_tool.py")
            rest = str_elems[tool_idx + 1 :]
            if not rest:
                continue
            subcommand = rest[0]
            flags = [tok for tok in rest[1:] if tok.startswith("--")]
            calls.append((subcommand, flags))
    return calls


# Extract SQLite table and column names declared in `SCHEMA_SQL` via SQL tokens.
def _schema_identifiers(schema_sql: str) -> set[str]:
    """Collect declared table and column identifiers from `SCHEMA_SQL`.

    Args:
        schema_sql: Canonical SQLite DDL string from `src.adapters.sqlite_schema`.

    Returns:
        Lowercased set of SQL identifiers present in the DDL schema.
    """
    return {tok.lower() for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", schema_sql)}


# Validate nbformat structure, AST syntax, and security/quarantine guardrails.
@pytest.mark.parametrize(
    ("notebook_path", "expected_code_cells"),
    [
        pytest.param(_NOTEBOOK_PATH, 11, id="interactive-runbook"),
        pytest.param(_BATCH_NOTEBOOK_PATH, 6, id="unattended-batch"),
    ],
)
def test_colab_notebook_nbformat_ast_and_security_invariants(
    notebook_path: Path, expected_code_cells: int
) -> None:
    """Verify nbformat 4.x structure, valid Python 3.12 AST, and security invariants.

    Asserts clean GPU metadata, expected code cell count, zero `shell=True`, zero hardcoded
    credentials, zero `google.adk` / mutating `src.curation` imports, and zero direct
    `/content/drive` SQLite `--db` or `LUCIDIA_GPU_LOCK_PATH` paths.
    """
    notebook = _load_notebook(notebook_path)
    assert notebook["nbformat"] == 4
    assert int(notebook["nbformat_minor"]) >= 5
    metadata = notebook["metadata"]
    assert metadata.get("accelerator") == "GPU"
    assert metadata["kernelspec"]["name"] == "python3"

    code_cells = _code_cell_sources(notebook)
    assert len(code_cells) == expected_code_cells
    md_text = "\n".join(_markdown_cell_sources(notebook))
    for num in range(1, expected_code_cells + 1):
        assert f"## Cell {num} —" in md_text, f"Missing Markdown section header for Cell {num}"

    forbidden_prefixes = ("src.curation", "google." + "adk")
    for idx, src in enumerate(code_cells, start=1):
        # Ensure pure Python cells (no IPython `!` shell bangs or `%` line magics).
        for line in src.splitlines():
            stripped = line.lstrip()
            assert not stripped.startswith(("!", "%")), f"Cell {idx} uses shell/magic: {stripped}"

        assert not _SECRET_LITERAL_RE.search(src), f"Cell {idx} contains potential secret literal"
        tree = ast.parse(src, filename=f"colab_cell_{idx}.py")

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "shell":
                        assert isinstance(kw.value, ast.Constant) and kw.value.value is False, (
                            f"Cell {idx} sets shell!=False"
                        )
                # Reject dynamic host-kernel imports of ADK or Context-A curation modules.
                if _dynamic_import_callee(node.func) is not None and node.args:
                    mod_arg = _eval_str_expr(node.args[0])
                    if mod_arg is not None:
                        assert not mod_arg.startswith(forbidden_prefixes), (
                            f"Cell {idx} dynamically imports forbidden module: {mod_arg}"
                        )
            # Enforce ADK and Context-A quarantine via AST imports cleanly.
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"Cell {idx} directly imports forbidden module: {alias.name}"
                    )
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"Cell {idx} imports from forbidden module: {node.module}"
                )

        # Ensure SQLite WAL DB and flock lock flags never point at Google Drive FUSE mounts.
        if "--db" in src:
            assert (
                "/content/drive" not in src or "DB_PATH" in src or "/content/lucidia_work" in src
            ), f"Cell {idx} may pass Google Drive path to --db"
            if notebook_path == _NOTEBOOK_PATH:
                assert 'DB_PATH = DATA_DIR / "lucidia.db"' in code_cells[0]
            else:
                assert 'LOCAL_DB_PATH = WORK_DIR / "lucidia_batch.db"' in code_cells[0]
                assert "/content/drive" not in (
                    src.split("--db", 1)[1].splitlines()[1]
                    if len(src.split("--db", 1)[1].splitlines()) > 1
                    else ""
                )
        if "--session-db" in src:
            assert "/content/drive" not in src or "ADK_SESSION_DB" in src, (
                f"Cell {idx} may pass Google Drive path to --session-db"
            )
            assert 'ADK_SESSION_DB = DATA_DIR / "adk_sessions.db"' in code_cells[0]
        if "LUCIDIA_GPU_LOCK_PATH" in src:
            assert 'LUCIDIA_GPU_LOCK_PATH = "/content/drive' not in src
        for legacy in ("studio-render", "--checkpoint-out", "CHECKPOINT_PATH"):
            assert legacy not in src, f"Cell {idx} still references legacy {legacy!r}"
        assert "kok" + "oro" not in src.lower(), f"Cell {idx} still references legacy TTS"


# Validate every CLI subcommand and flag used in notebook cells against `lucidia_tool`.
@pytest.mark.parametrize(
    ("notebook_path", "expected_subcommands"),
    [
        pytest.param(_NOTEBOOK_PATH, _EXPECTED_SUBCOMMANDS, id="interactive-runbook"),
        pytest.param(_BATCH_NOTEBOOK_PATH, _BATCH_EXPECTED_SUBCOMMANDS, id="unattended-batch"),
    ],
)
def test_colab_notebook_cli_flags_match_lucidia_tool_parser(
    notebook_path: Path, expected_subcommands: frozenset[str]
) -> None:
    """Assert every `lucidia_tool.py` subcommand and `--flag` exists on `build_parser()`.

    Prevents CLI drift when `lucidia_tool.py` flags or subcommands evolve.
    """
    notebook = _load_notebook(notebook_path)
    code_cells = _code_cell_sources(notebook)
    trees: list[ast.AST] = [ast.parse(src) for src in code_cells]
    cli_calls = _extract_lucidia_cli_calls(trees)
    assert cli_calls, "Expected lucidia_tool.py CLI invocations inside Colab notebook."

    allowed_by_cmd = _subparser_option_strings(lucidia_tool.build_parser())
    seen_commands: set[str] = set()
    for subcommand, flags in cli_calls:
        assert subcommand in allowed_by_cmd, f"Unknown lucidia_tool subcommand: {subcommand!r}"
        seen_commands.add(subcommand)
        allowed = allowed_by_cmd[subcommand]
        for flag in flags:
            assert flag in allowed, (
                f"Flag {flag!r} not valid for {subcommand!r}; allowed={sorted(allowed)}"
            )

    assert expected_subcommands.issubset(seen_commands), (
        f"Missing expected CLI subcommands: {sorted(expected_subcommands - seen_commands)}"
    )


# Validate SQLite identifiers, format enums, and Cell 5 fail-closed preflight gate checks.
def test_colab_notebook_sql_identifiers_and_preflight_gate() -> None:
    """Verify SQLite table/column names, enums, and Cell 5 preflight verification gate.

    Ensures notebook SQL queries stay synced with `SCHEMA_SQL` and that Cell 5 validates
    required binaries, Noto Sans font, models, and `--dry-run-studio` CLI roundtrip.
    """
    notebook = _load_notebook()
    code_cells = _code_cell_sources(notebook)
    full_source = "\n".join(code_cells)
    schema_ids = _schema_identifiers(SCHEMA_SQL)

    required_sql_ids = (
        "CONTENT_ITEMS",
        "API_BUDGET_LEDGER",
        "lifecycle_state",
        "item_id",
        "title",
        "updated_at",
        "provider",
        "estimated_usd",
        "input_tokens",
        "output_tokens",
        "tts_chars",
    )
    for ident in required_sql_ids:
        assert ident in full_source, f"Expected SQL identifier {ident!r} referenced in notebook"
        assert ident.lower() in schema_ids, f"Identifier {ident!r} missing from SCHEMA_SQL"

    # Check exact Context A state and video format literals referenced in Cell 6.
    assert ContentState.TRIAGED_CANDIDATE.value in full_source
    assert VideoFormat.DUAL_FUNNEL.value in full_source

    # Cell 5 (index 4 among code cells) is the mandatory fail-closed preflight gate.
    gate_cell = code_cells[4]
    assert "timeout=360" in gate_cell, "Cell 5 _ollama_chat warmup must allow >= 360s on L4"
    assert "sys.path.insert" not in gate_cell, "Cell 5 must verify briefs via VENV_PY subprocess"
    required_gate_tokens = (
        "ffmpeg",
        "ffprobe",
        "manim",
        "piper",
        "espeak-ng",
        "chatterbox",
        "safetensors",
        "huggingface_hub",
        "latex",
        "dvisvgm",
        "Noto Sans",
        "REQUIRED_OLLAMA_MODELS",
        "ACTIVE_VISION_MODEL",
        '"think": False',
        '"num_predict": 64',
        "_has_chat_content",
        "urllib.error.HTTPError",
        "/api/generate",
        '"keep_alive": 0',
        "ACTIVE_PROFILE",
        "--dry-run-studio",
        "studio-resume",
        "studio-smoke",
        "STUDIO_SMOKE_OK",
        "raise RuntimeError",
    )
    for token in required_gate_tokens:
        assert token in gate_cell, f"Cell 5 preflight gate missing required check: {token!r}"
    assert "local_ollama_gpu_v1" not in gate_cell, (
        "Cell 5 must use ACTIVE_PROFILE, not hardcoded local_ollama_gpu_v1"
    )
    # Verify Cell 1 supports pre-PR fork/branch checkout, profile, and Track 2 delivery switches.
    assert all(
        tok in code_cells[0]
        for tok in (
            "REPO_URL",
            "GIT_REF",
            "LIVE_PREFLIGHT_SMOKE",
            "STUDIO_PROFILE",
            "LUCIDIA_STUDIO_PROFILE",
            "STUDIO_ASPECT",
            "STUDIO_BGM_PATH",
            "STUDIO_BURN_CAPTIONS",
            "STUDIO_ENCODING_PROFILE",
            '"auto"',
        )
    )
    assert "FETCH_HEAD" in code_cells[1] and ".venv" in code_cells[1]

    # Cell 6 (index 5 among code cells) handles nested Drive lookup + .venv brief verification.
    brief_cell = code_cells[5]
    assert 'rglob("brief-item-22a8a23a1477a196.json")' in brief_cell
    assert "ACTIVE_TRIAGE_MODEL" in brief_cell, "Cell 6 triage must wire ACTIVE_TRIAGE_MODEL"
    assert "sys.path.insert" not in brief_cell, "Cell 6 must verify briefs via VENV_PY subprocess"

    # Cells 7 & 9 wire ACTIVE_PROFILE and Track 2 delivery flags with zero legacy literals.
    for cell_num, cell_src in ((7, code_cells[6]), (9, code_cells[8])):
        assert "ACTIVE_PROFILE" in cell_src, f"Cell {cell_num} must pass ACTIVE_PROFILE"
        assert "--encoding-profile" in cell_src, f"Cell {cell_num} must pass --encoding-profile"
        assert "STUDIO_BGM_PATH" in cell_src, f"Cell {cell_num} must wire STUDIO_BGM_PATH"
        assert "STUDIO_BURN_CAPTIONS" in cell_src, f"Cell {cell_num} must wire STUDIO_BURN_CAPTIONS"
        assert "local_ollama_gpu_v1" not in cell_src, (
            f"Cell {cell_num} must not hardcode local_ollama_gpu_v1"
        )
    assert "--aspect" in code_cells[6], "Cell 7 must pass --aspect"

    # Cell 2 (index 1) pins Python 3.12 venv packages, Chatterbox/espeak-ng, and pkg cleanup.
    setup_cell = code_cells[1]
    assert "--configure" in setup_cell
    assert "python3.12-dev" in setup_cell
    assert "python3.12-venv" in setup_cell
    assert 'shutil.which("python3.12") or sys.executable' in setup_cell
    assert "espeak-ng" in setup_cell
    assert ".[dev,studio,media,chatterbox]" in setup_cell
    assert '"--upgrade", "diffusers", "accelerate"' in setup_cell
    assert "spacy-curated-transformers" in setup_cell
    assert "HF_ACCESS_TOKEN" in code_cells[2]
    assert "TTS_STUDIO_ENV" in code_cells[2] and "TTS_STUDIO_ENV" in code_cells[8]
    assert "curated-transformers" in setup_cell

    # Cell 4 (index 3) configures 3-tier VRAM auto-selection and legacy T4 fallback aliases.
    ollama_cell = code_cells[3]
    assert "OLLAMA_CONTEXT_LENGTH" in ollama_cell
    required_profile_tokens = (
        "local_a100_v2",
        "local_l4_v2",
        "local_t4_v2",
        "local_ollama_gpu_v1",
        "qwen3.8:27b",
        "gemma4:31b",
        "gemma4:26b",
        "qwen3-coder:30b",
        "qwen3-vl:8b-instruct",
        "gemma4:12b",
        "vram_mib >= 35000",
        "vram_mib >= 20000",
        'ACTIVE_PROFILE == "local_ollama_gpu_v1" and vram_mib < 20000',
        "gemma4:e4b",
        "num_ctx",
    )
    for token in required_profile_tokens:
        assert token in ollama_cell, f"Cell 4 missing required profile token: {token!r}"

    # Verify Cell 4 PROFILE_OLLAMA_MODELS and PROFILE_CONTEXT_LENGTH stay synced with routing.
    from src.studio.model_routing import context_length_for_profile, list_profile_ollama_models

    cell4_tree = ast.parse(ollama_cell, filename="colab_cell_4.py")
    profile_models_node = next(
        node.value
        for node in cell4_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "PROFILE_OLLAMA_MODELS" for t in node.targets)
    )
    profile_models_map = ast.literal_eval(profile_models_node)
    for pid in ("local_a100_v2", "local_l4_v2", "local_t4_v2"):
        assert profile_models_map[pid] == list_profile_ollama_models(pid), (
            f"Colab Cell 4 models drift for {pid}"
        )

    profile_ctx_node = next(
        node.value
        for node in cell4_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "PROFILE_CONTEXT_LENGTH" for t in node.targets)
    )
    profile_ctx_map = ast.literal_eval(profile_ctx_node)
    assert profile_ctx_map == {
        pid: context_length_for_profile(pid)
        for pid in ("local_a100_v2", "local_l4_v2", "local_t4_v2", "local_ollama_gpu_v1")
    }
    assert "str(PROFILE_CONTEXT_LENGTH[ACTIVE_PROFILE])" in ollama_cell
    assert '"OLLAMA_CONTEXT_LENGTH": "16384"' not in ollama_cell
    assert ollama_cell.index("ACTIVE_PROFILE =") < ollama_cell.index('"serve"')

    # Cell 11 (index 10) performs WAL-safe .backup() on both lucidia.db and ADK_SESSION_DB.
    backup_cell = code_cells[10]
    assert "ADK_SESSION_DB" in backup_cell and ".backup(" in backup_cell

    # Cell 10 (index 9) passes video path positionally so IPython.display.Video avoids TypeError.
    playback_cell = code_cells[9]
    assert "Video(str(video), embed=True)" in playback_cell
    assert "MAX_INLINE_EMBED_BYTES" in playback_cell
    assert "Video(filename=" not in playback_cell
