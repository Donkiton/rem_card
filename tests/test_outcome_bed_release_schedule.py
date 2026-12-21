from datetime import datetime, timedelta
import threading
from types import SimpleNamespace

import pytest

from rem_card.data.dao.patient_dao import PatientDAO
from rem_card.data.dao.db_manager import DatabaseManager
from rem_card.services.patient_service import PatientService
from rem_card.services.remcard_facade import RemCardService
from rem_card.services.sync_coordinator import SyncCoordinator
from test_unified_write_outcomes import _service_harness, _wait_until
from test_late_card_outcome import _MemoryDb


class _Clock(datetime):
    current = datetime(2026, 10, 3, 8)

    @classmethod
    def now(cls, tz=None):
        return cls.current


@pytest.fixture
def clock(monkeypatch):
    from rem_card.services import patient_service
    from rem_card.data.dao import patient_dao

    state = SimpleNamespace(mono=1000.0)
    _Clock.current = datetime(2026, 10, 3, 8)
    monkeypatch.setattr(patient_service, "datetime", _Clock)
    monkeypatch.setattr(patient_dao, "datetime", _Clock)
    # Patch the module reference rather than the process-wide time module.
    monkeypatch.setattr(patient_service, "time", SimpleNamespace(
        monotonic=lambda: state.mono, perf_counter=lambda: state.mono,
    ))

    def advance(seconds):
        state.mono += seconds
        _Clock.current += timedelta(seconds=seconds)

    state.advance = advance
    return state


class _ScheduleDao:
    def __init__(self):
        self.deadline = None
        self.reads = 0
        self.releases = 0
        self.before_read = None

    def get_next_outcome_bed_release_at(self, *, delay_minutes):
        self.reads += 1
        if self.before_read:
            self.before_read()
        return self.deadline

    def release_due_outcome_beds(self, *, delay_minutes):
        self.releases += 1
        self.deadline = None
        return 1


def test_idle_hour_has_sixty_checks_and_no_mutations(clock):
    dao = _ScheduleDao()
    service = PatientService(dao)
    for _ in range(1800):
        service.maybe_release_due_outcome_beds()
        clock.advance(2)
    assert dao.reads == 60
    assert dao.releases == 0


def test_deadline_is_checked_between_control_reconciliations(clock):
    dao = _ScheduleDao()
    dao.deadline = _Clock.current + timedelta(seconds=31)
    service = PatientService(dao)
    assert service.maybe_release_due_outcome_beds() == 0
    clock.advance(30)
    assert service.maybe_release_due_outcome_beds() == 0
    assert dao.reads == 1
    clock.advance(2)
    assert service.maybe_release_due_outcome_beds() == 1
    assert dao.reads == 2
    assert dao.releases == 1
    clock.advance(16)
    assert service.maybe_release_due_outcome_beds() == 0
    assert service._outcome_release_schedule_known


@pytest.mark.parametrize("entity", ["beds", "admissions", "patient_status_events"])
def test_other_client_changes_invalidate_schedule_without_sql(clock, entity):
    dao = _ScheduleDao()
    patients = PatientService(dao)
    patients.maybe_release_due_outcome_beds()
    facade = RemCardService.__new__(RemCardService)
    facade._patients = patients
    payload = SyncCoordinator.classify({"changes": [{"entity_name": entity}]})
    facade._handle_data_changes_for_cache(payload)
    assert dao.reads == 1
    assert not patients._outcome_release_schedule_known
    dao.deadline = _Clock.current - timedelta(seconds=1)
    clock.advance(16)
    assert patients.maybe_release_due_outcome_beds() == 1


def test_unrelated_clinical_changes_do_not_schedule_empty_checks(clock):
    dao = _ScheduleDao()
    patients = PatientService(dao)
    patients.maybe_release_due_outcome_beds()
    facade = RemCardService.__new__(RemCardService)
    facade._patients = patients
    for entity in ("vitals", "fluids", "lab_orders"):
        facade._handle_data_changes_for_cache(SyncCoordinator.classify({"changed_entities": [entity]}))
    clock.advance(16)
    patients.maybe_release_due_outcome_beds()
    assert dao.reads == 1


@pytest.mark.parametrize("reason", ["recovery", "cursor_moved_backwards", "partial_change_rows"])
def test_recovery_and_change_log_gaps_discard_schedule(clock, reason):
    patients = PatientService(_ScheduleDao())
    patients.maybe_release_due_outcome_beds()
    facade = RemCardService.__new__(RemCardService)
    facade._patients = patients
    facade._vitals = SimpleNamespace(invalidate_cache=lambda: None)
    facade._handle_data_changes_for_cache(SyncCoordinator.classify({"reason": reason}))
    assert not patients._outcome_release_schedule_known


