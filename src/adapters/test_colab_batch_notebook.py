"""Hermetic CI contract tests for `notebooks/colab_studio_batch_runner.ipynb`.

Validates batch-notebook-specific operational invariants: 6-cell unattended
config, Drive-free SQLite/lock assertions, `diffusers`/`accelerate` & Ollama
model alignment, loopback FLUX worker startup without unread pipes, `studio-batch`
flag parity (including conditional `--max-briefs`/`--also-short`), traversal-safe
Drive mirroring, and AST-verified `try...finally` worker cleanup.
"""

from __future__ import annotations

import ast

import lucidia_tool
from src.adapters.test_colab_notebook import (
    _BATCH_NOTEBOOK_PATH,
    _code_cell_sources,
    _extract_lucidia_cli_calls,
    _load_notebook,
    _subparser_option_strings,
)
from src.studio.model_routing import NodeRole, get_model_routing_profile


# Verify Cell 1 config keys, CUDA check, and strict Drive-FUSE locality guards.
def test_batch_notebook_cell1_config_gpu_and_locality() -> None:
    """Cell 1 exposes the single config block, checks CUDA, and guards Drive FUSE paths."""
    cells = _code_cell_sources(_load_notebook(_BATCH_NOTEBOOK_PATH))
    assert len(cells) == 6
    cell1 = cells[0]
    required = (
        "DRIVE_PROJECT_ROOT",
        "GIT_REPO_URL",
        'GIT_REF = os.environ.get("LUCIDIA_GIT_REF", "main")',
        'BATCH_FORMAT = "auto"',
        'CONCURRENCY = "auto"',
        "MAX_BRIEFS",
        "ALSO_SHORT = False",
        'DEFAULT_LOCALE = "fr-FR"',
        'PALETTE = "editorial_light"',
        'STYLE = "REMOTION_MOTION"',
        "TTS_PROVIDER",
        "CHATTERBOX_CFG_WEIGHT = 0.40",
        "CHATTERBOX_EXAGGERATION = 0.40",
        "CHATTERBOX_ATEMPO = 0.92",
        "CHATTERBOX_VOICE_REF",
        'userdata.get("HF_TOKEN")',
        'userdata.get("HF_ACCESS_TOKEN")',
        "torch.cuda.is_available()",
        'LUCIDIA_GPU_LOCK_PATH = "/tmp/lucidia_gpu_vram.lock"',
        'WORK_DIR = Path("/content/lucidia_work")',
        "is_relative_to(DRIVE_FUSE_ROOT)",
    )
    for token in required:
        assert token in cell1, f"Cell 1 missing required token: {token!r}"


# Verify Cell 2 installs diffusers/accelerate, avoids bash -c/os.system, and aligns Ollama models.
def test_batch_notebook_cell2_bootstrap_and_ollama_alignment() -> None:
    """Cell 2 installs media/FLUX deps without `bash -c` and pulls profile-aligned Ollama models."""
    cells = _code_cell_sources(_load_notebook(_BATCH_NOTEBOOK_PATH))
    cell2 = cells[1]
    assert ".[studio,media,chatterbox]" in cell2
    assert ".[studio,media]" in cell2
    assert 'TTS_PROVIDER in {"chatterbox", "auto"}' in cell2
    assert '"--upgrade"' in cell2 and '"diffusers"' in cell2 and '"accelerate"' in cell2
    assert "127.0.0.1:11434" in cell2
    # AST-extract exact Ollama model tag literals pulled in Cell 2 (no substring false positives).
    cell2_tree = ast.parse(cell2)
    pulled_tags: set[str] = set()
    for node in ast.walk(cell2_tree):
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == "ollama_models_to_pull" for t in node.targets
            )
            and isinstance(node.value, ast.List)
        ):
            pulled_tags.update(
                elt.value
                for elt in node.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "extend"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "ollama_models_to_pull"
            and node.args
            and isinstance(node.args[0], ast.List)
        ):
            pulled_tags.update(
                elt.value
                for elt in node.args[0].elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            )
    # Collect exact Context B Ollama tags from hybrid_agy_v1 vision + local_ollama_gpu_v1 fallback.
    hybrid_vision = get_model_routing_profile("hybrid_agy_v1").resolve(
        NodeRole.VISION_CRITIC_GATE_B
    )
    fallback_prof = get_model_routing_profile("local_ollama_gpu_v1")
    studio_roles = (
        NodeRole.BLUEPRINT_ARCHITECT,
        NodeRole.LOCALE_TRANSLATOR,
        NodeRole.SCENE_CODER_INITIAL,
        NodeRole.SCENE_CODER_ESCALATION,
        NodeRole.VISION_CRITIC_GATE_B,
    )
    # Every Context B role tag used by --profile auto must be pulled explicitly.
    expected_tags = {hybrid_vision.model_name} | {
        fallback_prof.resolve(role).model_name for role in studio_roles
    }
    assert pulled_tags == expected_tags, f"Cell 2 pulled tags {pulled_tags} != {expected_tags}"
    # Forbid shell-out primitives across every code cell in the batch notebook.
    for idx, src in enumerate(cells, start=1):
        assert "os.system" not in src, f"Cell {idx} uses forbidden os.system"
        assert '"-c"' not in src, f"Cell {idx} uses forbidden shell -c invocation"


