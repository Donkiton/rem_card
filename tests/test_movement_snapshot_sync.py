import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal, QCoreApplication, QEvent, QTime, QTimer
from PySide6.QtWidgets import QWidget, QApplication, QDateTimeEdit, QDialog, QLineEdit, QVBoxLayout

from rem_card.data.dto.remcard_dto import PatientStatus, PatientStatusEventDTO
from rem_card.app.sqlite_shared import SQLiteTransactionCleanupError
from rem_card.services.concurrency import EXPECTED_ABSENT
from rem_card.services.patient_status_service import PatientStatusService
from rem_card.ui.rem_card_sectors import sector_events as module
from rem_card.ui.rem_card_sectors.sector_events import SectorEvents
from rem_card.ui.shared import recovery_bed_status_actions
from rem_card.ui.shared.remcard_layout import RemCardLayoutManager


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def snapshot(admission_id=1, *, status=PatientStatus.ACTIVE, archive=False):
    event = PatientStatusEventDTO(id=1, admission_id=admission_id, status=status)
    return {
        "admission_id": admission_id, "version": 1, "events": [event],
        "current_status": event, "total_events": 1, "is_archive": archive, "late_state": {},
    }


class ManualWorker(QObject):
    succeeded = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(self, fn, *args):
        super().__init__()
        self.fn, self.args = fn, args

    def start(self):
        pass

    def complete(self, result):
        self.succeeded.emit(result)
        self.finished.emit()


@pytest.fixture
def sector(app, monkeypatch):
    monkeypatch.setattr(module, "AsyncCallThread", ManualWorker)
    widget = SectorEvents()
    widget.set_patient(1, SimpleNamespace(get_movement_snapshot=lambda *args: snapshot()))
    yield widget
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def start(sector):
    sector._refresh_timer.stop()
    sector._start_snapshot_refresh()
    return sector._refresh_worker


def test_dispatch_and_undo_use_displayed_revision_and_publish_confirmed_snapshot(sector, monkeypatch):
    service = sector.status_service
    initial = snapshot()
    initial["current_status"].revision = 4
    start(sector).complete(initial)
    service.get_current_status = lambda *_: pytest.fail("Blocking status lookup on the UI thread")
    submitted = []
    service.enqueue_change_status = lambda *_args, **kwargs: submitted.append(kwargs)
    service.enqueue_rollback_last_status = lambda *_args, **kwargs: submitted.append(kwargs)
    monkeypatch.setattr(sector, "_show_question", lambda *_: module.CustomMessageBox.Yes)
    published = []
    sector.committed_snapshot_ready.connect(published.append)

    sector.on_status_btn_clicked(PatientStatus.OR)
    assert submitted[-1]["expected_active_event_id"] == 1
    assert submitted[-1]["expected_active_revision"] == 4
    assert sector._current_status == PatientStatus.ACTIVE
    submitted[-1]["on_success"](True)
    assert not published
    operating_room = snapshot(status=PatientStatus.OR)
    operating_room["version"] = 2
    operating_room["current_status"].id = 2
    operating_room["current_status"].revision = 5
    start(sector).complete(operating_room)
    assert published == [operating_room]
    assert sector._current_status == PatientStatus.OR
    assert not sector.card_snapshot_is_current(1, {"version": 1})

    sector.on_rollback_clicked()
    assert submitted[-1]["expected_active_event_id"] == 2
    assert submitted[-1]["expected_active_revision"] == 5
    submitted[-1]["on_success"](True)
    restored = {**initial, "version": 3}
    start(sector).complete(restored)
    assert published[-1] == restored
    assert sector._current_status == PatientStatus.ACTIVE


def test_empty_movement_snapshot_records_expected_absence(sector):
    observed = {**snapshot(), "events": [], "current_status": None, "latest_event": None, "total_events": 0}
    start(sector).complete(observed)
    submitted = []
    sector.status_service.enqueue_change_status = lambda *_args, **kwargs: submitted.append(kwargs)

    sector.on_status_btn_clicked(PatientStatus.OUT)

    assert submitted[-1]["expected_active_event_id"] == EXPECTED_ABSENT
    assert submitted[-1].get("expected_active_revision") is None


