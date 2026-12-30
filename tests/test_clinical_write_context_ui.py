import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from rem_card.services.shift_service import ShiftService
from rem_card.services.card_entry_undo import UndoSelectionChanged
from rem_card.ui.shared.vitals_widget import VitalsWidget, CustomMessageBox
from rem_card.ui.shared.components.balance_controller import BalanceController
from rem_card.ui.shared.balance_snapshot_sync import BalanceSnapshotSync


SHIFT = datetime(2026, 9, 6, 8)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class QueuedService:
    status_service = None
    normalize_time = staticmethod(ShiftService.normalize_time)
    is_time_input_valid = staticmethod(ShiftService.is_time_input_valid)
    resolve_datetime = staticmethod(ShiftService.resolve_datetime)
    get_day_period = staticmethod(ShiftService.get_day_period)
    next_full_hour = staticmethod(lambda *_: "09:00")
    display_hint = staticmethod(lambda value, _: {"label": value, "text": ""})
    suggest_vital_time = staticmethod(lambda *_a, **_k: "08:00")
    get_vitals = staticmethod(lambda *_: [])
    get_effective_bounds = staticmethod(lambda *_: (SHIFT, SHIFT + timedelta(days=1)))

    def __init__(self):
        self.queue = []
        self.saved = []
        self.undone = []
        self.vital_service = SimpleNamespace(shift_service=ShiftService)

    def enqueue_write(self, **operation):
        self.queue.append(operation)

    def finish(self, index=0):
        request = self.queue.pop(index)
        result = request["operation"]()
        request["on_success"](result)

    def add_vital(self, dto, shift, **_kwargs):
        self.saved.append((dto.admission_id, shift))
        dto.id, dto.revision = len(self.saved), 0
        return {"admission_id": dto.admission_id, "vital_id": dto.id, "revision": 0, "before": None}

    def undo_vital_change(self, change):
        self.undone.append(dict(change))
        return {"action": "delete", "vital_id": change["vital_id"]}

    def upsert_hourly_output(self, **values):
        self.saved.append(values)
        return {"action": "add", "fluid_id": len(self.saved), "new_revision": 0, "old_value": 0, "new_value": values["value"]}

    def delete_fluid_by_id(self, fluid_id, **kwargs):
        self.undone.append((fluid_id, kwargs["expected_revision"]))

    def restore_hourly_output(self, fluid_id, row_key, old_value, *, expected_revision):
        self.undone.append((fluid_id, expected_revision))
        return expected_revision + 1


@pytest.fixture
def widget(app, monkeypatch):
    monkeypatch.setattr(CustomMessageBox, "question", lambda *_: CustomMessageBox.Yes)
    service = QueuedService()
    view = VitalsWidget(service, 1, SHIFT, allow_future_input=True, forced_settings={"pulse": 1})
    view.patient = SimpleNamespace(admission_datetime=None)
    view._cached_vitals = []
    view.pulse.setText("70")
    return view, service


def test_vital_save_captures_date_and_does_not_clear_new_patient_input(widget):
    view, service = widget
    view.save_data()
    view.admission_id, view.shift_date = 2, SHIFT + timedelta(days=1)
    view.pulse.setText("90")
    view._cached_vitals = []
    service.finish()
    assert service.saved == [(1, SHIFT)]
    assert view.pulse.text() == "90"
    assert view._cached_vitals == []
    view.update_undo_button_state()
    assert not view.undo_btn.isEnabled()
    view.admission_id, view.shift_date = 1, SHIFT
    view.update_undo_button_state()
    assert view.undo_btn.isEnabled()


def test_roundtrip_navigation_does_not_clear_reentered_values(widget):
    view, service = widget
    view.save_data()
    view.admission_id = 2
    view.admission_id = 1
    view.pulse.setText("70")
    service.finish()
    assert view.pulse.text() == "70"


def test_vital_confirmed_receipt_hydrates_local_projection(widget):
    view, service = widget
    service.add_vital = lambda *_a, **_k: {"admission_id": 1, "vital_id": 15, "revision": 3, "before": {"temp": 36.7}}
    view.save_data()
    service.finish()
    assert view._cached_vitals[0].id == 15
    assert view._cached_vitals[0].revision == 3
    assert view._cached_vitals[0].temp == 36.7


@pytest.mark.parametrize("peer_change", ["edited", "deleted", "replaced"])
def test_vital_late_save_receipt_keeps_newer_snapshot(widget, peer_change):
    from rem_card.data.dao.vitals_dao import VitalsDAO
    from test_collaborative_clinical_writes import ClinicalDb, save_vital

    view, service = widget
    db = ClinicalDb()
    with closing(db.conn) as conn:
        def persist(dto, _shift, *, force, expected_revision):
            with db.remcard_transaction():
                return VitalsDAO(db).add_vital(dto, expected_revision=expected_revision)

        service.add_vital = persist
        view.save_data()
        request = service.queue.pop()
        receipt = request["operation"]()
        if peer_change == "edited":
            latest, _ = save_vital(db, expected=receipt["revision"], pulse=90, temp=37)
        else:
            with db.remcard_transaction():
                conn.execute("DELETE FROM vitals WHERE id=?", (receipt["vital_id"],))
            latest = save_vital(db, pulse=90, temp=37)[0] if peer_change == "replaced" else None
        view.apply_context_snapshot(
            patient=view.patient, settings={"pulse": 1},
            effective_bounds=(SHIFT, SHIFT + timedelta(days=1)),
            has_vitals=latest is not None, vitals=[latest] if latest is not None else [],
        )
        notifications, refreshes = [], []
        view.vital_changed.connect(notifications.append)
        view.data_changed.connect(lambda: refreshes.append(True))

        request["on_success"](receipt)

        assert view._cached_vitals == ([latest] if latest is not None else [])
        assert notifications == []
        assert refreshes == [True]
        assert view.save_btn.isEnabled()


