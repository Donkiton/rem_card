from __future__ import annotations

import os
import threading
import time
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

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
