from __future__ import annotations

from contextlib import closing
import sqlite3
import subprocess
import sys
import textwrap
import threading

import pytest

from rem_card.app import startup_db_guard
from rem_card.app.sqlite_shared import db_writer_busy
from rem_card.app.sqlite_uri import build_sqlite_file_uri


def _create_hot_journal(tmp_path):
    archive = tmp_path / "archiv"
    archive.mkdir()
    database = archive / "rao_journal.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE records (value BLOB NOT NULL)")
        conn.execute("INSERT INTO records VALUES ('confirmed')")
        conn.commit()
    script = textwrap.dedent("""
        import os
        import sqlite3
        import sys
        from pathlib import Path
        from rem_card.app.sqlite_shared import FileWriteLock

        lock = FileWriteLock(str(Path(sys.argv[1]).with_name("db.lock")))
        assert lock.acquire(owner_id="synthetic-dead-writer", source="startup-hot-journal-test")
        conn = sqlite3.connect(sys.argv[1])
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA cache_size=2")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE records SET value='uncommitted'")
        conn.executemany("INSERT INTO records VALUES (zeroblob(4000))", [()] * 24)
        os._exit(2)
    """)
    result = subprocess.run([sys.executable, "-c", script, str(database)], timeout=10, check=False)
    assert result.returncode == 2
    return database


def test_startup_recovers_hot_journal_in_place_under_application_locks(tmp_path, monkeypatch):
    database = _create_hot_journal(tmp_path)
    archive = database.parent
    journal = archive / "rao_journal.db-journal"
    assert journal.is_file()
    assert (archive / "db.lock").is_file()
    with closing(sqlite3.connect(build_sqlite_file_uri(database, mode="ro"), uri=True)) as conn:
        with pytest.raises(sqlite3.OperationalError) as raised:
            conn.execute("PRAGMA quick_check").fetchone()
    assert raised.value.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK

    monkeypatch.setattr(startup_db_guard, "resolve_baza_dir", lambda: str(tmp_path))
    monkeypatch.setattr(startup_db_guard, "_load_or_create_client_policy", lambda *_: None)
    original = startup_db_guard._acquire_lock_with_wait
    locks = []

    def record(path, *args, **kwargs):
        locked = original(path, *args, **kwargs)
        locks.append(path)
        return locked

    monkeypatch.setattr(startup_db_guard, "_acquire_lock_with_wait", record)
    admitted = startup_db_guard.run_startup_db_guard(role="doctor")
    assert admitted.ok, admitted.technical_reason
    assert not admitted.recovered  # SQLite rolls back without a backup restore
    assert locks[:2] == [str(tmp_path / "locks" / "recovery.lock"), str(archive / "db.lock")]
    assert not journal.exists()
    assert (archive / "db.lock").is_file()
    assert not db_writer_busy(str(archive / "db.lock"))
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert conn.execute("SELECT value FROM records").fetchall() == [("confirmed",)]


def test_readonly_io_error_never_opens_write_connection(tmp_path, monkeypatch):
    opened = []

    def connect(database, **_kwargs):
        opened.append(database)
        error = sqlite3.OperationalError("attempt to write a readonly database")
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY
        raise error

    monkeypatch.setattr(startup_db_guard, "_acquire_lock_with_wait", lambda *a, **k: (None, None))
    monkeypatch.setattr(startup_db_guard.sqlite3, "connect", connect)
    assert not startup_db_guard._recover_sqlite_rollback_journal(
        baza_dir=str(tmp_path), db_path=str(tmp_path / "db.sqlite"), role="nurse", owner_id="test",
    )
    assert len(opened) == 1 and "mode=ro" in opened[0]


@pytest.mark.parametrize("blocked_lock", ["recovery", "write"])
def test_hot_journal_lock_wait_keeps_qt_responsive_and_cancels_safely(tmp_path, monkeypatch, blocked_lock):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from rem_card.app.sqlite_shared import FileWriteLock
    from rem_card.app.startup_check_worker import StartupCheckAborted, startup_check_runner
    from rem_card.ui.shared.startup_check import role_startup_check_runner

    app = QApplication.instance() or QApplication([])
    database = _create_hot_journal(tmp_path)
    archive = database.parent
    recovery_path = tmp_path / "locks" / "recovery.lock"
    recovery_path.parent.mkdir(exist_ok=True)
    write_path = archive / "db.lock"
    blocked_path = recovery_path if blocked_lock == "recovery" else write_path
    blocker = FileWriteLock(str(blocked_path))
    assert blocker.acquire(owner_id="live-test-process", source="regression-test")

    monkeypatch.setattr(startup_db_guard, "resolve_baza_dir", lambda: str(tmp_path))
    monkeypatch.setattr(startup_db_guard, "_load_or_create_client_policy", lambda *_: None)
    monkeypatch.setattr(startup_db_guard, "DB_LOCK_WAIT_SEC", 3)
    progress = []
    cancel = threading.Event()
    runner = role_startup_check_runner(cancel, progress.append)
    runner.force_full_scan = True
    waiting_thread = []
    wait = runner.wait_recovery_lock

    def wait_in_worker(seconds):
        waiting_thread.append(threading.get_ident())
        wait(seconds)

    runner.wait_recovery_lock = wait_in_worker
    qt_ticks_while_waiting = []
    safety_timer = QTimer()
    safety_timer.setSingleShot(True)
    safety_timer.timeout.connect(cancel.set)
    safety_timer.start(5000)
    timer = QTimer()

    def cancel_during_lock_wait():
        if waiting_thread:
            qt_ticks_while_waiting.append(threading.get_ident())
            cancel.set()

    timer.timeout.connect(cancel_during_lock_wait)
    timer.start(20)
    try:
        with startup_check_runner(runner), pytest.raises(StartupCheckAborted):
            startup_db_guard.run_startup_db_guard(role="doctor")
        assert waiting_thread and qt_ticks_while_waiting
        assert waiting_thread[0] != qt_ticks_while_waiting[0] == threading.get_ident()
        assert "Восстановление доступа к общей базе данных…" in progress
        assert archive.joinpath("rao_journal.db-journal").is_file()
        assert blocked_path.is_file()
        if blocked_lock == "write":
            assert not recovery_path.exists()
            assert db_writer_busy(str(write_path))
    finally:
        timer.stop()
        safety_timer.stop()
        blocker.release()
        app.processEvents()