def test_vital_late_save_receipt_can_update_an_older_snapshot_of_same_row(widget):
    from rem_card.data.dto.remcard_dto import VitalDTO

    view, service = widget
    original = VitalDTO(id=15, admission_id=1, timestamp=SHIFT, pulse=65, revision=2)
    view._cached_vitals = [original]
    service.add_vital = lambda *_a, **_kw: {"admission_id": 1, "vital_id": 15, "revision": 3}
    view.save_data()
    view.apply_context_snapshot(
        patient=view.patient, settings={"pulse": 1},
        effective_bounds=(SHIFT, SHIFT + timedelta(days=1)), has_vitals=True, vitals=[original],
    )
    notifications = []
    view.vital_changed.connect(notifications.append)

    service.finish()

    assert len(notifications) == 1
    assert view._cached_vitals[0].pulse == 70
    assert view._cached_vitals[0].revision == 3


def test_vital_late_undo_receipt_keeps_a_newer_confirmed_row(widget):
    from rem_card.data.dto.remcard_dto import VitalDTO

    view, service = widget
    current = VitalDTO(id=15, admission_id=1, timestamp=SHIFT, pulse=80, revision=2)
    view._cached_vitals = [current]
    view._undo_by_context[view._write_context()] = [{
        "admission_id": 1, "vital_id": 15, "revision": 2, "previous_revision": 1, "before": {"pulse": 70},
    }]
    service.undo_vital_change = lambda *_: {
        "action": "upsert", "vital_id": 15, "revision": 3,
        "vital": {"id": 15, "admission_id": 1, "timestamp": SHIFT, "pulse": 70, "revision": 3},
    }
    view.undo_last_vital()
    newer = VitalDTO(id=15, admission_id=1, timestamp=SHIFT, pulse=90, revision=4)
    view.apply_context_snapshot(
        patient=view.patient, settings={"pulse": 1},
        effective_bounds=(SHIFT, SHIFT + timedelta(days=1)), has_vitals=True, vitals=[newer],
    )
    notifications = []
    view.vital_changed.connect(notifications.append)

    service.finish()

    assert view._cached_vitals == [newer]
    assert not notifications
    assert not view.undo_btn.isEnabled()


def test_vital_checks_current_status_once_in_write_worker(widget, monkeypatch):
    from rem_card.data.dto.remcard_dto import PatientStatus, PatientStatusEventDTO
    from rem_card.services.vital_service import VitalService

    view, service = widget
    view.patient.transfer_datetime = None
    time_read = []
    commits = []
    warnings = []
    in_transaction = False
    state = PatientStatus.ACTIVE

    @contextmanager
    def transaction():
        nonlocal in_transaction
        in_transaction = True
        try:
            yield
        finally:
            in_transaction = False

    def get_event_at(_admission_id, when):
        assert in_transaction
        time_read.append(when)
        return PatientStatusEventDTO(status=state, start_time=when - timedelta(minutes=1))

    vital_service = VitalService(
        SimpleNamespace(
            db=SimpleNamespace(remcard_transaction=transaction),
            add_vital=lambda dto, **_kw: commits.append(dto),
        ),
        SimpleNamespace(get_patient_by_id=lambda _: view.patient),
        SimpleNamespace(get_event_at=get_event_at),
    )
    service.add_vital_from_card = vital_service.add_vital_from_card
    monkeypatch.setattr(CustomMessageBox, "warning", lambda _, __, message: warnings.append(message))

    view.save_data()
    assert not time_read
    state = PatientStatus.DEAD
    request = service.queue.pop()
    with pytest.raises(ValueError, match="умер") as error:
        request["operation"]()
    request["on_error"](error.value)
    assert len(time_read) == 1 and not commits
    assert view.pulse.text() == "70" and len(warnings) == 1
    assert view.save_btn.isEnabled()

    state = PatientStatus.ACTIVE
    view.save_data()
    service.finish()
    assert len(time_read) == 2 and len(commits) == 1


def test_queued_vital_undo_keeps_original_patient_and_service(widget):
    view, service = widget
    view.save_data()
    service.finish()
    view.undo_last_vital()
    view.admission_id = 2
    view.service = QueuedService()
    service.finish()
    assert service.undone[0]["admission_id"] == 1
    assert service.undone[0]["vital_id"] == 1
    assert not view.service.undone


def test_vital_undo_is_disabled_for_foreign_rows(widget):
    view, _ = widget
    view._has_vitals = True
    view.update_undo_button_state()
    assert not view.undo_btn.isEnabled()


def test_operblock_queued_writer_retains_original_operation_context():
    from rem_card.ui.operblock_view.operblock_vitals_adapter import OperBlockVitalsServiceAdapter
    from rem_card.data.dto.remcard_dto import VitalDTO
    calls = []
    def add(dto, **kwargs):
        calls.append(dto.admission_id)
        return {"admission_id": dto.admission_id, "vital_id": 1, "revision": 0, "before": None}
    adapter = OperBlockVitalsServiceAdapter(QueuedService(), SimpleNamespace(add_vital_record=add))
    adapter.set_operation_context(operation_case_id=1, admission_id=1, started_at=SHIFT, ended_at=None)
    captured = adapter.capture_vital_writer()
    adapter.set_operation_context(operation_case_id=2, admission_id=2, started_at=SHIFT + timedelta(hours=2), ended_at=None)
    result = captured.add_vital(VitalDTO(id=None, admission_id=1, timestamp=SHIFT, pulse=70))
    assert calls == [1] and result["operation_case_id"] == 1


