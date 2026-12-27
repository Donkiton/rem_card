import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from rem_card.app.unified_runtime import SessionShutdown
from rem_card.ui.unified_window import UnifiedWindow


@pytest.fixture
def shell(tmp_path, monkeypatch):
    from rem_card.app import local_administrator
    monkeypatch.setattr(local_administrator, "is_local_administrator", lambda: False)
    app = QApplication.instance() or QApplication([])
    old_unified = app.property('unified_entry')
    window = UnifiedWindow()
    window.store = SimpleNamespace(control_dir=tmp_path / 'control')
    yield window
    window.container = None
    window.role_window = None
    window._busy = window._leaving = False
    window._workers.clear()
    window._exit_update_checked = True
    window._candidate = None
    window._restart = window._pending_exit = False
    window.close()
    window.deleteLater()
    app.processEvents()
    app.setProperty('unified_entry', old_unified)


def state(mode, generation, operation=None):
    return dict(state=mode, generation=generation, operation_id=operation, owner_token='token')


def test_minimized_doctor_checks_midnight_on_access_and_stops_on_outage(shell, monkeypatch, tmp_path):
    from datetime import datetime
    from PySide6.QtCore import QObject, Signal
    from rem_card.app import network_log_scheduler as scheduler
    from rem_card.services import storage_maintenance

    class Service(QObject):
        network_outage_detected = Signal(dict)

    started = threading.Event()
    calls = []

    def run_daily(service, *, now, cancelled):
        calls.append((service.root, now, cancelled))
        started.set()

    now = datetime(2026, 12, 31, 23, 59, 45)
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=lambda: now))
    monkeypatch.setattr(storage_maintenance.StorageMaintenanceService, "run_daily", run_daily)
    monkeypatch.setattr(shell, "refresh_access", lambda: None)
    shell.role = "doctor"
    shell.lease = SimpleNamespace(held=True)
    shell.container = SimpleNamespace(
        runtime_context=SimpleNamespace(mode="network", baza_dir=str(tmp_path)), data_service=Service())
    shell._role_transition_ready()
    shell.showMinimized()
    assert shell.isMinimized()
    now = datetime(2027, 1, 1, 0, 0, 10)
    shell._access_received(state("open", 0))
    assert started.wait(1)
    assert calls[0][:2] == (tmp_path, now)
    assert not calls[0][2]()
    shell.container.data_service.network_outage_detected.emit({})
    QApplication.processEvents()
    assert calls[0][2]()
    shell.lease = None


@pytest.mark.parametrize("already_queued", [False, True])
def test_nurse_outage_reports_rejected_intake_and_continues_exit(shell, tmp_path, monkeypatch, already_queued):
    import sqlite3
    from contextlib import closing
    from datetime import datetime
    from PySide6.QtTest import QTest
    from rem_card.services.clinical_write import ClinicalJournalBusy, clinical_write
    from rem_card.services.data_service import DataService
    from rem_card.ui.main_window import MainWindow
    from rem_card.ui.shared.custom_message_box import CustomMessageBox

    central = tmp_path / "central.db"
    with closing(sqlite3.connect(central)) as conn:
        conn.execute("CREATE TABLE synthetic (id INTEGER)")
    db = SimpleNamespace(db_path=str(central), runtime_context=SimpleNamespace(mode="network"))
    service = DataService(db, monitor_enabled=False)
    callbacks, warnings, outcomes, exits = [], [], [], []
    try:
        journal_path = tmp_path / "pending.db"
        facade = SimpleNamespace()
        service.configure_clinical_writes(facade, "nurse", journal_path=journal_path)
        command = clinical_write(facade, "mark_lab_order_completed", 37,
                                 completed_at=datetime(2026, 11, 6, 11, 30), expected_revision=0)
        shell.container = SimpleNamespace(data_service=service)
        shell.role = "nurse"
        shell.show()
        monkeypatch.setattr(shell, "_save_geometry", lambda _: None)
        monkeypatch.setattr(shell, "_wait_before_drain", lambda: exits.append(True))
        monkeypatch.setattr(CustomMessageBox, "warning", lambda _, title, message: warnings.append(message))
        with closing(sqlite3.connect(journal_path, isolation_level=None)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            assert service.enqueue_write("lab_mark:37", command, on_error=callbacks.append,
                                         on_settled=lambda state, error: outcomes.append((state, error)))
            if already_queued:
                # The signal is queued but Qt has not dispatched the callback yet.
                assert service._wait_for_write_submissions(5)
                assert service.clinical_intake_exit_state() == (False, True, 1)
                shell.request_application_exit(confirmed=True)
            service.quiesce_runtime_outage_background_work({"role": "nurse"})
            with ThreadPoolExecutor(max_workers=1) as pool:
                outcome = pool.submit(MainWindow._drain_runtime_outage, service, "nurse").result(timeout=8)
            lock.rollback()

        def finish_nurse(*_args):
            shell._restart = True

        worker = object()
        host = SimpleNamespace(
            _runtime_outage_worker=worker, _runtime_outage_context=(shell.container, service, "nurse"),
            _runtime_outage_context_is_current=lambda *_: True, _finish_nurse_runtime_outage=finish_nurse,
            close=shell._finish_runtime_outage,
        )
        MainWindow._complete_runtime_outage_drain(host, worker, outcome=outcome)
        QTest.qWait(100)
        assert outcome[0] and outcome[1]["queue_settled"]
        (state, error), = outcomes
        assert state == "failed" and isinstance(error, ClinicalJournalBusy)
        assert service._clinical_writes.journal.read() == [] and not command.is_journaled
        assert not callbacks and service.clinical_intake_exit_state() == (False, False, 1)
        assert service.take_shutdown_intake_notices() == ()
        message, = warnings
        assert "Лабораторные анализы" in message and "Запись №37" in message and "11:30" in message
        assert exits == [True] and shell._leaving and shell._restart and not shell.isVisible()
    finally:
        assert service.shutdown(timeout=5, application_exit=True)


@pytest.mark.parametrize('active,pending,expected', [(False, 0, False), (False, 2, True), (True, 0, True)])
def test_opblock_scheduler_is_created_only_for_role_or_pending_queue(tmp_path, monkeypatch, active, pending, expected):
    from unittest.mock import Mock
    from rem_card.app import operblock_local_sync as sync, operblock_offline_store as store
    (tmp_path / 'active').mkdir()
    (tmp_path / 'active' / 'operblock_local.db').touch()
    monkeypatch.setattr(store, 'get_operblock_offline_root', lambda: str(tmp_path))
    monkeypatch.setattr(sync, 'completed_pending_count', lambda root: pending)
    factory = Mock()
    monkeypatch.setattr(sync, 'OperBlockLocalSyncScheduler', factory)
    host = SimpleNamespace(_closing=False, _local_operblock=active, _leaving=False,
                           _opblock_sync=None, root='test-central', _on_opblock_sync_status=lambda p: None)
    UnifiedWindow._configure_opblock_sync(host)
    assert factory.called == expected
    if expected:
        assert factory.call_args.kwargs['maintenance_enabled'] == active
        host._leaving = True
        host._opblock_sync_close_pending = False
        UnifiedWindow._request_opblock_sync(host)
        host._opblock_sync.set_maintenance_enabled.assert_called_with(False)


@pytest.mark.parametrize('role', ['doctor', 'nurse'])
def test_empty_opblock_background_cycle_does_not_resize_clinical_page(role):
    from PySide6.QtWidgets import QMainWindow, QWidget, QStatusBar
    app = QApplication.instance() or QApplication([])
    window = QMainWindow()
    window.role = role
    window._pending_exit = False
    window._maintenance_deadline = None
    window._opblock_pending_delivery = 0
    page = QWidget()
    window.setCentralWidget(page)
    window.resize(1000, 700)
    window.show()
    app.processEvents()
    before = page.geometry()
    try:
        for payload in ({'state': 'sending', 'pending': 0, 'ok': True},
                        {'state': 'maintenance', 'pending': 0, 'ok': True},
                        {'state': 'idle', 'pending': 0, 'ok': True}):
            UnifiedWindow._on_opblock_sync_status(window, payload)
            app.processEvents()
            assert page.geometry() == before
            bar = window.findChild(QStatusBar)
            assert bar is None or not bar.isVisible()
        UnifiedWindow._on_opblock_sync_status(window, {'state': 'sending', 'pending': 2})
        app.processEvents()
        assert window.statusBar().isVisible()
        assert '(2)' in window.statusBar().currentMessage()
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_random_clicks_cancelled_admission_releases_before_next_role(shell, monkeypatch, tmp_path):
    shell.root = str(tmp_path)
    calls = []
    released = []
    monkeypatch.setattr(shell, '_async', lambda *args: calls.append(args))
    monkeypatch.setattr(shell, 'refresh_access', lambda: None)
    shell.enter_role('nurse')
    for _ in range(30):
        shell.enter_role('doctor')
    assert len(calls) == 1 and shell.role == 'nurse'
    old_session = shell.session_id
    shell.cancel_role_entry()
    assert shell._busy
    shell.enter_role('doctor')
    assert len(calls) == 1
    # Admission finished late; its lease must be released without preflight.
    calls[0][1](SimpleNamespace(release=lambda: released.append('released')))
    assert shell._busy and not released
    calls[1][1](calls[1][0]())
    assert released == ['released'] and not shell._busy and shell.lease is None
    shell.enter_role('doctor')
    assert len(calls) == 3 and shell.session_id != old_session
    shell.cancel_role_entry()
    calls[2][1](SimpleNamespace(release=lambda: None))
    calls[3][1](calls[3][0]())


def test_maintenance_cancels_pending_entry_except_administrator(shell, monkeypatch, tmp_path):
    import threading
    shell._entry_cancel = threading.Event()
    shell._busy = True
    shell.role = 'doctor'
    monkeypatch.setattr(shell, '_route_unreachable_access', lambda state: False)
    shell._access_received(state('draining', 1, 'maintenance'))
    assert shell._entry_cancel.is_set()
    shell._entry_cancel = threading.Event()
    shell._local_administrator = True
    shell._access_received(state('draining', 2, 'maintenance2'))
    assert not shell._entry_cancel.is_set()
    shell._entry_cancel = None


def test_close_during_probe_requests_cancel_without_releasing_lease(shell, monkeypatch):
    import threading
    from PySide6.QtGui import QCloseEvent
    shell._entry_cancel = threading.Event()
    shell._busy = True
    lease = SimpleNamespace(release=lambda: pytest.fail('premature release'))
    shell.lease = lease
    event = QCloseEvent()
    shell.closeEvent(event)
    assert not event.isAccepted() and shell._pending_exit
    assert shell._entry_cancel.is_set() and shell.lease is lease
    shell.lease = None
    shell._entry_cancel = None


def test_failed_admission_clears_pending_cancel_state(shell, monkeypatch):
    import threading
    shell._entry_cancel = threading.Event()
    shell._busy = True
    shell._admission_failed(ValueError('synthetic admission failure'))
    assert shell._entry_cancel is None and not shell._busy


def test_initial_loading_precedes_role_chooser(shell, monkeypatch, tmp_path):
    from rem_card.app import runtime_paths
    from rem_card.ui.shared.async_call import AsyncCallThread

    announcement_workers = []
    monkeypatch.setattr(runtime_paths, 'is_compiled', lambda: False)
    monkeypatch.setattr(runtime_paths, 'resolve_baza_dir', lambda: str(tmp_path))
    monkeypatch.setattr(shell, '_configure_store', lambda: None)
    monkeypatch.setattr(shell, '_async', lambda *a: None)
    monkeypatch.setattr(AsyncCallThread, 'start', lambda worker: announcement_workers.append(worker))
    monkeypatch.setattr(shell, 'refresh_access', lambda: None)
    monkeypatch.setattr(shell, '_check_updates', lambda: None)
    shell.stack.setCurrentWidget(shell.welcome)
    shell.initialize()
    assert shell.stack.currentWidget() is shell.loading
    shell._ready()
    assert shell.stack.currentWidget() is shell.loading
    worker, = announcement_workers
    worker.succeeded.emit(None)
    assert shell.stack.currentWidget() is shell.welcome


def test_cancel_during_window_construction_defers_shutdown_until_setup_unwinds(shell, monkeypatch):
    import threading
    shell._entry_cancel = threading.Event()
    shell._entry_setup_active = True
    shell._busy = True
    shell.container = object()
    shell.cancel_role_entry()
    assert shell._entry_cancel.is_set()
    assert not shell._leaving
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    shell._finish_entry_setup()
    assert calls == [True] and not shell._entry_setup_active
    shell._entry_cancel = None


def test_role_preparation_stays_on_chooser_and_error_restores_controls(shell, monkeypatch, tmp_path):
    shell.root = str(tmp_path)
    calls = []
    monkeypatch.setattr(shell, '_async', lambda *a: calls.append(a))
    shell.stack.setCurrentWidget(shell.welcome)
    shell.enter_role('doctor')
    assert shell.stack.currentWidget() is shell.welcome
    assert shell.welcome.role_buttons['doctor'].property('preparing')
    assert not shell.welcome.theme_switch.isEnabled()
    assert not any(button.isEnabled() for button in shell.welcome.role_buttons.values())
    shell.enter_role('nurse')
    assert shell.role == 'doctor' and len(calls) == 1
    shell._error(RuntimeError('Нет доступа'))
    assert not shell.welcome.role_buttons['doctor'].property('preparing')
    assert shell.welcome.theme_switch.isEnabled() == shell.welcome.theme_switch.runtime_enabled


def test_configured_database_compatibility_error_still_blocks_central_roles(shell, monkeypatch, tmp_path):
    from rem_card.app.unified_runtime import CompatibilityError

    shell.root = str(tmp_path)
    updates = []
    monkeypatch.setattr(shell, '_check_updates', lambda: updates.append(True))
    shell._error(CompatibilityError('Требуется обновление RemCard'))
    assert shell._compatibility_error == 'Требуется обновление RemCard'
    assert updates == [True]
    assert not shell.welcome.role_buttons['doctor'].isEnabled()
    assert not shell.welcome.role_buttons['nurse'].isEnabled()
    assert shell.welcome.role_buttons['operblock_planned'].isEnabled()
    assert shell.welcome.role_buttons['operblock_emergency'].isEnabled()


def test_entry_theme_updates_chrome_loading_and_survives_resize(shell):
    for mode in ('light', 'dark', 'light'):
        shell.welcome.set_theme(mode)
        assert shell.entry_chrome.property('entry_theme') == mode
        assert shell.entry_chrome.title_bar.property('entry_theme') == mode
        assert shell.loading._theme_mode == mode
        shell.loading.set_stage(1)
        assert all(row._theme_mode == mode for row in shell.loading.stage_rows)
        shell.welcome.resize(1194, 744)
        QApplication.processEvents()
        assert shell.welcome._theme_mode == mode


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_about_button_opens_dialog_in_current_theme_and_accepts_click(shell, mode):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtWidgets import QDialogButtonBox
    from PySide6.QtTest import QTest
    from rem_card.ui.shared.unified_settings_dialogs import EntryInformationDialog
    shell.welcome.theme_switch._on_theme_changed(mode)
    observed = []

    def accept_dialog():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, EntryInformationDialog):
            observed.append((dialog.chrome.property('entry_theme'), dialog.styleSheet()))
            box = dialog.findChild(QDialogButtonBox)
            QTest.mouseClick(box.button(QDialogButtonBox.Ok), Qt.LeftButton)
        elif dialog is not None:
            dialog.reject()

    QTimer.singleShot(0, accept_dialog)
    shell.welcome.about_button.click()
    assert len(observed) == 1
    assert observed[0][0] == mode
    assert ('#fffdf9' in observed[0][1]) == (mode == 'light')


