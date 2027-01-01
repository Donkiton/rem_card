import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from rem_card.app.clinical_write_journal import ClinicalWriteJournal, database_generation
from rem_card.app.unified_db_schema import ensure_unified_schema
from rem_card.data.dto.remcard_dto import OrderDTO, PatientStatus, VitalDTO
from rem_card.services.clinical_write import (
    ClinicalJournalUnavailable, ClinicalWriteCoordinator, ClinicalWriteRejected, clinical_write,
)
from rem_card.services.concurrency import EXPECTED_ABSENT, DataConflictError
from rem_card.services.data_service import DataService


class AckLost(Exception):
    outcome_unknown = True


class TestDatabase:
    __test__ = False
    _node_id = "synthetic-client"

    def __init__(self, path):
        self.db_path = str(path)
        self.failure = None
        self.lose_reply = False
        self.fail_after_mutation = False
        self.connection = None
        with closing(sqlite3.connect(path)) as conn:
            ensure_unified_schema(conn)
            conn.execute("CREATE TABLE IF NOT EXISTS synthetic_amount (amount, revision)")
            if not conn.execute("SELECT 1 FROM synthetic_amount").fetchone():
                conn.execute("INSERT INTO synthetic_amount VALUES (0, 0)")
            conn.commit()

    def _current_thread_write_metadata(self):
        return {}

    def run_write_operation(self, operation, *, source, write_options):
        if self.failure is not None:
            raise self.failure
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            self.connection = conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = operation(conn.cursor())
            finally:
                self.connection = None
        if self.lose_reply:
            raise AckLost()
        return result

    def upsert_hourly_output(self, _admission, _date, _hour, _field, delta, *, expected_revision=0):
        row = self.connection.execute("SELECT amount, revision FROM synthetic_amount").fetchone()
        if row[1] != expected_revision:
            raise DataConflictError("stale revision")
        self.connection.execute("UPDATE synthetic_amount SET amount=amount+?, revision=revision+1", (delta,))
        if self.fail_after_mutation:
            return False
        return {"new_value": row[0] + delta, "new_revision": row[1] + 1}

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return (conn.execute("SELECT amount, revision FROM synthetic_amount").fetchone(),
                    conn.execute("SELECT COUNT(*) FROM runtime_write_receipts").fetchone()[0])


@pytest.fixture
def client(tmp_path):
    db = TestDatabase(tmp_path / "central.db")
    journal_path = tmp_path / "local" / "pending.db"
    facade = SimpleNamespace(fluid_service=db)

    def start(new_db=db, role="doctor"):
        return ClinicalWriteCoordinator(
            new_db, SimpleNamespace(fluid_service=new_db),
            ClinicalWriteJournal(journal_path, db.db_path, role),
            database_generation(new_db.db_path), role, DataService._terminal_write_state,
        )

    def action(amount=120, revision=0):
        return clinical_write(facade.fluid_service, "upsert_hourly_output", 12, datetime(2026, 11, 6),
                              8, "urine", amount, expected_revision=revision, target="fluid")

    return db, start, action


@pytest.mark.parametrize("method, label", [
    ("set_nurse_order_mark", "Установка отметки по назначению"),
    ("cancel_nurse_order_mark", "Снятие отметки по назначению"),
])
def test_recovery_distinguishes_setting_and_cancelling_a_mark_without_database(method, label):
    owner = SimpleNamespace(_decode_row=lambda row: ("facade", method, (123,), {}))
    result = ClinicalWriteCoordinator._report_context(owner, {})
    assert result["label"] == label
    assert result["detail"] == "Запись №123"


@pytest.mark.parametrize("as_kwargs", [True, False])
def test_night_balance_notice_uses_the_same_calendar_day_as_the_write(as_kwargs):
    from rem_card.services.clinical_write import clinical_action_context

    shift = datetime(2026, 11, 6, 8)
    args = () if as_kwargs else (12, shift, 2, "urine", 60)
    kwargs = dict(admission_id=12, shift_date=shift, hour=2, row_key="urine", value=60) if as_kwargs else {}
    context, _ = clinical_action_context("upsert_hourly_output", args, kwargs)
    assert context == {"admission_id": 12, "detail": "07.11.2026 · 02:00 · Диурез"}


@pytest.mark.parametrize("resolution", ["discard", "reconcile", "unknown"])
def test_locked_status_change_does_not_make_conflict_retryable(client, resolution):
    db, start, action = client
    writer = start()
    command = action()
    writer.prepare(command, "balance:12")
    assert not command.discard()
    with closing(sqlite3.connect(writer.journal.path, isolation_level=None)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        writer.failed(command.operation_id, AckLost() if resolution == "unknown" else DataConflictError("stale"))
        lock.rollback()
    assert writer.journal.read()[0]["state"] == "pending"
    with pytest.raises(ClinicalJournalUnavailable):
        writer.prepare(command, "balance:12")
    if resolution == "reconcile":
        entry, = writer.recover()
        assert entry["state"] == "conflict" and not entry["retryable"]
    if resolution == "unknown":
        assert not command.discard() and writer.journal.read()
    else:
        assert command.discard() and not writer.journal.read()
    assert db.state() == ((0, 0), 0)


def test_restart_offers_explicit_retry_and_keeps_role_scope(client):
    db, start, action = client
    writer = start()
    writer.prepare(action(), "balance:12")
    assert db.state() == ((0, 0), 0)
    assert start(role="nurse").recover() == []
    assert db.state() == ((0, 0), 0)
    assert writer.recover() == []
    reopened = start()
    report, = reopened.recover()
    assert report["state"] == "failed" and report["retryable"]
    assert report["admission_id"] == 12
    assert db.state() == ((0, 0), 0)
    pending = reopened.recovered_action(report["operation_id"])
    reopened.prepare(pending, "balance:12")()
    assert db.state() == ((120, 1), 1)
    assert start().recover() == []
    assert db.state() == ((120, 1), 1)


@pytest.mark.parametrize("role,mark", [
    ("nurse", "nurse_executed"), ("nurse", "nurse_not_executed"), ("doctor", "nurse_executed"),
    ("doctor", "nurse_not_executed"),
])
def test_recovery_closes_only_superseded_order_mark(client, role, mark):
    db, start, _ = client
    writer = start(role=role)
    _seed_mark_fixture(db, writer)
    method = f"set_{role}_order_mark"
    first = clinical_write(writer.facade, method, 15, mark, expected_version=0, marked_at=datetime(2026, 1, 1, 9))
    writer.prepare(first, "mark")
    writer.failed(first.operation_id, sqlite3.OperationalError("database is locked"))
    assert start(role=role).recover()[0]["retryable"]
    later = datetime(2026, 1, 1, 9, 0, 7, 123456)
    repeat = clinical_write(writer.facade, method, 15, mark, expected_version=0, marked_at=later)
    writer.prepare(repeat, "mark")()
    assert start(role=role).recover() == []
    assert not writer.journal.read()
    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT version,comment,actual_time FROM administrations").fetchall() == [
            (1, mark, later.isoformat()),
        ]
        assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [(repeat.operation_id,)]


def _seed_mark_fixture(db, writer):
    from rem_card.services.order_domain_service import OrderDomainService

    with closing(sqlite3.connect(db.db_path)) as conn, conn:
        conn.execute("INSERT INTO patients (id, full_name) VALUES (1,'Synthetic')")
        conn.execute("INSERT INTO admissions (id,patient_id,bed_number,history_number,admission_datetime) "
                     "VALUES (1,1,1,'X','2026-01-01')")
        conn.execute("INSERT INTO orders (id,admission_id,datetime,text,is_committed) "
                     "VALUES (1,1,'2026-01-01','Synthetic',1)")
        conn.execute("INSERT INTO administrations (id,order_id,cell_role,planned_time,status,is_committed) "
                     "VALUES (15,1,'single','2026-01-01T09:00:00','planned',1)")
    db.remcard_transaction = lambda: closing(db.connection.cursor())
    domain = OrderDomainService(db)
    domain._legacy_statuses_sanitized = True
    writer.facade.set_nurse_order_mark = domain.set_nurse_status
    writer.facade.set_doctor_order_mark = domain.set_doctor_status


