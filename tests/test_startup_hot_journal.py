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


@pytest.mark.parametrize("error", [TimeoutError("lock wait"), sqlite3.OperationalError("read failed")])
def test_guard_failure_records_actual_step_and_elapsed_time(tmp_path, monkeypatch, error):
    database = tmp_path / "archiv" / "rao_journal.db"
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE records (id INTEGER PRIMARY KEY)")
    failures = []

    def audit(event, **fields):
        if event == "db_guard_failed":
            failures.append(fields["details"])

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(startup_db_guard, "resolve_baza_dir", lambda: str(tmp_path))
    monkeypatch.setattr(startup_db_guard, "_load_or_create_client_policy", lambda *_: None)
    monkeypatch.setattr(startup_db_guard, "write_audit_event", audit)
    monkeypatch.setattr(startup_db_guard, "_check_quick_with_retries", fail)
    assert not startup_db_guard.run_startup_db_guard(role="nurse").ok
    details, = failures
    assert details["step"] == "quick_check" and details["elapsed_ms"] >= 0
    assert details["error_class"] == type(error).__name__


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


def _runtime_reader(database, role):
    from types import SimpleNamespace
    from rem_card.data.dao.db_manager import DatabaseManager

    manager = DatabaseManager.__new__(DatabaseManager)
    manager._thread_state = threading.local()
    manager.db_path = str(database)
    manager.baza_dir = str(database.parent.parent)
    manager.medical_db_lock_path = str(database.with_name("db.lock"))
    manager.runtime_context = SimpleNamespace(
        medical_db_path=manager.db_path, baza_dir=manager.baza_dir, mode="network",
    )
    manager._runtime_role = role
    manager._closed = False
    manager._remcard_conn = object()
    manager._in_current_thread_remcard_transaction = lambda: False
    return manager


@pytest.mark.parametrize("role,scoped", [("doctor", False), ("nurse", True)])
def test_runtime_recovers_only_the_hot_journal_and_retries_original_read(tmp_path, monkeypatch, role, scoped):
    from rem_card.data.dao import db_manager

    database = _create_hot_journal(tmp_path)
    manager = _runtime_reader(database, role)
    events = []
    monkeypatch.setattr(db_manager, "notify_database_unavailable", lambda *a, **k: pytest.fail("false outage"))
    monkeypatch.setattr(db_manager, "record_metric", lambda name, value, **kw: events.append((name, kw)))
    if scoped:
        with closing(sqlite3.connect(build_sqlite_file_uri(database, mode="ro"), uri=True)) as reader:
            with manager.existing_central_read_scope(reader):
                assert tuple(manager._fetch_one_central("SELECT value FROM records")) == ("confirmed",)
            assert reader.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
    else:
        rows = manager._fetch_all_central("SELECT value FROM records")
        assert [tuple(row) for row in rows] == [("confirmed",)]
    assert not database.with_name("rao_journal.db-journal").exists()
    assert not db_writer_busy(manager.medical_db_lock_path)
    assert not (tmp_path / "locks" / "recovery.lock").exists()
    assert [row["status"] for name, row in events if name == "central_read_journal_recovery_ms"] == ["verified"]


def test_runtime_skips_writer_locks_if_peer_already_recovered(tmp_path, monkeypatch):
    database = _create_hot_journal(tmp_path)
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT value FROM records").fetchall() == [("confirmed",)]
    monkeypatch.setattr(startup_db_guard, "_acquire_lock_with_wait", lambda *a, **k: pytest.fail("unnecessary lock"))
    assert startup_db_guard.recover_runtime_read_journal(
        baza_dir=str(tmp_path), db_path=str(database), role="doctor", owner_id="peer",
    )


def test_runtime_never_recovers_under_another_writer(tmp_path, monkeypatch):
    from rem_card.app.sqlite_shared import FileWriteLock
    from rem_card.data.dao import db_manager

    database = _create_hot_journal(tmp_path)
    manager = _runtime_reader(database, "doctor")
    lock = FileWriteLock(manager.medical_db_lock_path)
    assert lock.acquire(owner_id="live-writer", source="test")
    monkeypatch.setattr(db_manager, "notify_database_unavailable", lambda *a, **k: RuntimeError("outage"))
    try:
        with pytest.raises(RuntimeError, match="outage") as caught:
            manager._fetch_one_central("SELECT value FROM records")
        assert caught.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK
        lock.assert_owned()
        assert database.with_name("rao_journal.db-journal").is_file()
    finally:
        lock.release()


@pytest.mark.parametrize("case", ["repeated", "other_code", "cancel", "snapshot", "local", "wrong_path"])
def test_runtime_journal_retry_boundaries(tmp_path, monkeypatch, case):
    from rem_card.data.dao import db_manager

    manager = _runtime_reader(tmp_path / "archiv" / "rao_journal.db", "nurse")
    if case == "repeated":
        manager = _runtime_reader(_create_hot_journal(tmp_path), "nurse")
    attempts, notifications, recoveries = [], [], []
    def fail(*args):
        attempts.append(1)
        error = sqlite3.OperationalError("attempt to write a readonly database")
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY if case == "other_code" else sqlite3.SQLITE_READONLY_ROLLBACK
        raise error
    def notify(exc, **kw):
        notifications.append(exc)
        return RuntimeError("outage")
    monkeypatch.setattr(db_manager, "notify_database_unavailable", notify)
    monkeypatch.setattr(startup_db_guard, "_recover_sqlite_rollback_journal",
                        lambda **kw: recoveries.append(kw) or True)
    if case == "snapshot":
        from types import SimpleNamespace
        manager._thread_state.central_read_scope_conn = SimpleNamespace(in_transaction=True)
        monkeypatch.setattr(manager, "_fetch_all_with_cancel", lambda *a, **kw: fail())
    if case == "local":
        manager.runtime_context.mode = "emergency"
    if case == "wrong_path":
        manager.db_path = manager.runtime_context.medical_db_path = str(tmp_path / "replica.db")
    monkeypatch.setattr(manager, "_open_readonly_central_connection", fail)
    with pytest.raises(RuntimeError, match="cancelled" if case == "cancel" else "outage"):
        manager._fetch_all_central("SELECT 1", cancel_check=lambda: case == "cancel")
    assert len(attempts) == (2 if case == "repeated" else 1)
    assert len(recoveries) == int(case == "repeated")
    assert len(notifications) == int(case != "cancel")
