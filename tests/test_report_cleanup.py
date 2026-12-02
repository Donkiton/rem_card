from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread

from rem_card.app import report_cleanup


FIVE_AM = datetime(2026, 12, 2, 5)


def test_schedule_runs_during_five_am_minute_once():
    schedule = report_cleanup.ReportCleanupSchedule(FIVE_AM - timedelta(seconds=10))

    assert not schedule.take_due(FIVE_AM - timedelta(seconds=1))
    assert schedule.take_due(FIVE_AM + timedelta(seconds=5))
    assert not schedule.take_due(FIVE_AM + timedelta(seconds=20))
    assert schedule.take_due(FIVE_AM + timedelta(days=1, seconds=2))


def test_schedule_skips_missed_run_and_startup_after_five():
    sleeping = report_cleanup.ReportCleanupSchedule(FIVE_AM - timedelta(hours=1))
    restarted = report_cleanup.ReportCleanupSchedule(FIVE_AM + timedelta(seconds=5))

    assert not sleeping.take_due(FIVE_AM + timedelta(minutes=1))
    assert not restarted.take_due(FIVE_AM + timedelta(seconds=20))
    assert sleeping.take_due(FIVE_AM + timedelta(days=1))
    assert restarted.take_due(FIVE_AM + timedelta(days=1))


def test_sleeping_through_a_day_keeps_the_next_five_am_window():
    schedule = report_cleanup.ReportCleanupSchedule(FIVE_AM - timedelta(hours=1))

    assert schedule.take_due(FIVE_AM + timedelta(days=2, seconds=15))
    assert not schedule.take_due(FIVE_AM + timedelta(days=2, seconds=30))


def test_cleanup_handles_missing_and_locked_pdf_and_preserves_other_files(tmp_path, monkeypatch):
    cutoff = (FIVE_AM - timedelta(days=7)).timestamp()
    paths = {name: tmp_path / name for name in ("old.PDF", "missing.pdf", "locked.pdf", "fresh.pdf", "old.txt")}
    for path in paths.values():
        path.write_bytes(b"test")
    child_dir = tmp_path / "folder.pdf"
    child_dir.mkdir()
    nested = child_dir / "nested.pdf"
    nested.write_bytes(b"test")

    def creation_time(path):
        return cutoff if Path(path) == paths["fresh.pdf"] else cutoff - 1

    real_unlink = report_cleanup.os.unlink

    def unlink(path, *args, **kwargs):
        if Path(path) == paths["missing.pdf"]:
            real_unlink(path)
            raise FileNotFoundError
        if Path(path) == paths["locked.pdf"]:
            raise PermissionError
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(report_cleanup, "_report_creation_timestamp", creation_time)
        patch.setattr(report_cleanup.os, "unlink", unlink)
        result = report_cleanup.cleanup_old_report_files(tmp_path, cutoff)

    assert result == {"deleted": 1, "missing": 1, "locked_or_denied": 1}
    assert not paths["old.PDF"].exists()
    assert all(paths[name].exists() for name in ("locked.pdf", "fresh.pdf", "old.txt"))
    assert nested.exists()


def test_two_processes_cannot_clean_together_or_retry_that_day(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    entered = Event()
    finish = Event()

    def fail_after_acquiring(directory, cutoff):
        entered.set()
        if not finish.wait(timeout=20):
            raise TimeoutError("Test worker timed out")
        raise PermissionError("Report directory unavailable")

    monkeypatch.setattr(report_cleanup, "cleanup_old_report_files", fail_after_acquiring)
    monkeypatch.delenv("REMCARD_REPORT_RETENTION_DAYS", raising=False)
    owner = Thread(target=report_cleanup.run_report_cleanup, args=(str(tmp_path), FIVE_AM), daemon=True)
    owner.start()
    contender = """
import sys
from datetime import datetime
from rem_card.app import report_cleanup

def record_scan(*args):
    print('scanned')
    return {'deleted': 0, 'missing': 0, 'locked_or_denied': 0, 'failed': 0}

report_cleanup.cleanup_old_report_files = record_scan
report_cleanup.run_report_cleanup(sys.argv[1], datetime.fromisoformat(sys.argv[2]))
"""

    def run_contender(at):
        result = subprocess.run(
            [sys.executable, "-c", contender, str(tmp_path), at.isoformat()],
            timeout=10, check=True, capture_output=True, text=True,
        )
        return "scanned" in result.stdout.splitlines()

    try:
        assert entered.wait(timeout=10)
        assert not run_contender(FIVE_AM + timedelta(days=1))
    finally:
        finish.set()
        owner.join(timeout=10)
    assert not owner.is_alive()
    assert not run_contender(FIVE_AM)
    assert run_contender(FIVE_AM + timedelta(days=1))
    assert (locks / "report_cleanup.attempt").read_text(encoding="ascii").strip() == "2026-12-03"