def test_invalidation_during_query_cannot_publish_old_schedule(clock):
    dao = _ScheduleDao()
    patients = PatientService(dao)
    dao.before_read = patients.invalidate_outcome_release_schedule
    patients.maybe_release_due_outcome_beds()
    assert not patients._outcome_release_schedule_known
    dao.before_read = None
    clock.advance(16)
    patients.maybe_release_due_outcome_beds()
    assert dao.reads == 2


def test_failed_query_retries_without_trusting_an_empty_schedule(clock):
    dao = _ScheduleDao()
    patients = PatientService(dao)

    def fail():
        raise OSError("network unavailable")

    dao.before_read = fail
    patients.maybe_release_due_outcome_beds()
    assert not patients._outcome_release_schedule_known
    dao.before_read = None
    clock.advance(16)
    patients.maybe_release_due_outcome_beds()
    assert patients._outcome_release_schedule_known


def test_forward_clock_jump_runs_known_deadline(clock):
    dao = _ScheduleDao()
    dao.deadline = _Clock.current + timedelta(minutes=10)
    patients = PatientService(dao)
    patients.maybe_release_due_outcome_beds()
    clock.mono += 16
    _Clock.current += timedelta(minutes=11)
    assert patients.maybe_release_due_outcome_beds() == 1


def test_missed_notification_is_caught_within_a_minute(clock):
    dao = _ScheduleDao()
    patients = PatientService(dao)
    patients.maybe_release_due_outcome_beds()
    dao.deadline = _Clock.current - timedelta(minutes=1)
    clock.advance(59)
    assert patients.maybe_release_due_outcome_beds() == 0
    clock.advance(1)
    assert patients.maybe_release_due_outcome_beds() == 1


def test_failed_schedule_read_leaves_no_write_and_outage_blocks_new_checks(clock):
    data = _service_harness()
    dao = _ScheduleDao()
    patients = PatientService(dao, data_service=data)

    def fail():
        raise OSError("network path is unavailable")

    dao.before_read = fail
    try:
        assert patients.maybe_release_due_outcome_beds_async(force=True)
        assert _wait_until(lambda: not patients._outcome_release_worker_active)
        assert not data.write_outcomes()
        assert not patients._outcome_release_schedule_known
        data.block_new_writes_for_runtime_outage({"category": "network_unavailable"})
        assert not patients.maybe_release_due_outcome_beds_async(force=True)
        assert dao.reads == 1
    finally:
        assert data.shutdown(timeout=1, application_exit=True)


def test_idle_schedule_does_not_submit_tasks_to_real_write_queue(clock):
    data = _service_harness()
    dao = _ScheduleDao()
    patients = PatientService(dao, data_service=data)
    read_started = threading.Event()
    finish_read = threading.Event()
    user_write_finished = threading.Event()

    def wait_on_read():
        read_started.set()
        assert finish_read.wait(3)

    try:
        dao.before_read = wait_on_read
        assert patients.maybe_release_due_outcome_beds_async(force=True)
        assert read_started.wait(1)
        assert not data.write_outcomes()
        assert data.enqueue_write("status_rollback:1", lambda: user_write_finished.set())
        assert user_write_finished.wait(1)
        finish_read.set()
        assert _wait_until(lambda: not patients._outcome_release_worker_active)
        dao.before_read = None
        clock.advance(16)
        assert not patients.maybe_release_due_outcome_beds_async()
        assert len(data.write_outcomes()) == 1
        # An overdue visible row can force reconciliation even if the cache
        # has not yet received the other client's change notification.
        dao.deadline = _Clock.current - timedelta(seconds=1)
        assert patients.maybe_release_due_outcome_beds_async(force=True)
        assert _wait_until(lambda: len(data.write_outcomes()) == 2 and data.write_outcomes()[1]["state"] == "committed")
        assert dao.releases == 1
    finally:
        finish_read.set()
        assert data.shutdown(timeout=1)


@pytest.fixture
def db(clock):
    database = _MemoryDb(datetime(2026, 10, 2, 8))

    def write(operation, **kwargs):
        with database.remcard_transaction() as cursor:
            return operation(cursor)

    database.run_write_operation = write
    database.conn.execute("DELETE FROM patient_status_events")
    database.conn.commit()
    try:
        yield database
    finally:
        database.close()


