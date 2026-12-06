import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from rem_card.app.clinical_write_journal import ClinicalWriteJournal, database_generation
from rem_card.app.db_runtime_context import build_operblock_offline_runtime_context
from rem_card.app.operblock_schema import _apply_operblock_schema
from rem_card.data.dao import db_manager as db_module, patient_status_dao as status_dao_module
from rem_card.data.dao.patient_status_dao import PatientStatusDAO
from rem_card.data.dto.remcard_dto import PatientStatus
from rem_card.services import operblock_handoff_service as handoff_module
from rem_card.services import patient_status_service as status_module
from rem_card.services.clinical_write import ClinicalWriteCoordinator
from rem_card.services.concurrency import EXPECTED_ABSENT, DataConflictError
from rem_card.services.data_service import DataService
from rem_card.services.patient_status_service import PatientStatusService


ADMITTED = datetime(2026, 9, 6, 8)
ACCEPTED = ADMITTED.replace(hour=17)
REOPENED = ACCEPTED + timedelta(hours=16)


@pytest.fixture
def movement(tmp_path, monkeypatch):
    class Clock(datetime):
        instant = ACCEPTED

        @classmethod
        def now(cls):
            return cls.instant

    monkeypatch.setattr(status_module, "datetime", Clock)
    monkeypatch.setattr(status_dao_module, "datetime", Clock)
    monkeypatch.setattr(handoff_module, "datetime", Clock)
    monkeypatch.setattr(db_module, "get_client_id", lambda: "synthetic-status-test")
    monkeypatch.setattr(db_module, "LOCAL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("REMCARD_LOCAL_FIRST_SYNC", "0")
    monkeypatch.setenv("REMCARD_LOCAL_OUTBOX_SYNC", "0")
    context = replace(build_operblock_offline_runtime_context(str(tmp_path)),
                      mode="network", is_network=True, emergency_session_id=None)
    db = db_module.DatabaseManager(context.medical_db_path, runtime_context=context, role="doctor")
    dao = PatientStatusDAO(db)
    journal_path = tmp_path / "station" / "pending.db"
    try:
        with db.remcard_transaction(source="status_fixture") as cursor:
            _apply_operblock_schema(cursor, allow_local_schema_upgrades=True)
            cursor.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            cursor.execute(
                "INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                "VALUES (1, 1, 1, 'Synthetic', ?)",
                (ADMITTED.isoformat(),),
            )
            cursor.execute(
                "INSERT INTO beds (bed_number, status, current_admission_id) VALUES (1, 'OCCUPIED', 1)"
                "ON CONFLICT (bed_number) DO UPDATE SET status='OCCUPIED', current_admission_id=1"
            )

        def open_station(ventilation=None):
            service = PatientStatusService(dao, ventilation_service=ventilation)
            coordinator = ClinicalWriteCoordinator(
                db, SimpleNamespace(status_service=service),
                ClinicalWriteJournal(journal_path, db.db_path, "doctor"),
                database_generation(db.db_path), "doctor", DataService._terminal_write_state,
            )

            def enqueue_write(*, description, operation, **_callbacks):
                coordinator.prepare(operation, description)

            service.data_service = SimpleNamespace(enqueue_write=enqueue_write)
            return service, coordinator

        yield db, dao, open_station, Clock
    finally:
        assert db.close(timeout_sec=5)


def retry_from_journal(db, coordinator):
    report, = coordinator.recover()
    assert report["retryable"]
    action = coordinator.recovered_action(report["operation_id"])
    invoke = coordinator.prepare(action, report["description"])
    with db.write_metadata_context({"clinical_transaction": True, "write_budget_ms": 10000}):
        try:
            return invoke()
        except Exception as exc:
            coordinator.failed(action.operation_id, exc)
            raise


@pytest.mark.parametrize("new_status", [PatientStatus.OUT, PatientStatus.OR])
def test_retry_movement_uses_original_time_across_shifts(movement, new_status):
    db, dao, open_station, clock = movement
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ADMITTED)
    active = dao.get_active_event(1)
    service, first = open_station()
    service.enqueue_change_status(
        1, new_status, expected_active_event_id=active.id, expected_active_revision=active.revision,
    )
    assert first.journal.read()[0]["state"] == "pending"
    assert timeline(dao) == [(PatientStatus.ACTIVE, ADMITTED, None)]

    clock.instant = REOPENED
    _, reopened = open_station()
    assert retry_from_journal(db, reopened)
    assert timeline(dao) == [
        (PatientStatus.ACTIVE, ADMITTED, ACCEPTED),
        (new_status, ACCEPTED, None),
    ]
    assert reopened.journal.read() == []
    assert db.fetch_one_remcard("SELECT COUNT(*) FROM runtime_write_receipts")[0] == 1
    assert dao.get_active_event(1).created_at == REOPENED
    if new_status == PatientStatus.OR:
        handoff = db.fetch_one_remcard("SELECT dispatched_at, expected_arrival_at FROM operblock_handoffs")
        assert tuple(handoff) == (ACCEPTED.isoformat(), (ACCEPTED + timedelta(minutes=5)).isoformat())


