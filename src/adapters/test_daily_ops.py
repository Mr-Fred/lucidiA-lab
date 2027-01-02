"""Hermetic tests for Desktop Context A nightly ops runner (`scripts/context_a_nightly.py`).

Covers stage ordering (`discover -> triage -> digest`), `lucidia_tool.build_parser()`
flag parity, `shell=False` AST enforcement, non-blocking cross-platform OS overlap
guards, local-disk FUSE/Drive rejection, secret scrubbing, and atomic Drive inbox sync.
"""

from __future__ import annotations

import argparse
import ast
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
from src.adapters._os_compat import open_regular_fd, try_lock_file_nb, unlock_file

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

    # Capture exact argv vectors and emit a synthetic digest when digest runs.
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

    # Hold an exclusive OS lock from this test process before invoking run_nightly.
    db_path = tmp_path / "lucidia.db"
    fd = open_regular_fd(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert try_lock_file_nb(fd) is True
        rc = nightly.run_nightly(
            [
                "--db",
                str(db_path),
                "--drive-root",
                str(drive_root),
                "--lock-path",
                str(lock_path),
            ],
            runner=_never_called,
        )
    finally:
        unlock_file(fd)
        os.close(fd)

    assert rc == 0
    assert calls == []
    # Lock file must not be unlinked and neither Drive nor local status may be written.
    assert lock_path.exists()
    assert not (drive_root / "inbox" / "nightly_status.json").exists()
    assert not (db_path.parent / "digests" / "nightly_status.json").exists()


# Verify non-zero triage failure stops before digest, scrubs secrets, and writes FAILED status.
def test_nightly_triage_failure_stops_before_digest_and_scrubs_secrets(tmp_path: Path) -> None:
    """Failed triage halts before digest, scrubs tokens, writes FAILED status, and exits 1."""
    drive_root = tmp_path / "drive"
    drive_root.mkdir()
    calls: list[str] = []

    # Inject multiple secret token patterns into failing triage stderr.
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
    # Confirm failed stage telemetry and complete redaction of secret strings.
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

    # Reject symlink --lock-path and --db without truncating or overwriting target files.
    victim_lock = tmp_path / "victim_lock.json"
    victim_lock.write_text('{"important":"keep_me"}\n', encoding="utf-8")
    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(victim_lock)
    with pytest.raises(ValueError, match="symlink"), nightly.nightly_lock(sym_lock):
        pass
    assert victim_lock.read_text(encoding="utf-8") == '{"important":"keep_me"}\n'
    assert nightly.run_nightly(["--db", str(tmp_path / "ok.db"), "--lock-path", str(sym_lock)]) == 1
    assert victim_lock.read_text(encoding="utf-8") == '{"important":"keep_me"}\n'

    victim_db = tmp_path / "victim.db"
    victim_db.write_text("db-bytes", encoding="utf-8")
    sym_db = tmp_path / "sym.db"
    sym_db.symlink_to(victim_db)
    assert nightly.run_nightly(["--db", str(sym_db), "--lock-path", str(tmp_path / "ok.lock")]) == 1
    assert victim_db.read_text(encoding="utf-8") == "db-bytes"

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


# Build a SHA-256-verified SynthesisBrief fixture for nightly queue tests.
def _make_verified_brief(brief_id: str, *, locales: tuple[str, ...] = ("fr-FR",)) -> Any:
    """Create a real `SynthesisBrief` with valid canonical `brief_sha256`."""
    from src.curation.content_models import ContentItem, ContentState, VideoFormat
    from src.curation.synthesis_brief import build_synthesis_brief
    from src.curation.triage_scoring import TriageEvaluation, TriageScores

    # Build a Gate-1-approved ContentItem with valid CC-BY attribution.
    item = ContentItem(
        item_id=f"item-{brief_id}",
        source_id="src-daily",
        canonical_url=f"https://example.org/{brief_id}",
        source_locale="en-US",
        title=f"Topic {brief_id}",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="a" * 64,
        simhash_64="0" * 16,
        attribution_text="Example Org (CC-BY-4.0)",
        discovered_at="2026-12-31T00:00:00Z",
        updated_at="2026-12-31T00:00:00Z",
    )
    # Pair with a valid Stage-1 TriageEvaluation matching the item.
    ev = TriageEvaluation(
        eval_id=f"eval-{brief_id}",
        item_id=item.item_id,
        revision_id=f"rev-{brief_id}",
        audience_profile_id="francophone_africa_v1",
        scores=TriageScores(
            conceptual_depth=85,
            visual_explainability=85,
            learner_relevance=85,
            language_gap=85,
            hook_strength=85,
        ),
        weighted_score=85.0,
        recommended_format=VideoFormat.DUAL_FUNNEL,
        next_state=ContentState.APPROVED_FOR_SYNTHESIS,
        learner_angles_by_locale={"fr-FR": f"Angle {brief_id}"},
        rationale="Evergreen visual explainer.",
        model_name="agy-flash",
        evaluated_at="2026-12-31T00:00:00Z",
    )
    return build_synthesis_brief(
        brief_id=brief_id,
        primary_item=item,
        evaluation=ev,
        clustered_items=(),
        target_locales=locales,
        target_format=VideoFormat.DUAL_FUNNEL,
        merged_source_markdown=f"Technical explainer notes for {brief_id}.",
        preserved_tech_terms=("KV-Cache",),
    )


# Persist a strict BatchManifest JSON under <drive_root>/batch_checkpoints/.
def _write_manifest(
    drive_root: Path,
    jobs: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> None:
    """Write a schema-valid `batch_manifest.json` fixture to `drive_root`."""
    ckpt = drive_root / "batch_checkpoints"
    ckpt.mkdir(parents=True, exist_ok=True)
    # Match strict BatchManifest schema_version 1.0 counts and job records.
    payload = {
        "schema_version": "1.0",
        "format_mode": "auto",
        "concurrency_mode": "auto",
        "max_workers": 2,
        "auto_approve_gate2": True,
        "dry_run": dry_run,
        "total_jobs": len(jobs),
        "approved_count": sum(1 for j in jobs if j["status"] == "APPROVED"),
        "awaiting_gate2_count": sum(1 for j in jobs if j["status"] == "AWAITING_GATE2"),
        "failed_count": sum(1 for j in jobs if j["status"] == "FAILED"),
        "pending_count": sum(1 for j in jobs if j["status"] == "PENDING"),
        "skipped_resumed": 0,
        "updated_at_utc": "2026-12-31T01:00:00Z",
        "jobs": jobs,
    }
    (ckpt / "batch_manifest.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


# Verify --archive-completed moves APPROVED + matching SHA briefs and rejects unsafe cases.
def test_archive_completed_briefs_sha_status_and_dry_run_guards(tmp_path: Path) -> None:
    """Only non-dry-run fully APPROVED briefs with matching SHA move to completed/."""
    drive_root = tmp_path / "drive"
    approved_dir = drive_root / "approved_briefs"
    approved_dir.mkdir(parents=True)

    # Create four distinct briefs covering ok, failed, mismatched-SHA, and partial cases.
    b_ok = _make_verified_brief("brief-ok")
    b_fail = _make_verified_brief("brief-fail")
    b_sha = _make_verified_brief("brief-sha")
    b_partial = _make_verified_brief("brief-partial")
    for name, b in (
        ("01_brief-ok.json", b_ok),
        ("brief-fail.json", b_fail),
        ("brief-sha.json", b_sha),
        ("brief-partial.json", b_partial),
    ):
        (approved_dir / name).write_text(b.model_dump_json(indent=2), encoding="utf-8")

    jobs = [
        {
            "job_id": "brief-ok:episode",
            "brief_id": "brief-ok",
            "brief_sha256": b_ok.brief_sha256,
            "kind": "episode",
            "status": "APPROVED",
            "output_paths": ["/content/lucidia_work/batch_out/ok.mp4"],
            "updated_at_utc": "2026-12-31T01:00:00Z",
        },
        {
            "job_id": "brief-fail:episode",
            "brief_id": "brief-fail",
            "brief_sha256": b_fail.brief_sha256,
            "kind": "episode",
            "status": "FAILED",
            "output_paths": [],
            "updated_at_utc": "2026-12-31T01:00:00Z",
        },
        {
            "job_id": "brief-sha:episode",
            "brief_id": "brief-sha",
            "brief_sha256": "0" * 64,
            "kind": "episode",
            "status": "APPROVED",
            "output_paths": ["/content/lucidia_work/batch_out/sha.mp4"],
            "updated_at_utc": "2026-12-31T01:00:00Z",
        },
        {
            "job_id": "brief-partial:episode",
            "brief_id": "brief-partial",
            "brief_sha256": b_partial.brief_sha256,
            "kind": "episode",
            "status": "APPROVED",
            "output_paths": ["/content/lucidia_work/batch_out/p.mp4"],
            "updated_at_utc": "2026-12-31T01:00:00Z",
        },
        {
            "job_id": "brief-partial:short",
            "brief_id": "brief-partial",
            "brief_sha256": b_partial.brief_sha256,
            "kind": "short",
            "status": "FAILED",
            "output_paths": [],
            "updated_at_utc": "2026-12-31T01:00:00Z",
        },
    ]

    # Dry-run manifest must never archive real briefs.
    _write_manifest(drive_root, jobs, dry_run=True)
    assert nightly.archive_completed_briefs(drive_root) == 0
    assert (approved_dir / "01_brief-ok.json").exists()

    # Non-dry-run manifest archives only brief-ok (even with priority filename prefix).
    _write_manifest(drive_root, jobs, dry_run=False)
    assert nightly.archive_completed_briefs(drive_root) == 1
    assert not (approved_dir / "01_brief-ok.json").exists()
    assert (approved_dir / "completed" / "01_brief-ok.json").exists()
    assert (approved_dir / "brief-fail.json").exists()
    assert (approved_dir / "brief-sha.json").exists()
    assert (approved_dir / "brief-partial.json").exists()


# Verify evergreen backlog auto-drip sorting, queue cap, dedupe, and corrupt file resilience.
def test_promote_backlog_briefs_drip_dedupe_and_corrupt_skip(tmp_path: Path) -> None:
    """Backlog drip respects target size, sorted order, dedupe, and skips corrupt JSONs."""
    drive_root = tmp_path / "drive"
    approved_dir = drive_root / "approved_briefs"
    completed_dir = approved_dir / "completed"
    backlog_dir = drive_root / "backlog_briefs"
    for d in (approved_dir, completed_dir, backlog_dir):
        d.mkdir(parents=True)

    b_existing = _make_verified_brief("brief-existing")
    b_done = _make_verified_brief("brief-done")
    b_next1 = _make_verified_brief("brief-next1")
    b_next2 = _make_verified_brief("brief-next2")

    (approved_dir / "brief-existing.json").write_text(
        b_existing.model_dump_json(), encoding="utf-8"
    )
    (completed_dir / "brief-done.json").write_text(b_done.model_dump_json(), encoding="utf-8")

    # Seed corrupt, tampered-SHA, duplicate-approved, duplicate-completed, and 2 valid briefs.
    (backlog_dir / "00_corrupt.json").write_text("{not valid json", encoding="utf-8")
    tampered = json.loads(b_next2.model_dump_json())
    tampered["merged_source_markdown"] = "tampered content"
    (backlog_dir / "01_tampered.json").write_text(json.dumps(tampered), encoding="utf-8")
    (backlog_dir / "02_dup_approved.json").write_text(
        b_existing.model_dump_json(), encoding="utf-8"
    )
    (backlog_dir / "03_dup_completed.json").write_text(b_done.model_dump_json(), encoding="utf-8")
    (backlog_dir / "04_first_valid.json").write_text(b_next1.model_dump_json(), encoding="utf-8")
    (backlog_dir / "05_second_valid.json").write_text(b_next2.model_dump_json(), encoding="utf-8")

    # 1 existing pending + target 2 -> promotes exactly 1 sorted valid brief (04_first_valid).
    # Corrupt, tampered-SHA, and duplicate brief_ids must be skipped without error.
    promoted, pending = nightly.promote_backlog_briefs(drive_root, backlog_dir, 2)
    assert (promoted, pending) == (1, 2)
    assert (approved_dir / "04_first_valid.json").exists()
    assert not (backlog_dir / "04_first_valid.json").exists()
    assert (backlog_dir / "05_second_valid.json").exists()

    # Already meeting target_queue_size=2 -> promotes 0.
    assert nightly.promote_backlog_briefs(drive_root, backlog_dir, 2) == (0, 2)


# Verify cross-device EXDEV fallback and archive-before-drip ordering inside run_nightly.
def test_nightly_archive_before_backlog_drip_and_exdev_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_nightly archives completed briefs first, then drips from backlog even across EXDEV."""
    drive_root = tmp_path / "drive"
    approved_dir = drive_root / "approved_briefs"
    backlog_dir = drive_root / "backlog_briefs"
    approved_dir.mkdir(parents=True)
    backlog_dir.mkdir(parents=True)

    b_old = _make_verified_brief("brief-old")
    b_new = _make_verified_brief("brief-new")
    (approved_dir / "brief-old.json").write_text(b_old.model_dump_json(), encoding="utf-8")
    (backlog_dir / "01_brief-new.json").write_text(b_new.model_dump_json(), encoding="utf-8")
    _write_manifest(
        drive_root,
        [
            {
                "job_id": "brief-old:episode",
                "brief_id": "brief-old",
                "brief_sha256": b_old.brief_sha256,
                "kind": "episode",
                "status": "APPROVED",
                "output_paths": ["/content/lucidia_work/batch_out/old.mp4"],
                "updated_at_utc": "2026-12-31T01:00:00Z",
            }
        ],
    )

    # Force EXDEV on os.replace for brief moves to exercise copy+fsync+unlink fallback.
    real_replace = os.replace

    def _exdev_on_backlog(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if "01_brief-new.json" in str(src) and ".tmp-" not in str(src):
            raise OSError(18, "Invalid cross-device link")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _exdev_on_backlog)

    def _ok_runner(
        argv: Sequence[str], _cwd: Path, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if "digest" in argv:
            out_file = Path(argv[argv.index("--out") + 1])
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text("# Digest\n", encoding="utf-8")
        return subprocess.CompletedProcess(list(argv), 0, "ok\n", "")

    rc = nightly.run_nightly(
        [
            "--db",
            str(tmp_path / "lucidia.db"),
            "--drive-root",
            str(drive_root),
            "--archive-completed",
            "--target-queue-size",
            "1",
            "--lock-path",
            str(tmp_path / "nightly.lock"),
        ],
        runner=_ok_runner,
    )
    assert rc == 0
    assert (approved_dir / "completed" / "brief-old.json").exists()
    assert (approved_dir / "01_brief-new.json").exists()
    assert not (backlog_dir / "01_brief-new.json").exists()

    status = json.loads((drive_root / "inbox" / "nightly_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "OK"
    assert status["archived_completed_briefs"] == 1
    assert status["promoted_from_backlog"] == 1
    assert status["pending_approved_briefs"] == 1


# Verify DAILY_OPS_RUNBOOK.md scheduler templates and fr-FR approve CLI flags.
def test_daily_ops_runbook_templates_and_cli_parity() -> None:
    """Runbook includes systemd Persistent=true, crontab, and parser-verified approve commands."""
    runbook_path = Path(__file__).resolve().parents[2] / "docs" / "ops" / "DAILY_OPS_RUNBOOK.md"
    text = runbook_path.read_text(encoding="utf-8")
    for required in (
        "Persistent=true",
        "OnCalendar=*-*-* 02:00:00",
        'Environment="PATH=',
        "0 2 * * *",
        "--archive-completed",
        "--target-queue-size 2",
        "--locales fr-FR",
        "--format DUAL_FUNNEL",
        "--archetype auto",
        "approved_briefs",
        "backlog_briefs",
        "notebooks/colab_studio_batch_runner.ipynb",
    ):
        assert required in text, f"Runbook missing required snippet: {required!r}"

    # Validate approve flags shown in the runbook against lucidia_tool.build_parser().
    # Ensures documentation commands never drift from CLI definitions.
    allowed_approve = _allowed_flags_by_subcommand()["approve"]
    for flag in ("--briefs-dir", "--locales", "--format", "--archetype"):
        assert flag in allowed_approve


# End-to-end Desktop dry-run smoke exercising real triage --dry-run-llm and digest subprocesses.
def test_nightly_dry_run_smoke_end_to_end(tmp_path: Path) -> None:
    """Dry-run smoke promotes 2 fr-FR briefs, mirrors digest/status, and archives APPROVED."""
    drive_root = tmp_path / "drive"
    backlog_dir = drive_root / "backlog_briefs"
    backlog_dir.mkdir(parents=True)
    db_path = tmp_path / "local" / "lucidia.db"
    lock_path = tmp_path / "lucidia_context_a_nightly.lock"

    b1 = _make_verified_brief("brief-fr-01", locales=("fr-FR",))
    b2 = _make_verified_brief("brief-fr-02", locales=("fr-FR",))
    (backlog_dir / "01_brief-fr-01.json").write_text(b1.model_dump_json(indent=2), encoding="utf-8")
    (backlog_dir / "02_brief-fr-02.json").write_text(b2.model_dump_json(indent=2), encoding="utf-8")

    # Stub only `discover` (zero sockets) while executing real `triage --dry-run-llm` & `digest`.
    def _hermetic_smoke_runner(
        argv: Sequence[str], cwd: Path, timeout_s: float
    ) -> subprocess.CompletedProcess[str]:
        if len(argv) >= 3 and argv[2] == "discover":
            return subprocess.CompletedProcess(list(argv), 0, "discovered=0 (hermetic)\n", "")
        return nightly._default_stage_runner(argv, cwd, timeout_s)

    rc = nightly.run_nightly(
        [
            "--db",
            str(db_path),
            "--drive-root",
            str(drive_root),
            "--dry-run-llm",
            "--target-queue-size",
            "2",
            "--lock-path",
            str(lock_path),
        ],
        runner=_hermetic_smoke_runner,
    )
    assert rc == 0
    assert (drive_root / "inbox" / "gate1_digest.md").is_file()
    status = json.loads((drive_root / "inbox" / "nightly_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "OK"
    assert status["promoted_from_backlog"] == 2
    assert status["pending_approved_briefs"] == 2
    assert (drive_root / "approved_briefs" / "01_brief-fr-01.json").is_file()
    assert (drive_root / "approved_briefs" / "02_brief-fr-02.json").is_file()

    # Simulate completed Colab batch manifest and confirm --archive-completed moves both briefs.
    # Confirms full Desktop -> Backlog -> Approved -> Completed lifecycle.
    _write_manifest(
        drive_root,
        [
            {
                "job_id": "brief-fr-01:episode",
                "brief_id": "brief-fr-01",
                "brief_sha256": b1.brief_sha256,
                "kind": "episode",
                "status": "APPROVED",
                "output_paths": ["/content/lucidia_work/batch_out/b1.mp4"],
                "updated_at_utc": "2026-12-31T02:00:00Z",
            },
            {
                "job_id": "brief-fr-02:episode",
                "brief_id": "brief-fr-02",
                "brief_sha256": b2.brief_sha256,
                "kind": "episode",
                "status": "APPROVED",
                "output_paths": ["/content/lucidia_work/batch_out/b2.mp4"],
                "updated_at_utc": "2026-12-31T02:00:00Z",
            },
        ],
    )
    rc2 = nightly.run_nightly(
        [
            "--db",
            str(db_path),
            "--drive-root",
            str(drive_root),
            "--dry-run-llm",
            "--archive-completed",
            "--lock-path",
            str(lock_path),
        ],
        runner=_hermetic_smoke_runner,
    )
    assert rc2 == 0
    status2 = json.loads((drive_root / "inbox" / "nightly_status.json").read_text(encoding="utf-8"))
    assert status2["archived_completed_briefs"] == 2
    assert status2["pending_approved_briefs"] == 0
    assert (drive_root / "approved_briefs" / "completed" / "01_brief-fr-01.json").is_file()
    assert (drive_root / "approved_briefs" / "completed" / "02_brief-fr-02.json").is_file()


# PR #57: Verify --batch-size default 2, custom 4, invalid bounds (0/-1/11/bool), and HF scrub.
def test_nightly_triage_batch_size_forwarding_and_validation(tmp_path: Path) -> None:
    """Forward --batch-size 2 by default, respect 4, reject 0/-1/11, and scrub HF hub tokens."""
    db_path = tmp_path / "local" / "lucidia.db"
    digest_path = tmp_path / "local" / "gate1_digest.md"

    default_args = nightly.build_parser().parse_args([])
    stages_default = dict(
        nightly.build_stage_commands(default_args, db_path=db_path, local_digest_path=digest_path)
    )
    triage_default = stages_default["triage"]
    assert triage_default[triage_default.index("--batch-size") + 1] == "2"

    custom_args = nightly.build_parser().parse_args(["--batch-size", "4"])
    stages_custom = dict(
        nightly.build_stage_commands(custom_args, db_path=db_path, local_digest_path=digest_path)
    )
    triage_custom = stages_custom["triage"]
    assert triage_custom[triage_custom.index("--batch-size") + 1] == "4"

    # Reject out-of-range and boolean batch sizes in both build_stage_commands and run_nightly.
    for bad_val in (0, -1, 11, True):
        bad_ns = nightly.build_parser().parse_args([])
        bad_ns.batch_size = bad_val
        with pytest.raises(ValueError, match="batch-size"):
            nightly.build_stage_commands(bad_ns, db_path=db_path, local_digest_path=digest_path)
    for bad_cli in ("0", "-1", "11"):
        assert (
            nightly.run_nightly(
                [
                    "--db",
                    str(db_path),
                    "--lock-path",
                    str(tmp_path / "nightly.lock"),
                    "--batch-size",
                    bad_cli,
                ]
            )
            == 1
        )

    # Confirm underscore/hyphen hf_ tokens and HUGGINGFACE_HUB_TOKEN values are redacted.
    scrubbed = nightly.scrub_secrets(
        "err hf_fine_grained-12345 HUGGINGFACE_HUB_TOKEN=hubSecret99999"
    )
    assert "hf_fine_grained-12345" not in scrubbed
    assert "hubSecret99999" not in scrubbed
    assert "[REDACTED]" in scrubbed


# Verify local-only nightly_status.json (no --drive-root) and Windows scheduler scripts.
def test_nightly_local_status_without_drive_root_and_windows_scripts(tmp_path: Path) -> None:
    """Emit local nightly_status.json on OK/FAILED without Drive and validate PS1 wrappers."""
    db_ok = tmp_path / "ok_run" / "lucidia.db"
    local_digest = db_ok.parent / "digests" / "gate1_digest.md"

    def _ok_runner(
        argv: Sequence[str], _cwd: Path, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if "digest" in argv:
            out_file = Path(argv[argv.index("--out") + 1])
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text("# Local Digest\n", encoding="utf-8")
        return subprocess.CompletedProcess(list(argv), 0, "ok\n", "")

    rc_ok = nightly.run_nightly(
        ["--db", str(db_ok), "--lock-path", str(tmp_path / "local_ok.lock")],
        runner=_ok_runner,
    )
    assert rc_ok == 0
    status_ok: dict[str, Any] = json.loads(
        (db_ok.parent / "digests" / "nightly_status.json").read_text(encoding="utf-8")
    )
    assert status_ok["status"] == "OK"
    assert status_ok["digest_path"] == str(local_digest)
    assert isinstance(status_ok["wall_seconds"], float)

    # Confirm triage failure without --drive-root still writes scrubbed local FAILED status.
    db_fail = tmp_path / "fail_run" / "lucidia.db"

    def _fail_triage(
        argv: Sequence[str], _cwd: Path, _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[2] == "triage":
            return subprocess.CompletedProcess(
                list(argv), 1, "", "Auth failure AIzaSyD9876543210wxyz"
            )
        return subprocess.CompletedProcess(list(argv), 0, "ok\n", "")

    rc_fail = nightly.run_nightly(
        ["--db", str(db_fail), "--lock-path", str(tmp_path / "local_fail.lock")],
        runner=_fail_triage,
    )
    assert rc_fail == 1
    status_fail: dict[str, Any] = json.loads(
        (db_fail.parent / "digests" / "nightly_status.json").read_text(encoding="utf-8")
    )
    assert status_fail["status"] == "FAILED"
    assert status_fail["failed_stage"] == "triage"
    assert "AIzaSyD9876543210wxyz" not in status_fail["error_summary"]
    assert "[REDACTED]" in status_fail["error_summary"]

    # Verify Windows PowerShell nightly runner & Task Scheduler registration scripts.
    scripts_dir = _SCRIPT_PATH.parent
    runner_ps1 = scripts_dir / "run_windows_nightly.ps1"
    register_ps1 = scripts_dir / "register_windows_nightly_task.ps1"
    assert runner_ps1.is_file()
    assert register_ps1.is_file()

    runner_text = runner_ps1.read_text(encoding="utf-8")
    register_text = register_ps1.read_text(encoding="utf-8")
    for token in (r"agy\bin", "context_a_nightly.py", "--llm-backend", "--batch-size"):
        assert token in runner_text, f"Missing required runner token: {token!r}"
    for token in ("-StartWhenAvailable", "-MultipleInstances IgnoreNew"):
        assert token in register_text, f"Missing required register token: {token!r}"
    assert "invoke-expression" not in runner_text.lower()
    assert "invoke-expression" not in register_text.lower()