def _outcome(db, status="TRANSFERRED", at="2026-10-03T07:30:00"):
    db.conn.execute(
        "INSERT INTO patient_status_events(admission_id, status, start_time) VALUES (1, ?, ?)",
        (status, at),
    )
    db.conn.commit()


@pytest.mark.parametrize("status", ["TRANSFERRED", "DEAD"])
def test_real_sqlite_releases_at_exact_thirty_minute_boundary(db, clock, status):
    _outcome(db, status)
    patients = PatientService(PatientDAO(db))
    _Clock.current = datetime(2026, 10, 3, 7, 59, 59)
    assert patients.maybe_release_due_outcome_beds() == 0
    assert db.conn.execute("SELECT status FROM beds").fetchone()[0] == "OCCUPIED"
    clock.advance(1)
    assert patients.maybe_release_due_outcome_beds(force=True) == 1
    assert db.conn.execute("SELECT status FROM beds").fetchone()[0] == "FREE"


@pytest.mark.parametrize("change", ["cancel", "postpone", "correct_due_time", "replace_patient", "replace_due_patient"])
def test_transaction_rechecks_racing_outcome_or_bed_change(db, clock, change, tmp_path):
    db.runtime_context = SimpleNamespace(mode="network")
    db._runtime_role = "nurse"
    db._fetch_all_central = db.fetch_all_remcard
    db.medical_db_lock_path = str(tmp_path / "db.lock")
    _outcome(db)
    original_write = db.run_write_operation

    def race(operation, **kwargs):
        if change == "cancel":
            db.conn.execute("UPDATE patient_status_events SET end_time = '2026-10-03T08:00:00'")
        elif change == "postpone":
            db.conn.execute("UPDATE patient_status_events SET start_time = '2026-10-03T07:59:00'")
        elif change == "correct_due_time":
            db.conn.execute("UPDATE patient_status_events SET start_time = '2026-10-03T07:20:00'")
        else:
            db.conn.execute("UPDATE beds SET current_admission_id = 2")
            if change == "replace_due_patient":
                db.conn.execute("UPDATE patient_status_events SET admission_id = 2")
        db.conn.commit()
        return original_write(operation, **kwargs)

    db.run_write_operation = race
    assert PatientService(PatientDAO(db)).maybe_release_due_outcome_beds() == 0
    assert db.conn.execute("SELECT status FROM beds").fetchone()[0] == "OCCUPIED"


def test_two_clients_cannot_release_twice(db, clock):
    _outcome(db)
    assert PatientService(PatientDAO(db)).maybe_release_due_outcome_beds() == 1
    assert PatientService(PatientDAO(db)).maybe_release_due_outcome_beds() == 0


def test_schedule_preserves_ready_replica_read_policy_without_central_access(db, clock):
    _outcome(db)
    manager = DatabaseManager.__new__(DatabaseManager)
    manager._in_current_thread_remcard_transaction = lambda: False
    manager._should_read_from_local = lambda: True
    manager._local_replica = SimpleNamespace(fetch_all=db.fetch_all_remcard)

    def forbid_central(*args, **kwargs):
        raise AssertionError("central access must not be added for a ready replica")

    manager._fetch_all_central = forbid_central
    assert PatientDAO(manager).get_next_outcome_bed_release_at() == _Clock.current


def test_invalid_time_closed_outcome_and_free_bed_do_not_create_deadlines(db, clock):
    _outcome(db, at="not-a-time")
    dao = PatientDAO(db)
    assert dao.get_next_outcome_bed_release_at() is None
    db.conn.execute("UPDATE patient_status_events SET start_time = '2026-10-03T07:30:00', end_time = '2026-10-03T07:45:00'")
    assert dao.get_next_outcome_bed_release_at() is None
    db.conn.execute("UPDATE patient_status_events SET end_time = NULL")
    db.conn.execute("UPDATE beds SET status = 'FREE'")
    assert dao.get_next_outcome_bed_release_at() is None


def _hold_release_slot(path, ready, stop):
    import os
    from rem_card.app.sqlite_shared import outcome_release_slot

    with outcome_release_slot(path) as elected:
        assert elected
        ready.set()
        stop.wait(10)
        os._exit(7)


