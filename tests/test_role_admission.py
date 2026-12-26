import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from rem_card.app import role_admission as admission, startup_db_guard as guard
from rem_card.app.startup_check_worker import StartupCheckAborted, run_startup_probe, startup_check_runner


@pytest.fixture(autouse=True)
def clean_admission():
    admission.invalidate_role_admission()
    yield
    admission.invalidate_role_admission()


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "archiv" / "rao_journal.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE example(value TEXT)")
        conn.execute("INSERT INTO example VALUES ('synthetic')")
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES (1), (1012)")
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
    monkeypatch.setattr(guard, "resolve_baza_dir", lambda: str(tmp_path))
    monkeypatch.setattr(guard, "_load_or_create_client_policy", lambda *args: None)
    monkeypatch.setattr(guard, "write_audit_event", lambda *args, **kwargs: None)
    return path


def _runner():
    calls = []
    def check(path):
        calls.append("full")
        check.admission_receipt = None
        ok, result, corrupt = guard._check_quick_direct(path, capture_admission=True)
        if ok and result != "ok":
            check.admission_receipt = json.loads(result)
            result = "ok"
        return ok, result, corrupt
    def light(path):
        calls.append("light")
        ok, result, _ = admission.read_only_admission_probe(path)
        return json.loads(result) if ok else None
    check.admission_probe = light
    check.check_cancelled = lambda: None
    check.calls = calls
    return check


def _enter(runner, role="doctor"):
    with startup_check_runner(runner):
        return guard.run_startup_db_guard(role)


@pytest.mark.parametrize("attempts", [1, 3])
def test_busy_source_waits_only_between_checks(database, attempts):
    from rem_card.app.sqlite_shared import FileWriteLock

    # Persistent metadata from a previous migration must not extend normal retries.
    stale = FileWriteLock(str(database.with_name("db.lock")))
    assert stale.acquire("previous", "schema_init")
    assert stale.release()
    probes, waits = [], []

    def busy(path):
        probes.append(path)
        return False, "database is locked", False

    busy.wait_for_access = waits.append
    with startup_check_runner(busy):
        result = guard._check_quick_with_retries(
            str(database), baza_dir=str(database.parent.parent), role="doctor", attempts=attempts)
    assert result == (False, "database is locked", False)
    assert probes == [str(database)] * attempts
    assert waits == [2.0] * (attempts - 1)


@pytest.mark.parametrize("stage", ["snapshot", "profile", "confirmation", "policy_changed"])
def test_migration_restarts_admission_without_reusing_old_snapshot(database, monkeypatch, stage):
    from rem_card.app.sqlite_shared import FileWriteLock
    from rem_card.app.startup_snapshot import _WRITER_BUSY

    writer = FileWriteLock(str(database.with_name("db.lock")))
    runner = _runner()
    runner.requires_confirmation = True
    policies, checks, discarded = [], [], []

    def policy(_root, role):
        policies.append(role)
        if stage == "policy_changed" and len(policies) == 2:
            raise guard.StartupPolicyError("Требуется новая версия")

    def scan(path):
        checks.append(path)
        if len(checks) == 1:
            if stage != "confirmation":
                assert writer.acquire("other", "schema_init")
            if stage == "snapshot":
                return _WRITER_BUSY
            runner.startup_snapshot = {"old": True}
        return runner(path)

    def finish_migration(_seconds):
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("INSERT INTO schema_migrations VALUES (2)")
        assert writer.release()

    def discard():
        if getattr(runner, "startup_snapshot", None):
            discarded.append(runner.startup_snapshot)
            runner.startup_snapshot = None

    original_probe = runner.admission_probe

    def confirm(path):
        if stage == "confirmation" and len(checks) == 1:
            assert writer.acquire("other", "schema_init")
            finish_migration(0)
        return original_probe(path)

    monkeypatch.setattr(guard, "_load_or_create_client_policy", policy)
    monkeypatch.setattr(guard, "_check_quick", scan)
    runner.wait_recovery_lock = finish_migration
    runner.discard_snapshot = discard
    runner.admission_probe = confirm
    try:
        result = _enter(runner, "nurse")
    finally:
        writer.release()
    assert policies == ["nurse", "nurse"]
    assert discarded == ([] if stage == "snapshot" else [{"old": True}])
    receipt, _ = admission.recent_admission(str(database))
    if stage == "policy_changed":
        assert not result.ok and result.user_message == "Требуется новая версия"
        assert receipt is None and len(checks) == 1 and admission.HANDOFF_ENV not in os.environ
    else:
        assert result.ok and len(checks) == 2
        assert receipt["state"]["migration"] == 2 and receipt["snapshot"] is None