def test_confirmed_application_exit_does_not_ask_to_return_to_roles(shell, monkeypatch):
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    monkeypatch.setattr(CustomMessageBox, 'question', lambda *a, **k: pytest.fail('second confirmation'))
    shell.container = SimpleNamespace()
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    shell.request_application_exit(confirmed=True)
    assert shell._pending_exit
    assert calls == [True]


@pytest.mark.parametrize("rejected", [False, True])
def test_application_exit_waits_for_local_admission_and_preserves_a_rejected_input_dialog(shell, monkeypatch, rejected):
    from PySide6.QtTest import QTest

    admission_state = [(True, False, 0)]
    service = SimpleNamespace(clinical_intake_exit_state=lambda: admission_state[0])
    shell.container = SimpleNamespace(data_service=service)
    calls = []
    monkeypatch.setattr(shell, "request_role_exit", lambda force=False: calls.append(force))
    shell.show()
    shell.request_application_exit(confirmed=True)
    assert shell.isVisible()
    assert not calls and shell._exit_started is None

    admission_state[0] = (False, rejected, int(rejected))
    deadline = time.monotonic() + 2
    while shell._clinical_intake_exit_waiting and time.monotonic() < deadline:
        QTest.qWait(20)

    assert not shell._clinical_intake_exit_waiting
    assert shell.isVisible() == rejected
    assert calls == ([] if rejected else [True])


@pytest.mark.parametrize('exit_action', ['button', 'native_close'])
def test_application_exit_hides_window_and_keeps_runtime_until_drain(shell, monkeypatch, exit_action):
    from PySide6.QtWidgets import QWidget
    from PySide6.QtGui import QCloseEvent
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    monkeypatch.setattr(CustomMessageBox, 'question', lambda *a, **k: QMessageBox.Yes)
    data = SimpleNamespace(set_shutting_down=lambda: None)
    container = SimpleNamespace(data_service=data)
    role = QWidget()
    role.doctor_main = role.nurse_main = role.operblock_main = None
    role.iter_runtime_containers = lambda: [container]
    shell.stack.addWidget(role)
    shell.stack.setCurrentWidget(role)
    shell.container, shell.role_window, shell.role = container, role, 'doctor'
    shell.show()
    pages = []
    shell.stack.currentChanged.connect(lambda _: pages.append((shell.stack.currentWidget(), shell.isVisible())))
    waits = []
    monkeypatch.setattr(shell, '_wait_before_drain', lambda: waits.append(True))
    if exit_action == 'button':
        shell.request_application_exit()
    else:
        event = QCloseEvent()
        shell.closeEvent(event)
        assert not event.isAccepted()
    assert not shell.isVisible()
    assert not shell.stack.isEnabled()
    assert shell.stack.currentWidget() is role
    assert pages == []
    assert shell.container is container and shell._shutdown is not None
    assert shell._leaving and waits == [True]
    # Simulate a delayed update check after runtime disposal: neither phase
    # may expose the role chooser, even for one currentChanged signal.
    closed = []
    monkeypatch.setattr(shell, 'close', lambda: closed.append(True))
    shell._finish_drained()
    shell.show_roles()
    QApplication.processEvents()
    assert closed == [True]
    assert not shell.isVisible()
    assert not any(visible for _, visible in pages)


def test_application_exit_during_return_to_roles_cancels_transition(shell, monkeypatch):
    from unittest.mock import Mock
    shell._leaving = True
    transition = Mock()
    shell._transition = transition
    shell.request_application_exit(confirmed=True)
    transition.cancel.assert_called_once()
    assert not shell.isVisible()
    assert not shell.stack.isEnabled()