@pytest.mark.parametrize("status", ["TRANSFERRED", "DEAD"])
def test_contender_rechecks_after_peer_exit_and_lost_commit(db, clock, tmp_path, status):
    import multiprocessing

    _outcome(db, status)
    db.runtime_context = SimpleNamespace(mode="network")
    db._runtime_role = "doctor"
    db._fetch_all_central = db.fetch_all_remcard
    db.medical_db_lock_path = str(tmp_path / "db.lock")
    ctx = multiprocessing.get_context("spawn")
    ready, stop = ctx.Event(), ctx.Event()
    peer = ctx.Process(target=_hold_release_slot, args=(db.medical_db_lock_path, ready, stop))
    peer.start()
    service = PatientService(PatientDAO(db))
    try:
        assert ready.wait(5)
        assert service.maybe_release_due_outcome_beds(force=True) == 0
        assert not service._outcome_release_schedule_known
        assert db.conn.execute("SELECT status FROM beds").fetchone()[0] == "OCCUPIED"
    finally:
        stop.set()
        peer.join(5)
    assert peer.exitcode == 7
    original = db.run_write_operation
    writes = []

    def lost_reply(op, **kwargs):
        writes.append(original(op, **kwargs))
        raise OSError("lost commit response")

    db.run_write_operation = lost_reply
    clock.advance(16)
    assert service.maybe_release_due_outcome_beds() == 0
    assert writes == [1]
    assert db.conn.execute("SELECT is_active FROM admissions WHERE id=1").fetchone()[0] == 0
    # The local schedule still sees the previous occupant. Only the central
    # precheck is allowed to decide whether another write is needed.
    db._fetch_all_central = db.fetch_all_remcard
    db.fetch_all_remcard = lambda *_: [{"outcome_time": "2026-10-03 07:30:00"}]
    clock.advance(16)
    assert service.maybe_release_due_outcome_beds() == 0
    assert writes == [1]


def test_slow_elected_reconciliation_does_not_block_user_queue(tmp_path):
    started, resume, saved = threading.Event(), threading.Event(), threading.Event()
    data = _service_harness()

    def central(*args):
        started.set()
        assert resume.wait(5)
        return []

    db = SimpleNamespace(
        runtime_context=SimpleNamespace(mode="network"), _runtime_role="nurse",
        medical_db_lock_path=str(tmp_path / "db.lock"), _fetch_all_central=central,
        fetch_all_remcard=lambda *_: [{"outcome_time": "2020-01-01 10:00:00"}],
    )
    service = PatientService(PatientDAO(db), data)
    try:
        assert service.maybe_release_due_outcome_beds_async(force=True)
        assert started.wait(3)
        assert not data.write_outcomes()
        assert data.enqueue_write("status_rollback:1", saved.set)
        assert saved.wait(1)
    finally:
        resume.set()
        assert _wait_until(lambda: not service._outcome_release_worker_active)
        assert data.shutdown(timeout=1)


def test_failed_release_rolls_back_then_peer_can_finish(db, clock, tmp_path):
    _outcome(db)
    db.runtime_context = SimpleNamespace(mode="network")
    db._runtime_role = "doctor"
    db._fetch_all_central = db.fetch_all_remcard
    db.medical_db_lock_path = str(tmp_path / "db.lock")
    original = db.run_write_operation

    def fail(op, **kwargs):
        def rollback(cursor):
            assert op(cursor) == 1
            raise RuntimeError("interrupted")
        return original(rollback, **kwargs)

    db.run_write_operation = fail
    assert PatientService(PatientDAO(db)).maybe_release_due_outcome_beds(force=True) == 0
    assert db.conn.execute("SELECT status FROM beds").fetchone()[0] == "OCCUPIED"
    db.run_write_operation = original
    assert PatientService(PatientDAO(db)).maybe_release_due_outcome_beds(force=True) == 1


@pytest.mark.parametrize("mode,role", [
    ("emergency", "doctor"), ("emergency", "nurse"), ("opblock_offline", "opblock"),
    ("snapshot", "doctor"), ("network", "operblock"),
])
def test_local_runtime_preserves_original_read_and_skips_election(db, clock, monkeypatch, mode, role):
    from rem_card.data.dao import patient_dao

    db.runtime_context = SimpleNamespace(mode=mode)
    db._runtime_role = role
    db._fetch_all_central = lambda *_: pytest.fail("unexpected direct central read")
    monkeypatch.setattr(patient_dao, "outcome_release_slot", lambda *_: pytest.fail("unexpected election"))
    _outcome(db)
    dao = PatientDAO(db)
    assert not dao.shared_outcome_release
    assert dao.release_due_outcome_beds() == 1