@pytest.mark.parametrize("panel", ["current", "w1"])
def test_order_panels_send_displayed_version_to_captured_service(panel):
    from rem_card.ui.shared.components.current_orders_widget import CurrentNurseOrdersWidget
    from rem_card.ui.rem_card_sectors.sector_w1a import SectorW1a
    requests, written = [], []
    service = SimpleNamespace(set_nurse_order_mark=lambda *args, **kwargs: written.append((args, kwargs)))
    harness = SimpleNamespace(
        _display_enabled=True, _pending_marks={}, _all_data=[{"id": 17, "version": 7, "expected_revision": 7}], service=service,
        _is_shutting_down=False, _cache_key=lambda: (1, SHIFT),
        _is_lab_order_card_id=lambda _: False, _get_pending_mark=lambda _: None,
        _set_pending_mark=lambda *_: None, _render_from_cache=lambda: None,
        _enqueue_write=lambda *args, **kwargs: requests.append((args, kwargs)),
        localBalanceChanged=SimpleNamespace(emit=lambda: None),
    )
    method = CurrentNurseOrdersWidget.handle_status_change if panel == "current" else SectorW1a.handle_status_change
    before_click = datetime.now()
    method(harness, 17, "nurse_executed")
    after_click = datetime.now()
    harness.service = SimpleNamespace()
    args, kwargs = requests[0]
    operation = kwargs.get("operation") or args[1]
    operation()
    assert len(written) == 1
    values, options = written[0]
    assert values == (17, "nurse_executed")
    assert options["expected_version"] == 7
    assert before_click <= options["marked_at"] <= after_click


def test_balance_history_is_separate_for_patient_and_day(app):
    service = QueuedService()
    controller = BalanceController(service, 1, SHIFT)
    refreshes = []
    controller.refresh_requested.connect(lambda: refreshes.append(True))
    controller._process_update("urine", 8, 100)
    service.finish()
    controller.admission_id = 2
    controller.undo()
    assert not service.queue
    controller.admission_id = 1
    controller.shift_date = SHIFT + timedelta(days=1)
    controller.undo()
    assert not service.queue
    controller.shift_date = SHIFT
    controller.undo()
    service.finish()
    assert service.undone == [(1, 0)]
    assert len(refreshes) == 2


@pytest.mark.parametrize("section", ["vitals", "balance"])
def test_shared_undo_prompts_again_before_using_a_new_token(widget, monkeypatch, section):
    view, service = widget
    preview_method = "preview_vital_undo" if section == "vitals" else "preview_hourly_output_undo"
    previews = iter([
        {"token": ("first", 1), "description": "10:00", "before": None, "current": {}},
        {"token": ("second", 2), "description": "11:00", "before": None, "current": {}},
    ])
    setattr(service, preview_method, lambda admission_id: next(previews))
    prompts = []

    def question(_parent, _title, text):
        prompts.append(text)
        assert not service.queue
        return CustomMessageBox.Yes

    monkeypatch.setattr(CustomMessageBox, "question", question)
    if section == "vitals":
        view.undo_last_vital()
    else:
        controller = BalanceController(service, 1, SHIFT)
        controller.undo()

    def wait_for_queued_operation():
        for _ in range(100):
            if service.queue:
                return service.queue.pop(0)
            QTest.qWait(10)
        pytest.fail("Undo was not queued after confirmation")

    first = wait_for_queued_operation()
    assert first["operation"].args == (1, ("first", 1))
    first["on_error"](UndoSelectionChanged("Данные изменились"))
    second = wait_for_queued_operation()
    assert second["operation"].args == (1, ("second", 2))
    assert len(prompts) == 2 and "10:00" in prompts[0]
    assert "Данные изменились" in prompts[1] and "11:00" in prompts[1]
    second["on_success"](None)


def test_balance_completion_does_not_unlock_another_pending_patient(app):
    service = QueuedService()
    controller = BalanceController(service, 1, SHIFT)
    controller._process_update("urine", 8, 100)
    controller.admission_id = 2
    controller._process_update("urine", 8, 200)
    service.finish()
    assert controller._write_pending
    assert controller._undo_stack == []
    service.finish()
    assert not controller._write_pending
    assert len(controller._undo_stack) == 1
    controller.admission_id = 1
    assert len(controller._undo_stack) == 1


def test_balance_sequential_undo_uses_revision_produced_by_previous_undo(app):
    service = QueuedService()
    controller = BalanceController(service, 1, SHIFT)
    controller._undo_stack.extend([
        ("add", 10, 0), ("update", 10, "urine", 100, 1, 0), ("update", 10, "urine", 200, 2, 1),
    ])
    for _ in range(3):
        controller.undo()
        service.finish()
    assert service.undone == [(10, 2), (10, 3), (10, 4)]
    assert not controller._undo_stack


@pytest.mark.parametrize("peer_edited", [False, True])
def test_vital_sequential_undo_keeps_peer_field_in_same_minute(widget, peer_edited):
    from rem_card.data.dao.vitals_dao import VitalsDAO
    from rem_card.services.concurrency import DataConflictError
    from rem_card.services.vital_service import VitalService
    from test_collaborative_clinical_writes import ClinicalDb, save_vital

    view, service = widget
    db = ClinicalDb()
    with closing(db.conn) as conn:
        service.undo_vital_change = VitalService(VitalsDAO(db), None).undo_vital_change

        def save(dto, _, **kwargs):
            kwargs.pop("force")
            with db.remcard_transaction():
                return VitalsDAO(db).add_vital(dto, **kwargs)

        service.add_vital = save
        view.save_data()
        service.finish()
        if peer_edited:
            peer, _ = save_vital(db, temp=37, expected=0)
            view._cache_saved_vital(peer)
        view._set_time_from_service("08:00")
        view.pulse.setText("80")
        view.save_data()
        service.finish()
        view.undo_last_vital()
        service.finish()

        view.undo_last_vital()
        if peer_edited:
            request = service.queue.pop()
            with pytest.raises(DataConflictError):
                request["operation"]()
            assert tuple(conn.execute("SELECT pulse, temp FROM vitals").fetchone()) == (70, 37)
        else:
            service.finish()
            assert conn.execute("SELECT id FROM vitals").fetchone() is None