def timeline(dao):
    return [(event.status, event.start_time, event.end_time) for event in dao.get_events(1)]


def test_handoff_does_not_close_status_before_it_started_within_the_same_minute(movement):
    db, dao, open_station, clock = movement
    active_start = ACCEPTED + timedelta(seconds=10)
    clock.instant = ACCEPTED + timedelta(seconds=30)
    submitted_at = clock.instant
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=active_start)
    active = dao.get_active_event(1)
    service, _ = open_station()
    service.enqueue_change_status(
        1, PatientStatus.OR, expected_active_event_id=active.id, expected_active_revision=active.revision,
    )

    clock.instant = REOPENED
    _, reopened = open_station()
    assert retry_from_journal(db, reopened)
    assert timeline(dao) == [
        (PatientStatus.ACTIVE, active_start, submitted_at),
        (PatientStatus.OR, submitted_at, None),
    ]


@pytest.mark.parametrize("new_status", [PatientStatus.OUT, PatientStatus.OR])
@pytest.mark.parametrize("another_station_writes", [False, True])
def test_retry_movement_honors_the_displayed_absence_of_active_status(movement, new_status, another_station_writes):
    db, dao, open_station, clock = movement
    service, _ = open_station()
    service.enqueue_change_status(1, new_status, expected_active_event_id=EXPECTED_ABSENT)

    if another_station_writes:
        assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ACCEPTED + timedelta(minutes=1))
    clock.instant = REOPENED
    _, reopened = open_station()
    if another_station_writes:
        with pytest.raises(DataConflictError):
            retry_from_journal(db, reopened)
        assert timeline(dao) == [(PatientStatus.ACTIVE, ACCEPTED + timedelta(minutes=1), None)]
        assert reopened.journal.read()[0]["state"] == "conflict"
        assert db.fetch_one_remcard("SELECT COUNT(*) FROM runtime_write_receipts")[0] == 0
    else:
        assert retry_from_journal(db, reopened)
        assert timeline(dao) == [(new_status, ACCEPTED, None)]


@pytest.mark.parametrize("record_cpr", [False, True])
def test_retry_structured_status_preserves_a_new_active_status(movement, record_cpr):
    db, dao, open_station, clock = movement
    service, _ = open_station()
    if record_cpr:
        service.enqueue_record_cpr_recovery(1, ACCEPTED, ACCEPTED + timedelta(minutes=5),
                                            expected_active_event_id=EXPECTED_ABSENT)
    else:
        service.enqueue_change_status_with_outcome_details(1, PatientStatus.TRANSFERRED, ACCEPTED,
                                                            admission_details={"transfer_department": "Synthetic"},
                                                            expected_active_event_id=EXPECTED_ABSENT)

    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ACCEPTED + timedelta(minutes=1))
    clock.instant = REOPENED
    _, reopened = open_station()
    with pytest.raises(DataConflictError):
        retry_from_journal(db, reopened)
    assert timeline(dao) == [(PatientStatus.ACTIVE, ACCEPTED + timedelta(minutes=1), None)]
    assert reopened.journal.read()[0]["state"] == "conflict"


@pytest.mark.parametrize("new_status", [PatientStatus.OUT, PatientStatus.OR, PatientStatus.TRANSFERRED])
@pytest.mark.parametrize("peer_ends_later", [False, True])
def test_retry_cannot_overlap_a_closed_primary_interval(movement, new_status, peer_ends_later):
    db, dao, open_station, clock = movement
    service, _ = open_station()
    if new_status == PatientStatus.TRANSFERRED:
        service.enqueue_change_status_with_outcome_details(1, new_status, ACCEPTED,
                                                            admission_details={"transfer_department": "Тест"},
                                                            expected_active_event_id=EXPECTED_ABSENT)
    else:
        service.enqueue_change_status(1, new_status, expected_active_event_id=EXPECTED_ABSENT)

    peer_start = ACCEPTED + timedelta(minutes=10) if peer_ends_later else ADMITTED
    peer_end = ACCEPTED + timedelta(minutes=20) if peer_ends_later else ACCEPTED
    clock.instant = peer_start
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=peer_start)
    peer = dao.get_active_event(1)
    assert dao.update_event_bounds(peer.id, peer_start, peer_end, expected_revision=peer.revision)
    assert dao.get_active_event(1) is None

    clock.instant = REOPENED
    _, reopened = open_station()
    expected_timeline = [(PatientStatus.ACTIVE, peer_start, peer_end)]
    if peer_ends_later:
        with pytest.raises(DataConflictError):
            retry_from_journal(db, reopened)
        assert reopened.journal.read()[0]["state"] == "conflict"
        assert db.fetch_one_remcard("SELECT COUNT(*) FROM runtime_write_receipts")[0] == 0
    else:
        assert retry_from_journal(db, reopened)
        expected_timeline.append((new_status, ACCEPTED, None))
    assert timeline(dao) == expected_timeline