def test_schema_wait_is_bounded_and_leaves_other_owner_intact(database, monkeypatch):
    from rem_card.app import startup_check_worker
    from rem_card.app.sqlite_shared import FileWriteLock, db_writer_busy
    from rem_card.app.startup_snapshot import _WRITER_BUSY

    writer = FileWriteLock(str(database.with_name("db.lock")))
    assert writer.acquire("other", "schema_migration")
    runner = _runner()
    waits = []
    runner.wait_recovery_lock = waits.append
    monkeypatch.setattr(startup_check_worker, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    monkeypatch.setattr(guard, "_check_quick", lambda _path: _WRITER_BUSY)
    try:
        with pytest.raises(StartupCheckAborted, match="Обновление базы") as error:
            _enter(runner)
        assert error.value.reason == "migration_timeout"
        assert sum(waits) == pytest.approx(60) and db_writer_busy(writer.lock_path)
        assert admission.HANDOFF_ENV not in os.environ
    finally:
        writer.release()


def test_migration_during_profile_open_waits_past_normal_deadline_and_drops_handoff(database, monkeypatch):
    from rem_card.app import startup_check_worker
    from rem_card.app.sqlite_shared import FileWriteLock
    from rem_card.data.dao import db_manager

    runner = _runner()
    assert _enter(runner).ok and admission.HANDOFF_ENV in os.environ
    manager = SimpleNamespace(runtime_context=SimpleNamespace(is_network=True),
                              _record_startup_metric=lambda *_args: None,
                              _startup_pre_connect_fingerprint={"old": True})
    lock = FileWriteLock(str(database.with_name("db.lock")))
    writer = FileWriteLock(lock.lock_path)
    waits = []

    def advance(seconds):
        waits.append(seconds)
        if sum(waits) >= 18:
            assert writer.release()

    clock = SimpleNamespace(monotonic=lambda: sum(waits), perf_counter=lambda: sum(waits), sleep=advance)
    monkeypatch.setattr(db_manager, "time", clock)
    monkeypatch.setattr(db_manager, "CONNECTION_PROFILE_LOCK_TIMEOUT_SEC", 12)
    monkeypatch.setattr(startup_check_worker, "time", clock)
    assert writer.acquire("other", "schema_init")
    try:
        with startup_check_runner(runner):
            db_manager.DatabaseManager._acquire_connection_profile_lock(manager, lock, "self")
        lock.assert_owned()
        assert sum(waits) == 18 and manager._startup_pre_connect_fingerprint is None
        assert admission.HANDOFF_ENV not in os.environ and admission.recent_admission(str(database))[0] is None
    finally:
        lock.release()
        writer.release()


@pytest.fixture
def cancel_during_access_wait():
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from rem_card.ui.shared.startup_check import role_startup_check_runner

    app = QApplication.instance() or QApplication([])
    cancel = threading.Event()
    messages = []

    def preparing(message):
        messages.append((message, threading.get_ident()))
        if message == "Восстановление доступа к общей базе данных…" or "обновление базы" in message:
            # Only a responsive GUI loop will process this cancellation.
            QTimer.singleShot(0, cancel.set)

    runner = role_startup_check_runner(cancel, preparing)
    runner.messages = messages
    yield runner
    app.processEvents()


def test_exclusive_sqlite_before_snapshot_shows_access_wait_and_accepts_cancel(database, cancel_during_access_wait):
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(StartupCheckAborted, match="Вход отменён"):
            _enter(cancel_during_access_wait)
        assert writer.in_transaction
    assert admission.recent_admission(str(database))[0] is None


@pytest.mark.parametrize("stage", ["profile", "migration"])
@pytest.mark.parametrize("source", ["clinical", "schema_init"])
def test_bootstrap_writer_wait_accepts_cancel_and_closes_partial_connection(
        database, cancel_during_access_wait, monkeypatch, stage, source):
    from dataclasses import replace
    from rem_card.app import schema_migration_guard
    from rem_card.app.db_runtime_context import build_emergency_runtime_context
    from rem_card.app.sqlite_shared import FileWriteLock, db_writer_busy
    from rem_card.data.dao import db_manager

    context = replace(build_emergency_runtime_context(str(database.parent.parent)),
                      mode="network", is_network=True, is_emergency=False)
    monkeypatch.setattr(db_manager, "get_client_id", lambda: "synthetic")
    monkeypatch.setattr(db_manager, "CONNECTION_PROFILE_LOCK_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(schema_migration_guard, "database_upgrades_disabled", lambda: False)
    monkeypatch.setattr(schema_migration_guard, "SCHEMA_MIGRATION_LOCK_TIMEOUT_SEC", 1.0)
    blocker = FileWriteLock(context.medical_db_lock_path)
    opened = []

    def block_after_profile(manager):
        opened.append(manager._remcard_conn)
        assert blocker.acquire("other", source)

    monkeypatch.setattr(db_manager.DatabaseManager, "_verify_quick_integrity_or_restore", block_after_profile)
    if stage == "profile":
        assert blocker.acquire("other", source)
    try:
        with startup_check_runner(cancel_during_access_wait), pytest.raises(StartupCheckAborted) as error:
            db_manager.DatabaseManager(str(database), runtime_context=context, role="doctor")
        assert error.value.reason == "cancelled" and not error.value.cleanup_failed
        text, thread = cancel_during_access_wait.messages[-1]
        assert ("обновление базы" in text) == (source == "schema_init")
        assert thread == threading.get_ident()
        assert db_writer_busy(context.medical_db_lock_path)
        if stage == "migration":
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                opened[0].execute("SELECT 1")
        else:
            assert not opened
    finally:
        blocker.release()


def test_ordinary_writes_reuse_full_scan_and_keep_original_timestamp(database):
    runner = _runner()
    assert _enter(runner).ok
    first, _ = admission.recent_admission(str(database))
    assert first
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("INSERT INTO example VALUES (?)", ("synthetic" * 15000,))
    assert _enter(runner, "nurse").ok
    second, _ = admission.recent_admission(str(database))
    assert second is first
    assert runner.calls == ["full", "light"]
    handoff = json.loads(os.environ[admission.HANDOFF_ENV])
    assert handoff["check_mode"] == "recent"
    assert handoff["full_checked_at_epoch"] == first["checked_at_epoch"]
    from rem_card.data.dao.db_manager import DatabaseManager
    manager = DatabaseManager.__new__(DatabaseManager)
    matched, _ = manager._startup_guard_quickcheck_matches(handoff)
    assert matched
    assert manager._startup_quickcheck_skipped_ts == int(first["checked_at_epoch"])
    admission.invalidate_role_admission()
    os.environ[admission.HANDOFF_ENV] = json.dumps(handoff)
    assert not manager._startup_guard_quickcheck_matches(handoff)[0]


def test_expiry_is_not_extended_by_repeated_role_entries(database, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(admission, "time", SimpleNamespace(monotonic=lambda: now[0]))
    # Guard's clock must match the cache clock, without changing Python's clock.
    monkeypatch.setattr(guard, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    runner = _runner()
    assert _enter(runner).ok
    now[0] = 100.0 + 16 * 60
    assert _enter(runner, "nurse").ok
    now[0] = 100.0 + admission.ADMISSION_TTL_SEC
    assert _enter(runner).ok
    assert runner.calls == ["full", "light", "full"]


@pytest.mark.parametrize("cached", [False, True])
def test_expiry_during_profile_application_performs_full_scan_before_handoff(database, monkeypatch, cached):
    epoch = [time.time()]
    monotonic = [100.0]
    clock = SimpleNamespace(time=lambda: epoch[0], monotonic=lambda: monotonic[0])
    monkeypatch.setattr(admission, "time", clock)
    monkeypatch.setattr(guard, "time", clock)
    runner = _runner()
    assert _enter(runner).ok
    original = epoch[0]
    if cached:
        # Model a protected cache receipt consumed by a fresh process.
        admission.invalidate_role_admission()
        normal_check = runner
        forced = []

        def cached_check(path):
            forced.append(cached_check.force_full_scan)
            result = normal_check(path)
            cached_check.admission_receipt = normal_check.admission_receipt
            cached_check.full_checked_at_epoch = None if cached_check.force_full_scan else original
            return result

        cached_check.force_full_scan = False
        cached_check.requires_confirmation = True
        cached_check.admission_probe = normal_check.admission_probe
        runner = cached_check
    epoch[0] += admission.ADMISSION_TTL_SEC - 1
    monotonic[0] += admission.ADMISSION_TTL_SEC - 1
    apply_profile = guard._apply_network_safe_profile_with_lock

    def profile_then_expire(**kwargs):
        result = apply_profile(**kwargs)
        epoch[0] += 2
        monotonic[0] += 2
        return result

    monkeypatch.setattr(guard, "_apply_network_safe_profile_with_lock", profile_then_expire)
    assert _enter(runner, "nurse").ok
    if cached:
        assert forced == [False, True]
    else:
        assert runner.calls == ["full", "light", "full"]
    receipt, _ = admission.recent_admission(str(database))
    assert receipt and receipt["checked_at_epoch"] == epoch[0]
    handoff = json.loads(os.environ[admission.HANDOFF_ENV])
    assert handoff["full_checked_at_epoch"] == epoch[0]


def test_expired_full_handoff_is_rejected_even_with_fresh_handoff_timestamp(database, monkeypatch):
    from rem_card.data.dao.db_manager import DatabaseManager
    runner = _runner()
    assert _enter(runner).ok
    handoff = json.loads(os.environ[admission.HANDOFF_ENV])
    handoff["check_mode"] = "full"
    handoff["full_checked_at_epoch"] = time.time() - admission.ADMISSION_TTL_SEC
    os.environ[admission.HANDOFF_ENV] = json.dumps(handoff)
    manager = DatabaseManager.__new__(DatabaseManager)
    assert not manager._startup_guard_quickcheck_matches(handoff)[0]
    assert guard._admission_handoff_mode(SimpleNamespace(requires_confirmation=True), None, False) == "admission"


@pytest.mark.parametrize("change", ["schema", "migration", "revision", "replacement", "quarantine", "profile", "recovery"])
def test_changed_database_requires_full_scan(database, change):
    from rem_card.app.unified_db_schema import SCHEMA_FASTPATH_META_KEY
    runner = _runner()
    assert _enter(runner).ok
    if change == "replacement":
        replacement = database.with_name("replacement.db")
        replacement.write_bytes(database.read_bytes())
        os.replace(replacement, database)
    elif change == "quarantine":
        folder = database.parent.parent / "quarantine" / "shared_db"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "synthetic_failure").write_text("synthetic")
    elif change == "recovery":
        (database.parent.parent / "locks" / "recovery.lock").write_text("synthetic")
    else:
        with closing(sqlite3.connect(database)) as conn, conn:
            if change == "schema":
                conn.execute("CREATE TABLE changed(value TEXT)")
            elif change == "migration":
                conn.execute("INSERT INTO schema_migrations VALUES (2)")
            elif change == "revision":
                conn.execute("INSERT INTO meta VALUES (?, 'changed')", (SCHEMA_FASTPATH_META_KEY,))
            else:
                conn.execute("PRAGMA journal_mode=WAL")
    assert _enter(runner, "nurse").ok
    assert runner.calls == ["full", "light", "full"]


def test_unavailable_probe_never_grants_entry_or_requests_recovery(database, monkeypatch):
    runner = _runner()
    assert _enter(runner).ok
    database.unlink()
    monkeypatch.setattr(guard, "_check_quick_with_retries", lambda *a, **kw: (False, "database file does not exist", False))
    monkeypatch.setattr(guard, "recover_shared_db_with_locks", lambda **kw: pytest.fail("missing DB recovery"))
    assert not _enter(runner).ok
    assert admission.recent_admission(str(database))[0] is None
    assert admission.HANDOFF_ENV not in os.environ


@pytest.mark.parametrize("failure", ["policy", "rotation", "profile", "cancel"])
def test_failure_or_cancellation_discards_previous_admission(database, monkeypatch, failure):
    runner = _runner()
    assert _enter(runner).ok
    def failed(*args, **kwargs):
        raise RuntimeError("synthetic failure")
    if failure == "policy":
        monkeypatch.setattr(guard, "_load_or_create_client_policy", failed)
    elif failure == "rotation":
        from unittest.mock import Mock
        gate = Mock()
        gate.acquire.return_value = False
        monkeypatch.setattr(guard, "FileWriteLock", lambda *a, **kw: gate)
    elif failure == "profile":
        monkeypatch.setattr(guard, "_apply_network_safe_profile_with_lock", failed)
    else:
        runner.check_cancelled = lambda: (_ for _ in ()).throw(StartupCheckAborted())
    if failure == "cancel":
        with pytest.raises(StartupCheckAborted):
            _enter(runner)
    else:
        assert not _enter(runner).ok
    assert admission.recent_admission(str(database))[0] is None
    assert admission.HANDOFF_ENV not in os.environ
    if failure in {"policy", "rotation", "cancel"}:
        assert runner.calls == ["full"]


def test_unreliable_file_identity_disables_reuse_only(database, monkeypatch):
    def unsupported(*args):
        raise ValueError("synthetic missing file identity")
    monkeypatch.setattr(admission, "file_identity", unsupported)
    runner = _runner()
    assert _enter(runner).ok
    assert _enter(runner).ok
    assert runner.calls == ["full", "full"]


def test_path_change_and_process_change_cannot_reuse(database, monkeypatch):
    runner = _runner()
    assert _enter(runner).ok
    receipt, _ = admission.recent_admission(str(database))
    receipt["pid"] = -1
    assert admission.recent_admission(str(database))[0] is None
    assert _enter(runner).ok
    assert admission.recent_admission(str(database.parent / "other.db"))[0] is None


def test_error_during_scan_cannot_republish_admission(database, monkeypatch):
    runner = _runner()
    original = guard.run_quick_check
    def scan(conn):
        result = original(conn)
        admission.invalidate_role_admission()
        return result
    monkeypatch.setattr(guard, "run_quick_check", scan)
    assert _enter(runner).ok
    assert admission.recent_admission(str(database))[0] is None
    assert admission.HANDOFF_ENV not in os.environ


@pytest.mark.parametrize("message,expected", [
    ("database disk image is malformed", "corruption"),
    ("schema incompatible", "schema_incompatible"),
    ("client_policy min_client_version", "policy_block"),
])
def test_runtime_database_failure_discards_admission(database, message, expected):
    from rem_card.services.data_service import DataService
    runner = _runner()
    assert _enter(runner).ok
    service = SimpleNamespace()
    category = DataService._handle_database_access_failure(
        service, sqlite3.DatabaseError(message), source="synthetic")
    assert category == expected
    assert admission.recent_admission(str(database))[0] is None


def test_direct_failure_discards_admission_before_report_delivery(database, monkeypatch):
    from rem_card.app import db_availability
    from rem_card.services import crash_reports
    runner = _runner()
    assert _enter(runner).ok
    def capture(*args, **kwargs):
        assert admission.recent_admission(str(database))[0] is None
        return None
    monkeypatch.setattr(crash_reports, "capture_database_failure", capture)
    monkeypatch.setattr(db_availability, "_publish_direct_central_failure", lambda event: True)
    monkeypatch.setattr(db_availability, "_incident_active", False)
    monkeypatch.setattr(db_availability, "_warning_presented_for_incident", False)
    db_availability.notify_database_unavailable(
        sqlite3.OperationalError("disk i/o error"), logger=SimpleNamespace(error=lambda *a, **kw: None),
        database_path=str(database), runtime_mode="network")
    assert admission.HANDOFF_ENV not in os.environ


@pytest.mark.parametrize("reason", ["timeout", "cancelled"])
def test_blocked_light_child_can_be_aborted_and_releases_database(database, reason):
    import multiprocessing
    conn = sqlite3.connect(database)
    conn.execute("BEGIN EXCLUSIVE")
    cancel = threading.Event()
    timer = threading.Timer(1.2, cancel.set) if reason == "cancelled" else None
    if timer:
        timer.start()
    try:
        with pytest.raises(StartupCheckAborted) as error:
            run_startup_probe(str(database), cancel, admission_mode="light", timeout=1.2 if reason == "timeout" else 20)
        assert error.value.reason == reason
        assert not [p for p in multiprocessing.active_children() if p.name == "RemCardStartupCheck"]
    finally:
        if timer:
            timer.cancel()
        conn.close()
    moved = database.with_name("after_cancel.db")
    database.rename(moved)
    with closing(sqlite3.connect(moved, timeout=0.1)) as check, check:
        check.execute("BEGIN EXCLUSIVE")


def test_real_child_full_and_light_probes_release_handles_and_do_not_write(database):
    before = database.read_bytes()
    cancel = threading.Event()
    full = run_startup_probe(str(database), cancel, admission_mode="full")
    light = run_startup_probe(str(database), cancel, admission_mode="light")
    assert full[0] and light[0]
    assert json.loads(full[1]) == json.loads(light[1])
    assert database.read_bytes() == before
    with closing(sqlite3.connect(database, timeout=0.1)) as conn, conn:
        conn.execute("BEGIN EXCLUSIVE")
    assert run_startup_probe(str(database.parent / "missing.db"), cancel, admission_mode="light")[0] is False


def test_actual_qt_role_runner_uses_child_and_keeps_timers_alive(database):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from rem_card.ui.shared.startup_check import role_startup_check_runner
    app = QApplication.instance() or QApplication([])
    preparing, ticks = [], []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        runner = role_startup_check_runner(threading.Event(), preparing.append)
        result = _enter(runner)
        assert result.ok, result.technical_reason
        assert _enter(runner, "nurse").ok
        assert preparing[0] == "Создание проверенной копии базы…"
        assert preparing[-1] == "Проверка доступности базы…"
        assert len(ticks) > 10
    finally:
        timer.stop()
        app.processEvents()


def test_busy_snapshot_fallback_keeps_a_live_admission_without_seed(database):
    from PySide6.QtWidgets import QApplication
    from rem_card.app.local_replica_worker import replica_snapshot_gate_path
    from rem_card.app.sqlite_shared import FileWriteLock
    from rem_card.ui.shared.startup_check import role_startup_check_runner
    from rem_card.data.dao.db_manager import DatabaseManager
    app = QApplication.instance() or QApplication([])
    gate = FileWriteLock(replica_snapshot_gate_path(str(database)))
    assert gate.acquire(f"synthetic:{os.getpid()}:other_copy", "synthetic")
    try:
        runner = role_startup_check_runner(threading.Event(), lambda text: None)
        result = _enter(runner)
        assert result.ok, result.technical_reason
        receipt, _ = admission.recent_admission(str(database))
        assert receipt and receipt["snapshot"] is None
        handoff = json.loads(os.environ[admission.HANDOFF_ENV])
        assert handoff["check_mode"] == "admission"
        manager = DatabaseManager.__new__(DatabaseManager)
        assert manager._startup_guard_quickcheck_matches(handoff)[0]
        assert _enter(runner, "nurse").ok
        assert admission.recent_admission(str(database))[0] is receipt
    finally:
        gate.release()
        app.processEvents()