@pytest.mark.parametrize("peer_edited", [False, True])
def test_balance_sequential_undo_keeps_peer_field_in_same_hour(app, peer_edited):
    from rem_card.data.dao.fluids_dao import FluidsDAO
    from rem_card.services.concurrency import DataConflictError
    from rem_card.services.fluid_service import FluidService
    from rem_card.services.shift_service import ShiftService
    from test_collaborative_clinical_writes import ClinicalDb

    db = ClinicalDb()
    with closing(db.conn) as conn:
        backend = FluidService(FluidsDAO(db), SimpleNamespace(shift_service=ShiftService()))
        bounds = SHIFT, SHIFT + timedelta(days=1)
        queue = QueuedService()
        service = SimpleNamespace(enqueue_write=queue.enqueue_write, upsert_hourly_output=backend.upsert_hourly_output,
                                  undo_hourly_output=backend.undo_hourly_output)
        controller = BalanceController(service, 1, SHIFT)
        controller._process_update("urine", 8, 100)
        queue.finish()
        if peer_edited:
            backend.upsert_hourly_output(1, SHIFT, 8, "drain_output", 40, expected_revision=0)
            controller.apply_loaded_data(backend.get_fluids_in_bounds(1, *bounds), bounds)
        controller._process_update("urine", 8, 120)
        queue.finish()
        controller.undo()
        queue.finish()

        controller.undo()
        if peer_edited:
            request = queue.queue.pop()
            with pytest.raises(DataConflictError):
                request["operation"]()
            assert tuple(conn.execute("SELECT urine, drain_output FROM fluids").fetchone()) == (100, 40)
        else:
            queue.finish()
            assert conn.execute("SELECT id FROM fluids").fetchone() is None


def test_balance_refresh_only_schedules_read(app):
    controller = BalanceController(QueuedService(), 1, SHIFT)
    requests = []
    controller.refresh_requested.connect(lambda: requests.append(True))
    controller.refresh()
    assert requests == [True]


def test_balance_roundtrip_keeps_new_input_and_clears_other_patient_revisions(app):
    controller = BalanceController(QueuedService(), 1, SHIFT)
    cleared = []
    controller._hour_revision_map[8] = 12
    controller._process_update("urine", 8, 100, on_success=lambda _: cleared.append(True))
    controller.admission_id = 2
    assert controller._hour_revision_map == {}
    controller.admission_id = 1
    controller.service.finish()
    assert cleared == []
    assert len(controller._undo_stack) == 1


def test_balance_current_shift_does_not_read_patient_or_accept_cached_archive(app):
    now = datetime.now()
    controller = BalanceController(QueuedService(), 1, now)
    assert controller.is_current_shift()
    controller.shift_date = now - timedelta(days=2)
    controller._effective_bounds_cache = ShiftService.get_day_period(controller.shift_date)
    assert not controller.is_current_shift()


def test_quick_balance_outcome_guard_runs_in_queued_operation(app):
    reads = []
    service = QueuedService()
    status = SimpleNamespace(status=SimpleNamespace(is_outcome=lambda: True), start_time=SHIFT)
    service.vital_service.status_service = SimpleNamespace(get_current_status=lambda adm: reads.append(adm) or status)
    controller = BalanceController(service, 1, SHIFT)
    controller._process_update("urine", 9, 100, quick_input_time=SHIFT + timedelta(minutes=61))
    assert not reads
    with pytest.raises(ValueError, match="исхода"):
        service.queue[0]["operation"]()
    assert reads == [1]
    assert service.saved == []


@pytest.mark.parametrize("action", ["save", "undo"])
def test_vital_queue_rejection_releases_pending_state(widget, monkeypatch, action):
    view, service = widget
    if action == "undo":
        view.save_data()
        service.finish()
    errors = []
    monkeypatch.setattr(CustomMessageBox, "critical", lambda *args: errors.append(args))
    def reject(**_kwargs):
        raise RuntimeError("Queue is closed")
    service.enqueue_write = reject
    view.save_data() if action == "save" else view.undo_last_vital()
    assert errors and not view._pending_contexts
    assert view.save_btn.isEnabled()


def test_failed_balance_load_keeps_last_good_snapshot_and_reports_status(app):
    messages = []
    sync = BalanceSnapshotSync(app, context_provider=lambda: "patient-1", load_snapshot=lambda _: {}, apply_snapshot=lambda *_: None, role="test", status_callback=messages.append)
    accepted = {"change_id": 3, "balance_runtime": {"oral_totals": {"actual": 350}}}
    sync._accepted_snapshot = accepted
    sync._active_request = {"context": "patient-1", "generation": sync._generation}
    sync._on_failed(OSError("synthetic read failure"))
    assert sync._accepted_snapshot is accepted
    assert sync.is_dirty and sync._pending
    assert messages and "не обновлён" in messages[-1]
    sync._on_succeeded({**sync._active_request, "snapshot": {"change_id": 4, "balance_runtime": {"oral_totals": {"actual": 400}}}})
    assert not sync.is_dirty
    assert messages[-1] == ""
    sync.shutdown()