def test_late_movement_error_keeps_new_visit_pending_and_names_original_card(sector, monkeypatch):
    service = sector.status_service
    start(sector).complete(snapshot())
    submitted, failures = [], []
    service.enqueue_change_status = lambda *_args, **kwargs: submitted.append(kwargs)
    monkeypatch.setattr(module, "show_detached_clinical_write_failure",
                        lambda _widget, error, **kwargs: failures.append((error, kwargs)))

    sector.on_status_btn_clicked(PatientStatus.OR)
    old_write, = submitted
    sector.set_patient(2, service)
    start(sector).complete(snapshot(admission_id=2))
    sector.on_status_btn_clicked(PatientStatus.OUT)
    assert len(submitted) == 2 and sector._status_write_pending
    error = RuntimeError("Отказ записи")
    old_write["on_error"](error)

    assert failures == [(error, {"message": "Не удалось изменить статус пациента.", "admission_id": 1})]
    assert sector._status_write_pending
    assert sector._displayed_snapshot["admission_id"] == 2


def test_undo_keeps_visible_event_when_confirmation_receives_live_update(sector, monkeypatch):
    observed = snapshot(status=PatientStatus.OUT)
    movement_event = observed["current_status"]
    movement_event.revision = 4
    observed["latest_event"] = movement_event
    start(sector).complete(observed)
    submitted = []
    sector.status_service.enqueue_rollback_last_status = lambda *_args, **kwargs: submitted.append(kwargs)

    def update_during_confirmation(*_args):
        cpr = PatientStatusEventDTO(id=2, admission_id=1, status=PatientStatus.CPR,
                                    start_time=movement_event.start_time, end_time=movement_event.start_time)
        sector._apply_snapshot({**observed, "events": [movement_event, cpr], "latest_event": cpr, "version": 2})
        return module.CustomMessageBox.Yes

    monkeypatch.setattr(sector, "_show_question", update_during_confirmation)
    sector.on_rollback_clicked()

    assert submitted[-1]["expected_latest_event_id"] == movement_event.id
    assert submitted[-1]["expected_latest_revision"] == 4


def test_transfer_reads_form_context_in_worker_and_prompts_after_committed_snapshot(sector, monkeypatch):
    recorded = []
    service = sector.status_service
    initial = snapshot()
    initial["current_status"].revision = 4
    start(sector).complete(initial)
    service.get_current_status = lambda *_: pytest.fail("Blocking status lookup on the UI thread")
    service.get_admission_outcome_context = lambda *_: {"revision": 9}
    service.enqueue_change_status_with_outcome_details = lambda *_args, **kwargs: recorded.append(kwargs)
    when = datetime.now().replace(second=0, microsecond=0)

    class Dialog:
        def __init__(self, *_args):
            recorded.append("opened")

        def set_submit_handler(self, handler):
            self.submit = handler

        def exec(self):
            self.submit({"event_time": when}, self)
            return QDialog.Accepted

        def set_submit_pending(self, pending):
            pass

        def accept(self):
            pass

    monkeypatch.setattr(module, "TransferOutcomeDialog", Dialog)
    monkeypatch.setattr(sector, "_show_outcome_report_reminder", lambda value: recorded.append(value))
    sector.committed_snapshot_ready.connect(lambda result: recorded.append(result["current_status"].status))

    sector.on_status_btn_clicked(PatientStatus.TRANSFERRED)
    assert not recorded
    worker = sector._outcome_context_worker
    worker.complete(worker.fn(*worker.args))
    submitted = recorded[-1]
    assert submitted["expected_active_event_id"] == 1
    assert submitted["expected_active_revision"] == 4
    assert submitted["expected_admission_revision"] == 9
    submitted["on_success"](True)
    assert when not in recorded
    start(sector).complete({**snapshot(status=PatientStatus.TRANSFERRED), "version": 2})
    assert recorded[-2:] == [PatientStatus.TRANSFERRED, when]