def test_role_button_still_returns_to_chooser_after_drain(shell, monkeypatch):
    from unittest.mock import Mock
    schedule = shell._network_logs = Mock()
    shell.container = SimpleNamespace(data_service=SimpleNamespace(set_shutting_down=lambda: None))
    monkeypatch.setattr(shell, '_wait_before_drain', lambda: None)
    monkeypatch.setattr(shell, '_animate_page', lambda page, *args: shell.stack.setCurrentWidget(page))
    monkeypatch.setattr(shell, 'refresh_access', lambda: None)
    shell.request_role_exit(force=True)
    schedule.stop.assert_called_once()
    assert shell._network_logs is None
    shell._finish_drained()
    assert not shell._pending_exit
    assert shell.stack.currentWidget() is shell.welcome


@pytest.mark.parametrize("success", [True, False])
def test_exit_waits_for_followup_order_save(shell, monkeypatch, success):
    from PySide6.QtCore import QObject, Signal

    class Orders(QObject):
        localDraftResolutionFinished = Signal(bool)

        def has_unjournaled_followup(self):
            return True

    orders = Orders()
    shell.role_window = SimpleNamespace(_doctor_orders_widget_for_close=lambda: orders)
    calls = []
    monkeypatch.setattr(shell, "request_role_exit", lambda **kwargs: calls.append(kwargs))
    shell._begin_application_exit()
    assert shell._defer_role_exit_for_order_save()
    assert shell._defer_role_exit_for_order_save()
    assert not shell.stack.isEnabled()
    assert not calls

    orders.localDraftResolutionFinished.emit(success)
    QApplication.processEvents()

    assert not shell._orders_exit_waiting
    if success:
        assert calls == [{"force": True}]
    else:
        assert not calls
        assert not shell._pending_exit
        assert shell.isVisible()
        assert shell.stack.isEnabled()


@pytest.mark.parametrize('index,result', [(0, QMessageBox.Yes), (1, QMessageBox.No)])
def test_role_confirmation_buttons_visibly_press_and_return_result(shell, index, result):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    dialog = CustomMessageBox('Выход из роли', 'Вернуться к выбору ролей?', 'warning', parent=shell,
                              action_buttons=[('Вернуться к ролям', QMessageBox.Yes), ('Остаться', QMessageBox.No)])
    dialog.show()
    QApplication.processEvents()
    button = dialog.findChildren(QPushButton, 'DialogOkBtn')[index]
    QTest.mouseMove(button, button.rect().center())
    QApplication.processEvents()
    before = button.grab().toImage()
    geometry = button.geometry()
    QTest.mousePress(button, Qt.LeftButton)
    QApplication.processEvents()
    assert button.isDown()
    assert button.grab().toImage() != before
    assert button.geometry() == geometry
    QTest.mouseRelease(button, Qt.LeftButton)
    assert dialog.result() == result and not dialog.isVisible()
    dialog.deleteLater()


def test_application_close_uses_exit_confirmation_not_role_confirmation(shell, monkeypatch):
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    from PySide6.QtGui import QCloseEvent
    messages = []
    def confirm(parent, title, message):
        messages.append(message)
        return QMessageBox.Yes
    monkeypatch.setattr(CustomMessageBox, 'question', confirm)
    shell.container = SimpleNamespace()
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    event = QCloseEvent()
    shell.closeEvent(event)
    assert not event.isAccepted()
    assert messages == ['Вы действительно хотите выйти из программы?']
    assert calls == [True]


def test_resize_cursor_clears_when_pointer_enters_child(shell):
    from PySide6.QtCore import QEvent, Qt
    shell.entry_chrome.setCursor(Qt.SizeFDiagCursor)
    QApplication.sendEvent(shell.welcome, QEvent(QEvent.Enter))
    assert shell.entry_chrome.cursor().shape() == Qt.ArrowCursor


def test_inner_content_is_clipped_and_role_mode_restores_entry_header(shell):
    from PySide6.QtCore import QPoint
    shell.showNormal()
    QApplication.processEvents()
    chrome = shell.entry_chrome
    assert not chrome.content.mask().contains(QPoint(0, 0))
    assert chrome.content.mask().contains(chrome.content.rect().center())
    chrome.set_role_mode(True)
    assert chrome.title_bar.isHidden()
    chrome.set_role_mode(False)
    assert not chrome.title_bar.isHidden()
    assert not chrome.content.mask().contains(QPoint(0, 0))


@pytest.mark.parametrize('role_mode', [False, True])
@pytest.mark.parametrize('theme', ['light', 'dark'])
@pytest.mark.parametrize('maximize_mode', ['native', 'custom'])
def test_maximized_frame_fills_all_corners_and_restores_rounding(shell, role_mode, theme, maximize_mode):
    from PySide6.QtCore import QPoint
    chrome = shell.entry_chrome
    chrome.set_role_mode(role_mode)
    chrome.set_theme(theme)
    shell.showNormal()
    QApplication.processEvents()
    normal = shell.grab().toImage()
    assert normal.pixelColor(0, 0).alpha() == 0

    if maximize_mode == 'native':
        shell.showMaximized()
    else:
        shell._is_custom_maximized = True
        chrome._update_masks()
        chrome.update()
    QApplication.processEvents()
    maximized = shell.grab().toImage()
    for x in (0, maximized.width() - 1):
        for y in (0, maximized.height() - 1):
            assert maximized.pixelColor(x, y).alpha() == 255
    assert chrome.content.mask().contains(QPoint(0, 0))

    shell._is_custom_maximized = False
    shell.showNormal()
    chrome._update_masks()
    chrome.update()
    QApplication.processEvents()
    assert shell.grab().toImage().pixelColor(0, 0).alpha() == 0
    assert not chrome.content.mask().contains(QPoint(0, 0))


def test_transition_passes_intermediate_rectangles_and_returns_to_saved_size(shell, monkeypatch):
    from PySide6.QtCore import QRect, QEventLoop, QTimer
    display = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1920, 1040))
    monkeypatch.setattr(shell, 'screen', lambda: display)
    monkeypatch.setattr(QApplication, 'screenAt', lambda point: display)
    shell.showNormal()
    shell.setGeometry(100, 100, 1000, 650)
    QApplication.processEvents()
    original = QRect(shell.geometry())
    shell._save_geometry('animation_origin')
    screen = shell.screen().availableGeometry()
    target = QRect(screen.left(), screen.top(), min(1250, screen.width()), min(max(800, shell.minimumHeight()), screen.height()))
    shell.settings.setValue('animation_destination/normal_rect', target)
    shell.settings.setValue('animation_destination/maximized', False)
    observed = []
    loop = QEventLoop()
    sampler = QTimer()
    sampler.setInterval(15)
    sampler.timeout.connect(lambda: observed.append(QRect(shell.geometry())))
    sampler.start()
    shell._animate_page(shell.loading, 'animation_destination', False, loop.quit)
    QTimer.singleShot(3000, loop.quit)
    loop.exec()
    sampler.stop()
    assert not shell._transition.running
    assert shell.geometry() == target
    assert any(rect != original and rect != target for rect in observed)
    shell._animate_page(shell.welcome, 'animation_origin', False, loop.quit)
    QTimer.singleShot(3000, loop.quit)
    loop.exec()
    assert shell.geometry() == original
    assert not shell._transition.running


def test_drain_waits_for_live_animation_without_releasing_runtime(shell, monkeypatch):
    from PySide6.QtCore import QRect, QTimer
    container = object()
    shell.container = container
    shell._shutdown = SimpleNamespace(containers=[container])
    shell._transition.start(QRect(shell.geometry()), lambda: None, lambda: None)
    queued = []
    monkeypatch.setattr(QTimer, 'singleShot', lambda delay, callback: queued.append(callback))
    monkeypatch.setattr(shell, '_async', lambda *args: pytest.fail('Drain during animation'))
    shell._wait_before_drain()
    assert shell.container is container and queued == [shell._wait_before_drain]
    shell._transition.cancel()


def test_return_animation_resizes_chooser_instead_of_clinical_page(shell):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QWidget
    role_page = QWidget()
    shell.stack.addWidget(role_page)
    shell.stack.setCurrentWidget(role_page)
    shell.entry_chrome.set_role_mode(True)
    shell.showNormal()
    QApplication.processEvents()
    prepared = []
    def prepare():
        prepared.append(True)
        shell.stack.setCurrentWidget(shell.welcome)
        shell.entry_chrome.set_role_mode(False)
    shell._transition.start(QRect(shell.geometry()), prepare, lambda: None,
                            prepare_before_resize=True)
    assert shell._transition.running and prepared == [True]
    assert role_page.isHidden() and shell.welcome.isVisible()
    shell._transition.cancel()


def test_role_page_keeps_ownership_but_does_not_resize_until_reveal(shell):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QWidget
    role_page = QWidget()
    shell.role_window = role_page
    shell.stack.addWidget(role_page)
    shell.stack.setCurrentWidget(shell.welcome)
    shell.settings.setValue('test_role/normal_rect', QRect(0, 0, 1400, 850))
    shell.settings.setValue('test_role/maximized', False)
    shell._animate_page(role_page, 'test_role', True, lambda: None)
    assert shell.stack.indexOf(role_page) == -1
    assert role_page.parentWidget() is shell.stack
    assert shell.role_window is role_page
    shell._transition.animation.setCurrentTime(shell._transition.animation.duration())
    assert shell.stack.currentWidget() is role_page
    assert shell.stack.indexOf(role_page) >= 0


def test_transition_does_not_reapply_unchanged_native_masks(shell, monkeypatch):
    shell.showNormal()
    QApplication.processEvents()
    shell.entry_chrome._update_masks()
    calls = []
    monkeypatch.setattr(shell, 'setMask', lambda mask: calls.append(mask))
    shell.entry_chrome._update_masks()
    shell.entry_chrome._update_masks()
    assert not calls


