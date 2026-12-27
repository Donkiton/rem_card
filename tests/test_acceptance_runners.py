"""Exercise the acceptance scripts themselves so their expectations cannot silently drift."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import network_acceptance_runner as network


def _run(script, tmp_path, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("REMCARD_")}
    env.update(PYTHONUTF8="1", QT_QPA_PLATFORM="offscreen", REMCARD_BAZA_DIR=str(tmp_path / "baza"),
               REMCARD_LOCAL_LOGS_DIR=str(tmp_path / "logs"), REMCARD_OPERBLOCK_OFFLINE_ROOT=str(tmp_path / "op"))
    for key in ("PROGRAMDATA", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"):
        env[key] = str(tmp_path / key)
    proc = subprocess.run(
        [sys.executable, str(network.SCRIPT_DIR / script), *args],
        cwd=network.PROJECT_ROOT, env=env, encoding="utf-8", errors="replace", capture_output=True, timeout=120,
    )
    report = network._extract_last_json_dict(proc.stdout)
    assert proc.returncode == 0 and report and report["status"] == "passed", (
        proc.stdout[-3000:], proc.stderr[-1000:]
    )
    return report


def test_closed_case_delivery_and_retention(tmp_path):
    report = _run("operblock_offline_acceptance_runner.py", tmp_path)
    passed = {item["name"] for item in report["results"] if item["ok"]}
    assert {"active_allows_closed_export", "same_table_different_cases", "duplicate_protocol_numbers",
            "runtime_drop_same_case", "retention", "retention_archive_changed", "retention_preserves_unverified"} <= passed


def test_network_restore_uses_the_post_stress_backup(tmp_path):
    report = _run("network_acceptance_runner.py", tmp_path, "--operations", "3", "--skip-benchmark")
    checks = {step["name"]: step["payload"] for step in report["checks"]}
    backup, restored = checks["create_backup"], checks["restore_drill"]
    assert backup["comparison"]["equivalent"] and backup["comparison"]["source"]["rows"] > 0
    assert backup["backup_path"] == restored["backup_source_path"]
    assert backup["sha256"] == restored["restored_db_hash"]


@pytest.mark.parametrize("change", [
    {"backup_source_path": "unrelated.db"}, {"restored_db_hash": "b" * 64},
    {"restored_db_hash": None}, {"validation_status": "not_run"}, {"restore_drill_result": "failed"},
])
def test_restore_rejects_mismatched_or_unverified_result(change):
    expected = Path("expected.db")
    digest = "a" * 64
    payload = dict(restore_drill_result="ok", validation_status="ok",
                   backup_source_path=str(expected), restored_db_hash=digest)
    ok, _ = network._validate_restore_drill(0, {**payload, **change}, backup_path=expected, sha256=digest)
    assert not ok