def _wait_for_discard(app, predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    pytest.fail("Timed out waiting for the local journal or its Qt callback")


@pytest.mark.parametrize("acknowledge_now", [True, False])
def test_validation_acknowledgement_clears_only_rejected_input(app, widget, tmp_path, acknowledge_now):
    from rem_card.app.clinical_write_journal import ClinicalWriteJournal, database_generation
    from rem_card.app.unified_db_schema import ensure_unified_schema
    from rem_card.services.clinical_validation import ClinicalValidationError
    from rem_card.services.clinical_write import ClinicalWriteCoordinator
    from rem_card.services.data_service import DataService
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    view, service = widget
    source = str(tmp_path / "central.db")
    with closing(sqlite3.connect(source)) as conn:
        ensure_unified_schema(conn)
    db = SimpleNamespace(db_path=source)

    def reopen():
        journal = ClinicalWriteJournal(tmp_path / "pending.db", source, "doctor")
        return ClinicalWriteCoordinator(db, service, journal, database_generation(source), "doctor",
                                        DataService._terminal_write_state)

    writer = reopen()
    view.save_data()
    request = service.queue.pop()
    operation = request["operation"]
    writer.prepare(operation, request["description"])
    error = ClinicalValidationError("Проверьте значение показателя.")
    writer.failed(operation.operation_id, error)
    writer.journal.record("other", writer.generation, "other", operation.freeze_payload())
    writer.journal.transition("other", "failed", retryable=True)
    observed = []

    def respond():
        dialog = app.activeModalWidget()
        buttons = dialog.findChildren(QPushButton, "DialogOkBtn")
        observed.append([button.text() for button in buttons])
        if acknowledge_now:
            buttons[0].click()
        else:
            dialog.reject()

    QTimer.singleShot(0, respond)
    request["on_error"](error)
    assert observed == [["Понятно"]]
    assert view.pulse.text() == "70"
    if not acknowledge_now:
        reopened = reopen()
        record, unrelated = reopened.recover()
        assert record["state"] == "validation_rejected"
        assert unrelated["retryable"]
        recovery = SimpleNamespace(discard_recovered_clinical_write=lambda op: reopened.discard(op, recovered=True))
        show_recovered_writes(view, recovery, [record], lambda: True, service.saved.append)
        dialog = app.activeModalWidget()
        button, = dialog.findChildren(QPushButton, "DialogOkBtn")
        assert button.text() == "Понятно"
        button.click()
    _wait_for_discard(app, lambda: not writer.journal.read(operation.operation_id))
    remaining, = reopen().recover()
    assert remaining["operation_id"] == "other" and remaining["retryable"]
    assert not service.saved and not service.queue
    view.pulse.setText("80")
    view.save_data()
    assert service.queue[0]["operation"].operation_id != operation.operation_id
    service.finish()
    assert service.saved == [(1, SHIFT)]


def test_validation_with_unknown_outcome_never_acknowledges_local_write(app, monkeypatch):
    from rem_card.services.clinical_validation import ClinicalValidationError
    from rem_card.ui.shared.clinical_write_dialog import show_clinical_write_failure

    error = ClinicalValidationError("invalid input")
    error.outcome_unknown = True
    messages = []
    monkeypatch.setattr(CustomMessageBox, "warning", lambda _, title, text: messages.append(title))
    monkeypatch.setattr(CustomMessageBox, "warning_with_actions", lambda *_: pytest.fail("unsafe acknowledgement"))
    show_clinical_write_failure(None, error, message="Ошибка", discard=lambda: pytest.fail("unexpected discard"))
    assert messages == ["Результат записи не подтверждён"]


@pytest.mark.parametrize("action", ["close", "esc", "shutdown", "cancel", "retry"])
def test_busy_dialog_discards_only_explicit_cancel(app, tmp_path, action):
    from rem_card.app.clinical_write_journal import ClinicalWriteJournal
    from rem_card.ui.shared.clinical_write_dialog import show_clinical_write_failure

    path = tmp_path / "journal.db"
    source = str(tmp_path / "central.db")
    journal = ClinicalWriteJournal(path, source, "doctor")
    journal.record("synthetic-operation", "generation", "procedure_cancel_ui:1", "{}")
    journal.transition("synthetic-operation", "failed", retryable=True)
    parent = QWidget()
    retried = []

    def respond():
        dialog = app.activeModalWidget()
        try:
            if action == "esc":
                QTest.keyClick(dialog, Qt.Key_Escape)
            elif action == "shutdown":
                dialog.reject()
            elif action == "close":
                dialog.findChild(QPushButton, "DialogCloseBtn").click()
            else:
                label = "Отменить" if action == "cancel" else "Повторить запись"
                next(button for button in dialog.findChildren(QPushButton) if button.text() == label).click()
        finally:
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, respond)
    show_clinical_write_failure(
        parent, sqlite3.OperationalError("database is locked"), message="Синтетическая запись",
        retry=lambda: retried.append(True),
        discard=lambda: journal.remove("synthetic-operation", only_resolved=True),
    )

    reopened = ClinicalWriteJournal(path, source, "doctor")
    if action == "cancel":
        _wait_for_discard(app, lambda: not reopened.read())
    remaining = [(row["state"], row["retryable"]) for row in reopened.read()]
    assert remaining == ([] if action == "cancel" else [("failed", 1)])
    assert retried == ([True] if action == "retry" else [])