@pytest.mark.parametrize("case", [
    "legacy_receipt", "other_node", "other_role", "other_method", "earlier", "other_mark",
    "performer", "undo", "changed_time", "cancelled_order", "newer_cell", "no_receipt",
    "unconfirmed", "wrong_generation", "prior_receipt", "equal_time", "fallback_node",
])
def test_recovery_keeps_order_mark_without_matching_central_proof(client, monkeypatch, case):
    db, start, _ = client
    writer = start(role="nurse")
    _seed_mark_fixture(db, writer)
    if case == "fallback_node":
        db._node_id = "legacy-host:rem_card"
    method = "set_nurse_order_mark"
    first = clinical_write(writer.facade, method, 15, "nurse_executed", expected_version=0,
                           marked_at=datetime(2026, 1, 1, 9, 0, 1))
    writer.prepare(first, "mark")
    writer.failed(first.operation_id, sqlite3.OperationalError("database is locked"))
    repeat = clinical_write(
        writer.facade, method, 15, "nurse_not_executed" if case == "other_mark" else "nurse_executed",
        expected_version=0, marked_at=datetime(2026, 1, 1, 9, 0, {"earlier": 0, "equal_time": 1}.get(case, 7)),
        performer_id=3 if case == "performer" else None,
    )
    writer.prepare(repeat, "mark")()
    mutations = {
        "legacy_receipt": "UPDATE runtime_write_receipts SET request_id=NULL",
        "prior_receipt": "UPDATE runtime_write_receipts SET committed_at='2000-01-01 00:00:00.000'",
        "other_node": "UPDATE runtime_write_receipts SET node_id='another'",
        "other_role": "UPDATE runtime_write_receipts SET role='doctor'",
        "other_method": "UPDATE runtime_write_receipts SET source='clinical:set_doctor_order_mark'",
        "undo": "UPDATE administrations SET version=2, comment='', actual_time=NULL",
        "changed_time": "UPDATE administrations SET actual_time='2026-01-01T09:00:08'",
        "cancelled_order": "UPDATE orders SET status='cancelled'",
        "newer_cell": "INSERT INTO administrations (order_id,cell_role,planned_time,status,is_committed) "
                      "VALUES (1,'single','2026-01-01T09:00:00','planned',1)",
        "no_receipt": "DELETE FROM runtime_write_receipts",
    }
    if case in mutations:
        with closing(sqlite3.connect(db.db_path)) as central, central:
            central.execute(mutations[case])
    reopened = start(role="nurse")
    expected = "conflict"
    if case == "unconfirmed":
        from rem_card.services.clinical_write import _ClinicalRecoveryProbe

        monkeypatch.setattr(_ClinicalRecoveryProbe, "_shared_writer_active", lambda self: True)
        expected = "unknown"
    if case == "wrong_generation":
        reopened.generation = "different"
        expected = "wrong_database"
    report, = reopened.recover()
    assert report["state"] == expected and not report["retryable"]
    row, = reopened.journal.read()
    assert row["operation_id"] == first.operation_id


def test_order_mark_recovery_defers_until_parent_order_is_published_again(client):
    db, start, _ = client
    writer = start(role="nurse")
    _seed_mark_fixture(db, writer)

    def mark(second):
        return clinical_write(writer.facade, "set_nurse_order_mark", 15, "nurse_executed",
                              expected_version=0, marked_at=datetime(2026, 1, 1, 9, 0, second))

    def publish(value):
        with closing(sqlite3.connect(db.db_path)) as central, central:
            central.execute("UPDATE orders SET status=NULL, is_committed=?", (value,))

    first = mark(1)
    writer.prepare(first, "mark")
    writer.failed(first.operation_id, sqlite3.OperationalError("database is locked"))
    publish(0)
    assert writer.recover()[0]["state"] == "unknown"
    publish(1)
    assert writer.recover()[0]["retryable"]
    writer.prepare(mark(2), "mark")()
    publish(0)
    assert writer.recover()[0]["state"] == "unknown"
    publish(1)
    assert writer.recover() == []


@pytest.mark.parametrize("method", ["set_nurse_order_mark", "cancel_nurse_order_mark", "cancel_doctor_order_mark"])
def test_recovery_rejects_stale_order_mark_even_after_cancellation(client, method):
    db, start, _ = client
    role = "doctor" if "doctor" in method else "nurse"
    writer = start(role=role)
    _seed_mark_fixture(db, writer)
    if method.startswith("set_"):
        action = clinical_write(writer.facade, method, 15, "nurse_executed",
                                expected_version=0, marked_at=datetime.now())
    else:
        action = clinical_write(writer.facade, method, 15, expected_version=0)
    writer.prepare(action, "mark")
    writer.failed(action.operation_id, sqlite3.OperationalError("database is locked"))
    assert start(role=role).recover()[0]["retryable"]
    with closing(sqlite3.connect(db.db_path)) as central, central:
        if method.startswith("set_"):
            central.execute("UPDATE orders SET status='cancelled'")
        else:
            central.execute("UPDATE administrations SET version=1")
    report, = start(role=role).recover()
    assert report["state"] == "conflict" and not report["retryable"]
    assert writer.journal.read()[0]["operation_id"] == action.operation_id


def test_restart_reconciles_lost_acknowledgement_without_duplicate(client):
    db, start, action = client
    writer = start()
    request = action()
    invoke = writer.prepare(request, "balance:12")
    db.lose_reply = True
    with pytest.raises(AckLost) as lost:
        invoke()
    assert writer.failed(request.operation_id, lost.value) == "unknown"
    assert writer.journal.read()[0]["state"] == "unknown"
    assert request.discard() is False
    db.lose_reply = False
    assert start().recover() == []
    assert db.state() == ((120, 1), 1)


def test_retry_reuses_id_and_conflict_leaves_central_value_intact(client):
    db, start, action = client
    writer = start()
    request = action()
    invoke = writer.prepare(request, "balance:12")
    db.failure = sqlite3.OperationalError("database is locked")
    with pytest.raises(sqlite3.OperationalError) as busy:
        invoke()
    assert writer.failed(request.operation_id, busy.value) == "failed"
    assert start().recover()[0]["retryable"] is True
    reopened = start()
    original = reopened.recovered_action(request.operation_id)
    db.failure = None
    assert reopened.prepare(original, "balance:12")()["new_value"] == 120

    stale = action(amount=99)
    with pytest.raises(DataConflictError) as conflict:
        writer.prepare(stale, "balance:12")()
    assert writer.failed(stale.operation_id, conflict.value) == "conflict"
    assert writer.recover()[0]["retryable"] is False
    with pytest.raises(ClinicalJournalUnavailable):
        writer.prepare(stale, "balance:12")
    assert db.state() == ((120, 1), 1)
    assert stale.discard() is True
    assert writer.recover() == []


def test_unknown_rollback_takes_priority_over_validation(client):
    from rem_card.services.clinical_validation import ClinicalValidationError

    db, start, action = client
    writer = start()
    request = action()
    writer.prepare(request, "balance:12")
    error = ClinicalValidationError("invalid input")
    error.outcome_unknown = True
    assert writer.failed(request.operation_id, error) == "unknown"
    assert not request.discard()
    assert writer.journal.read()[0]["state"] == "unknown"
    assert db.state() == ((0, 0), 0)


def test_replacement_at_same_path_is_not_replayed(client, tmp_path):
    db, start, action = client
    start().prepare(action(), "balance:12")
    replacement = tmp_path / "replacement.db"
    TestDatabase(replacement)
    replacement.replace(db.db_path)
    reopened = start()
    report = reopened.recover()
    assert report[0]["state"] == "wrong_database"
    assert reopened.recovered_action(report[0]["operation_id"]) is None
    assert db.state() == ((0, 0), 0)