# Verify Cell 3 loopback FLUX worker lifecycle, no unread PIPE, and Cell 4 empty-queue stop.
def test_batch_notebook_cell3_worker_and_cell4_preflight() -> None:
    """Cell 3 boots loopback FLUX worker cleanly without PIPE; Cell 4 handles empty queues."""
    cells = _code_cell_sources(_load_notebook(_BATCH_NOTEBOOK_PATH))
    cell3, cell4 = cells[2], cells[3]
    assert "src.adapters.colab_media_worker_server" in cell3
    assert '"local_l4_v2"' in cell3 and '"local_t4_v2"' in cell3
    assert '"127.0.0.1"' in cell3 and '"8090"' in cell3
    assert "http://127.0.0.1:8090/health" in cell3
    assert "atexit.register(_stop_flux_worker)" in cell3
    assert "FLUX_WORKER_PROC.poll() is not None" in cell3
    # FLUX worker must log to file, never an unread subprocess.PIPE.
    assert "subprocess.PIPE" not in cell3
    assert "FLUX_WORKER_LOG_PATH" in cell3

    # Verify _stop_flux_worker calls terminate -> wait -> kill.
    cell3_tree = ast.parse(cell3)
    stop_fn = next(
        n
        for n in cell3_tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_stop_flux_worker"
    )
    called_attrs = {
        n.func.attr
        for n in ast.walk(stop_fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    assert {"terminate", "wait", "kill"} <= called_attrs

    assert "No pending briefs in approved_briefs/ — stopping cleanly" in cell4
    assert "_stop_flux_worker()" in cell4
    assert "DEFAULT_LOCALE" in cell4


# Verify Cell 5 studio-batch flags (including conditional flags) and Cell 6 cleanup/mirroring.
def test_batch_notebook_cell5_cli_and_cell6_mirror_cleanup() -> None:
    """Cell 5 runs studio-batch with verified flags; Cell 6 mirrors safely and cleans worker."""
    cells = _code_cell_sources(_load_notebook(_BATCH_NOTEBOOK_PATH))
    cell5, cell6 = cells[4], cells[5]
    tree5 = ast.parse(cell5)
    cli_calls = _extract_lucidia_cli_calls([tree5])
    assert len(cli_calls) == 1
    subcmd, base_flags = cli_calls[0]
    assert subcmd == "studio-batch"

    required_flags = {
        "--db",
        "--briefs-dir",
        "--format",
        "--concurrency",
        "--auto-approve-gate2",
        "--gpu-lock-path",
        "--output-dir",
        "--checkpoint-dir",
        "--drive-checkpoint-dir",
        "--profile",
        "--style",
        "--palette",
        "--keyframes",
        "--media-rag",
        "--remotion-gl",
        "--media-worker-profile",
        "--media-worker-url",
        "--tts-provider",
    }
    assert required_flags <= set(base_flags)

    # Also validate conditional flags appended via extend/append against build_parser().
    allowed = _subparser_option_strings(lucidia_tool.build_parser())["studio-batch"]
    all_flag_literals = {
        node.value
        for node in ast.walk(tree5)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("--")
    }
    assert {"--max-briefs", "--also-short"} <= all_flag_literals
    assert all_flag_literals <= allowed
    assert "BATCH_EXIT_CODE not in (0, 2)" in cell5
    for cb_env in (
        "LUCIDIA_TTS_PROVIDER",
        "LUCIDIA_CHATTERBOX_CFG_WEIGHT",
        "LUCIDIA_CHATTERBOX_EXAGGERATION",
        "LUCIDIA_CHATTERBOX_ATEMPO",
        "LUCIDIA_CHATTERBOX_VOICE_REF",
        "HF_TOKEN",
    ):
        assert cb_env in cell5, f"Cell 5 missing Chatterbox env var {cb_env!r}"
    assert "src_ref.is_symlink()" in cell5
    assert "dst_ref.is_symlink()" in cell5
    assert "25 * 1024 * 1024" in cell5

    # AST-verify Cell 6 wraps mirroring in try...finally that calls _stop_flux_worker().
    tree6 = ast.parse(cell6)
    try_nodes = [n for n in tree6.body if isinstance(n, ast.Try)]
    assert try_nodes, "Cell 6 must wrap output mirroring in a top-level try...finally block"
    finally_calls = {
        n.func.id
        for t in try_nodes
        for stmt in t.finalbody
        for n in ast.walk(stmt)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "_stop_flux_worker" in finally_calls

    for token in (
        "_safe_brief_slug",
        "is_relative_to",
        "batch_manifest.json",
        "concurrency_audit.json",
        "episode_manifest.json",
        ".srt",
        "overlap_speedup_ratio",
        "gpu_overlap_violations",
        "cuda out of memory",
    ):
        assert token in cell6, f"Cell 6 missing required mirroring/audit token: {token!r}"