@pytest.mark.parametrize("recovery", [False, True])
def test_busy_journal_retries_only_explicit_discard_off_ui_thread(app, tmp_path, recovery):
    from rem_card.app.clinical_write_journal import ClinicalWriteJournal
    from rem_card.services.clinical_write import ClinicalWriteCoordinator, clinical_write
    from rem_card.services.data_service import DataService
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    journal = ClinicalWriteJournal(tmp_path / "pending.db", str(tmp_path / "central.db"), "doctor")
    coordinator = ClinicalWriteCoordinator(None, None, journal, "generation", "doctor", DataService._terminal_write_state)
    service = SimpleNamespace(_clinical_writes=coordinator)
    service.discard_recovered_clinical_write = DataService.discard_recovered_clinical_write.__get__(service)
    operation = clinical_write(service, "upsert_hourly_output", 1, SHIFT, 8, "urine", 60, target="fluid")
    coordinator.prepare(operation, "balance:1")
    busy = sqlite3.OperationalError("database is locked")
    assert coordinator.failed(operation.operation_id, busy) == "failed"
    initial = journal.read()
    attempts, writes = [], []
    remove = journal.remove

    def tracked_remove(operation_id, **kwargs):
        attempts.append((operation_id, threading.get_ident()))
        return remove(operation_id, **kwargs)

    journal.remove = tracked_remove
    parent = QWidget()

    def click(text):
        dialog = app.activeModalWidget()
        next(button for button in dialog.findChildren(QPushButton) if button.text() == text).click()

    with closing(sqlite3.connect(journal.path)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        if recovery:
            show_recovered_writes(parent, service, initial, lambda: True, writes.append)
            click("Отменить действие")
        else:
            controller = BalanceController(service, 1, SHIFT)
            controller.grid = parent
            QTimer.singleShot(0, lambda: click("Отменить"))
            controller._show_write_failure(
                busy, controller._context_key(), controller._context_generation,
                "Синтетическая запись", operation, lambda: writes.append("retry"),
            )
        _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
        assert journal.read() == initial
        assert [b.text() for b in app.activeModalWidget().findChildren(QPushButton, "DialogOkBtn")] == [
            "Повторить отмену", "Отложить",
        ]

    click("Повторить отмену")
    _wait_for_discard(app, lambda: not journal.read())
    assert [op for op, _ in attempts] == [operation.operation_id] * 2
    assert all(worker != threading.get_ident() for _, worker in attempts)
    assert not writes


def test_discard_false_defers_recovery_and_never_resubmits_on_escape(app):
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    parent = QWidget()
    calls = []

    def refuse(operation):
        calls.append(operation)
        return False

    show_recovered_writes(parent, SimpleNamespace(discard_recovered_clinical_write=refuse), [
        {"state": "failed", "operation_id": "first", "retryable": True},
        {"state": "unknown", "operation_id": "second"},
    ], lambda: True, lambda _: None)
    app.activeModalWidget().findChildren(QPushButton, "DialogOkBtn")[1].click()
    _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
    assert app.activeModalWidget().findChild(QPushButton, "DialogOkBtn").text() == "Повторить отмену"
    QTest.keyClick(app.activeModalWidget(), Qt.Key_Escape)
    _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
    assert app.activeModalWidget().findChild(QPushButton, "DialogOkBtn").text() == "Понятно"
    assert calls == ["first"]


def test_recovery_discard_finishes_without_reopening_a_closed_session(app):
    from rem_card.ui.shared.async_call import AsyncCallThread
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    parent = QWidget()
    session_active = True
    started, release = threading.Event(), threading.Event()

    def remove(_operation):
        started.set()
        release.wait(2)
        raise sqlite3.OperationalError("database is locked")

    show_recovered_writes(parent, SimpleNamespace(discard_recovered_clinical_write=remove), [
        {"state": "failed", "operation_id": "first", "retryable": True},
    ], lambda: session_active, lambda _: None)
    app.activeModalWidget().findChildren(QPushButton, "DialogOkBtn")[1].click()
    assert started.wait(1)
    session_active = False
    release.set()
    assert AsyncCallThread.shutdown_all(timeout_ms=2000)
    app.processEvents()
    assert app.activeModalWidget() is None


def test_balance_discard_error_does_not_open_a_dialog_while_leaving_role(app):
    from rem_card.ui.shared.clinical_write_dialog import discard_clinical_write

    shell = QWidget()
    grid = QWidget(shell)
    shell.show()
    release = threading.Event()
    checked = []

    def remove():
        release.wait(2)
        return False

    discard_clinical_write(grid, remove, message="Баланс жидкости", is_current=lambda: checked.append(True) or True)
    shell._leaving = True
    release.set()
    _wait_for_discard(app, lambda: checked)
    assert not grid.findChildren(QPushButton, "DialogOkBtn")


def test_failed_retry_keeps_previously_dismissed_recovery_records_deferred(app):
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    parent = QWidget()
    records = [{"state": "unknown", "operation_id": "deferred"},
               {"state": "failed", "operation_id": "second", "retryable": True}]
    service = SimpleNamespace(
        retry_recovered_clinical_write=lambda op, on_success, on_error: on_error(RuntimeError()),
        recover_clinical_writes=lambda on_success, on_error: on_success(records),
    )
    show_recovered_writes(parent, service, records, lambda: True, lambda _: None)
    app.activeModalWidget().reject()
    _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
    app.activeModalWidget().findChild(QPushButton, "DialogOkBtn").click()
    _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
    assert app.activeModalWidget().findChild(QPushButton, "DialogOkBtn").text() == "Повторить запись"


def test_discard_parent_rechecks_followup_before_offering_retry(app):
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    parent = QWidget()
    removed = []
    deferred = {"state": "unknown", "operation_id": "deferred"}
    first = {"state": "failed", "operation_id": "first", "retryable": True}
    child = {"state": "failed", "operation_id": "child", "parent_operation_id": "first", "retryable": True}

    def recheck(*, on_success, on_error):
        assert removed == ["first"]
        assert threading.current_thread() is threading.main_thread()
        on_success([deferred, dict(child, state="dependency_abandoned", retryable=False)])

    service = SimpleNamespace(
        discard_recovered_clinical_write=lambda op: removed.append(op) or True,
        recover_clinical_writes=recheck,
    )
    show_recovered_writes(parent, service, [deferred, first, child], lambda: True, lambda _: None)
    app.activeModalWidget().reject()
    _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
    app.activeModalWidget().findChildren(QPushButton, "DialogOkBtn")[1].click()
    _wait_for_discard(app, lambda: app.activeModalWidget() is not None)
    assert [b.text() for b in app.activeModalWidget().findChildren(QPushButton, "DialogOkBtn")] == [
        "Понятно", "Отменить действие",
    ]


def test_cancelling_procedure_conflicts_when_confirmation_outlives_the_displayed_revision(app, monkeypatch, tmp_path):
    from rem_card.app.unified_db_schema import ensure_unified_schema
    from rem_card.data.dao.procedures_dao import ProceduresDAO
    from rem_card.data.dto.procedures_dto import ProcedureDTO
    from rem_card.ui.procedures.procedures_panel import ProceduresPanel

    # The conflict triggers another asynchronous refresh. Its reader must not
    # share the connection that the UI thread closes when this test exits.
    path = tmp_path / "procedures.db"

    def fetch_all(query, params):
        with closing(sqlite3.connect(path)) as reader:
            reader.row_factory = sqlite3.Row
            return reader.execute(query, params).fetchall()

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        ensure_unified_schema(conn)
        adapter = SimpleNamespace(fetch_all_remcard=fetch_all)
        dao = ProceduresDAO(adapter)
        with conn:
            conn.execute("INSERT INTO patients (id, full_name) VALUES (1, 'Synthetic')")
            conn.execute(
                "INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                "VALUES (1, 1, 1, 'synthetic', ?)", (SHIFT.isoformat(),),
            )
            procedure_id = dao.save_procedure(conn.cursor(), ProcedureDTO(patient_id=1, admission_id=1))

        def cancel(procedure_id, **kwargs):
            with conn:
                dao.cancel_procedure(conn.cursor(), procedure_id, **kwargs)

        panel = ProceduresPanel()
        panel.set_runtime_context(SimpleNamespace(list_procedures=dao.list_by_admission, cancel_procedure=cancel), 1)
        deadline = time.monotonic() + 2.0
        while panel.list_widget.displayed_revision(procedure_id) is None and time.monotonic() < deadline:
            QTest.qWait(5)
        assert panel.list_widget.displayed_revision(procedure_id) == 0

        refreshed_revisions = []

        def peer_update_during_confirmation():
            dialog = app.activeModalWidget()
            try:
                with conn:
                    dao.save_procedure(
                        conn.cursor(), ProcedureDTO(id=procedure_id, admission_id=1, revision=0, notes="Свежая версия"),
                    )
                panel.refresh()
                deadline = time.monotonic() + 2.0
                while panel.list_widget.displayed_revision(procedure_id) != 1 and time.monotonic() < deadline:
                    QTest.qWait(5)
                refreshed_revisions.append(panel.list_widget.displayed_revision(procedure_id))
                next(button for button in dialog.findChildren(QPushButton) if button.text() == "Да").click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        warnings = []
        monkeypatch.setattr(
            CustomMessageBox, "warning_with_actions",
            lambda _parent, title, _text, actions: warnings.append((title, actions)) or CustomMessageBox.Ok,
        )
        QTimer.singleShot(0, peer_update_during_confirmation)
        panel._cancel_procedure(procedure_id)

        deadline = time.monotonic() + 2.0
        while panel._refresh_worker is not None and time.monotonic() < deadline:
            QTest.qWait(5)
        assert panel._refresh_worker is None and panel._pending_refresh is None
        assert panel.list_widget.displayed_revision(procedure_id) == 1
        row = conn.execute("SELECT notes, revision FROM procedures WHERE id = ?", (procedure_id,)).fetchone()
        assert refreshed_revisions == [1]
        assert row is not None and tuple(row) == ("Свежая версия", 1)
        assert warnings == [("Данные изменились", [("Обновить", CustomMessageBox.Ok)])]


def test_balance_timeout_explains_deadline_without_claiming_another_writer(app, monkeypatch):
    from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded
    from rem_card.ui.shared.clinical_write_dialog import show_clinical_write_failure

    messages, retries = [], []

    def respond(_parent, _title, text, _actions):
        messages.append(text)
        return CustomMessageBox.Retry

    monkeypatch.setattr(CustomMessageBox, "warning_with_actions", respond)
    error = QueuedWriteDeadlineExceeded.before_transaction("file_lock_timeout")
    show_clinical_write_failure(None, error, message="Не удалось сохранить данные баланса.",
                                retry=lambda: retries.append(True))
    assert retries == [True]
    assert "Истекло время ожидания записи" in messages[0]
    assert "занята" not in messages[0] and "file_lock_timeout" not in messages[0]


@pytest.mark.parametrize(
    "before, after, same_shift, refresh_settings",
    [
        (SHIFT, SHIFT + timedelta(hours=2, microseconds=1), True, False),
        (SHIFT + timedelta(hours=15, minutes=59), SHIFT + timedelta(hours=16), True, True),
        (SHIFT + timedelta(hours=23, minutes=59), SHIFT + timedelta(days=1), False, True),
    ],
)
def test_vitals_reopen_distinguishes_medical_shift_from_settings_date(
    app, before, after, same_shift, refresh_settings,
):
    view = VitalsWidget(QueuedService(), 1, before, snapshot_managed=True)

    def apply(when):
        view.apply_context_snapshot(
            patient=None, settings={"pulse": 1, "temp": int(when.date() != before.date())},
            effective_bounds=ShiftService.get_day_period(when), has_vitals=False, vitals=[],
        )

    apply(before)
    view.time_edit.set_time("22:30")
    view.pulse.setText("81")
    view.shift_date = after
    assert view.awaiting_vitals_snapshot is refresh_settings
    assert view._time_context_changed() is not same_shift
    # Both role controllers invalidate data on reopen, even for an unchanged shift.
    view.mark_dirty()
    apply(after)
    assert view.pulse.text() == ("81" if same_shift else "")
    assert view.time_edit.value_str() == ("22:30" if same_shift else "08:00")
    assert view._time_manually_edited is same_shift
    assert view._current_settings()["temp"] == int(after.date() != before.date())


def test_vitals_card_waits_for_snapshot_without_ui_reads_or_duplicate_loads(app):
    service = QueuedService()
    reads = []
    service.get_vital_settings_cached = lambda *_: reads.append("settings")
    service.get_effective_bounds = lambda *_: reads.append("bounds")
    service.get_vitals = lambda *_: reads.append("vitals")
    view = VitalsWidget(service, 1, SHIFT, snapshot_managed=True)
    view.show()
    view.refresh_time_only(force=True)
    view.save_data()
    assert not reads and not service.queue and not view.save_btn.isEnabled()
    assert view._context_worker is None

    def snapshot(settings):
        view.apply_context_snapshot(
            patient=None, settings=settings, effective_bounds=(SHIFT, SHIFT + timedelta(days=1)),
            has_vitals=False, vitals=[],
        )

    snapshot({"pulse": 1})
    assert view.save_btn.isEnabled() and view.pulse.isVisible()
    view.pulse.setText("79")
    snapshot({"pulse": 1})
    assert view.pulse.text() == "79"
    view.admission_id = 2
    assert not view.pulse.text() and not view.pulse.isVisible()
    view.save_data()
    assert not service.queue
    snapshot({"temp": 1})
    assert not view.pulse.isVisible() and view.temp.isVisible()
    view.temp.setText("37")
    view.shift_date = SHIFT + timedelta(days=1)
    view.refresh_time_only(force=True)
    assert not view.temp.text() and not view.save_btn.isEnabled()
    snapshot({})
    assert not view.save_btn.isEnabled()
    view.set_forced_read_only(True)
    snapshot({"pulse": 1})
    assert not view.save_btn.isEnabled()
    assert not reads


@pytest.mark.parametrize("change", ["admission", "date", "service", "snapshot"])
def test_standalone_vitals_ignores_late_read_after_context_change(app, change):
    service = QueuedService()
    entered, release = threading.Event(), threading.Event()
    reads = []

    def delayed(admission_id, date):
        reads.append((admission_id, date, threading.get_ident()))
        entered.set()
        assert release.wait(3)
        return {"temp": 1}

    service.get_vital_settings_cached = delayed
    service.get_patient = lambda *_: None
    view = VitalsWidget(service, 1, SHIFT)
    try:
        view.build_grid()
        worker = view._context_worker
        view.build_grid()
        assert entered.wait(1)
        assert len(reads) == 1 and reads[0][2] != threading.get_ident()
        if change == "admission":
            view.admission_id = 2
        elif change == "date":
            view.shift_date = SHIFT + timedelta(days=1)
        elif change == "service":
            view.service = QueuedService()
        view.apply_context_snapshot(
            patient=None, settings={"pulse": 1}, effective_bounds=(SHIFT, SHIFT + timedelta(days=1)),
            has_vitals=False, vitals=[],
        )
    finally:
        release.set()
    assert worker.wait(2000)
    app.processEvents()
    assert view._current_settings() == {"pulse": 1}
    assert view.save_btn.isEnabled()


def test_standalone_vitals_loads_its_context_in_worker(app):
    service = QueuedService()
    service.get_patient = lambda *_: "test patient"
    service.get_vital_settings_cached = lambda *_: {"temp": 1}
    view = VitalsWidget(service, 1, SHIFT)
    view.build_grid()
    worker = view._context_worker
    assert worker.wait(2000)
    app.processEvents()
    assert view._current_settings() == {"temp": 1}
    assert view.patient == "test patient"
    assert view.save_btn.isEnabled()


@pytest.mark.parametrize("role", ["doctor", "nurse"])
def test_same_card_snapshot_rehydrates_invalidated_vitals_but_not_stale_date(app, role):
    from rem_card.ui.doctor_view.card_features.snapshot_hydration import DoctorSnapshotHydrationMixin
    from rem_card.ui.nurse_view.nurse_main_widget import NurseMainWidget

    def noop(*_):
        pass

    view = VitalsWidget(QueuedService(), 1, SHIFT, snapshot_managed=True)
    view.mark_dirty()
    snapshot = {
        "settings": {"pulse": 1}, "effective_bounds": (SHIFT, SHIFT + timedelta(days=1)),
        "cache_key": "card", "version": 5, "scope": "full", "load_trace_id": "same",
    }
    request = {
        "request_id": 1, "patient_open_generation": 1, "admission_id": 1,
        "context_key": "current", "shift_date": SHIFT, "snapshot": snapshot,
    }
    card = SimpleNamespace(
        _is_closing=False, _snapshot_request_id=1, _patient_open_generation=1, admission_id=1,
        layout_manager=SimpleNamespace(current_admission_id=1), _current_date=SHIFT,
        _current_snapshot_context_key=lambda **_: "current", _card_snapshot_cache=dict(snapshot),
        _card_snapshot_apply_signature=lambda _: "same", _last_applied_card_snapshot_signature="same",
        _balance_snapshot_sync=SimpleNamespace(merge_card_snapshot=lambda data: data),
        _same_card_snapshot_load=DoctorSnapshotHydrationMixin._same_card_snapshot_load,
        _sync_burn_patient_from_snapshot=noop, _ensure_card_widgets_initialized=noop,
        _bind_balance_widgets_if_ready=noop, _schedule_chart_init=noop, _last_change_id=0,
        update_patient_info=noop, _update_emergency_notice_sector=noop, update_latest_indicators=noop,
        update_balance_data=noop, refresh_data=noop, vitals_input=view,
    )
    card._apply_vitals_input_snapshot = lambda *args: DoctorSnapshotHydrationMixin._apply_vitals_input_snapshot(
        card, *args,
    )
    controller = DoctorSnapshotHydrationMixin if role == "doctor" else NurseMainWidget
    controller._apply_card_snapshot(card, dict(request, shift_date=SHIFT - timedelta(days=1)))
    assert view.awaiting_vitals_snapshot
    controller._apply_card_snapshot(card, request)
    assert view._current_settings() == {"pulse": 1}
    assert view.save_btn.isEnabled()
