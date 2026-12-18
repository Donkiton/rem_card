from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rem_card.services import storage_maintenance as maintenance


@pytest.fixture
def root(tmp_path):
    (tmp_path / "archiv").mkdir()
    (tmp_path / "archiv/rao_journal.db").write_bytes(b"synthetic marker, not SQLite")
    return tmp_path


def old_file(root, relative, days=120, data=b"old diagnostic"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - days * maintenance.DAY
    os.utime(path, (stamp, stamp))
    return path


def test_inspection_is_readonly_and_policy_is_narrow(root):
    removable = [
        "logs/audit_20260518.jsonl", "logs/metrics_20260518.jsonl",
        "logs/nurse_20260518.log", "backup_health/daily_backup_2026-05-18.done.json",
        "backup_health/startup_quick_check_state.json.tmp_1_2_12345",
        "locks/replica_snapshots/.PC_123_ab.lock.PC.456." + "a" * 32 + ".tmp",
        "quarantine/locks/PC_12_ab.lock.20260816_030033_188711.e3b0c44298fc.c3b72d22.malformed",
        "logs/diagnostics/crashes/processed/2026/05/" + "b" * 32 + ".json",
        "logs/diagnostics/crashes/summaries/crash-summary_20260518_120000.md",
    ]
    protected = [
        "logs/nurse_20260518_p123_s" + "a" * 32 + "_000001_active.log",
        "logs/audit_20261340.jsonl", "logs/unknown.jsonl",
        "logs/diagnostics/crashes/incoming/2026-05-18_" + "b" * 32 + ".json",
        "backup_health/startup_quick_check_state.json", "backup_health/daily_backup_2026-05-18.reserved.json",
        "backups/valid/old.db", "quarantine/shared_db/old.db", "snapshots/old.db",
        "session_locks/nurse.lock", "locks/replica_snapshots/active.lock",
        "settings/backup_health/invalid_backups/old.db", "logs/diagnostics/review.json",
    ]
    for relative in removable + protected:
        old_file(root, relative, days=181)
    before = sorted(str(p) for p in root.rglob("*"))
    result = maintenance.StorageMaintenanceService(root).inspect()
    assert not result.errors
    assert {x.relative_path for x in result.candidates} == set(removable)
    assert sorted(str(p) for p in root.rglob("*")) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive deletion")
def test_clean_removes_only_unchanged_old_files_and_writes_report(root):
    old = old_file(root, "logs/audit_20260518.jsonl")
    changed = old_file(root, "logs/audit_20260519.jsonl")
    recent = old_file(root, "logs/audit_20260912.jsonl", days=1)
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    changed.write_bytes(b"new data")
    result = service.clean(preview)
    assert result['removed'] == 1, result
    assert not old.exists()
    assert changed.exists() and recent.exists()
    assert json.loads((root / "logs/maintenance/last.json").read_text(encoding="utf-8"))['status'] == 'finished'
    assert not (root / maintenance.LOCK_NAME).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive deletion")
def test_open_file_is_preserved(root):
    path = old_file(root, "logs/audit_20260518.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    with path.open("rb"):
        result = service.clean(preview)
    assert result['removed'] == 0
    assert path.exists()


def test_concurrent_cleanup_is_rejected(root):
    old_file(root, "logs/audit_20260518.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    (root / maintenance.LOCK_NAME).mkdir()
    with pytest.raises(RuntimeError, match="уже запущено"):
        service.clean(preview)
    assert (root / maintenance.LOCK_NAME).exists()


def test_forged_preview_cannot_delete_database(root):
    old_file(root, "logs/audit_20260518.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    preview.candidates = [replace(preview.candidates[0], relative_path="archiv/rao_journal.db")]
    assert service.clean(preview)['removed'] == 0
    assert (root / "archiv/rao_journal.db").exists()


def test_incomplete_preview_and_wrong_root_are_rejected(root, tmp_path):
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    preview.truncated = True
    with pytest.raises(ValueError):
        service.clean(preview)
    preview.truncated = False
    preview.root += "-other"
    with pytest.raises(ValueError):
        service.clean(preview)


def test_scan_limit_blocks_cleanup(root, monkeypatch):
    for day in (18, 19, 20):
        old_file(root, f"logs/audit_202605{day}.jsonl")
    monkeypatch.setattr(maintenance, 'MAX_SCAN', 2)
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    assert preview.truncated
    with pytest.raises(ValueError):
        service.clean(preview)


def test_report_failure_prevents_deletion(root, monkeypatch):
    path = old_file(root, "logs/audit_20260518.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    def fail(payload):
        raise PermissionError("report denied")
    monkeypatch.setattr(service, '_report', fail)
    with pytest.raises(PermissionError):
        service.clean(service.inspect())
    assert path.exists()
    assert not (root / maintenance.LOCK_NAME).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive deletion")
def test_replacement_after_reinspection_is_preserved(root, monkeypatch):
    path = old_file(root, "logs/audit_20260518.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    original = maintenance._delete_exclusive
    def replace_then_delete(candidate, item):
        candidate.unlink()
        candidate.write_bytes(b"new diagnostic content")
        return original(candidate, item)
    monkeypatch.setattr(maintenance, '_delete_exclusive', replace_then_delete)
    assert service.clean(preview)['removed'] == 0
    assert path.read_bytes() == b"new diagnostic content"


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive deletion")
def test_pass_limit_and_repeated_cleanup(root, monkeypatch):
    for day in (18, 19, 20):
        old_file(root, f"logs/audit_202605{day}.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    monkeypatch.setattr(maintenance, 'MAX_DELETE', 2)
    first = service.clean(service.inspect())
    assert first['removed'] == 2 and first['remaining'] == 1
    assert service.clean(service.inspect())['removed'] == 1
    assert not service.inspect().candidates


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive deletion")
def test_final_report_failure_retains_actual_result(root, monkeypatch):
    old_file(root, "logs/audit_20260518.jsonl")
    service = maintenance.StorageMaintenanceService(root)
    original = service._report
    def fail_final(payload):
        if payload['status'] == 'finished':
            raise PermissionError('network lost after deletion')
        original(payload)
    monkeypatch.setattr(service, '_report', fail_final)
    result = service.clean(service.inspect())
    assert result['removed'] == 1
    assert not result['report_written']
    assert result['errors']


@pytest.mark.parametrize('name,days', [
    ('logs/audit_20260518.jsonl', 60),
    ('logs/metrics_20260518.jsonl', 30),
    ('logs/nurse_20260518.log', 30),
    ('backup_health/daily_backup_2026-05-18.done.json', 90),
    ('logs/audit/2026/05/audit_20260518_p12_s' + 'a' * 32 + '_000001_closed.jsonl', 60),
    ('logs/maintenance/maintenance_20260518_000000_' + 'a' * 32 + '.json', 30),
    ('logs/diagnostics/crashes/processed/2026/05/' + 'a' * 32 + '.json', 90),
    ('logs/diagnostics/crashes/quarantine/2026-05-18_' + 'a' * 32 + '.invalid.reason.txt', 90),
    ('logs/diagnostics/crashes/summaries/crash-summary_202605.md', 180),
    ('logs/diagnostics/crashes/summaries/crash-summary_202605.json', 180),
])
def test_retention_boundary(root, name, days):
    path = old_file(root, name, days=days)
    modified = path.stat().st_mtime
    service = maintenance.StorageMaintenanceService(root)
    assert not service.inspect(now=modified + days * maintenance.DAY).candidates
    assert len(service.inspect(now=modified + days * maintenance.DAY + 1).candidates) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows junction")
def test_junction_is_not_followed(root, tmp_path):
    import subprocess
    outside = tmp_path / "outside"
    outside.mkdir()
    target = old_file(outside, "audit_20260518.jsonl")
    junction = root / "logs"
    subprocess.run(['cmd', '/c', 'mklink', '/J', str(junction), str(outside)], check=True, capture_output=True)
    try:
        result = maintenance.StorageMaintenanceService(root).inspect()
        assert not result.candidates
        assert result.errors
        assert target.exists()
    finally:
        junction.rmdir()


def _midnight():
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)


def test_daily_only_handles_log_tree_and_once_per_date(root):
    name = "audit_20260518_p71_s" + "d" * 32 + "_000001_"
    closed = old_file(root, "logs/audit/2026/05/" + name + "closed.jsonl")
    legacy = old_file(root, "logs/audit_20260518.jsonl")
    protected = [old_file(root, rel, days=300) for rel in [
        "logs/" + name + "active.jsonl",
        "logs/audit/2026/05/" + name + "active.jsonl",
        "logs/audit/2026/06/" + name + "closed.jsonl",
        "logs/audit/2026/05/other.jsonl",
        "logs/diagnostics/crashes/incoming/review.json",
        "logs/maintenance/custom.json",
        "backup_health/daily_backup_2026-05-18.done.json",
        "backups/valid/previous.db", "archiv/another.db",
    ]]
    today = _midnight()
    service = maintenance.StorageMaintenanceService(root)
    assert service.run_daily(now=today + timedelta(minutes=1))["status"] == "not_due"
    assert service.run_daily(now=today, cancelled=lambda: True)["status"] == "not_due"
    assert not (root / "logs/maintenance/last.json").exists()
    first = service.run_daily(now=today)
    assert first["removed"] == 2 and first["status"] == "finished"
    assert not closed.exists() and not legacy.exists()
    assert all(path.exists() for path in protected)
    assert service.last_report()["last_success"] == first["at"]
    assert maintenance.StorageMaintenanceService(root).run_daily(now=today)["status"] == "already_run"
    assert len(list((root / "logs/maintenance").glob("maintenance_*.json"))) == 1
    assert service.run_daily(now=today + timedelta(days=1))["status"] == "finished"


def test_two_clients_share_one_reservation_with_manual_and_cli(root, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()
    first = maintenance.StorageMaintenanceService(root)
    second = maintenance.StorageMaintenanceService(root)
    old_file(root, "logs/audit_20260518.jsonl")
    preview = second.inspect()
    scan = first._scan

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return scan(*args, **kwargs)

    monkeypatch.setattr(first, "_scan", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first.run_daily, now=_midnight())
        try:
            assert started.wait(3)
            assert second.run_daily(now=_midnight())["status"] == "busy"
            for run in (lambda: second.clean(preview), second.run_crashes):
                with pytest.raises(RuntimeError, match="уже запущено"):
                    run()
        finally:
            release.set()
        assert future.result(timeout=3)["removed"] == 1
    assert not (root / maintenance.LOCK_NAME).exists()


def test_last_success_survives_network_failure(root, monkeypatch):
    service = maintenance.StorageMaintenanceService(root)
    previous = service.run_daily(now=_midnight() - timedelta(days=1))
    path = old_file(root, "logs/audit_20260518.jsonl")

    def fail(*args, **kwargs):
        raise OSError("network lost")

    monkeypatch.setattr(service, "_scan", fail)
    result = service.run_daily(now=_midnight())
    assert result["status"] == "failed" and path.exists()
    assert service.last_report()["last_success"] == previous["at"]
    assert "network lost" in service.last_report()["errors"]
    assert service.run_daily(now=_midnight())["status"] == "already_run"


def test_manual_only_processes_unchanged_preview_inputs(root):
    directory = "logs/diagnostics/crashes/incoming/"
    changed = old_file(root, directory + "a" * 32 + ".json", data=b"bad")
    service = maintenance.StorageMaintenanceService(root)
    preview = service.inspect()
    assert len(preview.incoming) == 1 and not preview.candidates
    changed.write_bytes(b"changed")
    new = old_file(root, directory + "b" * 32 + ".json")
    result = service.clean(preview)
    assert result["skipped"] == 1 and result["invalid"] == 0
    assert new.exists() and changed.exists()
    assert service.clean(service.inspect())["invalid"] == 2
    assert not new.exists() and not changed.exists()


def test_legacy_report_and_unchanged_daily_marker_after_manual_clean(root):
    (root / "service_cleanup_last.json").write_text(json.dumps({
        "status": "finished", "at": "2026-09-01T04:30:00", "errors": []
    }))
    service = maintenance.StorageMaintenanceService(root)
    assert service.last_report()["last_success"] == "2026-09-01T04:30:00"
    service.run_daily(now=_midnight())
    service.clean(service.inspect())
    assert service.run_daily(now=_midnight())["status"] == "already_run"


def test_late_recovery_preserves_archive_for_full_retention(root, monkeypatch):
    from rem_card.services import crash_report_processor

    now = _midnight()
    report_id = "2" * 32
    raw = json.dumps(dict(id=report_id, schema_version=1, occurred_at=now.isoformat(),
                          event_type="ui_hang", fingerprint="abc", frames=[], details={})).encode()
    source = old_file(root, f"logs/diagnostics/crashes/incoming/{report_id}.json", data=raw)
    service = maintenance.StorageMaintenanceService(root)
    publish = crash_report_processor._publish

    def interrupt(path, *args, **kwargs):
        if path.suffix == ".md":
            raise OSError("network disconnected")
        publish(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(crash_report_processor, "_publish", interrupt)
        assert service.run_crashes(now=now)["errors"]
    assert source.exists()
    retry = now + timedelta(days=91)
    recovered = service.run_crashes(now=retry)
    assert not recovered["errors"] and not source.exists()
    archive, = (root / "logs/diagnostics/crashes/processed").rglob("*.json")
    assert archive.read_bytes() == raw
    assert archive.stat().st_mtime == retry.timestamp()
    assert service.run_crashes(now=retry + timedelta(days=90))["removed"] == 0
    assert service.run_crashes(now=retry + timedelta(days=91))["removed"] == 1


def test_open_monthly_summary_preserves_its_index(root):
    service = maintenance.StorageMaintenanceService(root)
    report_id = "3" * 32
    raw = json.dumps(dict(id=report_id, schema_version=1, occurred_at="2026-01-01T10:00:00",
                          event_type="ui_hang", fingerprint="abc", frames=[], details={})).encode()
    old_file(root, f"logs/diagnostics/crashes/incoming/{report_id}.json", data=raw)
    result = service.run_crashes(now=_midnight() - timedelta(days=195))
    summary = Path(result["summary_path"])
    index = summary.with_suffix(".json")
    assert service.run_crashes(now=_midnight() - timedelta(days=90))["removed"] == 1
    with summary.open("rb"):
        assert service.run_daily(now=_midnight())["removed"] == 0
    assert summary.exists() and index.exists()
    assert service.clean(service.inspect())["removed"] == 2


def test_failed_report_does_not_exhaust_delete_budget(root, monkeypatch):
    monkeypatch.setattr(maintenance, "MAX_DELETE", 1)
    report_id = "2" * 32
    path = old_file(root, "logs/audit_20260518.jsonl")
    archive = old_file(root, f"logs/diagnostics/crashes/processed/2026/01/{report_id}.json", days=195)
    source = old_file(root, f"logs/diagnostics/crashes/incoming/{report_id}.json", data=b"x" * (2**21 + 1))
    result = maintenance.StorageMaintenanceService(root).run_daily(now=_midnight())
    assert result["errors"] and source.exists() and archive.exists()
    assert not path.exists()