def test_recovery_bed_transfer_submits_after_dialog_closes_and_keeps_unknown_outcome(app, monkeypatch):
    recorded = []
    queue = SimpleNamespace(enqueue_write=lambda **request: recorded.append(request))
    status_service = PatientStatusService(SimpleNamespace(db=None), data_service=queue)
    def load_form(admission_id, shift, reference, *, force_central):
        assert admission_id == 7 and shift is None and force_central
        assert threading.current_thread() is not threading.main_thread()
        return {"revision": 9}, {}, SimpleNamespace(id=1, revision=4)

    status_service.load_outcome_form = load_form
    service = SimpleNamespace(status_service=status_service)
    patient = SimpleNamespace(id=7)
    notices = []
    refreshed = []

    class Dialog:
        result_data = {"event_time": datetime(2026, 12, 4, 10)}

        def __init__(self, *_args):
            recorded.append("opened")

        def exec(self):
            recorded.append("closed")
            return QDialog.Accepted

    monkeypatch.setattr(recovery_bed_status_actions, "TransferOutcomeDialog", Dialog)
    monkeypatch.setattr(recovery_bed_status_actions.CustomMessageBox, "information", lambda *_args: None)
    monkeypatch.setattr(recovery_bed_status_actions.CustomMessageBox, "warning", lambda *args: notices.append(args[-1]))
    owner = QWidget()
    assert recovery_bed_status_actions.open_recovery_transfer_dialog(owner, service, patient, lambda: refreshed.append(True))
    assert not recorded
    assert owner._dialog_preparation.worker.wait(2000)
    app.processEvents()
    assert recorded[:2] == ["opened", "closed"]
    assert not recovery_bed_status_actions.open_recovery_transfer_dialog(owner, service, patient)
    assert len(recorded) == 3
    error = SQLiteTransactionCleanupError("test unknown outcome")
    recorded[2]["on_settled"]("unknown", error)
    recorded[2]["on_error"](error)
    assert "не подтверждён" in notices[0]
    assert refreshed == [True]


@pytest.mark.parametrize("indirect", [False, True])
@pytest.mark.parametrize("backwards", [False, True])
def test_outcome_boundary_uses_same_shift_date_across_midnight(sector, indirect, backwards):
    shift = datetime(2026, 12, 2, 8)
    old, new = shift.replace(hour=23, minute=50), shift + timedelta(hours=16, minutes=10)
    if backwards:
        old, new = new, old
    active = PatientStatusEventDTO(id=1, admission_id=1, start_time=shift, end_time=old)
    final = PatientStatusEventDTO(id=2, admission_id=1, status=PatientStatus.TRANSFERRED, start_time=old)
    sector.shift_start = shift
    sector._displayed_snapshot = {"events": [active, final], "current_status": final}
    submitted = []
    sector.status_service.enqueue_update_event_bounds = lambda *args, **kwargs: submitted.append(args)
    row = sector._build_event_row(active if indirect else final, False)
    editors = row.findChildren(QDateTimeEdit)
    editors[-1].setTime(QTime(new.hour, new.minute))
    sector.on_save_time_clicked(active if indirect else final, editors[0], editors[-1] if indirect else None, QLineEdit())
    assert submitted[0][1:3] == ((shift, new) if indirect else (new, None))