@pytest.mark.parametrize("new_status", [PatientStatus.OUT, PatientStatus.OR])
def test_retry_can_cross_an_independent_cpr_interval(movement, new_status):
    db, dao, open_station, clock = movement
    service, _ = open_station()
    service.enqueue_change_status(1, new_status, expected_active_event_id=EXPECTED_ABSENT)
    peer_start = ACCEPTED + timedelta(minutes=10)
    peer_end = ACCEPTED + timedelta(minutes=20)
    clock.instant = peer_end
    assert dao.record_cpr_recovery(1, peer_start, peer_end, user_id="peer")
    assert dao.get_active_event(1) is None

    clock.instant = REOPENED
    _, reopened = open_station()
    assert retry_from_journal(db, reopened)
    assert timeline(dao) == [
        (new_status, ACCEPTED, None),
        (PatientStatus.CPR, peer_start, peer_end),
    ]


def test_retry_transfer_conflicts_with_newer_activity(movement):
    db, dao, open_station, clock = movement
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ADMITTED)
    active = dao.get_active_event(1)
    service, _ = open_station()
    service.enqueue_change_status_with_outcome_details(
        1, PatientStatus.TRANSFERRED, ACCEPTED, admission_details={"transfer_department": "Тест"},
        expected_active_event_id=active.id, expected_active_revision=active.revision,
        expected_admission_revision=0,
    )
    with db.remcard_transaction(source="status_peer_vitals") as cursor:
        cursor.execute("INSERT INTO vitals (admission_id, datetime, pulse) VALUES (1, ?, 75)",
                       ((ACCEPTED + timedelta(minutes=10)).isoformat(),))

    clock.instant = REOPENED
    _, reopened = open_station()
    with pytest.raises(DataConflictError):
        retry_from_journal(db, reopened)
    assert reopened.journal.read()[0]["state"] == "conflict"
    assert timeline(dao) == [(PatientStatus.ACTIVE, ADMITTED, None)]
    assert db.fetch_one_remcard("SELECT pulse FROM vitals WHERE admission_id=1")[0] == 75
    assert db.fetch_one_remcard("SELECT COUNT(*) FROM runtime_write_receipts")[0] == 0


def test_retry_undo_conflicts_with_cpr_inserted_by_colleague(movement):
    db, dao, open_station, clock = movement
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ADMITTED)
    assert dao.change_status(1, PatientStatus.OUT, event_time=ADMITTED + timedelta(hours=1))
    movement_event = dao.get_active_event(1)
    service, _ = open_station()
    service.enqueue_rollback_last_status(
        1, expected_active_event_id=movement_event.id, expected_active_revision=movement_event.revision,
        expected_latest_event_id=movement_event.id, expected_latest_revision=movement_event.revision,
    )

    clinical_time = ACCEPTED + timedelta(minutes=20)
    recovery_time = clinical_time + timedelta(minutes=10)
    assert dao.record_cpr_recovery(1, clinical_time, recovery_time, user_id="peer")
    before_retry = timeline(dao)
    assert before_retry[-1] == (PatientStatus.CPR, clinical_time, recovery_time)
    assert dao.get_active_event(1).revision == movement_event.revision

    clock.instant = REOPENED
    _, reopened = open_station()
    with pytest.raises(DataConflictError):
        retry_from_journal(db, reopened)
    assert timeline(dao) == before_retry
    assert reopened.journal.read()[0]["state"] == "conflict"


def test_retry_undo_rejects_new_revision_of_same_cpr(movement):
    db, dao, open_station, _ = movement
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ADMITTED)
    assert dao.record_cpr_recovery(1, ACCEPTED, ACCEPTED + timedelta(minutes=10), user_id="peer")
    active, cpr = dao.get_events(1)
    service, _ = open_station()
    service.enqueue_rollback_last_status(
        1, expected_active_event_id=active.id, expected_active_revision=active.revision,
        expected_latest_event_id=cpr.id, expected_latest_revision=cpr.revision,
    )
    assert dao.update_event_bounds(cpr.id, cpr.start_time, cpr.end_time, "Новый комментарий",
                                   expected_revision=cpr.revision)
    updated = dao.get_event_by_id(cpr.id)
    assert updated.revision > cpr.revision

    _, reopened = open_station()
    with pytest.raises(DataConflictError):
        retry_from_journal(db, reopened)
    assert dao.get_event_by_id(cpr.id) == updated


def test_retry_rolls_back_movement_if_ventilation_sync_fails(movement):
    db, dao, open_station, _ = movement
    assert dao.change_status(1, PatientStatus.ACTIVE, event_time=ADMITTED)
    active = dao.get_active_event(1)

    def blocked_ventilation(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    service, _ = open_station()
    service.enqueue_change_status(
        1, PatientStatus.OUT, expected_active_event_id=active.id, expected_active_revision=active.revision,
    )
    _, reopened = open_station(SimpleNamespace(sync_outcome_status=blocked_ventilation))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        retry_from_journal(db, reopened)
    assert timeline(dao) == [(PatientStatus.ACTIVE, ADMITTED, None)]
    assert db.fetch_one_remcard("SELECT COUNT(*) FROM runtime_write_receipts")[0] == 0
    assert reopened.journal.read()[0]["retryable"]