def test_transition_holds_entry_typography_and_restores_native_mask_on_cancel(shell):
    from PySide6.QtCore import QRect
    shell.showNormal()
    shell.resize(1200, 780)
    QApplication.processEvents()
    original_font = shell.welcome.heading.font()
    target = QRect(shell.geometry())
    target.setWidth(1800)
    shell._transition.start(target, lambda: None, lambda: None)
    shell._transition.animation.pause()
    shell._transition.animation.setCurrentTime(shell._transition.animation.duration() // 2)
    QApplication.processEvents()
    assert shell.width() > 1300
    assert shell.welcome.heading.font() == original_font
    assert shell.mask().isEmpty()
    assert not shell.entry_chrome.content.mask().isEmpty()
    shell._transition.cancel()
    assert not shell.mask().isEmpty()
    assert not shell.welcome._window_transition_active
    assert not shell.entry_chrome._transition_active


def test_failed_transition_preparation_restores_masks(shell):
    from PySide6.QtCore import QRect
    def fail():
        raise RuntimeError('preparation failed')
    with pytest.raises(RuntimeError, match='preparation failed'):
        shell._transition.start(QRect(shell.geometry()), fail, lambda: None,
                                prepare_before_resize=True)
    assert shell.updatesEnabled()
    assert not shell.entry_chrome._transition_active
    assert not shell._transition.running


def test_entry_status_does_not_move_quote(shell):
    shell.stack.setCurrentWidget(shell.welcome)
    shell.showNormal()
    QApplication.processEvents()
    page = shell.welcome
    original = page.quote_label.geometry()
    for message in ('Подготовка рабочего места…',
                    'Завершение сохранения и освобождение базы…', ''):
        page.set_access_state(message)
        QApplication.processEvents()
        assert page.quote_label.geometry() == original
        assert page.access_label.y() > page.quote_author.geometry().bottom()



def test_transition_keeps_live_text_at_native_resolution(shell, monkeypatch):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QWidget, QLabel
    page = QWidget()
    label = QLabel('RemCard · Чёткий текст', page)
    label.setGeometry(10, 10, 250, 40)
    label.setStyleSheet('font: 16px "Segoe UI"; color: black; background: white;')
    shell.stack.addWidget(page)
    shell.stack.setCurrentWidget(page)
    shell.showNormal()
    QApplication.processEvents()
    original = label.grab().toImage()
    # A transition must never replace live widgets with a stretched screenshot.
    monkeypatch.setattr(shell.entry_chrome, 'grab', lambda: pytest.fail('Screenshot animation'))
    target = QRect(shell.geometry())
    target.setWidth(target.width() + 200)
    target.setHeight(target.height() + 100)
    shell._transition.start(target, lambda: None, lambda: None)
    shell._transition.animation.pause()
    shell._transition.animation.setCurrentTime(shell._transition.animation.duration() // 2)
    QApplication.processEvents()
    assert label.isVisible() and shell.entry_chrome.content.isVisible()
    assert label.grab().toImage() == original
    shell._transition.cancel()
    assert label.isVisible()


def test_maximized_transition_keeps_work_area_and_normal_restore_rectangle(shell, monkeypatch):
    from PySide6.QtCore import QRect, QEventLoop, QTimer
    display = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1920, 1040))
    monkeypatch.setattr(shell, 'screen', lambda: display)
    monkeypatch.setattr(QApplication, 'screenAt', lambda point: display)
    shell.showNormal()
    shell.setGeometry(80, 80, 1000, 650)
    normal = QRect(shell.geometry())
    shell.settings.setValue('animation_max/normal_rect', normal)
    shell.settings.setValue('animation_max/maximized', True)
    loop = QEventLoop()
    shell._animate_page(shell.loading, 'animation_max', False, loop.quit)
    QTimer.singleShot(3000, loop.quit)
    loop.exec()
    assert shell.geometry() == shell.screen().availableGeometry()
    assert shell._is_custom_maximized
    assert shell._custom_normal_geometry == normal
    assert not shell._transition.running


def test_local_only_never_schedules_central_access_or_update_probe(shell, monkeypatch):
    calls = []
    shell._local_only = True
    monkeypatch.setattr(shell, '_async', lambda *args: calls.append(args))
    shell.refresh_access()
    shell._check_updates()
    shell.update_application()
    assert calls == []
    assert not shell._update_requested


def test_local_role_restores_central_path_and_sync_environment(shell, monkeypatch):
    import os
    monkeypatch.setenv('REMCARD_BAZA_DIR', 'central-original')
    monkeypatch.delenv('REMCARD_UNIFIED_LOCAL_ONLY', raising=False)
    monkeypatch.setenv('REMCARD_LOCAL_OUTBOX_SYNC', '1')
    shell.role = 'operblock_planned'
    shell._configure_role_environment()
    os.environ['REMCARD_BAZA_DIR'] = 'local-emergency'
    os.environ['REMCARD_UNIFIED_LOCAL_ONLY'] = '1'
    shell._restore_role_environment()
    assert os.environ['REMCARD_BAZA_DIR'] == 'central-original'
    assert 'REMCARD_UNIFIED_LOCAL_ONLY' not in os.environ
    assert os.environ['REMCARD_LOCAL_OUTBOX_SYNC'] == '1'


def test_cancelled_local_admission_restores_welcome_access_checks(shell):
    shell._local_only = True
    shell._admitted_failed(RuntimeError('local startup cancelled'))
    assert not shell._local_only
    assert shell.container is None
    assert shell.lease is None


def test_partial_central_owner_never_starts_local_fallback(shell, monkeypatch):
    calls = []
    failure = OSError('network lost during cleanup')
    failure.cleanup_failed = True
    failure.runtime_container = object()
    monkeypatch.setattr(shell, '_admitted_failed', lambda exc: calls.append(exc))
    shell._admission_failed(failure)
    assert calls == [failure]
    assert not shell._local_only


def test_leaving_local_storage_keeps_chooser_but_blocks_central_bootstrap(shell, monkeypatch):
    calls = []
    shell._local_only = True
    shell._leaving = True
    shell._shutdown = SimpleNamespace(containers=[])
    shell.lease = SimpleNamespace(release=lambda: calls.append('release'))
    monkeypatch.setattr(shell, '_async', lambda fn, done, failed=None: done(fn()))
    monkeypatch.setattr(shell, '_role_threads_running', lambda: False)
    monkeypatch.setattr(shell, 'close', lambda: calls.append('close'))
    shell._drained({'ok': True})
    assert calls == ['release']
    assert shell._requires_fresh_runtime
    assert not shell._restart
    assert shell.stack.currentWidget() is shell.welcome
    assert shell._suppress_exit_update


def test_restart_failure_cannot_reopen_role_with_cached_storage_paths(shell, monkeypatch, tmp_path):
    calls = []
    shell.root = str(tmp_path)
    shell._requires_fresh_runtime = True
    monkeypatch.setattr(shell, 'close', lambda: calls.append('restart'))
    monkeypatch.setattr(shell, '_async', lambda *args: calls.append('unsafe_bootstrap'))
    shell.enter_role('doctor')
    shell.update_application()
    assert calls == ['restart']
    assert not shell._update_requested


def test_old_open_notification_cannot_cancel_new_countdown(shell, monkeypatch):
    from rem_card.ui import unified_window

    now = 455.671
    monkeypatch.setattr(unified_window, 'time', SimpleNamespace(monotonic=lambda: now))
    shell.container = object()
    shell._access_received(state('draining', 2, 'operation'))
    deadline = shell._maintenance_deadline
    assert deadline == now + 60
    now += 1
    shell._access_received(state('open', 1))
    assert shell._maintenance_deadline == deadline
    shell._access_received(state('draining', 2, 'operation'))
    assert shell._maintenance_deadline == deadline
    shell._access_received(state('open', 3))
    assert shell._maintenance_deadline is None


def test_countdown_forces_exit_without_restore(shell, monkeypatch):
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    shell._maintenance_deadline = time.monotonic() - 2
    shell._tick_maintenance()
    assert calls == [True]


def test_double_click_submits_only_one_maintenance_mutation(shell, monkeypatch):
    shell._local_administrator = True
    calls = []
    monkeypatch.setattr(shell, '_async', lambda *args: calls.append(args))
    shell._maintenance_state = state('open', 0)
    shell._toggle_maintenance()
    shell._toggle_maintenance()
    assert len(calls) == 1


def test_cancel_close_does_not_leave_pending_exit(shell, monkeypatch):
    shell.container = object()
    shell._pending_exit = True
    shell._restart = True
    shell.request_role_exit()
    shell._role_exit_dialog.done(QMessageBox.No)
    assert not shell._pending_exit
    assert not shell._restart
    assert not shell._leaving


def test_unknown_access_forces_role_out(shell, monkeypatch):
    calls = []
    shell.container = object()
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    shell._access_received(state('unknown', None))
    assert calls == [True]


@pytest.mark.parametrize('role', ['doctor', 'nurse'])
def test_network_access_loss_routes_to_outage_handler(shell, monkeypatch, role):
    calls = []
    shell.role = role
    shell.container = SimpleNamespace(data_service=SimpleNamespace(
        _handle_database_access_failure=lambda exc, **kwargs: calls.append((exc, kwargs))))
    monkeypatch.setattr(shell, 'request_role_exit', lambda **kw: pytest.fail('bypassed outage dialog'))
    shell._access_received(dict(state='unknown', generation=None, error='root_unavailable'))
    assert shell._central_unavailable
    assert len(calls) == 1 and calls[0][1]['source'] == 'unified_access'
    assert shell.welcome.role_buttons['nurse'].isEnabled()


