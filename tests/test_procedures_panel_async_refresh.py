from __future__ import annotations

import os
import threading
import time
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QProgressDialog, QPushButton, QWidget  # noqa: E402

from rem_card.data.dto.procedures_dto import ProcedureDTO, ProcedureType  # noqa: E402
from rem_card.ui.procedures.procedures_panel import ProceduresPanel  # noqa: E402
from rem_card.ui.shared.custom_message_box import CustomMessageBox  # noqa: E402


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path):
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    QSettings.setPath(QSettings.IniFormat, QSettings.SystemScope, str(tmp_path))


def _pump_until(app, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    app.processEvents()
    return bool(predicate())


def _procedure(procedure_id: int, admission_id: int):
    return ProcedureDTO(
        id=procedure_id,
        admission_id=admission_id,
        procedure_type=ProcedureType.CVC.value,
        started_at=datetime(2026, 12, 8, 10),
        created_at=datetime(2026, 12, 8, 10),
    )


class BlockingProceduresService:
    def __init__(self, *, result_id_offset=0):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.thread_ids = []
        self.result_id_offset = result_id_offset

    def list_procedures(self, admission_id):
        admission_id = int(admission_id)
        self.calls.append(admission_id)
        self.thread_ids.append(threading.get_ident())
        self.started.set()
        assert self.release.wait(3.0)
        return [_procedure(admission_id + self.result_id_offset, admission_id)]


class ImmediateProceduresService:
    def __init__(self, result_id_offset=0):
        self.calls = []
        self.thread_ids = []
        self.result_id_offset = result_id_offset

    def list_procedures(self, admission_id):
        admission_id = int(admission_id)
        self.calls.append(admission_id)
        self.thread_ids.append(threading.get_ident())
        return [_procedure(admission_id + self.result_id_offset, admission_id)]


def test_slow_list_keeps_event_loop_alive_and_runs_facade_call_off_gui(app):
    panel = ProceduresPanel()
    service = BlockingProceduresService()
    gui_thread = threading.get_ident()
    heartbeat = []
    timer = QTimer(panel)
    timer.setInterval(10)
    timer.timeout.connect(lambda: heartbeat.append(time.monotonic()))
    timer.start()

    started_at = time.monotonic()
    panel.set_runtime_context(service, 7)
    returned_in = time.monotonic() - started_at
    assert service.started.wait(1.0)
    assert returned_in < 0.1

    assert _pump_until(app, lambda: len(heartbeat) >= 5, timeout=0.5)
    timer.stop()
    assert service.thread_ids and service.thread_ids[0] != gui_thread
    assert panel.status_label.text() == "Загрузка процедур..."

    service.release.set()
    assert _pump_until(app, lambda: panel._refresh_worker is None and panel.list_widget.rowCount() == 1)
    assert panel.status_label.text() == ""
    assert panel.list_widget.isEnabled()


def test_rapid_refreshes_coalesce_to_one_successor_and_keep_actions_disabled(app):
    panel = ProceduresPanel()
    service = BlockingProceduresService()
    panel.set_runtime_context(service, 11)
    assert service.started.wait(1.0)

    for _ in range(5):
        panel.refresh()
    assert service.calls == [11]
    assert not panel.list_widget.isEnabled()

    service.release.set()
    assert _pump_until(app, lambda: service.calls == [11, 11] and panel._refresh_worker is not None)
    assert _pump_until(app, lambda: panel._refresh_worker is None and panel.list_widget.rowCount() == 1)


def test_switching_context_does_not_apply_stale_procedure_list(app):
    panel = ProceduresPanel()
    first = BlockingProceduresService(result_id_offset=1000)
    second = ImmediateProceduresService(result_id_offset=2000)
    panel.set_runtime_context(first, 101)
    assert first.started.wait(1.0)

    panel.set_runtime_context(second, 202)
    assert panel.list_widget.rowCount() == 0
    first.release.set()
    assert _pump_until(app, lambda: second.calls == [202])
    assert _pump_until(app, lambda: panel._refresh_worker is None and panel.list_widget.rowCount() == 1)
    assert second.calls == [202]
    assert panel.list_widget._procedures[0].id == 2202
    assert panel.list_widget._procedures[0].admission_id == 202


def test_late_result_after_close_is_ignored(app):
    panel = ProceduresPanel()
    service = BlockingProceduresService()
    panel.set_runtime_context(service, 303)
    assert service.started.wait(1.0)
    panel.close()
    service.release.set()
    assert _pump_until(app, lambda: panel._refresh_worker is None)
    assert panel.list_widget.rowCount() == 0


def test_current_load_failure_reports_error_and_disables_list(app, monkeypatch):
    class FailingService:
        def list_procedures(self, _admission_id):
            raise RuntimeError("synthetic procedure failure")

    warnings = []
    monkeypatch.setattr(
        CustomMessageBox,
        "warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    panel = ProceduresPanel()
    panel.set_runtime_context(FailingService(), 404)
    assert _pump_until(app, lambda: panel._refresh_worker is None and bool(warnings))
    assert panel.status_label.text() == "Ошибка загрузки процедур."
    assert not panel.list_widget.isEnabled()
    assert warnings == [("Процедуры", "synthetic procedure failure")]


def test_old_list_actions_are_not_available_during_context_switch(app):
    panel = ProceduresPanel()
    first = ImmediateProceduresService()
    second = BlockingProceduresService()
    panel.set_runtime_context(first, 505)
    assert _pump_until(app, lambda: panel.list_widget.rowCount() == 1)
    assert panel.list_widget.isEnabled()

    panel.set_runtime_context(second, 606)
    assert panel.list_widget.rowCount() == 0
    assert not panel.list_widget.isEnabled()
    # A stale signal must not open/cancel/print a row from the old admission.
    panel._open_procedure(505)
    panel._print_protocol_from_list(505)
    panel._cancel_procedure(505)
    second.release.set()
    assert _pump_until(app, lambda: panel._refresh_worker is None)



def test_result_rechecks_parent_context_without_explicit_refresh(app):
    parent = QWidget()
    first = BlockingProceduresService(result_id_offset=1000)
    second = ImmediateProceduresService(result_id_offset=2000)
    parent.remcard_service = first
    parent.current_admission_id = 101
    panel = ProceduresPanel(parent)
    panel.refresh()
    assert first.started.wait(1.0)

    parent.remcard_service = second
    parent.current_admission_id = 202
    first.release.set()
    assert _pump_until(app, lambda: panel._refresh_worker is None and panel.list_widget.rowCount() == 1)
    assert second.calls == [202]
    assert panel.list_widget._procedures[0].id == 2202


def test_same_card_notifications_do_not_starve_first_visible_list(app):
    class Service:
        def __init__(self):
            self.calls = []
            self.release = [threading.Event(), threading.Event()]

        def list_procedures(self, admission_id):
            index = len(self.calls)
            self.calls.append(admission_id)
            assert self.release[index].wait(3)
            return [_procedure(admission_id + index, admission_id)]

    panel = ProceduresPanel()
    service = Service()
    panel.set_runtime_context(service, 101)
    assert _pump_until(app, lambda: service.calls == [101])
    panel.refresh()
    service.release[0].set()
    assert _pump_until(app, lambda: service.calls == [101, 101])
    assert panel.list_widget.rowCount() == 1
    assert panel.list_widget._procedures[0].id == 101
    assert not panel.list_widget.isEnabled()
    service.release[1].set()
    assert _pump_until(app, lambda: panel._refresh_worker is None)
    assert panel.list_widget._procedures[0].id == 102


def test_background_load_commits_transfusion_status_before_display(app, tmp_path):
    import sqlite3
    from contextlib import closing
    from datetime import timedelta
    from rem_card.app.unified_db_schema import ensure_unified_schema
    from rem_card.data.dao.procedures_dao import ProceduresDAO
    from rem_card.data.dto.procedures_dto import ProcedureStatus
    from rem_card.services.procedures_service import ProceduresService

    path = tmp_path / "procedures.sqlite"
    now = datetime.now().replace(second=0, microsecond=0)
    started, finished = (now - timedelta(minutes=30)).isoformat(), (now - timedelta(minutes=10)).isoformat()
    with closing(sqlite3.connect(path)) as conn, conn:
        ensure_unified_schema(conn)
        for aid in (11, 12):
            conn.execute("INSERT INTO patients (id, full_name) VALUES (?, 'fixture')", (aid,))
            conn.execute(
                "INSERT INTO admissions (id, patient_id, bed_number, history_number, admission_datetime) "
                "VALUES (?, ?, ?, 'fixture', ?)", (aid, aid, aid, started),
            )
            conn.execute(
                "INSERT INTO procedures (id, admission_id, procedure_type, started_at, finished_at, revision) "
                "VALUES (?, ?, ?, ?, ?, 1)", (aid, aid, ProcedureType.TRANSFUSION.value, started, finished),
            )

    class IsolatedDatabase:
        write_threads = []

        def _connect(self):
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            return conn

        def fetch_one_remcard(self, sql, params):
            with closing(self._connect()) as conn:
                return conn.execute(sql, params).fetchone()

        def fetch_all_remcard(self, sql, params):
            with closing(self._connect()) as conn:
                return conn.execute(sql, params).fetchall()

        def run_write_operation(self, operation, *, source):
            assert source == "procedure_transfusion_status_refresh:11"
            self.write_threads.append(threading.get_ident())
            with closing(self._connect()) as conn, conn:
                return operation(conn.cursor())

    db = IsolatedDatabase()
    panel = ProceduresPanel()
    panel.set_runtime_context(ProceduresService(ProceduresDAO(db)), 11)
    assert _pump_until(app, lambda: panel._refresh_worker is None and panel.list_widget.rowCount() == 1)
    assert panel.list_widget._procedures[0].status == ProcedureStatus.COMPLETED.value
    assert len(db.write_threads) == 1 and db.write_threads[0] != threading.get_ident()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id, status, revision FROM procedures ORDER BY id").fetchall() == [
            (11, ProcedureStatus.COMPLETED.value, 2),
            (12, ProcedureStatus.DRAFT.value, 1),
        ]


@pytest.mark.parametrize("outcome", ["open", "switch", "close", "hide", "different_admission", "failure"])
def test_editor_preparation_follows_original_patient_and_visible_panel(app, monkeypatch, outcome):
    from rem_card.data.dto.procedures_dto import ProcedureBundle
    from rem_card.ui.procedures import procedure_editor_dialog as editor

    entered, release = threading.Event(), threading.Event()
    reads, opened, errors = [], [], []

    class Service:
        def list_procedures(self, _admission):
            return []

        def create_empty_cvc_procedure(self, admission):
            reads.append((admission, threading.get_ident()))
            entered.set()
            assert release.wait(3)
            if outcome == "failure":
                raise OSError("offline")
            procedure = _procedure(None, 12 if outcome == "different_admission" else admission)
            return ProcedureBundle(procedure)

    def opened_dialog(dialog):
        opened.append((dialog.admission_id, dialog.doctor_combo.itemText(1), threading.get_ident()))

    monkeypatch.setattr(editor.DoctorListStore, "__init__", lambda self: None)
    monkeypatch.setattr(editor.DoctorListStore, "load_doctors", lambda self: ["Test"])
    monkeypatch.setattr(editor.ProcedureEditorDialog, "exec", opened_dialog)
    monkeypatch.setattr(CustomMessageBox, "warning", lambda *a: errors.append(a[-1]))
    panel = ProceduresPanel()
    panel.remcard_service = Service()
    panel.admission_id = 11
    loading = []
    monkeypatch.setattr(panel, "show_loading_indicator", lambda text, **kw: loading.append(text) or "editor", raising=False)
    monkeypatch.setattr(panel, "hide_loading_indicator", lambda key, **kw: loading.append(key), raising=False)
    panel.show()
    panel._create_cvc()
    task = panel._dialog_preparation
    try:
        assert entered.wait(1)
        panel._create_cvc()
        assert panel._dialog_preparation is task
        assert reads == [(11, reads[0][1])] and reads[0][1] != threading.get_ident()
        if outcome == "switch":
            panel.set_runtime_context(admission_id=12)
            panel.set_runtime_context(admission_id=11)
        elif outcome == "close":
            panel.close()
        elif outcome == "hide":
            panel.hide()
    finally:
        release.set()
    assert task.worker.wait(2000)
    assert _pump_until(app, lambda: panel._dialog_preparation is None and panel._refresh_worker is None)
    assert loading == ["Загрузка данных ЦВК…", "editor"]
    assert opened == ([(11, "Test", threading.get_ident())] if outcome == "open" else [])
    assert bool(errors) == (outcome in {"different_admission", "failure"})


def test_slow_transfusion_open_shows_animated_overlay_without_progress_window(app, monkeypatch):
    from rem_card.data.dto.procedures_dto import ProcedureBundle
    from rem_card.ui.procedures import procedure_editor_dialog as editor
    from rem_card.ui.shared.loading_overlay import LoadingOverlay

    procedure = _procedure(13, 11)
    procedure.procedure_type = ProcedureType.TRANSFUSION.value
    release = threading.Event()
    opened = []

    class Service:
        def list_procedures(self, admission):
            return [procedure]

        def get_procedure_bundle(self, procedure_id):
            assert release.wait(5)
            return ProcedureBundle(procedure)

    monkeypatch.setattr(editor.DoctorListStore, "__init__", lambda self: None)
    monkeypatch.setattr(editor.DoctorListStore, "load_doctors", lambda self: [])
    monkeypatch.setattr(editor.ProcedureEditorDialog, "exec", lambda dialog: opened.append(dialog.procedure_id))
    window = QWidget()
    panel = ProceduresPanel(window)
    overlay = LoadingOverlay(window)
    window.show_loading_indicator = lambda text, **kw: overlay.show_loading(text) or kw["key"]
    window.hide_loading_indicator = lambda key, **kw: overlay.hide_loading()
    window.show()
    panel.set_runtime_context(Service(), 11)
    assert _pump_until(app, lambda: panel._refresh_worker is None)
    actions = panel.list_widget.cellWidget(0, 4)
    next(btn for btn in actions.findChildren(QPushButton) if btn.text() == "Открыть").click()
    try:
        assert _pump_until(app, overlay.isVisible)
        assert not window.findChildren(QProgressDialog)
        assert not overlay.isWindow() and not overlay.findChildren(QPushButton)
        assert overlay.message_label.text() == "Загрузка данных гемотрансфузии…"
        phase = overlay.spinner_label._phase
        assert _pump_until(app, lambda: overlay.spinner_label._phase != phase)
        assert not panel._is_current_action(13)
    finally:
        release.set()
    assert _pump_until(app, lambda: opened and panel._refresh_worker is None)
    assert opened == [13]
    assert overlay.isHidden() and not overlay.spinner_label._timer.isActive()
    assert panel._is_current_action(13)


def test_existing_transfusion_prefetches_once_and_preserves_manual_values(app, monkeypatch):
    from rem_card.data.dto.procedures_dto import ProcedureBundle, ProcedureTransfusionDTO
    from rem_card.ui.procedures import procedure_editor_dialog as editor

    calls, opened, errors = [], [], []

    class Service:
        def list_procedures(self, _admission):
            return []

        def get_procedure_bundle(self, procedure_id):
            procedure = _procedure(procedure_id, 11)
            procedure.procedure_type = ProcedureType.TRANSFUSION.value
            procedure.finished_at = datetime(2026, 12, 8, 11)
            return ProcedureBundle(procedure, transfusion=ProcedureTransfusionDTO(
                observation_json='{"before":{"pulse":"75"}}',
            ))

        def get_transfusion_observation_values(self, admission, start, end):
            calls.append((threading.get_ident(), admission, start.hour, end.hour))
            return {"before": {"pulse": "99", "bp": "120/80"}}

    def opened_dialog(dialog):
        observations = dialog.transfusion_observation_widget
        opened.append((observations.pulse_edits["before"].text(), observations.bp_edits["before"].text()))

    monkeypatch.setattr(editor.DoctorListStore, "__init__", lambda self: None)
    monkeypatch.setattr(editor.DoctorListStore, "load_doctors", lambda self: [])
    monkeypatch.setattr(editor.ProcedureEditorDialog, "exec", opened_dialog)
    monkeypatch.setattr(CustomMessageBox, "warning", lambda *a: errors.append(a[-1]))
    panel = ProceduresPanel()
    panel.remcard_service = Service()
    panel.admission_id = 11
    panel._open_editor(procedure_id=13, procedure_type=ProcedureType.CVC.value)
    assert _pump_until(app, lambda: panel._dialog_preparation is None and panel._refresh_worker is None)
    assert not errors
    assert opened == [("75", "120/80")]
    assert len(calls) == 1 and calls[0][0] != threading.get_ident() and calls[0][1:] == (11, 10, 11)


class _DelayedObservations:
    def __init__(self):
        self.calls = []
        self.release = threading.Event()

    def get_transfusion_observation_values(self, admission, start, end):
        self.calls.append((threading.get_ident(), admission, start, end))
        assert self.release.wait(3.0)
        return {"before": {"pulse": str(70 + len(self.calls)), "bp": "120/80", "temp": "36.7"}}


def _observation_widget(service):
    from rem_card.ui.procedures.transfusion_widgets import TransfusionObservationWidget

    widget = TransfusionObservationWidget()
    widget.set_context(service, 11, datetime(2026, 12, 8, 10), datetime(2026, 12, 8, 11))
    return widget


def test_observation_refresh_coalesces_and_protects_manual_edits(app):
    from PySide6.QtTest import QTest

    service = _DelayedObservations()
    widget = _observation_widget(service)
    widget.load_json('{"before":{"pulse":"68","bp":"110/70"}}')
    widget.refresh_all()
    widget.refresh_slot("before", "pulse")
    try:
        assert _pump_until(app, lambda: service.calls)
        assert service.calls[0][0] != threading.get_ident()
        edit = widget.pulse_edits["before"]
        edit.selectAll()
        QTest.keyClicks(edit, "81")
        widget.refresh_missing()
        edit = widget.bp_edits["before"]
        edit.selectAll()
        QTest.keyClick(edit, Qt.Key_Backspace)
    finally:
        service.release.set()
    assert _pump_until(app, lambda: widget._observation_worker is None)
    assert len(service.calls) == 1
    assert widget.pulse_edits["before"].text() == "81"
    assert widget.bp_edits["before"].text() == ""
    assert widget.temp_edits["before"].text() == "36.7"
    widget.refresh_slot("before", "pulse")
    assert _pump_until(app, lambda: not widget.loading)
    assert widget.pulse_edits["before"].text() == "72"
    assert widget.bp_edits["before"].text() == ""


def test_observation_refresh_applies_only_last_context_including_return_to_initial(app):
    service = _DelayedObservations()
    widget = _observation_widget(service)
    start, end = widget.started_at, widget.finished_at
    widget.refresh_missing()
    try:
        assert _pump_until(app, lambda: service.calls)
        for patient, when in [(12, start), (11, end), (11, start)]:
            widget.set_context(service, patient, when, end)
            widget.refresh_missing()
            app.processEvents()
        assert len(service.calls) == 1
        assert widget.loading
    finally:
        service.release.set()
    assert _pump_until(app, lambda: not widget.loading)
    assert [call[1:] for call in service.calls] == [(11, start, end), (11, start, end)]
    assert widget.pulse_edits["before"].text() == "72"
    widget.set_context(service, 11, end, end)
    assert widget.pulse_edits["before"].text() == ""
    widget.load_json('{"before":{"pulse":"68"}}')
    widget.set_context(service, 11, start, end)
    assert widget.pulse_edits["before"].text() == "68"


@pytest.mark.parametrize("operation", ["close", "reload", "destroy"])
def test_observation_refresh_discards_response_after_close_or_reload(app, operation):
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    service = _DelayedObservations()
    widget = _observation_widget(service)
    widget.refresh_missing()
    try:
        assert _pump_until(app, lambda: service.calls)
        worker = widget._observation_worker
        if operation == "close":
            widget.close()
        elif operation == "destroy":
            widget.deleteLater()
            QCoreApplication.sendPostedEvents(widget, QEvent.DeferredDelete)
            assert not isValid(widget)
        else:
            widget.load_json('{"before":{"pulse":"68"}}')
    finally:
        service.release.set()
    assert _pump_until(app, lambda: not worker.isRunning())
    if operation != "destroy":
        assert _pump_until(app, lambda: widget._observation_worker is None)
        assert not widget.loading
        assert widget.pulse_edits["before"].text() == ("68" if operation == "reload" else "")
        assert widget.temp_edits["before"].text() == ""


def test_transfusion_editor_keeps_close_available_and_does_not_save_partial_data(app):
    from rem_card.data.dto.procedures_dto import ProcedureBundle, ProcedureTransfusionDTO
    from rem_card.ui.procedures.procedure_editor_dialog import ProcedureEditorDialog

    service = _DelayedObservations()
    procedure = _procedure(13, 11)
    procedure.procedure_type = ProcedureType.TRANSFUSION.value
    procedure.finished_at = datetime(2026, 12, 8, 11)
    bundle = ProcedureBundle(procedure, transfusion=ProcedureTransfusionDTO())
    dialog = ProcedureEditorDialog(service, 11, prepared=(bundle, [], {}))
    widget = dialog.transfusion_observation_widget
    dialog.finish_edit.setDateTime(dialog.finish_edit.dateTime().addSecs(60))
    try:
        assert _pump_until(app, lambda: service.calls)
        assert not dialog.save_btn.isEnabled() and not dialog.apply_btn.isEnabled()
        assert dialog.close_btn.isEnabled() and dialog.tabs.isEnabled()
        dialog.reject()
        assert not widget.loading
    finally:
        service.release.set()
    assert _pump_until(app, lambda: widget._observation_worker is None)
    assert not widget.temp_edits["before"].text()


def test_observation_refresh_failure_allows_retry(app):
    class Service:
        def get_transfusion_observation_values(self, *_):
            raise OSError("read failed")

    service = Service()
    widget = _observation_widget(service)
    failures = []
    widget.refresh_failed.connect(lambda: failures.append(True))
    widget.refresh_missing()
    assert _pump_until(app, lambda: not widget.loading and widget._observation_worker is None)
    assert failures == [True]
    service.get_transfusion_observation_values = lambda *_: {"before": {"pulse": "65"}}
    widget.refresh_missing()
    assert _pump_until(app, lambda: not widget.loading)
    assert widget.pulse_edits["before"].text() == "65"


def test_transfusion_editor_does_not_accept_edits_during_apply_reload(app):
    from rem_card.data.dto.procedures_dto import ProcedureBundle, ProcedureTransfusionDTO
    from rem_card.ui.procedures.procedure_editor_dialog import ProcedureEditorDialog

    procedure = _procedure(13, 11)
    procedure.procedure_type = ProcedureType.TRANSFUSION.value
    bundle = ProcedureBundle(procedure, transfusion=ProcedureTransfusionDTO())
    dialog = ProcedureEditorDialog(_DelayedObservations(), 11, prepared=(bundle, [], {}))
    field = dialog.transfusion_observation_widget.temp_edits["before"]
    assert field.isEnabled()
    dialog._set_write_pending(True, "Сохранение")
    assert not field.isEnabled()
    dialog._set_write_pending(True, "Обновление")
    assert not field.isEnabled()
    dialog._set_write_pending(False, "Обновлено")
    assert field.isEnabled()
