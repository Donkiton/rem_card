from __future__ import annotations

import threading
import time
import sqlite3
from collections import OrderedDict, deque
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import pytest

from rem_card.app import sqlite_connection_diagnostics as registry
from rem_card.data.dao.db_manager import DatabaseManager
from rem_card.services.data_update_monitor import DataUpdateMonitor
from rem_card.services.read_coordinator import ReadCoordinator
from rem_card.services.remcard_facade import RemCardService


class _Connection:
    def __init__(self):
        self.open_thread_id = threading.get_ident()
        self.close_thread_id = None
        self.closed = False

    def close(self):
        self.close_thread_id = threading.get_ident()
        self.closed = True


class _Db:
    def __init__(self):
        self.open_count = 0
        self.connections: list[_Connection] = []
        self.scope_connections: list[_Connection] = []

    def open_persistent_readonly_connection(self, *, source: str, cancel_check=None, defer_to_writer=False):
        assert source == "data_update_monitor"
        assert defer_to_writer is True
        self.open_count += 1
        conn = _Connection()
        self.connections.append(conn)
        return conn

    @contextmanager
    def existing_central_read_scope(self, conn, *, force_central: bool, cancel_check=None, defer_to_writer=None):
        assert force_central is True
        assert defer_to_writer is True
        self.scope_connections.append(conn)
        yield self


class _DataService:
    def __init__(self, db):
        self.db = db
        self._shutting_down = False
        self._runtime_role = "doctor"
        self.maintenance_calls = 0
        self.latest_change_id = 0
        self.change_rows = []

    def run_poll_maintenance_tasks(self):
        self.maintenance_calls += 1

    def get_latest_change_id(self):
        return self.latest_change_id

    def fetch_changes_since(self, _last_change_id):
        return list(self.change_rows)


def test_monitor_reuses_one_connection_across_poll_scopes():
    db = _Db()
    monitor = DataUpdateMonitor(_DataService(db), enabled=True)

    with monitor._persistent_read_scope():
        monitor._poll_once(force_emit=False, force_sources=[], run_maintenance=False)
    with monitor._persistent_read_scope():
        monitor._poll_once(force_emit=False, force_sources=[], run_maintenance=False)

    assert db.open_count == 1
    assert db.scope_connections == [db.connections[0], db.connections[0]]
    monitor._close_persistent_read_connection()
    assert db.connections[0].closed is True


def test_monitor_forces_full_refresh_for_partial_change_log_gap():
    db = _Db()
    service = _DataService(db)
    service.latest_change_id = 20
    service.change_rows = [
        {
            "id": 15,
            "entity_name": "vitals",
            "entity_id": 1,
            "admission_id": 7,
            "action": "update",
            "changed_at": "2026-08-28 00:00:00",
            "changed_by": "doctor",
            "version": None,
        }
    ]
    monitor = DataUpdateMonitor(service, enabled=True)
    monitor._last_seen_id = 10
    monitor._last_seen_settings_id = 0
    emitted = []
    monitor._emit_payload = lambda **payload: emitted.append(payload)

    monitor._poll_once(
        force_emit=False,
        force_sources=[],
        run_maintenance=False,
    )

    assert monitor._last_seen_id == 20
    assert monitor._state_epoch == 1
    assert len(emitted) == 1
    assert emitted[0]["gap_detected"] is True
    assert emitted[0]["forced"] is True
    assert emitted[0]["reason"] == "partial_change_rows"
    assert emitted[0]["changes"] == []


def test_monitor_reopens_after_connection_is_discarded():
    db = _Db()
    monitor = DataUpdateMonitor(_DataService(db), enabled=True)

    with monitor._persistent_read_scope():
        pass
    first = db.connections[0]
    monitor._close_persistent_read_connection()
    with monitor._persistent_read_scope():
        pass

    assert first.closed is True
    assert db.open_count == 2
    assert db.connections[1] is not first
    monitor._close_persistent_read_connection()


