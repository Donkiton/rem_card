import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from rem_card.app.sqlite_shared import FileWriteLock
from rem_card.services import clinical_write as clinical_write_module
from rem_card.services.clinical_write import clinical_write
from test_clinical_write_journal import _isolated_shared_db


def _interrupted_balances(db, data, tmp_path, hours):
    facade = SimpleNamespace(fluid_service=db)
    path = tmp_path / "local" / "pending.db"
    data.configure_clinical_writes(facade, "nurse", journal_path=path)
    previous_coordinator = data._clinical_writes
    operations = [clinical_write(
        db, "upsert_hourly_output", 12, datetime(2026, 11, 6),
        hour=hour, row_key="urine", target="fluid",
    ) for hour in hours]
    for action in operations:
        previous_coordinator.prepare(action, "balance:12")
    data.configure_clinical_writes(facade, "nurse", journal_path=path)
    return data._clinical_writes, [action.operation_id for action in operations]


def test_recovery_keeps_unknown_without_waiting_for_db_lock_and_clears_committed_receipt(tmp_path, monkeypatch):
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        coordinator, (committed, unresolved) = _interrupted_balances(db, data, tmp_path, [8, 9])
        with db.remcard_transaction(source="synthetic_receipt") as central:
            central.execute(
                "INSERT INTO runtime_write_receipts (operation_id, source, node_id, role) VALUES (?, ?, ?, ?)",
                (committed, "clinical:upsert_hourly_output", db._node_id, "nurse"),
            )
        lock = FileWriteLock(db.medical_db_lock_path)
        assert lock.acquire("clinical-recovery-fixture", "synthetic_recovery")
        try:
            started = time.monotonic()
            report, = coordinator.recover()
            assert time.monotonic() - started < 1.5
            assert report["operation_id"] == unresolved
            assert report["state"] == "unknown" and not report["retryable"]
            assert [(r["operation_id"], r["state"]) for r in coordinator.journal.read()] == [(unresolved, "pending")]
        finally:
            lock.release()
        assert Path(db.medical_db_lock_path).is_file()
        report, = coordinator.recover()
        assert report["state"] == "failed" and report["retryable"]


def test_missing_receipt_stays_unknown_when_writer_probe_fails(tmp_path, monkeypatch):
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        coordinator, (pending_id,) = _interrupted_balances(db, data, tmp_path, [8])

        def disconnected(path):
            assert path == db.medical_db_lock_path
            raise OSError("SMB share unavailable")

        monkeypatch.setattr(clinical_write_module, "db_writer_busy", disconnected)
        report, = coordinator.recover()
        assert report["operation_id"] == pending_id
        assert report["state"] == "unknown" and not report["retryable"]
        assert coordinator.journal.read(pending_id)[0]["state"] == "pending"


def test_recovery_shares_one_busy_timeout_and_uses_local_context(tmp_path, monkeypatch):
    monkeypatch.setattr(clinical_write_module, "_RECOVERY_READ_BUDGET_SEC", 0.1)
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        coordinator, operations = _interrupted_balances(db, data, tmp_path, range(8, 24))
        with closing(sqlite3.connect(db.db_path)) as central:
            central.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            report = coordinator.recover()
            assert time.monotonic() - started < 0.8
        assert [r["operation_id"] for r in report] == operations
        assert all(r["state"] == "unknown" and not r["retryable"] for r in report)
        assert report[0]["admission_id"] == 12 and "Диурез" in report[0]["detail"]
        assert all(r["state"] == "pending" for r in coordinator.journal.read())


def test_recovery_is_off_write_queue_and_delivers_result_on_gui_thread(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        coordinator, (pending_id,) = _interrupted_balances(db, data, tmp_path, [8])
        actual_recover = coordinator.recover
        recovery_started = threading.Event()
        release_recovery = threading.Event()
        write_committed = threading.Event()
        reports = []

        def held_recovery(**kwargs):
            recovery_started.set()
            assert release_recovery.wait(4)
            return actual_recover(**kwargs)

        def live_write():
            with db.remcard_transaction(source="synthetic_live_write") as cursor:
                cursor.execute("INSERT INTO patients (id, full_name) VALUES (10, 'Synthetic')")
            write_committed.set()

        monkeypatch.setattr(coordinator, "recover", held_recovery)
        try:
            assert data.recover_clinical_writes(on_success=lambda report: reports.append((threading.get_ident(), report)))
            assert recovery_started.wait(2)
            assert data.enqueue_write("synthetic_live_write", live_write)
            assert write_committed.wait(2), "the live write still waits behind recovery"
        finally:
            release_recovery.set()
        deadline = time.monotonic() + 2.0
        while not reports and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        (callback_thread, report), = reports
        assert callback_thread == threading.get_ident()
        assert report[0]["operation_id"] == pending_id and report[0]["retryable"]


def test_recovery_skips_an_operation_that_became_active_during_probe(tmp_path, monkeypatch):
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        coordinator, (pending_id,) = _interrupted_balances(db, data, tmp_path, [8])
        coordinator.journal.transition(pending_id, "failed", retryable=True)
        action = coordinator.recovered_action(pending_id)
        check_complete = threading.Event()
        release_check = threading.Event()
        find_state = coordinator._recovery_state

        def delayed_probe(row, probe):
            state = find_state(row, probe)
            check_complete.set()
            assert release_check.wait(3.0)
            return state

        monkeypatch.setattr(coordinator, "_recovery_state", delayed_probe)
        with ThreadPoolExecutor(max_workers=1) as pool:
            report = pool.submit(coordinator.recover)
            try:
                assert check_complete.wait(2.0)
                assert coordinator.prepare(action, "balance:12")
            finally:
                release_check.set()
            assert report.result(timeout=3.0) == []
        assert coordinator.journal.read(pending_id)[0]["state"] == "pending"