def test_false_clinical_result_rolls_back_and_keeps_rejected_intent_for_next_login(client):
    db, start, action = client
    writer = start()
    db.fail_after_mutation = True
    command = action()
    with pytest.raises(ClinicalWriteRejected) as rejected:
        writer.prepare(command, "balance:12")()
    writer.failed(command.operation_id, rejected.value)
    assert db.state() == ((0, 0), 0)
    report, = start().recover()
    assert report["state"] == "failed" and not report["retryable"]


def test_concurrent_empty_card_creation_offers_refresh(client):
    db, start, _action = client
    writer = start()
    writer.facade.create_empty_card = lambda *_args, **_kwargs: False
    command = clinical_write(writer.facade, "create_empty_card", 12, datetime(2026, 11, 6), ensure_initial_status=True)
    with pytest.raises(DataConflictError, match="Карта уже создана") as conflict:
        writer.prepare(command, "synthetic_create_card")()
    assert writer.failed(command.operation_id, conflict.value) == "conflict"
    assert db.state() == ((0, 0), 0)
    assert start().recover()[0]["state"] == "conflict"


def test_recovery_keeps_unsure_intent_when_database_cannot_be_checked(client):
    db, start, action = client
    writer = start()
    request = action()
    writer.prepare(request, "balance:12")
    reopened = start()
    with closing(sqlite3.connect(db.db_path)) as central:
        central.execute("BEGIN EXCLUSIVE")
        report, = reopened.recover()
    assert report["state"] == "unknown" and not report["retryable"]
    assert report["admission_id"] == 12
    assert reopened.journal.read()[0]["state"] == "pending"
    with pytest.raises(ClinicalJournalUnavailable):
        reopened.prepare(reopened.recovered_action(request.operation_id), "balance:12")


def test_nested_failure_restores_its_part_of_clinical_transaction():
    from rem_card.data.dao.db_manager import DatabaseManager

    manager = SimpleNamespace(_current_thread_remcard_tx_depth=lambda: 2)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE fixture (value INTEGER)")
        conn.execute("INSERT INTO fixture VALUES (10)")
        cursor = conn.cursor()
        with pytest.raises(RuntimeError, match="injected"), DatabaseManager._clinical_nested_transaction(manager, cursor):
            cursor.execute("UPDATE fixture SET value=20")
            raise RuntimeError("injected")
        assert conn.in_transaction
        assert conn.execute("SELECT value FROM fixture").fetchone()[0] == 10


def test_draft_dto_and_tuple_map_round_trip_without_widget_state(client):
    _db, start, _action = client
    writer = start()
    key = (17, datetime(2026, 11, 6, 11, 30))
    dto = VitalDTO(id=None, admission_id=12, timestamp=key[1], pulse=75)
    request = clinical_write(None, "commit_local_order_draft_for_refresh", 12, key[1],
                             admin_map={key: dto}, dirty_admin_keys={key}, status=PatientStatus.ACTIVE)
    writer.prepare(request, "doctor_commit:12")
    reopened = start()
    restored = reopened.recovered_action(request.operation_id)
    assert restored.args == (12, key[1])
    assert restored.kwargs == request.kwargs
    assert restored.kwargs["admin_map"][key] is not dto


@pytest.mark.parametrize(("method", "args", "kwargs"), [
    ("change_status", (12, PatientStatus.OUT), {"expected_active_event_id": 4, "expected_active_revision": 0}),
    ("change_status", (12, PatientStatus.OUT), {"event_time": datetime(2026, 11, 6, 17)}),
    ("change_status_with_outcome_details", (12, PatientStatus.TRANSFERRED, None),
     {"expected_active_event_id": EXPECTED_ABSENT}),
    ("record_cpr_recovery", (12, None, datetime(2026, 11, 6, 17)), {"expected_active_event_id": EXPECTED_ABSENT}),
    ("rollback_last_status", (12,), {"expected_active_event_id": 4, "expected_active_revision": 0}),
    ("assign_diet_version", (12,), {"version_id": 5}),
    ("commit_local_order_draft_for_refresh", (12, datetime(2026, 11, 6, 8)), {"orders": [OrderDTO(id=5)]}),
])
@pytest.mark.parametrize("already_confirmed_missed", [False, True])
def test_legacy_unverifiable_commands_require_refresh(client, method, args, kwargs, already_confirmed_missed):
    _db, start, _action = client
    writer = start()
    target = "facade" if method in {"assign_diet_version", "commit_local_order_draft_for_refresh"} else "status"
    command = clinical_write(None, method, *args, target=target, **kwargs)
    writer.prepare(command, "synthetic_legacy_command")
    if already_confirmed_missed:
        writer.journal.transition(command.operation_id, "failed", retryable=True)
    report, = start().recover()
    assert report["state"] == "conflict" and report["retryable"] is False


@pytest.mark.parametrize("state", ["pending", "failed", "validation_rejected"])
def test_receipt_is_checked_before_legacy_status_command_is_reported_as_unresolved(client, state):
    db, start, _action = client
    writer = start()
    command = clinical_write(None, "change_status", 12, PatientStatus.OUT, target="status")
    writer.prepare(command, "synthetic_legacy_move")
    writer.journal.transition(command.operation_id, state)
    with closing(sqlite3.connect(db.db_path)) as central, central:
        central.execute("INSERT INTO runtime_write_receipts (operation_id, source, node_id, role) VALUES (?, ?, ?, ?)",
                        (command.operation_id, "clinical:change_status", db._node_id, "doctor"))
    assert start().recover() == []
    assert writer.journal.read() == []


def test_legacy_new_diet_command_can_only_create_a_missing_assignment(client):
    _db, start, _action = client
    writer = start()
    command = clinical_write(None, "assign_diet_version", 12, expected_version=None, version_id=None)
    writer.prepare(command, "synthetic_legacy_diet_assignment")
    received = []
    reopened = start()
    reopened.facade.assign_diet_version = lambda *_args, **kwargs: received.append(kwargs)
    report, = reopened.recover()
    assert report["retryable"]
    recovered = reopened.recovered_action(command.operation_id)
    reopened.prepare(recovered, "synthetic_legacy_diet_assignment")()
    assert received == [{"version_id": None, "expected_version": EXPECTED_ABSENT}]