def test_repeated_actual_busy_reader_reopens_do_not_exhaust_connection_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "_connections", OrderedDict())
    monkeypatch.setattr(registry, "_recent_cleanup", deque(maxlen=registry.MAX_RECENT_CLEANUP))
    monkeypatch.setattr(registry, "_overflow", 0)
    path = str(tmp_path / "synthetic.db")
    seed = sqlite3.connect(path)
    try:
        seed.execute("CREATE TABLE sample(value INTEGER)")
        seed.execute("INSERT INTO sample VALUES (7)")
        seed.commit()
    finally:
        seed.close()

    class ActualDb:
        db_path = path
        _closed = False
        _remcard_conn = object()
        _thread_state = threading.local()
        _readonly_db_uri = DatabaseManager._readonly_db_uri
        _open_readonly_central_connection = DatabaseManager._open_readonly_central_connection
        open_persistent_readonly_connection = DatabaseManager.open_persistent_readonly_connection
        existing_central_read_scope = DatabaseManager.existing_central_read_scope

    monitor = DataUpdateMonitor(_DataService(ActualDb()), enabled=True)
    retained_closed_handles, failures, owner_threads = [], [], []
    cycles = registry.MAX_CONNECTIONS + 17

    def reopen_on_busy():
        blocker = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            for _ in range(cycles):
                try:
                    with monitor._persistent_read_scope():
                        connection = monitor._persistent_read_conn
                        retained_closed_handles.append(connection)  # Prevent id reuse from hiding a leak.
                        assert registry.connection_token(connection)
                        connection.execute("PRAGMA busy_timeout = 0")
                        blocker.execute("BEGIN EXCLUSIVE")
                        with pytest.raises(sqlite3.OperationalError) as caught:
                            connection.execute("SELECT value FROM sample").fetchone()
                        assert caught.value.sqlite_errorcode & 255 == sqlite3.SQLITE_BUSY
                finally:
                    # Same owning thread and same close path as run() after a failed poll.
                    monitor._close_persistent_read_connection()
                    owner_threads.append(threading.get_ident())
                    blocker.rollback()
                assert registry.connection_token(connection) is None
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    connection.execute("SELECT 1")
                observed = registry.candidates(registry.canonical_resource(path))
                assert observed["connection_registry_size"] == observed["connection_registry_overflow"] == 0
                assert observed["local_connection_candidates"] == []
                assert observed["native_owner_identified"] is False
        except BaseException as exc:
            failures.append(exc)
        finally:
            monitor._close_persistent_read_connection()
            blocker.close()

    thread = threading.Thread(target=reopen_on_busy)
    thread.start()
    thread.join(15)
    assert not thread.is_alive() and not failures
    assert len(retained_closed_handles) == cycles
    assert len(set(owner_threads)) == 1 and owner_threads[0] != threading.get_ident()
    assert monitor._persistent_read_conn is None


def test_paused_monitor_does_not_open_connection():
    db = _Db()
    monitor = DataUpdateMonitor(_DataService(db), enabled=False)
    monitor.start()
    time.sleep(0.03)
    monitor.stop()
    assert monitor.wait(2000)
    assert db.open_count == 0


def test_admin_monitor_does_not_hold_connection_needed_for_manual_rotation():
    db = _Db()
    service = _DataService(db)
    service._runtime_role = "admin"
    monitor = DataUpdateMonitor(service, enabled=True)

    with monitor._persistent_read_scope():
        monitor._poll_once(force_emit=False, force_sources=[], run_maintenance=False)

    assert db.open_count == 0


def test_runtime_role_change_to_admin_closes_existing_monitor_connection():
    db = _Db()
    service = _DataService(db)
    monitor = DataUpdateMonitor(service, enabled=True)

    with monitor._persistent_read_scope():
        pass
    connection = db.connections[0]
    service._runtime_role = "admin"
    with monitor._persistent_read_scope():
        pass

    assert connection.closed is True
    assert db.open_count == 1


def test_database_rotation_is_blocked_by_doctor_session_lock(tmp_path):
    manager = object.__new__(DatabaseManager)
    manager.baza_dir = str(tmp_path)

    blockers = manager._rotation_blocking_role_lock_paths()

    assert set(blockers) == {
        "doctor",
        "nurse",
        "nurse_emergency",
        "operblock",
        "operblock_emergency",
        "operblock_planned",
    }
    assert Path(blockers["doctor"]) == tmp_path / "session_locks" / "doctor.lock"
    assert Path(blockers["operblock_planned"]) == tmp_path / "session_locks" / "operblock_planned.lock"


def test_monitor_opens_and_closes_connection_in_its_own_thread():
    db = _Db()
    service = _DataService(db)
    monitor = DataUpdateMonitor(service, poll_interval_sec=0.5, enabled=True)
    monitor.start()
    deadline = time.monotonic() + 2.0
    while db.open_count == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    monitor.stop()
    assert monitor.wait(2000)

    assert db.open_count == 1
    conn = db.connections[0]
    assert conn.closed is True
    assert conn.open_thread_id == conn.close_thread_id
    assert conn.open_thread_id != threading.get_ident()


def test_monitor_requires_new_observation_after_pause_even_if_old_poll_finishes_late():
    from rem_card.services.observed_change import snapshot_is_current

    monitor = DataUpdateMonitor(_DataService(_Db()), enabled=True)
    service = SimpleNamespace(get_observed_change_state=monitor.get_change_state)
    monitor._set_last_seen_id(42, observed_refresh_seq=0)
    assert snapshot_is_current(service, 42)
    monitor.set_enabled(False)
    assert monitor.get_change_state()["change_id"] == 42
    assert not snapshot_is_current(service, 42)
    monitor.set_enabled(True)
    monitor._set_last_seen_id(42, observed_refresh_seq=0)
    assert not snapshot_is_current(service, 42)
    monitor._set_last_seen_id(42, observed_refresh_seq=monitor.get_change_state()["refresh_request_seq"])
    assert snapshot_is_current(service, 42)
    monitor.stop()
    assert not snapshot_is_current(service, 42)