@pytest.mark.parametrize('role,exit_expected', [('doctor', False), ('nurse', True)])
def test_outage_doctor_returns_to_chooser_nurse_finishes_restart(shell, monkeypatch, role, exit_expected):
    calls = []
    shell.role = role
    monkeypatch.setattr(shell, 'request_role_exit', lambda **kw: calls.append(kw))
    shell._finish_runtime_outage()
    assert shell._pending_exit is exit_expected
    assert shell._central_unavailable and shell._suppress_exit_update
    assert calls == [{'force': True}]


def test_offline_initialization_dispatches_emergency_continuation(shell, monkeypatch):
    from rem_card.app.unified_runtime import CentralUnavailable
    from rem_card.app.unified_preflight import attach_startup_request, build_startup_request
    calls = []
    attach_startup_request(shell, build_startup_request(role='nurse', emergency_startup_request='request.json'))
    monkeypatch.setattr(shell, 'enter_role', calls.append)
    monkeypatch.setattr(shell, '_check_updates', lambda: None)
    shell._initial_incompatible(CentralUnavailable('Нет сети'))
    QApplication.processEvents()
    assert calls == ['nurse']
    shell._dispatch_startup_role()
    QApplication.processEvents()
    assert calls == ['nurse']


def test_clean_process_restart_keeps_selected_role(shell, monkeypatch, tmp_path):
    calls = []
    shell.root = str(tmp_path)
    shell._requires_fresh_runtime = True
    monkeypatch.setattr(shell, '_restart_for_storage_boundary', lambda: calls.append(shell._restart_resume_role))
    shell.enter_role('nurse')
    assert calls == ['nurse']


@pytest.mark.parametrize('status', ['role_not_allowed', 'no_valid_standby', 'local_snapshot_central_mismatch'])
def test_rejected_offline_entry_explains_reason_and_keeps_chooser(shell, monkeypatch, status):
    from rem_card.app.unified_preflight import LocalOnlyStartupError
    messages = []
    shell._central_unavailable = True
    monkeypatch.setattr(QMessageBox, 'warning', lambda parent, title, message: messages.append(message))
    shell._admitted_failed(LocalOnlyStartupError('Копия недоступна: причина', status=status))
    assert messages == ['Копия недоступна: причина']
    assert shell.stack.currentWidget() is shell.welcome
    assert shell.welcome.role_buttons['nurse'].isEnabled()


def test_reconnect_preserves_role_and_drains_before_restart(shell, monkeypatch):
    calls = []
    shell.role = 'doctor'
    monkeypatch.setattr(QMessageBox, 'question', lambda *a: QMessageBox.Yes)
    monkeypatch.setattr(shell, 'request_role_exit', lambda **kw: calls.append(kw))
    shell._request_emergency_reconnect()
    assert calls == [{'force': True}]
    assert shell._restart_resume_role == 'doctor'


def test_network_access_loss_does_not_clear_known_incompatibility(shell):
    shell._compatibility_error = 'Требуется обновление RemCard'
    shell._access_received(dict(state='unknown', generation=None, error='root_unavailable'))
    assert not shell.welcome.role_buttons['nurse'].isEnabled()


class _Lease:
    def __init__(self):
        self.release_calls = 0

    def release(self):
        self.release_calls += 1


def test_replaced_network_container_blocks_drain_until_both_owners_close(shell, monkeypatch):
    """A network→local operblock switch must retain the replaced owner as well."""
    import rem_card.app.main as main

    old_network = SimpleNamespace(data_service=SimpleNamespace(write_outcomes=lambda: []), close_ok=False)
    local_replacement = SimpleNamespace(data_service=SimpleNamespace(write_outcomes=lambda: []), close_ok=True)
    calls = []

    def close_owner(window, _logger):
        container = window.iter_runtime_containers()[0]
        calls.append(container)
        return container.close_ok

    monkeypatch.setattr(main, '_shutdown_window_resources', close_owner)
    monkeypatch.setattr(shell, '_async', lambda fn, done, failed=None: done(fn()))
    shell.container = local_replacement
    shell._owned_containers = [old_network, local_replacement]
    shell.lease = _Lease()
    monkeypatch.setattr(shell, 'refresh_access', lambda: None)
    shell._shutdown = SessionShutdown(shell._owned_containers, session_id='test', role='operblock_planned')

    first = shell._shutdown.run()
    assert not first['ok']
    shell._drained(first)
    assert shell.lease.release_calls == 0
    assert shell._owned_containers == [old_network, local_replacement]
    assert calls == [old_network, local_replacement]

    old_network.close_ok = True
    second = shell._shutdown.run()
    assert second['ok']
    shell._drained(second)
    assert calls == [old_network, local_replacement, old_network]
    assert shell.lease is None
    assert shell._owned_containers == []


def test_runtime_outage_suppresses_exit_update_check(shell, tmp_path, monkeypatch):
    async_calls = []

    class _CloseEvent:
        def __init__(self):
            self.accepted = False
            self.ignored = False

        def accept(self):
            self.accepted = True

        def ignore(self):
            self.ignored = True

    shell.root = str(tmp_path)
    shell._suppress_exit_update = True
    monkeypatch.setattr(shell, '_async', lambda *args: async_calls.append(args))
    event = _CloseEvent()

    shell.closeEvent(event)

    assert async_calls == []
    assert event.accepted
    assert not event.ignored


@pytest.mark.parametrize('database_busy', [False, True])
def test_close_button_after_outage_releases_resources_with_unknown_receipt(shell, monkeypatch, database_busy):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtTest import QTest
    from rem_card.ui.shared.unified_chrome import _WindowButton

    closed, quit_calls, scheduled = [], [], []
    database_ready = not database_busy
    data = SimpleNamespace(
        _unknown_active_write=True,
        shutdown=lambda *, application_exit=False: application_exit,
        write_outcomes=lambda: [{"state": "unknown"}],
    )
    container = SimpleNamespace(data_service=data, db_manager=SimpleNamespace(
        close=lambda: closed.append("db") or database_ready))
    shell.container = container
    lease = shell.lease = _Lease()
    shell._shutdown = SessionShutdown([container])
    shell._leaving = shell._busy = True
    shell._central_unavailable = shell._suppress_exit_update = True
    shell.stack.setCurrentWidget(shell.welcome)
    monkeypatch.setattr(shell, '_async', lambda fn, done, failed=None: done(fn()))
    monkeypatch.setattr(QTimer, 'singleShot', lambda delay, callback: scheduled.append(callback))
    monkeypatch.setattr(QApplication, 'quit', lambda: quit_calls.append(True))
    shell.show()

    shell._retry_drain()
    assert not closed and lease.release_calls == 0
    assert shell._leaving and shell.isVisible()
    close_button = next(b for b in shell.entry_chrome.title_bar.findChildren(_WindowButton) if b.kind == 'close')
    QTest.mouseClick(close_button, Qt.LeftButton)
    assert shell._pending_exit
    scheduled.pop(0)()

    if database_busy:
        assert closed == ['db'] and lease.release_calls == 0
        assert not quit_calls and shell.container is container
        database_ready = True
        scheduled.pop(0)()
    assert closed == ['db'] * (2 if database_busy else 1) and lease.release_calls == 1
    assert quit_calls == [True] and not shell.isVisible()
    assert shell.container is None and not shell._leaving
    assert data._unknown_active_write and data.write_outcomes() == [{"state": "unknown"}]


def test_unavailable_database_skips_network_update_lookup_on_close(shell, tmp_path, monkeypatch):
    from PySide6.QtGui import QCloseEvent
    shell.root = str(tmp_path)
    shell._central_unavailable = True
    monkeypatch.setattr(shell, '_async', lambda *args: pytest.fail('network lookup during offline exit'))
    event = QCloseEvent()
    shell.closeEvent(event)
    assert event.isAccepted()


@pytest.mark.parametrize('role', ['doctor', 'nurse', 'operblock_emergency', 'operblock_planned'])
def test_maintenance_acknowledgment_keeps_countdown_and_about_button(shell, monkeypatch, role):
    from PySide6.QtWidgets import QPushButton
    shell.role = role
    shell.container = object()
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    shell._access_received(state('draining', 1, 'work'))
    deadline = shell._maintenance_deadline
    dialog = shell._maintenance_warning
    assert dialog is not None
    button = next(b for b in dialog.findChildren(QPushButton) if b.text() == 'ОК')
    button.click()
    assert shell._maintenance_warning is None
    assert shell._maintenance_deadline == deadline and not calls
    assert shell.welcome.about_button.text() == ''
    assert shell.welcome.about_button.accessibleName() == 'О программе'
    shell._access_received(state('draining', 1, 'work'))
    assert shell._maintenance_warning is None
    shell._maintenance_deadline = time.monotonic() - 1
    shell._tick_maintenance()
    assert calls == [True]


def test_local_administrator_is_not_evicted_but_unknown_access_still_closes(shell, monkeypatch):
    shell._local_administrator = True
    shell.container = object()
    shell._access_received(state('draining', 1, 'work'))
    assert shell._maintenance_warning is None
    assert shell._maintenance_deadline is None
    assert all(b.isEnabled() for b in shell.welcome.role_buttons.values())
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    shell._access_received(state('unknown', 2))
    assert calls == [True]