@contextmanager
def _isolated_shared_db(tmp_path, monkeypatch, *, role):
    from rem_card.app.db_runtime_context import build_operblock_offline_runtime_context
    from rem_card.data.dao import db_manager as db_module

    context = replace(
        build_operblock_offline_runtime_context(str(tmp_path)),
        mode="network", is_network=True, emergency_session_id=None,
        medical_db_lock_path=str(tmp_path / "db.lock"),
    )
    monkeypatch.setattr(db_module, "get_client_id", lambda: "synthetic-clinical-test")
    monkeypatch.setattr(db_module, "LOCAL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("REMCARD_LOCAL_FIRST_SYNC", "0")
    monkeypatch.setenv("REMCARD_LOCAL_OUTBOX_SYNC", "0")
    db = db_module.DatabaseManager(context.medical_db_path, runtime_context=context, role=role)
    data = DataService(db, monitor_enabled=False)
    try:
        yield db, data
    finally:
        assert data.shutdown(timeout=5, application_exit=True)
        assert db.close(timeout_sec=5)


def test_periodic_backup_validation_does_not_delay_queued_hourly_balance(tmp_path, monkeypatch):
    from rem_card.app import sqlite_shared
    from rem_card.app.daily_backup_scheduler import DAILY_BACKUP_ENV
    from rem_card.data.dao import db_manager as db_module
    from rem_card.data.dao.fluids_dao import FluidsDAO
    from rem_card.services.fluid_service import FluidService
    from rem_card.services.shift_service import ShiftService

    monkeypatch.setenv(DAILY_BACKUP_ENV, "0")
    monkeypatch.setenv("REMCARD_BACKGROUND_INTEGRITY_ENABLED", "0")
    monkeypatch.setenv("REMCARD_STARTUP_QUICKCHECK_BACKGROUND_ENABLED", "0")
    monkeypatch.setattr(db_module, "RUNTIME_AUTO_BACKUPS_ENABLED", False)
    shift = datetime(2026, 11, 6, 8)
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        with db.remcard_transaction(source="synthetic_balance_fixture") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (shift.isoformat(),))
            cursor.execute("INSERT INTO fluids (id, admission_id, datetime, urine, revision) "
                           "VALUES (1, 1, ?, 20, 0)", (shift.replace(hour=9).isoformat(),))

        fluid = FluidService(FluidsDAO(db), SimpleNamespace(shift_service=ShiftService()), data)
        facade = SimpleNamespace(fluid_service=fluid)
        data.configure_clinical_writes(facade, "nurse", journal_path=tmp_path / "local" / "pending.db")
        command = clinical_write(
            fluid, "upsert_hourly_output", 1, shift, 9, "urine", 120,
            is_sum=True, expected_revision=0, expected_fluid_id=1, target="fluid",
        )
        checking, release, completed = threading.Event(), threading.Event(), threading.Event()
        results = []
        validate = sqlite_shared.validate_sqlite_file

        def pause_validation(path):
            if threading.current_thread() is db._periodic_backup_timer:
                checking.set()
                assert release.wait(15), "test did not release backup validation"
            return validate(path)

        def finish(state, result):
            results.append((state, result))
            completed.set()

        monkeypatch.setattr(sqlite_shared, "validate_sqlite_file", pause_validation)
        monkeypatch.setattr(db_module, "RUNTIME_AUTO_BACKUPS_ENABLED", True)
        monkeypatch.setattr(db_module, "PERIODIC_BACKUP_RETRY_SEC", 0.01)
        monkeypatch.setattr(db_module, "should_defer_background_io", lambda **kwargs: (False, "", None))
        db._last_backup_ts = 0.0
        db._last_write_activity_ts = 0.0
        backup_dir = Path(db.medical_backups_valid_dir)
        db._request_periodic_backup(source="synthetic_balance_fixture")
        try:
            assert checking.wait(5), "scheduled backup never reached validation"
            assert data.enqueue_write("balance_output:1", command, on_settled=finish)
            assert data._wait_for_write_submissions(5)
            assert command.is_journaled
            assert completed.wait(5), "central confirmation is waiting for backup validation"
            (state, result), = results
            assert state == "committed", result
            assert result["new_value"] == 140.0
            assert Path(db.medical_db_lock_path).is_file()
            assert not sqlite_shared.db_writer_busy(db.medical_db_lock_path)
            assert not list(backup_dir.glob("periodic_*.db"))
            with closing(sqlite3.connect(db.db_path)) as central:
                assert central.execute("SELECT urine, revision FROM fluids").fetchall() == [(140.0, 1)]
                assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [
                    (command.operation_id,),
                ]
        finally:
            worker = db._periodic_backup_timer
            release.set()
            if worker is not None:
                worker.join(timeout=5)
            monkeypatch.setattr(db_module, "RUNTIME_AUTO_BACKUPS_ENABLED", False)

        assert db._periodic_backup_timer is None
        assert data._clinical_writes.journal.read() == []
        snapshot, = backup_dir.glob("periodic_*.db")
        with closing(sqlite3.connect(snapshot)) as backup:
            assert backup.execute("SELECT urine, revision FROM fluids").fetchall() == [(20.0, 0)]
            assert backup.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == []


@pytest.fixture
def queued_lab(tmp_path, monkeypatch):
    from rem_card.data.dao.lab_orders_dao import LabOrdersDAO
    from rem_card.data.dto.lab_orders_dto import LabOrderDTO
    from rem_card.services.lab_orders_service import LabOrdersService

    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        dao = LabOrdersDAO(db)
        event_time = datetime(2026, 11, 6, 11, 30)
        with db.remcard_transaction(source="synthetic_fixture") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (event_time.isoformat(),))
            order_id = dao.save_lab_order(cursor, LabOrderDTO(
                patient_id=1, admission_id=1, analysis_name="Synthetic", created_at=event_time, scheduled_at=event_time,
            ))
        facade = SimpleNamespace(mark_lab_order_completed=LabOrdersService(dao, data).mark_completed)
        journal_path = tmp_path / "local" / "pending.db"
        data.configure_clinical_writes(facade, "nurse", journal_path=journal_path)
        assert data._clinical_writes is not None
        command = clinical_write(facade, "mark_lab_order_completed", order_id,
                                 completed_at=event_time, expected_revision=0)
        yield db, data, command, facade


@pytest.mark.parametrize("flow", ["save", "reopen", "replace", "peer_mark"])
def test_order_deletions_survive_the_real_journal_and_keep_conflict_guards(tmp_path, monkeypatch, flow):
    from rem_card.data.dao.orders_dao import OrdersDAO
    from rem_card.services.order_service import OrderService
    from rem_card.services.remcard_facade import RemCardService

    shift = datetime(2026, 11, 6, 8)
    with _isolated_shared_db(tmp_path, monkeypatch, role="doctor") as (db, data):
        with db.remcard_transaction(source="synthetic_orders_fixture") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (shift.isoformat(),))
            cursor.executemany(
                "INSERT INTO orders (id, admission_id, datetime, text, latin, drug_key, type, status, "
                "is_committed, revision, created_at) "
                "VALUES (?, 1, ?, 'Synthetic order', 'Synthetic order', ?, 'medication', 'active', 1, 0, ?)",
                [(order_id, shift.isoformat(), f"synthetic-{order_id}", shift.isoformat()) for order_id in (1, 2)],
            )

        orders_dao = OrdersDAO(db)
        orders = orders_dao.get_orders(1, shift, only_committed=True)
        deleted = (1,) if flow == "save" else (1, 2)
        if flow in {"replace", "peer_mark"}:
            orders.insert(0, OrderDTO(id=-1, admission_id=1, drug_key="synthetic-replacement",
                                     latin="Synthetic replacement", dose_value=1, created_at=shift))
        facade = SimpleNamespace(_orders=OrderService(orders_dao))
        facade.commit_local_order_draft_for_refresh = RemCardService.commit_local_order_draft_for_refresh.__get__(facade)
        command = clinical_write(
            facade, "commit_local_order_draft_for_refresh", 1, shift,
            orders=orders, deleted_order_ids=deleted, expected_revisions={1: 0, 2: 0},
            admin_map={}, dirty_admin_keys=(), baseline_admin_map={}, expected_active_order_ids=(1, 2),
        )
        journal_path = tmp_path / "local" / "pending.db"
        if flow in {"reopen", "peer_mark"}:
            previous = ClinicalWriteCoordinator(db, facade, ClinicalWriteJournal(journal_path, db.db_path, "doctor"),
                                                database_generation(db.db_path), "doctor", DataService._terminal_write_state)
            previous.prepare(command, "orders_finalize:1")
        if flow == "peer_mark":
            db.run_write_operation(lambda cursor: cursor.execute(
                "INSERT INTO administrations (order_id, cell_role, planned_time, status, is_committed, comment) "
                "VALUES (2, 'single', ?, 'planned', 1, 'nurse_executed')", (shift.isoformat(),),
            ))

        data.configure_clinical_writes(facade, "doctor", journal_path=journal_path)
        if flow in {"reopen", "peer_mark"}:
            recovered, = data._clinical_writes.recover()
            assert recovered["retryable"]
            assert data.retry_recovered_clinical_write(recovered["operation_id"])
        else:
            assert data.enqueue_write("orders_finalize:1", command)
        assert data.shutdown(timeout=5, application_exit=True)

        with closing(sqlite3.connect(db.db_path)) as central:
            states = [row[0] for row in central.execute("SELECT status FROM orders ORDER BY id")]
            receipts = central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall()
        visible = {order.drug_key for order in orders_dao.get_orders(1, shift, only_committed=True)}
        if flow == "peer_mark":
            assert states == ["active", "active"] and receipts == []
            record, = data._clinical_writes.journal.read()
            assert record["state"] == "conflict"
            assert visible == {"synthetic-1", "synthetic-2"}
        else:
            assert states == {"save": ["deleted", "active"], "reopen": ["deleted", "deleted"],
                              "replace": ["deleted", "deleted", "active"]}[flow]
            assert visible == {"save": {"synthetic-2"}, "reopen": set(),
                               "replace": {"synthetic-replacement"}}[flow]
            assert receipts == [(command.operation_id,)]
            assert data._clinical_writes.journal.read() == []