def test_rotation_pause_waits_until_monitor_connection_is_closed():
    db = _Db()
    service = _DataService(db)
    monitor = DataUpdateMonitor(service, poll_interval_sec=0.5, enabled=True)
    monitor.start()
    deadline = time.monotonic() + 2.0
    while db.open_count == 0 and time.monotonic() < deadline:
        time.sleep(0.01)

    assert monitor.pause_and_wait(2.0) is True
    first = db.connections[0]
    assert first.closed is True
    assert first.open_thread_id == first.close_thread_id

    monitor.set_enabled(True)
    deadline = time.monotonic() + 2.0
    while db.open_count < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    monitor.stop()
    assert monitor.wait(2000)

    assert db.open_count == 2


@pytest.mark.parametrize("role", ["doctor", "nurse"])
def test_monitor_replaces_reader_only_after_consecutive_native_busy_polls(tmp_path, monkeypatch, role):
    path = str(tmp_path / "central.db")
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("CREATE TABLE change_log(id INTEGER PRIMARY KEY, entity_name TEXT, entity_id, admission_id)")
    writer.execute("INSERT INTO change_log VALUES(1,'vitals',1,7)")
    manager = object.__new__(DatabaseManager)
    manager._thread_state = threading.local()
    manager.db_path = path
    manager._closed = False
    manager._local_replica = None
    manager._last_seen_change_cursor = 1
    manager._last_locked_read_log_ts = 0
    manager._open_readonly_central_connection = lambda: sqlite3.connect(path, timeout=0)
    monkeypatch.setattr("rem_card.data.dao.db_manager.READ_LOCK_RETRY_DELAY_SEC", 0)
    service = _DataService(manager)
    service._runtime_role = role
    service.get_latest_change_id = manager.get_latest_change_id
    service.fetch_changes_since = manager.fetch_changes_since
    monitor = DataUpdateMonitor(service)
    metrics = []
    monkeypatch.setattr("rem_card.services.data_update_monitor.record_metric",
                        lambda name, value, **fields: metrics.append((name, value)))

    def poll():
        with monitor._persistent_read_scope():
            monitor._poll_once(force_emit=False, force_sources=[], run_maintenance=False)

    try:
        poll()
        original = monitor._persistent_read_conn
        reader = object.__new__(ReadCoordinator)
        facade = RemCardService.__new__(RemCardService)
        facade.data_service = SimpleNamespace(db=manager, get_observed_change_state=monitor.get_change_state,
                                              get_latest_change_id=manager.get_latest_change_id)
        reader.remcard_service = facade
        snapshot = {"version": 1}
        reader.get_cached_card = reader.get_cached_vitals = reader.get_cached_patient_scope = lambda key: snapshot
        key = ("patient", 7)
        checks = [reader.get_current_cached_card, reader.get_current_cached_vitals, reader.get_current_cached_patient_scope]
        reader._cache_version_validation = {"card": (0, 1)}
        assert reader._cache_validation_covers_monitor("card") == (True, 1)
        writer.execute("BEGIN EXCLUSIVE")
        poll()
        assert reader._cache_validation_covers_monitor("card") == (False, None)
        writer.rollback()
        poll()
        assert reader._cache_validation_covers_monitor("card") == (True, 1)
        assert all(check(key) is snapshot for check in checks)
        writer.execute("INSERT INTO change_log VALUES(2,'vitals',2,7)")
        writer.execute("BEGIN EXCLUSIVE")
        monitor.request_refresh()
        poll()
        assert monitor._persistent_read_conn is original
        poll()
        assert monitor.get_change_state()["refresh_observed_seq"] == 0
        assert reader._cache_validation_covers_monitor("card") == (False, None)
        assert all(check(key) is None for check in checks)
        assert monitor._persistent_read_conn is None
        assert [n for n, _ in metrics if n.startswith("monitor_reader_")] == ["monitor_reader_discarded"]
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            original.execute("SELECT 1")
        writer.rollback()
        poll()
        assert monitor._last_seen_id == 2
        assert monitor.get_change_state()["refresh_observed_seq"] == 1
        assert reader._cache_validation_covers_monitor("card") == (False, 2)
        assert all(check(key) is None for check in checks)
        snapshot["version"] = 2
        assert all(check(key) is snapshot for check in checks)
        assert len([v for n, v in metrics if n == "monitor_reader_recovered_ms" and v >= 0]) == 1
        replacement = monitor._persistent_read_conn
        assert replacement is not None and replacement is not original

        def local_writer(*_args):
            raise sqlite3.OperationalError("database is locked: waiting for a local writer")

        manager._fetch_one_central_with_retry = local_writer
        poll()
        poll()
        assert monitor._persistent_read_conn is replacement
        assert reader._cache_validation_covers_monitor("card") == (False, None)
        assert [n for n, _ in metrics if n.startswith("monitor_reader_")] == [
            "monitor_reader_discarded", "monitor_reader_recovered_ms"]
    finally:
        writer.close()
        monitor._close_persistent_read_connection()