def test_maintenance_is_embedded_in_control_center(shell, monkeypatch):
    from PySide6.QtWidgets import QWidget, QStackedWidget, QVBoxLayout
    from rem_card.ui.admin_view.admin_main_widget import AdminMainWidget
    class Center(QWidget):
        _show_maintenance_page = AdminMainWidget._show_maintenance_page
        go_back = AdminMainWidget.go_back
        def __init__(self):
            super().__init__()
            self.stack = QStackedWidget(self)
            QVBoxLayout(self).addWidget(self.stack)
            self.menu_widget = QWidget()
            self.stack.addWidget(self.menu_widget)
            self.settings_content_stack = QStackedWidget(self.menu_widget)
            QVBoxLayout(self.menu_widget).addWidget(self.settings_content_stack)
            category = QWidget()
            self.settings_content_stack.addWidget(category)
            self.settings_categories = [dict(key='maintenance', page=category)]
        def _prepare_settings_surface(self, page):
            pass
        def _select_settings_category(self, index):
            self.settings_content_stack.setCurrentWidget(self.settings_categories[index]['page'])
    center = Center()
    shell.stack.addWidget(center)
    shell.stack.setCurrentWidget(center)
    monkeypatch.setattr(shell, 'refresh_access', lambda: None)
    shell._maintenance_state = state('open', 0)
    shell.open_maintenance(center)
    assert shell.stack.currentWidget() is center
    assert center.stack.currentWidget() is center.menu_widget
    assert center.settings_content_stack.currentWidget() is shell._control_page
    assert not shell._control_page.isWindow()
    assert shell._control_page.property('settingsEmbedded')
    assert not shell._maintenance_button.isEnabled()
    assert center.go_back()
    assert center.settings_content_stack.currentWidget() is center.settings_categories[0]['page']
    shell.open_maintenance(center)
    shell._control_page.btn_back.click()
    assert center.settings_content_stack.currentWidget() is center.settings_categories[0]['page']


def test_local_role_reentry_never_acquires_central_lease(shell, monkeypatch, tmp_path):
    shell.root = str(tmp_path)
    shell._requires_fresh_runtime = True
    shell._local_runtime_roles = frozenset({'doctor', 'nurse'})
    calls = []
    monkeypatch.setattr(shell, '_admission_failed', lambda exc: calls.append(shell.role))
    monkeypatch.setattr(shell, '_async', lambda *a: pytest.fail('central access in pinned process'))
    monkeypatch.setattr(shell, '_restart_for_storage_boundary', lambda: pytest.fail('unnecessary restart'))
    shell.enter_role('nurse')
    assert calls == ['nurse']


def test_role_exit_confirmation_is_single_and_nonblocking(shell, monkeypatch):
    shell.container = object()
    shell.request_role_exit()
    dialog = shell._role_exit_dialog
    shell.request_role_exit()
    assert shell._role_exit_dialog is dialog
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    dialog.done(QMessageBox.Yes)
    assert calls == [True]
    assert shell._role_exit_dialog is None


def test_stale_role_exit_confirmation_cannot_close_new_session(shell, monkeypatch):
    shell.container = object()
    shell.session_id = 'old'
    shell.request_role_exit()
    dialog = shell._role_exit_dialog
    shell.session_id = 'new'
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append(force))
    dialog.done(QMessageBox.Yes)
    assert calls == []


def test_emergency_restart_is_requested_before_drain(shell, monkeypatch):
    shell.role = 'nurse'
    calls = []
    monkeypatch.setattr(shell, 'request_role_exit', lambda force=False: calls.append((force, shell._restart, shell._pending_exit)))
    shell._restart_emergency_to_network()
    assert calls == [(True, True, True)]
    assert shell._restart_resume_role == 'nurse'


def test_local_emergency_button_requests_reconnect(shell, monkeypatch):
    shell._local_only = True
    calls = []
    monkeypatch.setattr(shell, '_request_emergency_reconnect', lambda: calls.append('reconnect'))
    shell.request_emergency_mode_action()
    assert calls == ['reconnect']


def test_failed_local_writes_remain_visible_on_chooser(shell, monkeypatch):
    shell._local_only = True
    shell._leaving = True
    data = SimpleNamespace(write_outcomes=lambda: [{'state': 'failed'}])
    shell._shutdown = SimpleNamespace(containers=[SimpleNamespace(data_service=data)])
    monkeypatch.setattr(shell, '_role_threads_running', lambda: False)
    shell._drained({'ok': True})
    assert 'Не выполнено сохранений: 1' in shell.welcome._access_message
    assert 'сессия сохранена' not in shell.welcome._access_message


class _ExitGuard:
    def __init__(self):
        self.arms = []
        self.armed = False
        self.forced = 0
        self.disarmed = 0

    def arm(self, stage):
        self.arms.append(stage)
        self.armed = True

    def set_stage(self, stage):
        self.stage = stage

    def force(self):
        self.forced += 1

    def disarm(self):
        self.disarmed += 1
        self.armed = False


def _wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        # Отдаём GIL фоновому потоку, пока идёт сверка с ограничением по времени.
        time.sleep(0.01)
    assert predicate()


@pytest.mark.parametrize("role", ["doctor", "nurse"])
def test_shell_releases_completed_workers_and_their_arguments(shell, role):
    import gc
    import weakref

    shell.role = role
    results = []
    refs = []

    class Payload:
        pass

    def launch(fail):
        payload = Payload()
        refs.append(weakref.ref(payload))

        def load():
            if fail:
                raise RuntimeError("synthetic")
            return type(payload).__name__

        shell._async(load, results.append, lambda exc: results.append(type(exc).__name__))

    for fail in (True, False):
        launch(fail)
    refs.extend(weakref.ref(worker) for worker in shell._workers)
    _wait_for(lambda: not shell._workers and len(results) == 2)
    QApplication.processEvents()
    gc.collect()
    assert sorted(results) == ["Payload", "RuntimeError"]
    assert all(ref() is None for ref in refs)


def test_network_unlock_error_finishes_exit_instead_of_trapping_close(shell, monkeypatch):
    import threading
    from PySide6.QtCore import QThread
    callbacks, release_threads = [], []
    main_thread = threading.get_ident()
    guard = shell._exit_guard = _ExitGuard()
    shell._leaving = shell._busy = True
    shell.container = object()
    shell._shutdown = SimpleNamespace(containers=[])
    shell._restart = shell._update_requested = True

    def release():
        release_threads.append(threading.get_ident())
        error = OSError('synthetic network unlock failure')
        error.winerror = 59
        raise error

    shell.lease = SimpleNamespace(release=release)
    monkeypatch.setattr(shell, 'close', lambda: callbacks.append(QThread.currentThread()))
    shell._drained({'ok': True})
    _wait_for(lambda: not shell._workers)
    assert release_threads and release_threads[0] != main_thread
    assert callbacks == [QApplication.instance().thread()]
    assert shell.lease is None and shell.container is None
    assert not shell._busy and not shell._leaving
    assert shell._pending_exit and shell._suppress_exit_update
    assert not shell._restart and not shell._update_requested
    assert guard.arms == ['shutdown']
    monkeypatch.setattr(shell, '_async', lambda *a: pytest.fail('reused uncertain session'))
    shell.enter_role('doctor')


def test_hung_release_keeps_hidden_event_loop_and_exit_guard_active(shell, monkeypatch):
    import threading
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from rem_card.ui.shared.unified_chrome import _WindowButton
    entered, unblock = threading.Event(), threading.Event()
    calls, heartbeats = [], []
    guard = shell._exit_guard = _ExitGuard()
    shell._leaving = shell._busy = True
    shell.container = object()
    shell._shutdown = SimpleNamespace(containers=[])

    def release():
        calls.append('release')
        entered.set()
        unblock.wait(3)

    shell.lease = SimpleNamespace(release=release)
    monkeypatch.setattr(shell, 'close', lambda: None)
    monkeypatch.setattr(QMessageBox, 'question', lambda *a: QMessageBox.Yes)
    shell.show()
    try:
        shell._drained({'ok': True})
        _wait_for(entered.is_set)
        shell._drained({'ok': True})
        QTimer.singleShot(0, lambda: heartbeats.append(True))
        _wait_for(lambda: bool(heartbeats))
        button = next(b for b in shell.entry_chrome.title_bar.findChildren(_WindowButton) if b.kind == 'close')
        QTest.mouseClick(button, Qt.LeftButton)
        assert shell._pending_exit and guard.arms == ['shutdown']
        assert not shell.isVisible() and shell.lease is not None
        assert guard.armed and calls == ['release']
        heartbeats.clear()
        QTimer.singleShot(0, lambda: heartbeats.append(True))
        _wait_for(lambda: bool(heartbeats))
    finally:
        unblock.set()
        _wait_for(lambda: not shell._workers)


def test_native_second_close_leaves_the_original_deadline_for_the_next_process(shell, monkeypatch):
    guard = shell._exit_guard = _ExitGuard()
    shell._begin_application_exit()
    started = shell._exit_started
    prompts, ignored = [], []
    monkeypatch.setattr(QMessageBox, 'question', lambda *a: prompts.append(a) or QMessageBox.No)
    event = SimpleNamespace(spontaneous=lambda: True, ignore=lambda: ignored.append(True))
    shell.closeEvent(event)
    assert not prompts and ignored and not guard.forced
    assert shell._is_closing
    assert shell._exit_started == started and guard.arms == ['shutdown']


def test_cancelled_close_can_resume_normal_single_instance_activation(shell):
    guard = shell._exit_guard = _ExitGuard()
    shell._begin_application_exit()
    assert shell._is_closing
    shell._cancel_exit_deadline()
    shell._pending_exit = False
    assert not shell._is_closing
    assert not guard.armed