@pytest.mark.parametrize("restart_at", ["both_pending", "parent_committed", "legacy_projection", "parent_discarded"])
def test_order_followup_can_recover_in_sequence_without_qt_callbacks(tmp_path, monkeypatch, restart_at):
    from copy import deepcopy
    from rem_card.data.dao.orders_dao import OrdersDAO
    from rem_card.services.clinical_write import ClinicalOrderDependencyPending, _pack
    from rem_card.services.order_service import OrderConflictError, OrderService
    from rem_card.services.remcard_facade import RemCardService

    shift = datetime(2026, 11, 6, 8)
    with _isolated_shared_db(tmp_path, monkeypatch, role="doctor") as (db, data):
        with db.remcard_transaction(source="synthetic_order_followup") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (shift.isoformat(),))
        dao = OrdersDAO(db)
        facade = SimpleNamespace(_orders=OrderService(dao))
        facade.commit_local_order_draft_for_refresh = RemCardService.commit_local_order_draft_for_refresh.__get__(facade)
        journal_path = tmp_path / "local" / "pending.db"
        data.configure_clinical_writes(facade, "doctor", journal_path=journal_path)
        initial = data._clinical_writes
        draft = dict(
            orders=[OrderDTO(id=-1, admission_id=1, drug_key="synthetic", latin="Synthetic", created_at=shift)],
            deleted_order_ids=(), admin_map={}, dirty_admin_keys=(), baseline_admin_map={},
            expected_revisions={}, expected_active_order_ids=(),
        )
        desired = deepcopy(draft)
        desired["orders"][0].dose_value = 2
        parent = clinical_write(facade, "commit_local_order_draft_for_refresh", 1, shift, **draft)
        child = clinical_write(
            facade, "commit_local_order_followup", 1, shift,
            parent_operation_id=parent.operation_id, submitted=draft, desired=desired,
        )
        initial.prepare(parent, "orders_finalize:1")
        initial.prepare(child, "orders_finalize_followup:1")
        assert [row["operation_id"] for row in initial.journal.read()] == [parent.operation_id, child.operation_id]
        if restart_at in {"parent_committed", "legacy_projection"}:
            projection = initial.apply(parent.operation_id)
            if restart_at == "legacy_projection":
                initial.journal.store_order_projection(parent.operation_id, initial.generation, json.dumps(_pack(projection)))
                db.run_write_operation(lambda cursor: cursor.execute(
                    "UPDATE runtime_write_receipts SET result_json='null' WHERE operation_id=?", (parent.operation_id,),
                ))
        else:
            with pytest.raises(ClinicalOrderDependencyPending) as missing:
                initial.apply(child.operation_id)
            if restart_at == "parent_discarded":
                initial.failed(child.operation_id, missing.value)
                initial.failed(parent.operation_id, OrderConflictError())
                assert parent.discard()
        data.configure_clinical_writes(facade, "doctor", journal_path=journal_path)
        recovered = data._clinical_writes.recover()
        assert recovered[-1]["parent_operation_id"] == parent.operation_id
        if restart_at == "parent_discarded":
            record, = recovered
            assert record["state"] == "dependency_abandoned" and not record["retryable"]
            assert dao.get_orders(1, shift, only_committed=True) == []
            assert data.discard_recovered_clinical_write(child.operation_id)
            return
        assert all(row["retryable"] for row in recovered)
        assert recovered[-1]["operation_id"] == child.operation_id
        for row in recovered:
            assert data.retry_recovered_clinical_write(row["operation_id"])
        assert data.shutdown(timeout=5, application_exit=True)
        order, = dao.get_orders(1, shift, only_committed=True)
        assert order.id > 0 and order.dose_value == 2
        assert data._clinical_writes.journal.read() == []
        with closing(sqlite3.connect(db.db_path)) as central:
            receipts = central.execute("SELECT operation_id FROM runtime_write_receipts ORDER BY rowid").fetchall()
        assert receipts == [(parent.operation_id,), (child.operation_id,)]


def test_shutdown_drains_lab_operation_without_separate_child_admission(queued_lab):
    db, data, command, _facade = queued_lab
    entered = threading.Event()
    release = threading.Event()

    def occupy_queue():
        entered.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert data.enqueue_write("synthetic_barrier", occupy_queue)
            assert entered.wait(5)
            assert data.enqueue_write("synthetic_lab_mark", command)
            future = pool.submit(data.shutdown, 5, application_exit=True)
            with data._write_outcome_condition:
                assert data._write_outcome_condition.wait_for(lambda: not data._write_admission_open, timeout=5)
            assert data._wait_for_write_submissions(5)
            assert data._clinical_writes.journal.read(command.operation_id)[0]["state"] == "pending"
            with pytest.raises(RuntimeError, match="shutting down"):
                data.run_write("synthetic_new_write", lambda _cursor: None)
        finally:
            release.set()
        assert future.result(timeout=5)

    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT status, revision FROM lab_orders").fetchone() == ("completed", 1)
        assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [(command.operation_id,)]
    assert data._clinical_writes.journal.read() == []
    assert [(row["description"], row["state"]) for row in data.write_outcomes()] == [
        ("synthetic_barrier", "committed"), ("synthetic_lab_mark", "committed"),
    ]


@pytest.mark.parametrize("explicit_refusal", [False, True])
def test_nested_lab_result_does_not_confirm_a_rolled_back_clinical_command(queued_lab, explicit_refusal):
    db, data, command, facade = queued_lab
    mark_completed = facade.mark_lab_order_completed
    settled = threading.Event()

    def fail_after_child(*args, **kwargs):
        assert db.has_active_clinical_transaction()
        assert mark_completed(*args, **kwargs) > 0
        assert [row["state"] for row in data.write_outcomes()] == ["pending"]
        if explicit_refusal:
            return False
        raise ValueError("synthetic failure after nested write")

    facade.mark_lab_order_completed = fail_after_child
    assert data.enqueue_write("synthetic_failing_lab_mark", command, on_settled=lambda *_: settled.set(),
                              write_metadata={"interactive": True})
    assert settled.wait(5)
    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT status, revision FROM lab_orders").fetchone() == ("assigned", 0)
        assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == []
    assert [row["state"] for row in data.write_outcomes()] == ["failed"]
    record, = data._clinical_writes.journal.read()
    assert record["state"] == "failed" and not record["retryable"]


def test_cache_failure_after_commit_cannot_turn_confirmation_into_failure(queued_lab, monkeypatch):
    db, data, command, _facade = queued_lab
    maintenance_ran = threading.Event()
    settled = threading.Event()
    states = []

    def missing_cache_file():
        maintenance_ran.set()
        raise FileNotFoundError("synthetic cache entry removed by another instance")

    def on_settled(state, _result):
        states.append(state)
        settled.set()

    monkeypatch.setattr(db, "_after_write_committed", missing_cache_file)
    assert data.enqueue_write("synthetic_lab_mark", command, on_settled=on_settled)
    assert settled.wait(5)
    assert maintenance_ran.is_set() and states == ["committed"]
    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT status, revision FROM lab_orders").fetchone() == ("completed", 1)
        assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [(command.operation_id,)]
    assert data._clinical_writes.journal.read() == []