def test_movement_time_editors_keep_the_text_visible(sector, app):
    result = snapshot()
    active = result["current_status"]
    active.start_time = datetime(2026, 12, 2, 10, 15)
    active.end_time = datetime(2026, 12, 2, 17, 42)
    transfer = PatientStatusEventDTO(id=2, admission_id=1, status=PatientStatus.TRANSFERRED, start_time=active.end_time)
    result.update(events=[active, transfer], current_status=transfer)
    sector.resize(850, 370)
    sector.show()
    start(sector).complete(result)
    app.processEvents()
    editors = [edit for edit in sector.findChildren(QDateTimeEdit) if edit.isVisible()]
    assert sorted(edit.text() for edit in editors) == ["10:15", "17:42", "17:42"]
    for edit in editors:
        line = edit.findChild(QLineEdit)
        assert line.width() >= line.fontMetrics().horizontalAdvance(edit.text())
    start_edit = next(edit for edit in editors if edit.text() == "10:15")
    end_edit = next(edit for edit in editors if edit is not start_edit and edit.parent() is start_edit.parent())
    end_edit.setTime(QTime(17, 43))
    submitted = []
    sector.status_service.enqueue_update_event_bounds = lambda *args, **kwargs: submitted.append((args, kwargs))
    sector.on_save_time_clicked(active, start_edit, end_edit, QLineEdit())
    args, kwargs = submitted[0]
    assert args[:3] == (active.id, active.start_time, datetime(2026, 12, 2, 17, 43))
    assert kwargs["expected_revision"] == active.revision
    kwargs["on_success"](True)
    assert sector._refresh_pending


@pytest.mark.parametrize("status", [PatientStatus.TRANSFERRED, PatientStatus.DEAD, PatientStatus.ACTIVE])
def test_changes_coalesce_and_inflight_response_cannot_overwrite_new_status(sector, status):
    applied = []
    sector.snapshot_ready.connect(applied.append)
    first = start(sector)
    for _ in range(20):
        sector.refresh(force=True)
    assert start(sector) is first
    first.complete(snapshot(status=PatientStatus.ACTIVE))
    assert not applied
    second = start(sector)
    assert second is not first
    second.complete(snapshot(status=status))
    assert len(applied) == 1
    assert sector._current_status == status
    assert not sector._refresh_timer.isActive()


@pytest.mark.parametrize("change", ["patient", "date", "service", "round_trip"])
def test_navigation_rejects_old_response(sector, change):
    applied = []
    sector.snapshot_ready.connect(applied.append)
    first = start(sector)
    if change == "date":
        today = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
        sector.set_shift_context(today, today, today + timedelta(days=1))
    elif change == "service":
        sector.set_patient(1, SimpleNamespace(get_movement_snapshot=lambda *args: snapshot()))
    else:
        sector.set_patient(2, sector.status_service)
        if change == "round_trip":
            sector.set_patient(1, sector.status_service)
    first.complete(snapshot())
    assert not applied
    assert not sector._snapshot_cache
    assert sector._refresh_pending


def test_close_and_destroy_while_reading_drop_result(sector):
    applied = []
    sector.snapshot_ready.connect(applied.append)
    worker = start(sector)
    sector.close()
    worker.complete(snapshot())
    assert not applied
    assert not sector._refresh_timer.isActive()


def test_error_retries_without_new_user_action(sector):
    worker = start(sector)
    worker.failed.emit(OSError("synthetic slow share"))
    worker.finished.emit()
    assert sector._refresh_timer.isActive()
    worker = start(sector)
    worker.complete(snapshot())
    assert sector._current_status == PatientStatus.ACTIVE


def test_background_completion_preserves_started_editor(sector):
    worker = start(sector)
    sector._is_editing_time = True
    worker.complete(snapshot())
    assert sector._current_status is None
    assert sector._get_cached_snapshot() is not None


def test_write_invalidates_read_before_delayed_post_save_refresh(sector):
    applied = []
    sector.snapshot_ready.connect(applied.append)
    worker = start(sector)
    sector._set_status_write_pending(True)
    sector._set_status_write_pending(False)
    worker.complete(snapshot())
    assert not applied and not sector._snapshot_cache
    sector.refresh(force=True)
    start(sector).complete(snapshot(status=PatientStatus.TRANSFERRED))
    assert len(applied) == 1


def test_render_and_cache_validation_never_read_database(sector):
    def forbidden(*args, **kwargs):
        pytest.fail("database access from movement rendering")
    sector.status_service.get_current_status = forbidden
    sector.status_service.get_events = forbidden
    sector.status_service.get_latest_change_id = forbidden
    sector.status_service.get_late_outcome_card_state = forbidden
    start(sector).complete(snapshot())
    sector.refresh()
    assert sector._current_status == PatientStatus.ACTIVE