def test_busy_journal_rechecks_interrupted_command_without_new_login(shell, tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from PySide6.QtWidgets import QPushButton
    from test_clinical_recovery_queue import _interrupted_balances
    from test_clinical_write_journal import _isolated_shared_db

    def button(text):
        return next((b for b in shell.findChildren(QPushButton) if b.isVisible() and b.text() == text), None)

    with _isolated_shared_db(tmp_path, monkeypatch, role="nurse") as (db, data):
        coordinator, (pending_id,) = _interrupted_balances(db, data, tmp_path, [8])
        journal = coordinator.journal
        shell.container = SimpleNamespace(data_service=data)
        shell.role, shell.session_id = "nurse", "session"
        with closing(sqlite3.connect(journal.path, isolation_level=None)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            data.configure_clinical_writes(SimpleNamespace(fluid_service=db), "nurse", journal_path=journal.path)
            shell._recover_interrupted_writes()
            _wait_for(lambda: button("Повторить проверку"))
            lock.rollback()
        button("Повторить проверку").click()
        _wait_for(lambda: button("Повторить запись"))
        row, = journal.read()
        assert row["operation_id"] == pending_id and row["state"] == "failed" and row["retryable"]
        with closing(sqlite3.connect(db.db_path)) as central:
            assert central.execute("SELECT COUNT(*) FROM runtime_write_receipts").fetchone() == (0,)
        button("Повторить запись").window().reject()


@pytest.mark.parametrize("role", ["nurse", "doctor", "doctor_archive"])
@pytest.mark.parametrize("busy", [False, True])
def test_forced_card_refresh_notifies_live_monitor_once(shell, monkeypatch, role, busy):
    from unittest.mock import Mock
    from rem_card.ui.doctor_view import doctor_main_widget
    from rem_card.ui.doctor_view.card_features import navigation, snapshot_hydration
    from rem_card.ui.nurse_view import nurse_main_widget

    nurse = role == "nurse"
    module = nurse_main_widget if nurse else snapshot_hydration
    cls = module.NurseMainWidget if nurse else module.DoctorSnapshotHydrationMixin
    worker = Mock()
    monkeypatch.setattr(module, "AsyncCallThread", lambda *args: worker)
    monkeypatch.setattr(module, "show_app_loading", lambda *args, **kwargs: None)
    monkeypatch.setattr(doctor_main_widget, "_app_is_closing", lambda: False)
    data = Mock()
    card = SimpleNamespace(
        _get_data_service=lambda: None if role == "doctor_archive" else data,
        _is_closing=False, _current_date=None, admission_id=21,
        _snapshot_worker=object() if busy else None, _snapshot_request_id=0, _patient_open_generation=1,
        _should_ensure_initial_status_for_date=lambda date: False, _current_snapshot_context_key=lambda **kw: (),
        _build_card_snapshot_job=Mock(), _apply_card_snapshot=Mock(), _on_card_snapshot_failed=Mock(),
        _on_card_snapshot_finished=Mock(), _update_balance_calculations=Mock(), _ensure_orders_widget=lambda: None,
        layout_manager=SimpleNamespace(current_admission_id=21, selection_stack=SimpleNamespace(currentIndex=lambda: 0)),
    )
    card._request_card_snapshot = cls._request_card_snapshot.__get__(card)
    if nurse:
        card.force_refresh_everywhere = cls.force_refresh_everywhere.__get__(card)
        cls.auto_refresh(card, force=True)
    else:
        card.force_refresh_everywhere = navigation.DoctorNavigationMixin.force_refresh_everywhere.__get__(card)
        main = SimpleNamespace(_is_closing=False, remcard_widget=card, _get_data_service=lambda: data)
        doctor_main_widget.DoctorMainWidget.auto_refresh(main, force=True)
    if busy:
        worker.start.assert_not_called()
        card._snapshot_worker = None
        cls._request_pending_card_snapshot(card)
    worker.start.assert_called_once()
    data.request_immediate_refresh.assert_called_once()
    assert data.request_immediate_refresh.call_args.kwargs["force_emit"]


def test_recovered_nurse_conflict_requests_one_full_monitor_refresh(shell, monkeypatch):
    from rem_card.ui.shared import clinical_recovery_dialogs
    events = []
    monkeypatch.setattr(clinical_recovery_dialogs, "safe_write_metric",
                        lambda name, value, **fields: events.append(fields))
    from PySide6.QtWidgets import QLabel, QPushButton
    from rem_card.services.remcard_facade import RemCardService
    from rem_card.services.sync_coordinator import SyncCoordinator
    from rem_card.ui.nurse_view.nurse_main_widget import NurseMainWidget
    from rem_card.ui.shared.custom_message_box import CustomMessageBox

    notifications, discarded, cleared, beds = [], [], [], []
    data = SimpleNamespace(
        recover_clinical_writes=lambda on_success, on_error: on_success([{
            "state": "conflict", "operation_id": "test", "label": "Назначения и отметки",
            "admission_id": 21, "patient_label": "История №TEST", "accepted_at": time.time(),
        }]),
        request_immediate_refresh=lambda **kw: notifications.append(kw),
        discard_recovered_clinical_write=lambda op: discarded.append(op) or True,
    )
    facade = SimpleNamespace(
        data_service=data, orders_dao=SimpleNamespace(db=SimpleNamespace(
            prefer_fresh_clinical_reads=lambda: cleared.append("fresh"))),
        _vitals=SimpleNamespace(invalidate_cache=lambda: cleared.append("vitals")),
        read_coordinator=SimpleNamespace(**{
            f"invalidate_{section}_for_admission": lambda aid, reason, key=section: cleared.append((key, aid))
            for section in ("patient_vitals", "patient_card", "orders")}),
    )
    facade.prepare_clinical_conflict_refresh = RemCardService.prepare_clinical_conflict_refresh.__get__(facade)
    nurse = SimpleNamespace(_get_data_service=lambda: data, _update_balance_calculations=lambda: None,
                            layout_manager=SimpleNamespace(beds_selection_widget=SimpleNamespace(
                                refresh=lambda: beds.append(True))))
    nurse.auto_refresh = NurseMainWidget.auto_refresh.__get__(nurse)
    nurse.force_refresh_everywhere = NurseMainWidget.force_refresh_everywhere.__get__(nurse)
    shell.container = SimpleNamespace(data_service=data, runtime_mode="network", remcard_service=facade)
    shell.role, shell.session_id = "nurse", "session"
    shell.role_window = SimpleNamespace(nurse_main=nurse)
    shell._recover_interrupted_writes()
    QApplication.instance().processEvents()
    dialog = next(w for w in QApplication.topLevelWidgets() if isinstance(w, CustomMessageBox) and w.isVisible())
    text = " ".join(label.text() for label in dialog.findChildren(QLabel))
    dialog.findChild(QPushButton, "DialogOkBtn").click()
    _wait_for(lambda: len(events) == 3)
    assert [event["phase"] for event in events] == ["shown", "refresh_requested", "removed"]
    assert len({event["operation_id"] for event in events}) == 1
    assert "test" not in repr(events) and "История" not in repr(events)
    assert discarded == ["test"] and beds == [True]
    assert cleared == ["fresh", "vitals", ("patient_vitals", 21), ("patient_card", 21), ("orders", 21)]
    assert len(notifications) == 1
    notice = notifications[0]
    payload = SyncCoordinator.classify({"forced": notice["force_emit"], "force_sources": [notice["source"]]})
    assert payload["sync_actions"]["full_refresh_required"]
    assert "предыдущего сеанса" in text and "История №TEST" in text and "повторно" in text


def test_recovered_clinical_conflict_refreshes_central_data_without_retrying(shell):
    from PySide6.QtWidgets import QPushButton
    from rem_card.ui.shared.custom_message_box import CustomMessageBox

    app = QApplication.instance()
    calls = []
    service = SimpleNamespace(
        recover_clinical_writes=lambda on_success, on_error: on_success([{
            "state": "conflict", "operation_id": "operation", "label": "Баланс жидкости",
            "admission_id": 21, "accepted_at": time.time(),
        }]),
        discard_recovered_clinical_write=lambda operation: calls.append(("discard", operation)) or True,
        retry_recovered_clinical_write=lambda *args: pytest.fail("a conflict was retried"),
    )
    shell.container = SimpleNamespace(
        data_service=service, runtime_mode="network",
        remcard_service=SimpleNamespace(prepare_clinical_conflict_refresh=lambda patient, *, notify_monitor:
                                        calls.append(("central", patient, notify_monitor))),
    )
    shell.role, shell.session_id = "nurse", "session"
    shell.role_window = SimpleNamespace(nurse_main=SimpleNamespace(auto_refresh=lambda *, force: calls.append(("refresh", force))))

    shell._recover_interrupted_writes()
    app.processEvents()
    dialog = next(window for window in app.topLevelWidgets() if isinstance(window, CustomMessageBox) and window.isVisible())
    actions = [button for button in dialog.findChildren(QPushButton) if button.objectName() == "DialogOkBtn"]
    assert [button.text() for button in actions] == ["Обновить"]
    actions[0].click()
    _wait_for(lambda: len(calls) == 3)
    assert calls == [("central", 21, False), ("refresh", True), ("discard", "operation")]


def test_recovered_clinical_results_do_not_open_in_a_replaced_or_closed_session(shell, monkeypatch):
    from rem_card.ui.shared import clinical_recovery_dialogs

    received = []
    service = SimpleNamespace(
        recover_clinical_writes=lambda on_success, on_error: received.append(on_success),
    )
    shell.container = SimpleNamespace(data_service=service)
    shell.session_id = "previous"
    monkeypatch.setattr(clinical_recovery_dialogs, "show_recovered_writes",
                        lambda *args: pytest.fail("a stale recovery dialog was shown"))
    shell._recover_interrupted_writes()
    shell.session_id = "current"
    received[0]([{"state": "unknown"}])

    shell._recover_interrupted_writes()
    shell._begin_application_exit()
    received[1]([{"state": "unknown"}])


@pytest.mark.parametrize("action", ["Повторить запись", "Отменить действие"])
def test_recovered_confirmed_failure_offers_explicit_retry_or_cancel(shell, action):
    from PySide6.QtWidgets import QPushButton
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    calls = []

    def retry(operation_id, *, on_success, on_error):
        calls.append(("retry", operation_id))
        on_success(None)

    service = SimpleNamespace(
        retry_recovered_clinical_write=retry,
        discard_recovered_clinical_write=lambda operation: calls.append(("discard", operation)) or True,
    )
    show_recovered_writes(shell, service, [{
        "state": "failed", "operation_id": "operation", "retryable": True, "admission_id": 21,
    }], lambda: True, lambda patient: calls.append(("refresh", patient)))
    dialog = shell.findChild(CustomMessageBox)
    actions = [button for button in dialog.findChildren(QPushButton) if button.objectName() == "DialogOkBtn"]
    assert [button.text() for button in actions] == ["Повторить запись", "Отменить действие"]
    assert calls == []
    next(button for button in actions if button.text() == action).click()
    expected = [("retry", "operation"), ("refresh", 21)] if action == "Повторить запись" else [("discard", "operation")]
    _wait_for(lambda: bool(calls))
    assert calls == expected


def test_recovery_of_abandoned_order_followup_does_not_offer_retry(shell):
    from PySide6.QtWidgets import QPushButton
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes

    discarded = []
    service = SimpleNamespace(discard_recovered_clinical_write=lambda operation: discarded.append(operation) or True)
    show_recovered_writes(shell, service, [{
        "state": "dependency_abandoned", "operation_id": "followup",
    }], lambda: True, lambda _: None)
    dialog = shell.findChild(CustomMessageBox)
    buttons = [button for button in dialog.findChildren(QPushButton) if button.objectName() == "DialogOkBtn"]
    assert [button.text() for button in buttons] == ["Понятно", "Отменить действие"]
    buttons[1].click()
    _wait_for(lambda: bool(discarded))
    assert discarded == ["followup"]


def test_cancel_entry_unlock_error_also_finishes_exit(shell, monkeypatch):
    import threading
    shell._entry_cancel = threading.Event()
    shell._busy = True
    shell._exit_guard = _ExitGuard()
    closed = []

    def release():
        raise OSError('synthetic release failure during entry cancellation')

    shell.lease = SimpleNamespace(release=release)
    monkeypatch.setattr(shell, 'close', lambda: closed.append(True))
    shell._finish_cancelled_entry()
    _wait_for(lambda: not shell._workers and bool(closed))
    assert shell.lease is None and shell._entry_cancel is None and not shell._busy
    assert shell._pending_exit


def test_exclusive_unlock_error_prevents_restart_and_finishes_exit(shell, monkeypatch):
    closed = []
    shell._exit_guard = _ExitGuard()
    shell._restart = True

    def release():
        raise OSError('synthetic exclusive unlock failure')

    shell.exclusive = SimpleNamespace(release=release)
    monkeypatch.setattr(shell, 'close', lambda: closed.append(True))
    shell._release_exclusive_for_exit()
    _wait_for(lambda: not shell._workers)
    assert closed == [True] and shell.exclusive is None
    assert shell._pending_exit and not shell._restart


def test_drain_exception_retains_resources_and_allows_retry(shell, monkeypatch):
    from PySide6.QtCore import QTimer
    calls, scheduled = [], []
    shell.container = object()
    shell.lease = _Lease()
    shell._shutdown = SimpleNamespace(run=lambda **kw: None)
    monkeypatch.setattr(shell, '_async', lambda *args: calls.append(args))
    monkeypatch.setattr(QTimer, 'singleShot', lambda ms, fn: scheduled.append(fn))
    shell._start_drain()
    shell._start_drain()
    assert len(calls) == 1
    calls[0][2](RuntimeError('synthetic drain failure'))
    assert shell.container is not None and shell.lease.release_calls == 0
    scheduled.pop()()
    assert len(calls) == 2


def test_update_question_suspends_exit_deadline_and_rearms_after_answer(shell, monkeypatch):
    from rem_card.ui.shared.update_dialogs import UpdatePromptDialog
    guard = shell._exit_guard = _ExitGuard()
    shell._begin_application_exit()
    observed = []
    monkeypatch.setattr(shell, '_update_found', lambda candidate: None)
    monkeypatch.setattr(shell, 'close', lambda: None)

    def answer(*args):
        observed.append((guard.disarmed, shell._exit_started))
        return False

    monkeypatch.setattr(UpdatePromptDialog, 'ask', answer)
    shell._exit_update_found(SimpleNamespace(version='test'))
    assert observed == [(1, None)] and guard.arms == ['shutdown', 'shutdown']
    assert not shell._update_requested


def test_update_launch_is_async_responsive_and_not_duplicated(shell, monkeypatch):
    from rem_card.app import update_launcher
    from PySide6.QtCore import QTimer
    started, release = threading.Event(), threading.Event()
    gui_thread = threading.get_ident()
    launches, closed, ticks = [], [], []

    def launch(candidate, **kwargs):
        launches.append((candidate, kwargs, threading.get_ident()))
        started.set()
        assert release.wait(2)
        return True

    shell._candidate = SimpleNamespace(version='5.1.11')
    shell._update_requested = True
    shell._exit_guard = _ExitGuard()
    shell._exit_guard.handoff_breakaway = True
    monkeypatch.setattr(update_launcher, 'launch_unified_update', launch)
    monkeypatch.setattr(shell, 'close', lambda: closed.append(True))
    event = SimpleNamespace(ignore=lambda: None, spontaneous=lambda: False)
    try:
        shell.closeEvent(event)
        assert started.wait(1)
        assert shell._update_launch_in_flight
        assert shell._update_launch_dialog.isVisible()
        shell.closeEvent(event)
        assert len(launches) == 1 and launches[0][2] != gui_thread
        assert launches[0][1] == {'wait_for_parent': True, 'wait_for_window': True, 'breakaway': True}
        QTimer.singleShot(0, lambda: ticks.append(True))
        _wait_for(lambda: bool(ticks))
        assert not closed
    finally:
        release.set()
        _wait_for(lambda: not shell._workers)
        shell._hide_update_launch_dialog()
    assert closed == [True] and shell._update_launch_ready


@pytest.mark.parametrize('raises', [False, True])
def test_update_launch_failure_restores_application(shell, monkeypatch, raises):
    from rem_card.app import update_launcher
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    warnings = []

    def launch(*args, **kwargs):
        if raises:
            raise OSError('synthetic launch failure')
        return False

    shell._candidate = SimpleNamespace(version='5.1.11')
    shell._update_requested = True
    monkeypatch.setattr(update_launcher, 'launch_unified_update', launch)
    monkeypatch.setattr(shell, 'show_roles', lambda: None)
    monkeypatch.setattr(CustomMessageBox, 'exec', lambda dialog: warnings.append(dialog.parent()))
    shell._start_update_launch()
    _wait_for(lambda: not shell._workers)
    assert shell.isVisible() and shell.stack.isEnabled()
    assert not shell._pending_exit and not shell._update_requested
    assert not shell._update_launch_in_flight and not shell._update_launch_ready
    assert shell._update_launch_dialog is None and warnings == [shell]


def test_unified_doctor_outage_does_not_wait_for_monitor_in_gui(monkeypatch):
    from rem_card.ui.main_window import MainWindow
    from rem_card.ui.shared.custom_message_box import CustomMessageBox
    events = []
    dialog_entered = threading.Event()
    release_dialog = threading.Event()
    data = SimpleNamespace(
        quiesce_runtime_outage_background_work=lambda payload: events.append(('quiesced', payload)),
        prepare_runtime_outage_shutdown=lambda **kw: pytest.fail('blocking GUI shutdown'),
    )
    window = SimpleNamespace(
        _runtime_outage_handling=False, _is_closing=False, container=SimpleNamespace(data_service=data),
        doctor_main=SimpleNamespace(stop_auto_refresh=lambda: events.append(('role_stopped', None))),
        stack=SimpleNamespace(setEnabled=lambda enabled: None),
        window=lambda: SimpleNamespace(unified_controller=object()), close=lambda: events.append(('closed', None)))

    def unanswered_warning(*_args):
        dialog_entered.set()
        release_dialog.wait(1.0)

    monkeypatch.setattr(CustomMessageBox, 'warning', unanswered_warning)
    handler = threading.Thread(
        target=MainWindow._handle_runtime_network_outage,
        args=(window, {'role': 'doctor'}),
        daemon=True,
    )
    handler.start()
    assert dialog_entered.wait(0.5)
    assert events == [
        ('quiesced', {'role': 'doctor'}),
        ('role_stopped', None),
    ]
    release_dialog.set()
    handler.join(1.0)
    assert not handler.is_alive()
    assert events == [
        ('quiesced', {'role': 'doctor'}),
        ('role_stopped', None),
        ('closed', None),
    ]


def test_control_directory_probe_is_off_gui_and_existing_watch_is_reused(shell, monkeypatch, tmp_path):
    owner = threading.get_ident()
    probes = []
    calls = []

    class Control:
        def __str__(self):
            return str(tmp_path)

        def is_dir(self):
            probes.append(threading.get_ident())
            return True

    shell.store = SimpleNamespace(control_dir=Control(), read=lambda: state("open", 1))
    monkeypatch.setattr(shell, "_async", lambda *args: calls.append(args))
    shell._access_received(state("open", 0))
    assert not probes
    with ThreadPoolExecutor(1) as pool:
        for _ in range(2):
            shell.refresh_access()
            fn, done, _ = calls.pop()
            done(pool.submit(fn).result(timeout=2))
    assert len(probes) == 1 and owner not in probes
    assert str(tmp_path) in shell._watcher.directories()


def test_stale_access_callback_cannot_register_previous_database(shell, monkeypatch, tmp_path):
    calls = []
    shell.store = SimpleNamespace(control_dir=tmp_path, read=lambda: state("open", 22))
    monkeypatch.setattr(shell, "_async", lambda *args: calls.append(args))
    shell.refresh_access()
    fn, done, failed = calls.pop()
    result = fn()
    shell.store = SimpleNamespace(control_dir=tmp_path / "other")
    done(result)
    failed(OSError())
    assert str(tmp_path) not in shell._watcher.directories()
    assert shell._last_generation != 22
    assert not shell._central_unavailable