def test_shutdown_leaves_queue_open_for_a_clinical_submission_still_being_accepted(queued_lab, monkeypatch):
    db, data, command, _facade = queued_lab
    journal = data._clinical_writes.journal
    record = journal.record
    entered = threading.Event()
    release = threading.Event()

    def record_then_wait(*args, **kwargs):
        record(*args, **kwargs)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(journal, "record", record_then_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        accepted = pool.submit(data.enqueue_write, "synthetic_lab_mark", command)
        try:
            assert entered.wait(5)
            assert not data.shutdown(timeout=0, application_exit=True)
            assert data._queue.is_accepting()
        finally:
            release.set()
        assert accepted.result(timeout=5)
    assert data.shutdown(timeout=5, application_exit=True)
    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT status, revision FROM lab_orders").fetchone() == ("completed", 1)
    assert journal.read() == []


def test_local_intake_returns_before_disk_and_preserves_submission_order(queued_lab, monkeypatch):
    db, data, command, _facade = queued_lab
    journal = data._clinical_writes.journal
    record = journal.record
    entered = threading.Event()
    release = threading.Event()
    observed = []

    def wait_then_record(*args):
        entered.set()
        assert release.wait(5)
        record(*args)

    def observe_later():
        with closing(sqlite3.connect(db.db_path)) as central:
            observed.extend(central.execute("SELECT status FROM lab_orders").fetchall())

    monkeypatch.setattr(journal, "record", wait_then_record)
    with ThreadPoolExecutor(max_workers=1) as pool:
        submitted = pool.submit(data.enqueue_write, "synthetic_lab_mark", command)
        try:
            assert entered.wait(5)
            assert submitted.result(timeout=1)
            assert journal.read() == []
            assert data.enqueue_write("synthetic_later_write", observe_later)
            assert observed == []
            command.kwargs["expected_revision"] = 99
        finally:
            release.set()
    assert data.shutdown(5, application_exit=True)
    assert observed == [("completed",)]


@pytest.mark.parametrize("during_apply", [False, True])
def test_busy_local_journal_can_retry_the_same_intent(queued_lab, monkeypatch, during_apply):
    from rem_card.services.clinical_write import ClinicalJournalBusy

    db, data, command, _facade = queued_lab
    coordinator = data._clinical_writes
    journal = coordinator.journal
    apply = coordinator.apply
    settled = threading.Event()
    outcomes = []

    def on_settled(state, result):
        outcomes.append((state, result))
        settled.set()

    with closing(sqlite3.connect(journal.path, isolation_level=None, check_same_thread=False)) as local:
        if during_apply:
            def apply_with_busy_journal(operation_id):
                local.execute("BEGIN EXCLUSIVE")
                return apply(operation_id)

            monkeypatch.setattr(coordinator, "apply", apply_with_busy_journal)
        else:
            local.execute("BEGIN IMMEDIATE")
        assert data.enqueue_write("synthetic_lab_mark", command, on_settled=on_settled)
        assert settled.wait(5)
        (state, error), = outcomes
        assert state == "failed" and isinstance(error, ClinicalJournalBusy)
        assert not data._network_outage_detected
        local.rollback()

    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == []
    assert [row["state"] for row in journal.read()] == (["pending"] if during_apply else [])
    monkeypatch.setattr(coordinator, "apply", apply)
    settled.clear()
    assert error.retry_clinical_write()
    assert settled.wait(5)
    assert outcomes[-1][0] == "committed"
    with closing(sqlite3.connect(db.db_path)) as central:
        assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [(command.operation_id,)]
    assert journal.read() == []


def test_local_rejection_keeps_the_window_open_during_a_blocked_central_write(queued_lab, monkeypatch):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from rem_card.app import local_administrator
    from rem_card.services.clinical_write import ClinicalJournalBusy
    from rem_card.ui.unified_window import UnifiedWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(local_administrator, "is_local_administrator", lambda: False)
    _db, data, command, _facade = queued_lab
    journal = data._clinical_writes.journal
    entered, release = threading.Event(), threading.Event()
    reported, exits = [], []
    shell = UnifiedWindow()
    shell.container = SimpleNamespace(data_service=data)
    monkeypatch.setattr(shell, "request_role_exit", lambda **_kwargs: exits.append(True))

    def occupy_queue():
        entered.set()
        assert release.wait(5)

    try:
        assert data.enqueue_write("synthetic_barrier", occupy_queue)
        assert entered.wait(5)
        with closing(sqlite3.connect(journal.path, isolation_level=None)) as local:
            local.execute("BEGIN IMMEDIATE")
            assert data.enqueue_write("synthetic_lab_mark", command, on_error=reported.append)
            shell.show()
            shell.request_application_exit(confirmed=True)
            deadline = time.monotonic() + 2
            while not reported and time.monotonic() < deadline:
                QTest.qWait(20)
            error, = reported
            assert isinstance(error, ClinicalJournalBusy)
            while shell._clinical_intake_exit_waiting and time.monotonic() < deadline:
                QTest.qWait(20)
            assert shell.isVisible() and not exits and not shell._clinical_intake_exit_waiting
            assert not command.is_journaled
            local.rollback()
    finally:
        release.set()
        shell.container = None
        shell._exit_update_checked = True
        shell.close()
        shell.deleteLater()
        app.processEvents()


def test_order_receipt_commits_with_local_journal_locked(tmp_path, monkeypatch):
    from rem_card.data.dao.orders_dao import OrdersDAO
    from rem_card.services.order_service import OrderService
    from rem_card.services.remcard_facade import RemCardService

    shift = datetime(2026, 11, 6, 8)
    with _isolated_shared_db(tmp_path, monkeypatch, role="doctor") as (db, data):
        with db.remcard_transaction(source="synthetic_order_projection") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (shift.isoformat(),))
        facade = SimpleNamespace(_orders=OrderService(OrdersDAO(db)))
        publish = RemCardService.commit_local_order_draft_for_refresh.__get__(facade)
        journal_path = tmp_path / "local" / "pending.db"
        data.configure_clinical_writes(facade, "doctor", journal_path=journal_path)
        coordinator = data._clinical_writes
        command = clinical_write(
            facade, "commit_local_order_draft_for_refresh", 1, shift,
            orders=[OrderDTO(id=-1, admission_id=1, drug_key="synthetic", latin="Synthetic", created_at=shift)],
            deleted_order_ids=(), admin_map={}, dirty_admin_keys=(), baseline_admin_map={},
            expected_revisions={}, expected_active_order_ids=(),
        )
        settled = threading.Event()
        results = []

        def finish(state, result):
            results.append((state, result))
            settled.set()

        with closing(sqlite3.connect(journal_path, isolation_level=None, check_same_thread=False)) as peer:
            def publish_while_local_is_locked(*args, **kwargs):
                assert db.has_active_clinical_transaction()
                result = publish(*args, **kwargs)
                peer.execute("BEGIN EXCLUSIVE")
                return result

            facade.commit_local_order_draft_for_refresh = publish_while_local_is_locked
            assert data.enqueue_write("orders_finalize:1", command, on_settled=finish)
            assert settled.wait(5)
            assert results[0][0] == "committed"
            with closing(sqlite3.connect(db.db_path)) as central:
                receipt = central.execute("SELECT result_json FROM runtime_write_receipts WHERE operation_id=?",
                                          (command.operation_id,)).fetchone()
                assert coordinator._decode_order_projection(receipt, None) == results[0][1]
            peer.rollback()
        assert coordinator.recover() == []
        assert coordinator.journal.read() == []


