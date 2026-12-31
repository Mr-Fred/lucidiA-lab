"""Hermetic tests for Desktop Context A nightly ops runner (`scripts/context_a_nightly.py`).

Covers stage ordering (`discover -> triage -> digest`), `lucidia_tool.build_parser()`
flag parity, `shell=False` AST enforcement, non-blocking `fcntl.flock` overlap
guards, local-disk FUSE/Drive rejection, secret scrubbing, and atomic Drive inbox sync.
"""

from __future__ import annotations

import argparse
import ast
import fcntl
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import lucidia_tool
from scripts import context_a_nightly as nightly

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "context_a_nightly.py"


# Extract valid `--long-flag` names accepted by each `lucidia_tool.py` subparser.
def _allowed_flags_by_subcommand() -> dict[str, set[str]]:
    """Return allowed `--flag` strings keyed by `lucidia_tool.py` subcommand."""
    parser = lucidia_tool.build_parser()
    out: dict[str, set[str]] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                out[name] = {
                    opt
                    for sub_act in sub._actions
                    for opt in sub_act.option_strings
                    if opt.startswith("--")
                }
    return out


# Verify exact discover -> triage -> digest order, CLI flag parity, and atomic inbox mirror.
def test_nightly_stage_order_cli_parity_and_atomic_drive_mirror(tmp_path: Path) -> None:
    """Stubbed runner executes discover -> triage -> digest and mirrors inbox atomically."""
    drive_root = tmp_path / "drive"
    drive_root.mkdir()
    db_path = tmp_path / "local" / "lucidia.db"
    lock_path = tmp_path / "nightly.lock"
    calls: list[list[str]] = []

    def _fake_runner(
        argv: Sequence[str], _cwd: Path, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        calls.append(cmd)
        if "digest" in cmd:
            out_idx = cmd.index("--out") + 1
            out_file = Path(cmd[out_idx])
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text("# HITL Gate 1 — Triage Digest\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    rc = nightly.run_nightly(
        [
            "--db",
            str(db_path),
            "--drive-root",
            str(drive_root),
            "--sources",
            "hf_blog",
            "--llm-backend",
            "auto",
            "--digest-limit",
            "25",
            "--dry-run-llm",
            "--lock-path",
            str(lock_path),
        ],
        runner=_fake_runner,
    )
    assert rc == 0
    assert [c[2] for c in calls] == ["discover", "triage", "digest"]
    assert "--dry-run-llm" in calls[1]

    # Validate every emitted CLI flag directly against lucidia_tool.build_parser().
    allowed = _allowed_flags_by_subcommand()
    for cmd in calls:
        subcmd = cmd[2]
        assert subcmd in allowed
        for tok in cmd[3:]:
            if tok.startswith("--"):
                assert tok in allowed[subcmd]

    # Verify atomic Drive inbox mirror, UTC dated archive, and nightly_status.json payload.
    inbox_digest = drive_root / "inbox" / "gate1_digest.md"
    assert inbox_digest.read_text(encoding="utf-8") == "# HITL Gate 1 — Triage Digest\n"
    today_utc = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    archive_digest = drive_root / "inbox" / "archive" / f"gate1_digest_{today_utc}.md"
    assert archive_digest.read_text(encoding="utf-8") == "# HITL Gate 1 — Triage Digest\n"

    status: dict[str, Any] = json.loads(
        (drive_root / "inbox" / "nightly_status.json").read_text(encoding="utf-8")
    )
    assert status["status"] == "OK"
    assert status["discover_exit"] == 0
    assert status["triage_exit"] == 0
    assert status["digest_exit"] == 0
    assert status["digest_path"] == str(inbox_digest)
    assert isinstance(status["wall_seconds"], float)


# Verify overlap lock exits cleanly (0) without invoking discover or touching status JSON.
def test_nightly_overlap_lock_skips_when_already_held(tmp_path: Path) -> None:
    """Holding the nightly lock file makes a second invocation exit 0 without running stages."""
    drive_root = tmp_path / "drive"
    drive_root.mkdir()
    lock_path = tmp_path / "lucidia_context_a_nightly.lock"
    calls: list[list[str]] = []

    def _never_called(
        argv: Sequence[str], _cwd: Path, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = nightly.run_nightly(
            [
                "--db",
                str(tmp_path / "lucidia.db"),
                "--drive-root",
                str(drive_root),
                "--lock-path",
                str(lock_path),
            ],
            runner=_never_called,
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert rc == 0
    assert calls == []
    # Lock file must not be unlinked and inbox status must not be clobbered.
    assert lock_path.exists()
    assert not (drive_root / "inbox" / "nightly_status.json").exists()


# Verify non-zero triage failure stops before digest, scrubs secrets, and writes FAILED status.
def test_nightly_triage_failure_stops_before_digest_and_scrubs_secrets(tmp_path: Path) -> None:
    """Failed triage halts before digest, scrubs tokens, writes FAILED status, and exits 1."""
    drive_root = tmp_path / "drive"
    drive_root.mkdir()
    calls: list[str] = []

    def _fail_triage(
        argv: Sequence[str], _cwd: Path, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        stage = argv[2]
        calls.append(stage)
        if stage == "triage":
            leaked = (
                "Auth error AIzaSyD1234567890abcd hf_1234567890abcdef "
                "Bearer secretToken987654 https://user:topsecret@api.example/v1 "
                "GEMINI_API_KEY=supersecretkey123 sk-proj-abcdef12345678901234"
            )
            return subprocess.CompletedProcess(list(argv), 1, "", leaked)
        return subprocess.CompletedProcess(list(argv), 0, "ok", "")

    rc = nightly.run_nightly(
        [
            "--db",
            str(tmp_path / "lucidia.db"),
            "--drive-root",
            str(drive_root),
            "--lock-path",
            str(tmp_path / "nightly.lock"),
        ],
        runner=_fail_triage,
    )
    assert rc == 1
    assert calls == ["discover", "triage"]

    status = json.loads((drive_root / "inbox" / "nightly_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "FAILED"
    assert status["failed_stage"] == "triage"
    assert status["discover_exit"] == 0
    assert status["triage_exit"] == 1
    assert status["digest_exit"] is None
    err = status["error_summary"]
    for secret in (
        "AIzaSyD1234567890abcd",
        "hf_1234567890abcdef",
        "secretToken987654",
        "topsecret",
        "supersecretkey123",
        "sk-proj-abcdef12345678901234",
    ):
        assert secret not in err
    assert "[REDACTED]" in err


# Verify local-disk guards, symlink refusal, unmounted drive check, and shell=False AST.
def test_nightly_security_guards_and_shell_false_ast(tmp_path: Path) -> None:
    """Reject Drive DB/lock paths, unmounted Drive, negative queue, symlinks, and shell=True."""
    drive_root = tmp_path / "drive"
    drive_root.mkdir()

    # Reject --db under /content/drive, Desktop CloudStorage, or inside --drive-root.
    assert (
        nightly.run_nightly(
            ["--db", "/content/drive/MyDrive/lucidia.db", "--lock-path", str(tmp_path / "a.lock")]
        )
        == 1
    )
    assert (
        nightly.run_nightly(
            [
                "--db",
                "/Users/alice/Library/CloudStorage/GoogleDrive-x/lucidia.db",
                "--lock-path",
                str(tmp_path / "b.lock"),
            ]
        )
        == 1
    )
    assert (
        nightly.run_nightly(
            [
                "--db",
                str(drive_root / "lucidia.db"),
                "--drive-root",
                str(drive_root),
                "--lock-path",
                str(tmp_path / "c.lock"),
            ]
        )
        == 1
    )
    # Reject unmounted/missing --drive-root and negative --target-queue-size.
    assert nightly.run_nightly(["--drive-root", str(tmp_path / "missing_drive")]) == 1
    assert nightly.run_nightly(["--target-queue-size", "-1"]) == 1

    # Reject symlink destination in atomic_write_safe.
    target = tmp_path / "real.txt"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        nightly.atomic_write_safe(link, "overwrite")
    assert target.read_text(encoding="utf-8") == "keep"

    # Verify scripts/context_a_nightly.py never sets shell=True in AST.
    tree = ast.parse(_SCRIPT_PATH.read_text(encoding="utf-8"), filename=str(_SCRIPT_PATH))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell":
                    assert isinstance(kw.value, ast.Constant) and kw.value.value is False


# Verify default stage runner kills timed-out subprocess cleanly with returncode 124.
def test_default_stage_runner_enforces_timeout(tmp_path: Path) -> None:
    """Timed-out stage subprocess is killed via process group and returns exit 124."""
    res = nightly._default_stage_runner(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        tmp_path,
        0.15,
    )
    assert res.returncode == 124
    assert "timed out" in res.stderr.lower()