def test_status_header_refresh_only_schedules_background_read():
    calls = []
    layout = SimpleNamespace(
        current_admission_id=1, patient_status_service=object(), sector_4b=object(),
        ensure_events_sector=lambda: SimpleNamespace(refresh=lambda **kw: calls.append(kw)),
    )
    RemCardLayoutManager.refresh_current_status(layout)
    assert calls == [{"force": True}]
    layout.set_current_status_dto = calls.append
    RemCardLayoutManager._apply_movement_status(layout, snapshot(2))
    assert len(calls) == 1


def test_read_crossing_medical_day_boundary_is_refreshed(sector, monkeypatch):
    boundary = datetime(2026, 9, 4, 8)
    class Clock(datetime):
        current = boundary - timedelta(seconds=1)
        @classmethod
        def now(cls):
            return cls.current
    monkeypatch.setattr(module, "datetime", Clock)
    sector.set_shift_context(boundary - timedelta(days=1), boundary - timedelta(days=1), boundary)
    worker = start(sector)
    Clock.current = boundary + timedelta(seconds=1)
    worker.complete(snapshot())
    assert sector._refresh_pending
    assert not sector._snapshot_cache
    start(sector).complete(snapshot(archive=True))
    assert sector._get_cached_snapshot()["is_archive"]


def test_slow_read_keeps_modal_event_loop_responsive_and_survives_destruction(app):
    gate = threading.Event()
    started = threading.Event()
    owner_thread = threading.get_ident()
    def load(*args):
        assert threading.get_ident() != owner_thread
        started.set()
        assert gate.wait(3)
        return snapshot()
    dialog = QDialog()
    widget = SectorEvents(dialog)
    layout = QVBoxLayout(dialog)
    layout.addWidget(widget)
    widget.set_patient(1, SimpleNamespace(get_movement_snapshot=load))
    worker = start(widget)
    assert started.wait(1)
    ticks = []
    timer = QTimer(dialog)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start(5)
    QTimer.singleShot(60, dialog.accept)
    try:
        dialog.exec()
        assert ticks and not gate.is_set()
        dialog.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    finally:
        gate.set()
        assert worker.wait(2000)
        app.processEvents()


@pytest.mark.parametrize("outcome", [PatientStatus.TRANSFERRED, PatientStatus.DEAD])
@pytest.mark.parametrize("eligible", [True, False])
def test_service_snapshot_preserves_late_outcome_and_uses_one_read_scope(outcome, eligible):
    end = datetime(2026, 8, 27, 8)
    start_time = end - timedelta(days=1)
    active = PatientStatusEventDTO(id=1, start_time=start_time, end_time=end + timedelta(minutes=15))
    final = PatientStatusEventDTO(
        id=2, status=outcome, start_time=end + timedelta(minutes=15),
        created_at=end + timedelta(minutes=20),
    )
    reads = []
    scoped = []
    @contextmanager
    def scope(*args, **kwargs):
        assert kwargs["force_central"]
        scoped.append(True)
        yield
        scoped.pop()
    def events(admission_id):
        assert scoped
        reads.append(admission_id)
        return [active, final]
    service = PatientStatusService.__new__(PatientStatusService)
    service.status_dao = SimpleNamespace(
        db=SimpleNamespace(snapshot_read_scope=scope, get_latest_change_id=lambda **kw: 7),
        get_events=events, get_late_outcome_card_state=lambda *a, **kw: {"eligible": eligible},
    )
    result = service.get_movement_snapshot(1, start_time, end)
    assert [event.id for event in result["events"]] == ([1, 2] if eligible else [1])
    assert result["current_status"] is final
    assert result["version"] == 7 and reads == [1]