def test_local_acceptance_callback_precedes_blocked_central_completion(queued_lab, monkeypatch):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    _db, data, command, _facade = queued_lab
    coordinator = data._clinical_writes
    apply = coordinator.apply
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    events = []

    def blocked_apply(operation_id):
        entered.set()
        assert release.wait(5)
        return apply(operation_id)

    monkeypatch.setattr(coordinator, "apply", blocked_apply)
    command.on_journaled = lambda _: events.append("local")
    assert data.enqueue_write("synthetic_lab_mark", command, on_settled=lambda *_: completed.set())
    try:
        assert entered.wait(5)
        deadline = time.monotonic() + 2
        while not events and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert events == ["local"]
        assert [row["state"] for row in coordinator.journal.read()] == ["pending"]
        assert not completed.is_set()
    finally:
        release.set()
    assert completed.wait(5)


@pytest.mark.parametrize("outcome", ["rolled_back", "not_started", "unknown"])
def test_clinical_timeout_only_retries_confirmed_safe_outcome(client, monkeypatch, outcome):
    from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded
    from rem_card.services import clinical_write as module

    db, start, action = client
    writer = start(role="nurse")
    request = action()
    original = db.run_write_operation
    calls = []

    def interrupted(operation, **kwargs):
        calls.append(writer.journal.read(request.operation_id)[0]["payload"])
        if len(calls) == 1:
            error = QueuedWriteDeadlineExceeded("test")
            error.database_outcome = outcome
            if outcome == "rolled_back":
                def fail_after_receipt(cursor):
                    operation(cursor)
                    raise error
                return original(fail_after_receipt, **kwargs)
            raise error
        assert db.state() == ((0, 0), 0)
        return original(operation, **kwargs)

    monkeypatch.setattr(module, "sleep", lambda _: None)
    monkeypatch.setattr(db, "run_write_operation", interrupted)
    invoke = writer.prepare(request, "balance_upsert_output:12:urine:8")
    if outcome == "unknown":
        with pytest.raises(QueuedWriteDeadlineExceeded):
            invoke()
        assert len(calls) == 1
        assert db.state() == ((0, 0), 0)
        return
    assert invoke()["new_value"] == 120
    assert len(calls) == 2 and calls[0] == calls[1]
    assert db.state() == ((120, 1), 1)
    assert writer.journal.read() == []
    with closing(sqlite3.connect(db.db_path)) as conn:
        assert conn.execute("SELECT operation_id FROM runtime_write_receipts").fetchone() == (request.operation_id,)


@pytest.mark.parametrize("overrides,expected", [({}, 2), ({"write_budget_ms": 50}, 1),
                                               ({"write_deadline_monotonic": 1.0}, 1), ({"interactive": True}, 1)])
def test_retry_limit_and_explicit_deadlines(client, monkeypatch, overrides, expected):
    from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded
    from rem_card.services import clinical_write as module

    db, start, action = client
    calls = []

    def busy(operation, **kwargs):
        calls.append(kwargs)
        exc = QueuedWriteDeadlineExceeded("file lock")
        exc.database_outcome = "not_started"
        raise exc

    monkeypatch.setattr(module, "sleep", lambda _: None)
    monkeypatch.setattr(db, "_current_thread_write_metadata", lambda: dict(overrides))
    monkeypatch.setattr(db, "run_write_operation", busy)
    writer = start()
    request = action()
    with pytest.raises(QueuedWriteDeadlineExceeded) as failed:
        writer.prepare(request, "balance_upsert_output:12:urine:8")()
    assert len(calls) == expected
    assert writer.failed(request.operation_id, failed.value) == "failed"
    assert writer.journal.read()[0]["retryable"]
    assert db.state() == ((0, 0), 0)


@pytest.mark.parametrize("role", ["doctor", "nurse"])
def test_busy_journal_at_login_allows_save_after_unlock(tmp_path, monkeypatch, role):
    from rem_card.data.dao.fluids_dao import FluidsDAO
    from rem_card.services.fluid_service import FluidService
    from rem_card.services.shift_service import ShiftService

    shift = datetime(2026, 11, 6, 8)
    with _isolated_shared_db(tmp_path, monkeypatch, role=role) as (db, data):
        with db.remcard_transaction(source="synthetic_balance_fixture") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (shift.isoformat(),))
            cursor.execute("INSERT INTO fluids (id, admission_id, datetime, urine, revision) "
                           "VALUES (1, 1, ?, 20, 0)", (shift.replace(hour=12).isoformat(),))
        fluid = FluidService(FluidsDAO(db), SimpleNamespace(shift_service=ShiftService()), data)
        path = tmp_path / "local" / "pending.db"
        journal = ClinicalWriteJournal(path, db.db_path, role)
        with closing(sqlite3.connect(path, isolation_level=None)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            data.configure_clinical_writes(SimpleNamespace(fluid_service=fluid), role, journal_path=path)
            lock.rollback()

        command = clinical_write(fluid, "upsert_hourly_output", 1, shift, 12, "urine", 120,
                                 is_sum=True, expected_revision=0, expected_fluid_id=1, target="fluid")
        outcomes = []
        done = threading.Event()

        def finish(state, result):
            outcomes.append((state, result))
            done.set()

        assert data.enqueue_write("balance_upsert_output:1:urine:12", command, on_settled=finish)
        assert done.wait(5)
        assert outcomes[0][0] == "committed" and command.is_journaled
        assert journal.read() == []
        with closing(sqlite3.connect(db.db_path)) as central:
            assert central.execute("SELECT urine,revision FROM fluids").fetchall() == [(140, 1)]
            assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [(command.operation_id,)]


def test_unreadable_journal_at_login_never_bypasses_intake(tmp_path, monkeypatch):
    with _isolated_shared_db(tmp_path, monkeypatch, role="doctor") as (db, data):
        path = tmp_path / "pending.db"
        original = b"invalid database" * 100
        path.write_bytes(original)
        applied = []
        facade = SimpleNamespace(create_empty_card=lambda: applied.append(True))
        data.configure_clinical_writes(facade, "doctor", journal_path=path)
        outcomes = []
        assert not data.enqueue_write("orders", clinical_write(facade, "create_empty_card"),
                                      on_settled=lambda state, error: outcomes.append((state, error)))
        assert outcomes[0][0] == "failed" and isinstance(outcomes[0][1], ClinicalJournalUnavailable)
        assert not hasattr(outcomes[0][1], "retry_clinical_write")
        assert not applied and path.read_bytes() == original
        with closing(sqlite3.connect(db.db_path)) as central:
            assert central.execute("SELECT COUNT(*) FROM runtime_write_receipts").fetchone() == (0,)


def test_balance_queue_retries_real_rollback_without_double_add(tmp_path, monkeypatch):
    from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded
    from rem_card.data.dao.fluids_dao import FluidsDAO
    from rem_card.services.fluid_service import FluidService
    from rem_card.services.shift_service import ShiftService

    shift = datetime(2026, 11, 6, 8)
    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        with db.remcard_transaction(source="synthetic_balance_fixture") as cursor:
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute("INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                           "VALUES (1, 1, 1, 'Synthetic', ?)", (shift.isoformat(),))
            cursor.execute("INSERT INTO fluids (id, admission_id, datetime, urine, revision) "
                           "VALUES (1, 1, ?, 20, 0)", (shift.replace(hour=12).isoformat(),))

        fluid = FluidService(FluidsDAO(db), SimpleNamespace(shift_service=ShiftService()), data)
        data.configure_clinical_writes(SimpleNamespace(fluid_service=fluid), "nurse",
                                       journal_path=tmp_path / "local" / "pending.db")
        command = clinical_write(fluid, "upsert_hourly_output", 1, shift, 12, "urine", 120,
                                 is_sum=True, expected_revision=0, expected_fluid_id=1, target="fluid")
        original = db.write_controller._commit_transaction
        attempts, outcomes = [], []
        done = threading.Event()

        def before_commit(conn, state):
            if state.source == "balance_upsert_output:1:urine:12":
                attempts.append(conn.execute("SELECT operation_id FROM runtime_write_receipts").fetchone()[0])
                if len(attempts) == 1:
                    raise QueuedWriteDeadlineExceeded("simulated delay before COMMIT")
            return original(conn, state)

        def finish(state, result):
            outcomes.append((state, result))
            done.set()

        monkeypatch.setattr(db.write_controller, "_commit_transaction", before_commit)
        assert data.enqueue_write("balance_upsert_output:1:urine:12", command, on_settled=finish)
        assert done.wait(8)
        assert attempts == [command.operation_id] * 2
        (state, result), = outcomes
        assert state == "committed" and result["new_value"] == 140
        assert data._clinical_writes.journal.read() == []
        with closing(sqlite3.connect(db.db_path)) as central:
            assert central.execute("SELECT urine,revision FROM fluids").fetchall() == [(140, 1)]
            assert central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall() == [(command.operation_id,)]
            assert central.execute("SELECT count(*) FROM medical_audit_log WHERE table_name='fluids'").fetchone() == (2,)
            assert central.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("role,source", [("doctor", "doctor_table"), ("nurse", "nurse_table")])
def test_stale_mark_records_displayed_and_central_version_without_replay(client, tmp_path, monkeypatch, role, source):
    from rem_card.app.clinical_timing import mark_requested, mark_snapshot
    from rem_card.services import data_service

    db, start, _ = client
    writer = start(role=role)
    _seed_mark_fixture(db, writer)
    db.runtime_context = SimpleNamespace(mode="network")
    data = DataService(db, monitor_enabled=False)
    events = []
    monkeypatch.setattr(data_service, "record_metric", lambda name, value, **kw: events.append((name, kw)))
    path = tmp_path / "queued.db"
    try:
        data.configure_clinical_writes(writer.facade, role, journal_path=path)
        view = SimpleNamespace()
        mark_snapshot(view, "snapshot", 3, 10)
        command = clinical_write(writer.facade, f"set_{role}_order_mark", 15, "nurse_executed",
                                 expected_version=0, marked_at=datetime.now())
        mark_requested(command, view, source, 0)
        # Another connection commits between display and the queued command.
        with closing(sqlite3.connect(db.db_path)) as central, central:
            central.execute("UPDATE administrations SET version=1, comment='private' WHERE id=15")
        done = threading.Event()
        assert data.enqueue_write("order_mark:15", command, on_settled=lambda *_: done.set())
        assert done.wait(5)
        event, = [e for name, e in events if name == "accepted_write_outcome" and e["result"] == "failed"]
        assert event["clinical_operation_id"] == command.operation_id
        assert event["mark_source"] == source and event["snapshot_generation"] == 3
        assert event["displayed_version"] == event["expected_version"] == 0
        assert event["actual_version"] == 1 and event["conflict_reason"] == "displayed_version_changed"
        assert "private" not in repr(event) and "nurse_executed" not in repr(event)
        record, = data._clinical_writes.recover()
        assert record["state"] == "conflict" and not record["retryable"]
        assert data.discard_recovered_clinical_write(command.operation_id)
        data.configure_clinical_writes(writer.facade, role, journal_path=path)
        assert not data._clinical_writes.recover()
        assert db.state()[1] == 0
        with closing(sqlite3.connect(db.db_path)) as central:
            assert central.execute("SELECT version, comment FROM administrations").fetchall() == [(1, "private")]
    finally:
        assert data.shutdown(application_exit=True)


@pytest.mark.parametrize("reason", ["expiration", "admission", "vitals", "unexpected"])
def test_write_validation_logging_preserves_failure(queued_lab, monkeypatch, reason):
    from unittest.mock import Mock
    from rem_card.services import data_service
    from rem_card.services.procedures_service import ProceduresService

    db, data, command, facade = queued_lab
    service = ProceduresService(None)
    recorded = Mock()
    logged = threading.Event()
    recorded.error.side_effect = recorded.info.side_effect = lambda *_: logged.set()
    monkeypatch.setattr(data_service, "logger", recorded)

    def rejected(*args, **kwargs):
        if reason == "vitals":
            from rem_card.services.vital_validation import validate_vital_values
            validate_vital_values(sys=80, dia=100)
        if reason == "expiration":
            service._validate_transfusion_expiration(SimpleNamespace(expiration_date="01.01.2000"))
        if reason == "admission":
            procedure = SimpleNamespace(started_at=None, finished_at=None,
                                        patient_snapshot_json='{"admission_datetime":"2020-01-02T10:00"}')
            service._validate_transfusion_times(procedure, SimpleNamespace(request_at=datetime(2020, 1, 1)))
        raise ValueError("unexpected")

    facade.mark_lab_order_completed = rejected
    settled = threading.Event()
    results = []
    assert data.enqueue_write("synthetic:12345", command,
                              on_settled=lambda *args: (results.append(args), settled.set()))
    assert settled.wait(5)
    assert logged.wait(5)
    assert results[0][0] == "failed" and isinstance(results[0][1], ValueError)
    assert [row["state"] for row in data.write_outcomes()] == ["failed"]
    record, = data._clinical_writes.recover()
    assert record["state"] == ("failed" if reason == "unexpected" else "validation_rejected")
    assert not record["retryable"]
    with closing(sqlite3.connect(db.db_path)) as central:
        assert not central.execute("SELECT operation_id FROM runtime_write_receipts").fetchall()
    if reason == "unexpected":
        recorded.error.assert_called_once()
    else:
        recorded.error.assert_not_called()
        assert "validation_rejected" in str(recorded.info.call_args_list)
        assert "12345" not in str(recorded.info.call_args_list)


def test_emergency_notice_receipt_survives_lost_ack_and_blocks_conflicting_number(client):
    from functools import partial
    from rem_card.services.remcard_facade import RemCardService

    db, start, _ = client
    writer = start()
    with closing(sqlite3.connect(db.db_path)) as conn, conn:
        conn.execute("INSERT INTO patients (id, full_name) VALUES (1, 'QA')")
        conn.execute("""INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime,
                     patient_gender, diagnosis_code, diagnosis_text, department_profile, revision)
                     VALUES (12, 1, 1, 'QA', '2026-11-06 09:00', 'male', '', '', '', 1)""")
    facade = writer.facade
    facade._row_value = RemCardService._row_value
    facade.run_write = lambda _, op: op(db.connection.cursor())
    facade.get_day_period = lambda when: (when.replace(hour=8, minute=0), when)
    facade.save_emergency_notice = partial(RemCardService.save_emergency_notice, facade)
    submitted = datetime(2026, 11, 6, 9, 15)

    def command(number, expected_number=""):
        return clinical_write(facade, "save_emergency_notice", 12, number, expected_number=expected_number,
                              expected_revision=1, submitted_at=submitted)

    action = command("42")
    invoke = writer.prepare(action, "emergency_notice_save:12")
    assert action.is_journaled
    db.lose_reply = True
    with pytest.raises(AckLost) as lost:
        invoke()
    assert writer.failed(action.operation_id, lost.value) == "unknown"
    db.lose_reply = False
    assert start().recover() == []
    with pytest.raises(DataConflictError):
        writer.prepare(command("43"), "emergency_notice_save:12")()
    with pytest.raises(DataConflictError):
        writer.prepare(command("44", "42"), "emergency_notice_save:12")()
    assert db.state()[1] == 1
    with closing(sqlite3.connect(db.db_path)) as conn:
        row = conn.execute("""SELECT emergency_notice_number, emergency_notice_entered_at, updated_at, revision
                              FROM admissions WHERE id=12""").fetchone()
        assert row == ("42", "2026-11-06T08:00:00", submitted.isoformat(), 2)