def test_outcome_refreshes_conflicting_revisions_without_losing_form_input(sector, monkeypatch):
    from rem_card.services.concurrency import DataConflictError

    requests, loads, notices, workers = [], [], [], []
    initial_snapshot = snapshot()
    start(sector).complete(initial_snapshot)
    initial = initial_snapshot["current_status"]
    fresh = snapshot(status=PatientStatus.OUT)["current_status"]
    fresh.revision = 2
    when = datetime.now().replace(second=0, microsecond=0)
    payload = {"event_time": when, "admission_details": {"transfer_department": "Терапия"}}

    class Worker(ManualWorker):
        def start(self):
            workers.append(self)

    class Dialog:
        def __init__(self, context, *_args):
            self.admission_context = dict(context)
            self.pending = False

        def set_submit_handler(self, handler):
            self.submit = handler

        def set_submit_pending(self, pending):
            self.pending = pending

        def exec(self):
            self.submit(payload, self)
            requests[0][1]["on_error"](DataConflictError("stale"))
            assert self.pending
            worker = workers[-1]
            worker.complete(worker.fn(*worker.args))
            assert not self.pending
            assert len(requests) == 1
            assert self.admission_context["revision"] == 10
            self.submit(payload, self)
            return QDialog.Accepted

    def load(_admission, _shift, _reference, *, force_central=False):
        loads.append(force_central)
        return ({"revision": 10}, {}, fresh) if force_central else ({"revision": 9}, {}, initial)

    monkeypatch.setattr(module, "AsyncCallThread", Worker)
    monkeypatch.setattr(module, "TransferOutcomeDialog", Dialog)
    monkeypatch.setattr(module.CustomMessageBox, "warning", lambda *args: notices.append(args[-1]))
    sector.status_service.load_outcome_form = load
    sector.status_service.enqueue_change_status_with_outcome_details = (
        lambda *args, **kwargs: requests.append((args, kwargs))
    )
    sector.on_status_btn_clicked(PatientStatus.TRANSFERRED)
    worker = workers[0]
    worker.complete(worker.fn(*worker.args))

    assert loads == [False, True]
    assert [request["expected_admission_revision"] for _, request in requests] == [9, 10]
    assert [request["expected_active_revision"] for _, request in requests] == [0, 2]
    assert all(request["admission_details"] == payload["admission_details"] for _, request in requests)
    assert "подтвердите" in notices[0]


@pytest.mark.parametrize("change", ["row", "bed", "service", "pending", "closed", "stale_status", "missing"])
def test_transfer_drops_late_or_inconsistent_context(change, app, monkeypatch):
    owner = QWidget()
    patient = SimpleNamespace(id=7, bed_number="R1")
    owner._rows_by_admission_id = {7: SimpleNamespace(patient=patient)}
    pending = []
    opened, notices = [], []
    context = {"id": 7, "current_status_id": 2, "current_status_revision": 4}
    if change == "missing":
        context = {}
    event = SimpleNamespace(id=2, revision=5 if change == "stale_status" else 4)
    status = SimpleNamespace(
        load_outcome_form=lambda *a, **k: (context, {}, event),
        is_transfer_pending=lambda _: bool(pending),
    )
    owner.remcard_service = service = SimpleNamespace(status_service=status)
    monkeypatch.setattr(recovery_bed_status_actions, "TransferOutcomeDialog", lambda *a: opened.append(a))
    monkeypatch.setattr(recovery_bed_status_actions.CustomMessageBox, "warning", lambda *a: notices.append(a))
    assert recovery_bed_status_actions.open_recovery_transfer_dialog(owner, service, patient)
    assert not recovery_bed_status_actions.open_recovery_transfer_dialog(owner, service, patient)
    task = owner._dialog_preparation
    assert task.worker.wait(2000)
    if change == "row":
        owner._rows_by_admission_id.clear()
    elif change == "bed":
        patient.bed_number = "R2"
    elif change == "service":
        owner.remcard_service = None
    elif change == "pending":
        pending.append(True)
    elif change == "closed":
        owner.close()
    app.processEvents()
    assert not opened and owner._dialog_preparation is None
    assert bool(notices) == (change in {"stale_status", "missing"})
