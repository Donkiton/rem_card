"""One application window. Each role owns a fresh, fully drained runtime."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import time
import threading
import uuid

from PySide6.QtCore import QSettings, Qt, QTimer, QFileSystemWatcher, QThread, QObject
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMainWindow, QStackedWidget, QWidget, QPushButton, QMessageBox, QDialog

from rem_card.app import startup_diagnostics
from rem_card.app.exit_watchdog import record_exit_stage
from rem_card.app.network_log_scheduler import NetworkLogScheduler
from rem_card.app.version import APP_DISPLAY_TITLE, APP_VERSION
from rem_card.app.unified_runtime import CentralUnavailable, CompatibilityError, check_client_compatibility, lifecycle_event, SessionShutdown
from rem_card.ui.shared.async_call import AsyncCallThread, connect_worker_finished
from rem_card.ui.shared.unified_entry_pages import WelcomePage, StartupPage


_ANNOUNCEMENT_READ_TIMEOUT_MS = 900


class UnifiedWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        QApplication.instance().setProperty("unified_entry", True)
        self.unified_controller = self
        self.setWindowTitle(APP_DISPLAY_TITLE)
        self.setMinimumSize(1200, 880)
        self.settings = QSettings("MyHospital", "RemCardUnified")
        self.stack = QStackedWidget()
        from rem_card.ui.shared.unified_chrome import EntryChrome
        self.entry_chrome = EntryChrome(self, self.stack)
        self.setCentralWidget(self.entry_chrome)
        from rem_card.ui.shared.window_transition import WindowTransition
        self._transition = WindowTransition(self)
        self.loading = StartupPage()
        self.welcome = WelcomePage()
        self.welcome.theme_changed.connect(self.entry_chrome.set_theme)
        self.welcome.theme_changed.connect(self.loading.set_theme)
        self.entry_chrome.set_theme(self.welcome.theme_switch.mode)
        self.loading.set_theme(self.welcome.theme_switch.mode)
        self.stack.addWidget(self.loading)
        self.stack.addWidget(self.welcome)
        self.welcome.role_selected.connect(self.enter_role)
        self.welcome.cancel_entry_requested.connect(self.cancel_role_entry)
        self.welcome.settings_requested.connect(self.open_settings)
        self.welcome.about_requested.connect(self.about)
        self.welcome.update_requested.connect(self.update_application)
        self.root = ""
        self.store = None
        self.lease = None
        self.exclusive = None
        self.role_window = None
        self.container = None
        self.role = ""
        self.session_id = ""
        self._busy = False
        self._entry_cancel = None
        self._entry_setup_active = False
        self._entry_started = 0.0
        self._entry_rejections = 0
        self._leaving = False
        self._shutdown = None
        self._pending_exit = False
        # The application entry point installs the process guard. Embedded/test
        # windows do not own the lifetime of the hosting Python process.
        self._exit_guard = None
        self._exit_started = None
        self._lease_release_pending = False
        self._exclusive_release_pending = False
        self._drain_in_flight = False
        self._closing = False
        self._return_to_control = False
        self._restart = False
        self._restart_resume_role = None
        self._candidate = None
        self._startup_announcement_pending = False
        self._announcement_editor_open = False
        self._update_requested = False
        self._update_launch_in_flight = False
        self._update_launch_ready = False
        self._update_launch_dialog = None
        self._exit_update_checked = False
        self._suppress_exit_update = False
        self._maintenance_mutating = False
        from rem_card.app.local_administrator import is_local_administrator
        self._local_administrator = is_local_administrator()
        self._maintenance_warning = None
        self._owned_containers = []
        self._retired_widgets = []
        self._role_threads = []
        self._workers = set()
        self._maintenance_state = {}
        self._network_logs = None
        self._last_generation = -1
        self._exclusive_pending = False
        self._compatibility_error = ""
        self._central_unavailable = False
        self._local_only = False
        self._local_operblock = False
        self._requires_fresh_runtime = False
        self._local_runtime_roles = frozenset()
        self._role_exit_dialog = None
        self._orders_exit_waiting = False
        self._leave_notice = ""
        self._maintenance_deadline = None
        self._maintenance_operation = ""
        self._last_state_request = False
        self._institution = {"full_name": "", "short_name": ""}
        self._role_environment = None
        self._control_page = None
        self._opblock_sync = None
        self._opblock_sync_close_pending = False
        self._opblock_pending_delivery = 0
        self._restore_geometry("shell")
        self.statusBar().hide()
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self.refresh_access)
        self._watcher.fileChanged.connect(self.refresh_access)
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(30000)
        self._status_timer.timeout.connect(self.refresh_access)
        self._countdown = QTimer(self)
        self._countdown.setInterval(250)
        self._countdown.timeout.connect(self._tick_maintenance)

    def _async(self, fn, done, failed=None):
        worker = AsyncCallThread(fn)
        self._workers.add(worker)
        worker.succeeded.connect(done)
        worker.failed.connect(failed or self._error)
        connect_worker_finished(worker, self._workers.discard)
        worker.start()

    @property
    def _emergency_workflow(self):
        if self._local_only:
            return None
        return getattr(self.role_window, "_emergency_workflow", None)

    def show_loading_indicator(self, *args, **kwargs):
        if self.role_window:
            return self.role_window.show_loading_indicator(*args, **kwargs)

    def hide_loading_indicator(self, *args, **kwargs):
        if self.role_window:
            return self.role_window.hide_loading_indicator(*args, **kwargs)

    def _error(self, exc, *, database_setup=False):
        self.welcome.set_preparing()
        # A rejected candidate is not the configured database. Keep the
        # configuration actions available so another folder can be selected.
        if not database_setup:
            if isinstance(exc, CentralUnavailable):
                self._central_unavailable = True
                self._compatibility_error = ""
            elif isinstance(exc, CompatibilityError):
                self._compatibility_error = str(exc)
                self._check_updates()
        self._busy = False
        if self.container is None and self.lease is None:
            self._entry_cancel = None
        self.loading.set_error(str(exc))
        local_allowed = database_setup or (self._central_unavailable and not self._compatibility_error)
        self._set_welcome_access_state(str(exc), not local_allowed)
        self.stack.setCurrentWidget(self.welcome)
        lifecycle_event("unified_operation_failed", session_id=self.session_id, role=self.role,
                        error_class=type(exc).__name__)

    def initialize(self):
        self.stack.setCurrentWidget(self.loading)
        self.loading.reset()
        from rem_card.app.runtime_paths import resolve_baza_dir, is_compiled, read_configured_baza_dir
        icon_dir = Path(__file__).resolve().parents[1] / "icon"
        icon = icon_dir / "remcardicon.ico"
        self.setWindowIcon(QIcon(str(icon)))
        self.loading.set_stage(0)
        try:
            if is_compiled() and not read_configured_baza_dir():
                self._ready_without_central()
                return
            self.root = resolve_baza_dir()
        except Exception as exc:
            self._error(exc)
            self.change_database(first_run=True)
            return
        self.loading.complete_stage(0)
        self._configure_store()
        self.loading.set_stage(1)
        self._async(lambda: check_client_compatibility(self.root, APP_VERSION), self._initial_compatible, self._initial_incompatible)

    def _ready_without_central(self):
        """Show the chooser on a clean PC before central configuration."""

        self.root = ""
        self.store = None
        self._central_unavailable = True
        for stage in range(5):
            self.loading.complete_stage(stage)
        self.stack.setCurrentWidget(self.welcome)
        startup_diagnostics.event("chooser_ready")
        self._set_welcome_access_state(
            "Основная база ещё не настроена. Выберите врача, медсестру или настройки "
            "для подключения. Оперблок доступен локально.",
            False,
        )
        self._dispatch_startup_role()

    def _set_welcome_access_state(self, message="", blocked=False):
        """Apply central access state without disabling local operblock roles."""

        self.welcome.set_access_state(message, blocked)
        if (
            self.welcome._preparing_role
            or self._busy
            or self._leaving
            or self._closing
            or self._pending_exit
            or self.container is not None
        ):
            return
        from rem_card.app.roles import ROLE_OPERBLOCK_EMERGENCY, ROLE_OPERBLOCK_PLANNED

        for role in (ROLE_OPERBLOCK_PLANNED, ROLE_OPERBLOCK_EMERGENCY):
            card = self.welcome.role_buttons.get(role)
            if card is not None:
                card.setEnabled(True)

    def _initial_incompatible(self, exc):
        self._error(exc)
        if isinstance(exc, CentralUnavailable):
            self._dispatch_startup_role()
        self._check_updates()

    def _configure_store(self):
        from rem_card.app.unified_access import MaintenanceStore

        self.store = MaintenanceStore(self.root)
        self._last_generation = -1
        self._last_state_request = False
        # Watch parent as well: state file is atomically replaced, and control may be created later.
        if self._watcher.directories():
            self._watcher.removePaths(self._watcher.directories())
        self._watcher.addPath(self.root)
        self._status_timer.start()
        self._configure_opblock_sync()
        from rem_card.services.settings.startup_cache import activate_startup_settings_cache
        from rem_card.ui.shared.workspace_background_manager import background_manager

        activate_startup_settings_cache(self.root).start_refresh()
        background_manager(self.root)

    def _configure_opblock_sync(self):
        """Attach the shell-lifetime completed-case delivery scheduler."""

        if self._closing:
            return
        try:
            from rem_card.app.operblock_offline_store import (
                get_operblock_offline_metadata_path,
                get_operblock_offline_root,
            )
            local_root = get_operblock_offline_root()
            maintenance_enabled = bool(self._local_operblock and not self._leaving)
            from rem_card.app.operblock_local_sync import completed_pending_count
            if self._opblock_sync is None and not maintenance_enabled and not completed_pending_count(local_root):
                return
            local_exists = Path(get_operblock_offline_metadata_path(local_root)).is_file()
            if not local_exists:
                local_exists = (Path(local_root) / "active" / "operblock_local.db").is_file()
            if not local_exists:
                return
            from rem_card.app.operblock_local_sync import OperBlockLocalSyncScheduler

            if self._opblock_sync is None:
                self._opblock_sync = OperBlockLocalSyncScheduler(
                    self.root,
                    parent=self,
                    local_root=local_root,
                    maintenance_enabled=maintenance_enabled,
                )
                self._opblock_sync.status_changed.connect(self._on_opblock_sync_status)
            else:
                self._opblock_sync.set_maintenance_enabled(maintenance_enabled, request=False)
                setter = getattr(self._opblock_sync, "set_central_root", None)
                if callable(setter):
                    setter(self.root)
                else:
                    self._opblock_sync.central_root = str(self.root)
            self._opblock_sync.request_sync()
        except Exception as exc:
            lifecycle_event(
                "operblock_local_sync_attach_failed",
                error_class=type(exc).__name__,
            )

    def _request_opblock_sync(self):
        scheduler = self._opblock_sync
        if scheduler is not None and not self._opblock_sync_close_pending:
            scheduler.set_maintenance_enabled(bool(self._local_operblock and not self._leaving))

    def _pause_opblock_sync_for_local_admission(self):
        """Release backup/export file handles before local recovery/bootstrap."""

        scheduler = self._opblock_sync
        if scheduler is None:
            return
        scheduler.stop()
        scheduler.deleteLater()
        self._opblock_sync = None

    def _on_opblock_sync_status(self, payload):
        if self._pending_exit:
            return
        state = str((payload or {}).get("state") or "")
        if "pending" in (payload or {}):
            self._opblock_pending_delivery = int((payload or {}).get("pending") or 0)
        elif bool((payload or {}).get("ok")) and state == "idle":
            self._opblock_pending_delivery = 0
        pending = self._opblock_pending_delivery
        if state == "sending" and pending:
            self.statusBar().show()
            self.statusBar().showMessage(
                f"Оперблок: отправка завершённых карт ({pending})…"
            )
        elif pending:
            self.statusBar().show()
            self.statusBar().showMessage(
                f"Оперблок: локально сохранено {pending}; ожидает отправки в общую базу."
            )
        elif not self._maintenance_deadline:
            # statusBar() creates a visible bar on first access. Background
            # backups with an empty queue must not change the clinical layout.
            from PySide6.QtWidgets import QStatusBar
            bar = self.findChild(QStatusBar, options=Qt.FindDirectChildrenOnly)
            if bar is not None:
                bar.clearMessage()
                bar.hide()

    def _initial_compatible(self, _):
        self._compatibility_error = ""
        self._central_unavailable = False
        self.loading.complete_stage(1)
        self.loading.set_stage(2)
        cached = self.settings.value("institution/" + self.root, {})
        if isinstance(cached, dict):
            self._set_institution(cached)
        def prepared(institution):
            self._set_institution(institution)
            self.loading.complete_stage(2)
            self.loading.set_stage(3)
            # Clinical QObject services are constructed on role admission.
            def imports():
                from rem_card.app import bootstrap  # noqa: F401
                from rem_card.ui import main_window  # noqa: F401
            self._async(imports, self._preload_entry_ui)
        from rem_card.app.unified_runtime import read_institution
        self._async(lambda: read_institution(self.root), prepared)

    def _preload_entry_ui(self, _=None):
        from rem_card.ui.shared.role_entry_preload import RoleEntryPreload
        pool = RoleEntryPreload(self)
        QApplication.instance()._role_entry_preload = pool
        roles = iter(("doctor", "nurse", "shared"))

        def next_role():
            if self._closing:
                return
            role = next(roles, None)
            if role is None:
                self._ready()
                return
            label = {"doctor": "врача", "nurse": "медсестры", "shared": "управления пациентами"}[role]
            self.loading.set_stage(3, f"Подготовка интерфейса {label}…")

            def prepare():
                if self._closing:
                    return
                try:
                    if role == "shared":
                        pool.prepare_shared()
                    else:
                        pool.prepare(role)
                except Exception as exc:
                    # The normal admitted constructor remains the fallback.
                    lifecycle_event("role_entry_preload_failed", role=role,
                                    error_class=type(exc).__name__)
                QTimer.singleShot(0, self, next_role)
            QTimer.singleShot(16, self, prepare)

        next_role()

    def _ready(self, _=None):
        self.loading.complete_stage(3)
        self.loading.set_stage(4)
        self.loading.complete_stage(4)
        from rem_card.app.unified_preflight import get_startup_request

        if not self.root or get_startup_request(self).emergency_role:
            self._show_role_chooser()
            return

        from rem_card.services.settings.startup_announcement import announcement_for_startup

        root = self.root
        self._startup_announcement_pending = True
        # A stalled share must not hold up the chooser or application exit.
        worker = AsyncCallThread(
            announcement_for_startup, root, *self._announcement_suppression(),
        )
        worker.succeeded.connect(self._finish_startup_announcement)
        worker.failed.connect(self._startup_announcement_failed)
        QTimer.singleShot(_ANNOUNCEMENT_READ_TIMEOUT_MS, self, self._finish_startup_announcement)
        worker.start()

    def _announcement_suppression_key(self):
        root = os.path.normcase(os.path.normpath(self.root))
        return "startup_announcement/" + hashlib.sha256(root.encode("utf-8")).hexdigest()

    def _announcement_suppression(self):
        value = self.settings.value(self._announcement_suppression_key(), {})
        if isinstance(value, dict):
            return value.get("revision", ""), value.get("until", "")
        return "", ""

    def _startup_announcement_failed(self, exc):
        lifecycle_event("startup_announcement_read_failed", error_class=type(exc).__name__)
        self._finish_startup_announcement()

    def _finish_startup_announcement(self, announcement=None):
        if not self._startup_announcement_pending:
            return
        self._startup_announcement_pending = False
        if self._closing or self._exit_started is not None:
            return
        if announcement is not None:
            from rem_card.services.settings.startup_announcement import suppress_announcement
            from rem_card.ui.shared.startup_announcement_dialog import StartupAnnouncementDialog

            dialog = StartupAnnouncementDialog(self, announcement, theme=self.welcome.theme_switch.mode)
            try:
                dialog.exec()
                if dialog.hide_until_next_shift:
                    revision, until = suppress_announcement(announcement)
                    self.settings.setValue(self._announcement_suppression_key(), {"revision": revision, "until": until})
                    self.settings.sync()
            finally:
                dialog.deleteLater()
        if not self._closing and self._exit_started is None:
            self._show_role_chooser()

    def _show_role_chooser(self):
        startup_diagnostics.event("chooser_ready")
        self.stack.setCurrentWidget(self.welcome)
        self.refresh_access()
        self._check_updates()
        from rem_card.app.unified_shortcuts import migrate_known_legacy_shortcuts_once
        self._async(migrate_known_legacy_shortcuts_once, lambda _: None,
                    lambda exc: lifecycle_event("unified_shortcut_migration_failed", error_class=type(exc).__name__))
        self._dispatch_startup_role()

    def _dispatch_startup_role(self):
        from rem_card.app.unified_preflight import take_emergency_role_after_chooser_ready
        emergency_role = take_emergency_role_after_chooser_ready(self)
        if emergency_role:
            QTimer.singleShot(0, lambda: self.enter_role(emergency_role))

    def _check_updates(self):
        if self._local_only or self._requires_fresh_runtime:
            return
        from rem_card.app.main import _find_startup_update_candidate
        self._async(_find_startup_update_candidate, self._update_found,
                    lambda exc: lifecycle_event("unified_update_check_failed", error_class=type(exc).__name__))

    def _update_found(self, candidate):
        self._candidate = candidate
        self.welcome.set_update_available(candidate.version if candidate else "")

    def _set_institution(self, value):
        if not isinstance(value, dict):
            return
        self._institution = {k: str(value.get(k) or "") for k in ("full_name", "short_name")}
        for page in (self.welcome, self.loading):
            page.set_institution(self._institution["full_name"], self._institution["short_name"])
        self.settings.setValue("institution/" + self.root, self._institution)

    def enter_role(self, role):
        from rem_card.app.roles import ROLE_KEYS, is_operblock_role
        if role not in (*ROLE_KEYS, "settings"):
            return
        if self._closing or self._pending_exit or self._busy or self._leaving or self.container is not None:
            self._entry_rejections += 1
            if self._entry_rejections <= 3 or self._entry_rejections % 20 == 0:
                lifecycle_event("role_entry_rejected", session_id=self.session_id, role=role,
                                reason="transition_busy", count=self._entry_rejections)
            return
        if not self.root and not is_operblock_role(role):
            self.change_database(first_run=True)
            return
        reuse_local = self._requires_fresh_runtime and role in self._local_runtime_roles
        if self._requires_fresh_runtime and not (reuse_local or is_operblock_role(role)):
            self._restart_resume_role = role if role in {"doctor", "nurse"} else None
            self._restart_for_storage_boundary()
            return
        self._save_geometry("shell")
        self._busy = True
        self._entry_cancel = threading.Event()
        self._entry_started = time.monotonic()
        self._entry_rejections = 0
        self._leave_notice = ""
        self._return_to_control = False
        self.role = role
        self.session_id = uuid.uuid4().hex
        session = self.session_id
        lifecycle_event("role_requested", session_id=session, role=role)
        startup_diagnostics.role_requested(role, self.session_id)
        self.stack.setCurrentWidget(self.welcome)
        self.welcome.set_preparing(role, "Проверка доступа к рабочему месту…")
        if is_operblock_role(role):
            self._start_local_operblock_admission(session)
            return
        if reuse_local:
            self._admission_failed(CentralUnavailable("Продолжение локальной аварийной сессии"))
            return
        def admission():
            from rem_card.app.unified_access import SessionLease, MaintenanceStateError
            lease = SessionLease(self.root, role)
            try:
                acquired = lease.acquire()
            except MaintenanceStateError as exc:
                if lease.store.read().get("error") == "root_unavailable":
                    raise CentralUnavailable("Общая база недоступна. Возможен только локальный аварийный режим.") from exc
                raise
            if not acquired:
                raise RuntimeError("Вход закрыт: идут технические работы или база занята обслуживанием.")
            try:
                check_client_compatibility(self.root, APP_VERSION)
            except Exception:
                lease.release()
                raise
            return lease
        def start_admission():
            if session != self.session_id or self._entry_cancel is None:
                return
            if self._entry_cancel is not None and self._entry_cancel.is_set():
                self._finish_cancelled_entry()
                return
            if self._workers:
                QTimer.singleShot(100, start_admission)
            else:
                self._async(admission, self._admitted, self._admission_failed)
        start_admission()

    def _start_local_operblock_admission(self, session):
        """Admit planned/emergency operblock only against this PC's store."""

        def start():
            if session != self.session_id or self._entry_cancel is None:
                return
            if self._entry_cancel.is_set():
                self._finish_cancelled_entry()
                return
            if self._workers:
                QTimer.singleShot(100, start)
                return
            self._entry_setup_active = True
            self._local_only = True
            self._local_operblock = True
            try:
                self._pause_opblock_sync_for_local_admission()
                from rem_card.app.unified_preflight import (
                    bootstrap_local_only,
                    prepare_local_operblock_runtime_context,
                )

                admission = prepare_local_operblock_runtime_context(
                    role=self.role,
                    central_root=self.root,
                )
                self.lease = admission.local_lease
                self._configure_role_environment()
                self.container = bootstrap_local_only(admission=admission, shell=self)
                self._local_runtime_roles = frozenset()
                from rem_card.app.main import _apply_app_theme

                _apply_app_theme(QApplication.instance(), self.role)
                self._finish_admission()
                self._configure_opblock_sync()
            except (Exception, SystemExit) as failure:
                self._entry_setup_active = False
                self._admitted_failed(failure)
            finally:
                self._finish_entry_setup()

        start()

    def cancel_role_entry(self):
        if self._entry_cancel is None:
            return
        self._entry_cancel.set()
        self.welcome.cancel_entry_button.setEnabled(False)
        self.welcome.set_access_state("Отмена входа, освобождение ресурсов…", True)
        lifecycle_event("role_entry_cancel_requested", session_id=self.session_id, role=self.role)
        if self.container is not None and not self._entry_setup_active:
            self.request_role_exit(force=True)

    def _finish_entry_setup(self):
        self._entry_setup_active = False
        if self.container is not None and self._entry_cancel is not None and self._entry_cancel.is_set():
            self.request_role_exit(force=True)

    def _finish_cancelled_entry(self):
        if self.lease:
            self._release_session_lease(self._finish_cancelled_entry)
            return
        resume_local_sync = self._local_operblock
        self._restore_role_environment()
        self._local_operblock = False
        self._local_only = False
        self._local_only_runtime_state = None
        self.setProperty("remcard_local_only_runtime", None)
        self._entry_cancel = None
        self._busy = False
        self.welcome.set_preparing()
        lifecycle_event("role_entry_cancelled", session_id=self.session_id, role=self.role)
        self.role = ""
        if self._pending_exit:
            QTimer.singleShot(0, self.close)
        else:
            if resume_local_sync:
                self._configure_opblock_sync()
            self.refresh_access()

    def _configure_role_environment(self):
        keys = ("REMCARD_UI_ROLE", "REMCARD_LOCAL_FIRST_SYNC", "REMCARD_LOCAL_OUTBOX_SYNC",
                "REMCARD_BAZA_DIR", "REMCARD_UNIFIED_LOCAL_ONLY")
        self._role_environment = {key: os.environ.get(key) for key in keys}
        if self.role == "settings":
            os.environ.pop("REMCARD_UI_ROLE", None)
        else:
            os.environ["REMCARD_UI_ROLE"] = self.role
        if self.role.startswith("operblock"):
            os.environ["REMCARD_LOCAL_FIRST_SYNC"] = "0"
            os.environ["REMCARD_LOCAL_OUTBOX_SYNC"] = "0"

    def _admission_failed(self, exc):
        if self._entry_cancel is not None and self._entry_cancel.is_set():
            self._finish_cancelled_entry()
            return
        if self.lease or self.container is not None or getattr(exc, "cleanup_failed", False) or getattr(exc, "runtime_container", None) is not None:
            self._admitted_failed(exc)
            return
        if not isinstance(exc, (OSError, CentralUnavailable)) or self.role == "settings":
            self._error(exc)
            return
        self._central_unavailable = True
        self._local_only = True
        self._local_operblock = False
        self._entry_setup_active = True
        try:
            from rem_card.app.unified_preflight import prepare_local_only_runtime_context, bootstrap_local_only, CENTRAL_FAILURE_UNREACHABLE
            from rem_card.app.emergency_validation import emergency_snapshot_validation_attempt
            from rem_card.app.startup_diagnostics import startup_attempt
            with startup_attempt(self.session_id, self.role), emergency_snapshot_validation_attempt():
                admission = prepare_local_only_runtime_context(
                    role=self.role, central_root=self.root, central_failure=CENTRAL_FAILURE_UNREACHABLE,
                    restart_after_activation=True)
                self.lease = admission.local_lease
                self._configure_role_environment()
                self.container = bootstrap_local_only(admission=admission, shell=self)
                self._local_runtime_roles = (frozenset({"doctor", "nurse"}) if self.role in {"doctor", "nurse"}
                                             else frozenset({"operblock_planned", "operblock_emergency"}))
                from rem_card.app.main import _apply_app_theme
                _apply_app_theme(QApplication.instance(), self.role)
            self._finish_admission()
            self.statusBar().clearMessage()
            self.statusBar().hide()
        except (Exception, SystemExit) as failure:
            self._entry_setup_active = False
            self._admitted_failed(failure)
        finally:
            self._finish_entry_setup()

    def _admitted(self, lease):
        self.lease = lease
        if self._entry_cancel is not None and self._entry_cancel.is_set():
            self._finish_cancelled_entry()
            return
        self._central_unavailable = False
        self._local_only = False
        self._local_operblock = False
        self._entry_setup_active = True
        try:
            self._configure_role_environment()
            from rem_card.app.bootstrap import bootstrap
            from rem_card.app.main import _apply_app_theme
            _apply_app_theme(QApplication.instance(), self.role if self.role != "settings" else "doctor")
            self.welcome.set_preparing(self.role, "Подготовка рабочего места…")
            QApplication.processEvents()
            from rem_card.app.unified_preflight import get_startup_request, prepare_admitted_runtime_context, bootstrap_admitted_container
            request = get_startup_request(self)
            marker = request.emergency_startup_request if self.role == request.role else ""
            from rem_card.app.startup_check_worker import startup_check_runner, StartupCheckAborted
            from rem_card.app.startup_diagnostics import startup_attempt, startup_span
            from rem_card.ui.shared.startup_check import role_startup_check_runner
            from rem_card.app.emergency_validation import emergency_snapshot_validation_attempt
            cancel = self._entry_cancel or threading.Event()
            check = role_startup_check_runner(cancel, lambda text: self.welcome.set_preparing(self.role, text))
            with startup_attempt(self.session_id, self.role), startup_check_runner(check), emergency_snapshot_validation_attempt():
                with startup_span("role_preflight"):
                    runtime_context = prepare_admitted_runtime_context(
                        role=self.role, central_lease=lease, emergency_startup_request=marker)
                if cancel.is_set():
                    raise StartupCheckAborted()
                self.welcome.set_preparing(self.role, "Подготовка рабочего места…")
                with startup_span("role_bootstrap"):
                    self.container, _ = bootstrap_admitted_container(
                        bootstrap, role=self.role, central_lease=lease, runtime_context=runtime_context,
                        emergency_startup_request=marker)
            self._finish_admission()
        except (Exception, SystemExit) as exc:
            self._entry_setup_active = False
            self._admitted_failed(exc)
        finally:
            self._finish_entry_setup()

    def _finish_admission(self):
        from rem_card.app.unified_preflight import complete_startup_request
        self._owned_containers.append(self.container)
        if self._entry_cancel is not None and self._entry_cancel.is_set():
            self.request_role_exit(force=True)
            return
        self.container.data_service.set_runtime_session(self.session_id, self.role)
        settings_service = self.container.settings_service
        # The newly admitted service just primed a complete, versioned snapshot.
        # Keep it for clinical roles instead of discarding it before the first read.
        if self.role not in {"doctor", "nurse"}:
            settings_service.invalidate_cache()
        self._set_institution(settings_service.get_app_setting("institution", "identity", default={}))
        from rem_card.app.startup_diagnostics import startup_attempt, startup_span
        with startup_attempt(self.session_id, self.role), startup_span("role_window_create"):
            self._create_role_window()
        complete_startup_request(self)

    def _admitted_failed(self, exc):
        from rem_card.app.role_admission import invalidate_role_admission
        invalidate_role_admission()
        from rem_card.app.startup_check_worker import StartupCheckAborted
        if isinstance(exc, StartupCheckAborted) and not exc.cleanup_failed:
            self._finish_cancelled_entry()
            if exc.reason != "cancelled":
                self.welcome.set_access_state(str(exc), False)
            return
        restart_required = getattr(exc, "status", "") == "local_restart_required"
        if isinstance(exc, SystemExit):
            exc = RuntimeError("Открытие рабочего места отменено.")
        self._error(exc)
        if getattr(exc, "status", "") in {"role_not_allowed", "no_valid_standby", "active_session_invalid", "local_snapshot_central_mismatch"}:
            QMessageBox.warning(self, "Аварийный режим недоступен", str(exc))
        partial = getattr(exc, "runtime_container", None)
        if self.container is None and partial is not None:
            self.container = partial
        if self.container is not None:
            self.request_role_exit(force=True)
        elif self.lease:
            if getattr(exc, "cleanup_failed", False):
                self._busy = True
                self.welcome.set_access_state("Подготовка не завершена; освобождение базы не подтверждено. Требуется завершить процесс.", True)
            else:
                self._release_session_lease(lambda: self._finish_failed_admission(restart_required))
                return
        self._finish_failed_admission(restart_required)

    def _finish_failed_admission(self, restart_required):
        if self.container is None and self.lease is None:
            resume_local_sync = self._local_operblock
            self._busy = False
            self._entry_cancel = None
            self._local_only = False
            self._local_operblock = False
            self._local_only_runtime_state = None
            self.setProperty("remcard_local_only_runtime", None)
            self._restore_role_environment()
            if self._pending_exit:
                self.close()
            elif restart_required:
                self._restart_resume_role = self.role if self.role in {"doctor", "nurse"} else None
                self._restart_for_storage_boundary()
            elif resume_local_sync:
                self._configure_opblock_sync()

    def _restart_for_storage_boundary(self):
        self._requires_fresh_runtime = True
        self._candidate = None
        self.welcome.set_update_available("")
        self._restart = True
        self._suppress_exit_update = True
        self._busy = False
        self.close()

    def _restore_role_environment(self):
        for key, value in (self._role_environment or {}).items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._role_environment = None

    @startup_diagnostics.measured("role_window_create")
    def _create_role_window(self):
        from rem_card.ui.main_window import MainWindow

        shell = self
        class EmbeddedRoleWindow(MainWindow):
            def _apply_restored_maximization(self):
                # Legacy per-role timers must never resize the unified shell.
                return

            def _maybe_migrate_operblock_offline_after_release(self):
                shell._request_opblock_sync()

            def _request_shared_emergency_finish(self, *args, **kwargs):
                if shell._local_only:
                    shell._request_emergency_reconnect()
                    return False
                return super()._request_shared_emergency_finish(*args, **kwargs)

            def _activate_container(self, container):
                if container is not None and not any(c is container for c in shell._owned_containers):
                    shell._owned_containers.append(container)
                super()._activate_container(container)
                shell.container = container
                if container is not None:
                    container.data_service.set_runtime_session(shell.session_id, shell.role)

            def _replace_operblock_container_after_runtime_drop(self, local_container, role_key):
                for widget in (self._operblock_widgets or {}).values():
                    if widget not in shell._retired_widgets:
                        shell._retired_widgets.append(widget)
                shell._capture_role_threads()
                return super()._replace_operblock_container_after_runtime_drop(local_container, role_key)

            def _acquire_role_lock(self, role_key):
                self._last_active_role_key = role_key
                return bool(shell.lease)

            def _schedule_maintenance(self):
                # DbManager manages safe periodic backups. No detached UI cleanup on role switch.
                return

            def show_roles(self):
                shell.request_role_exit()

            def _launch_runtime_emergency_restart(self, marker_path):
                # Launch only after SessionShutdown confirms all writes/readers drained.
                shell._restart = True
                shell._restart_resume_role = "nurse"
                return True

            def _restart_after_emergency_workflow(self):
                shell._restart_emergency_to_network()
                return True

            def closeEvent(self, event):
                event.ignore()
                if getattr(self, "_runtime_outage_handling", False):
                    shell._finish_runtime_outage()
                else:
                    shell.request_application_exit()

        self.role_window = EmbeddedRoleWindow(self.container, role=None if self.role == "settings" else self.role)
        self.role_window.setWindowFlags(Qt.Widget)
        self.role_window.title_bar.window_ptr = self
        self.stack.addWidget(self.role_window)
        if self.role == "settings":
            self.role_window.on_settings_clicked()
        else:
            self.role_window.prepare_initial_role_ui_for_startup()
            if not self.role_window._initial_role_ui_ready:
                raise RuntimeError("Не удалось подготовить выбранную роль.")
            self._initial_data_started = time.monotonic()
            self.role_window.start_initial_role_refresh()
            if self.role not in {"doctor", "nurse"}:
                self.role_window.wake_initial_role_monitor()
        for index in range(5):
            self.loading.complete_stage(index)
        if self.role in {"doctor", "nurse"}:
            page, session = self.role_window, self.session_id
            deadline = time.monotonic() + 30
            transition_started = time.monotonic()
            def transitioned():
                lifecycle_event("role_entry_transition_ms", session_id=session, role=self.role,
                                elapsed_ms=round((time.monotonic() - transition_started) * 1000, 3))
                self._finish_role_entry(page, session, deadline)
            # The read workers now run during the resize. Keep clinical controls
            # hidden until both the animation and the first data refresh finish.
            self._animate_page(page, self.role, True,
                               transitioned,
                               maximize_default=True, defer_page=True)
        else:
            self._animate_page(self.role_window, self.role, True, self._role_transition_ready,
                               maximize_default=self.role != "settings")

    def _finish_role_entry(self, page, session, deadline):
        if self._closing or self._leaving or self.role_window is not page or self.session_id != session:
            return
        if self._entry_cancel is not None and self._entry_cancel.is_set():
            self.request_role_exit(force=True)
            return
        from rem_card.app.main import _initial_w1_state
        if _initial_w1_state(page).get("ready"):
            lifecycle_event("role_initial_data_observed_ready", session_id=session, role=self.role,
                            elapsed_ms=round((time.monotonic() - getattr(self, "_initial_data_started", time.monotonic())) * 1000, 3),
                            includes_transition=True)
            page.wake_initial_role_monitor()
            self.entry_chrome.set_role_mode(True)
            if self.stack.indexOf(page) < 0:
                self.stack.addWidget(page)
            self.stack.setCurrentWidget(page)
            self._role_transition_ready()
        elif time.monotonic() >= deadline:
            self._admitted_failed(RuntimeError(
                "Не удалось получить начальные данные рабочего места за 30 секунд. "
                "Проверьте соединение с базой и повторите вход."))
        else:
            self.welcome.set_preparing(self.role, "Загрузка актуального списка пациентов…")
            QTimer.singleShot(40, self, lambda: self._finish_role_entry(page, session, deadline))

    def _role_transition_ready(self):
        if self._entry_cancel is not None and self._entry_cancel.is_set():
            self.request_role_exit(force=True)
            return
        lifecycle_event("role_entry_duration_ms", session_id=self.session_id, role=self.role,
                        elapsed_ms=round((time.monotonic() - self._entry_started) * 1000, 3))
        self._entry_cancel = None
        startup_diagnostics.role_ready()
        self.welcome.set_preparing()
        self._busy = False
        self._compatibility_error = ""
        lifecycle_event("role_enter_ready", session_id=self.session_id, role=self.role)
        self.refresh_access()
        if self._pending_exit and not self._leaving:
            self.request_role_exit()
        elif self.role in {"doctor", "nurse"} and getattr(self.container, "runtime_mode", "network") == "network":
            if self.role == "doctor" and not self._local_only and not self._leaving:
                schedule = NetworkLogScheduler(self.role, getattr(self.container, "runtime_context", None))
                self._network_logs = schedule
                outage = getattr(self.container.data_service, "network_outage_detected", None)
                if outage is not None:
                    outage.connect(schedule.stop, Qt.QueuedConnection)
            self._recover_interrupted_writes()

    def _recover_interrupted_writes(self):
        container = self.container
        data_service = getattr(container, "data_service", None)
        recover = getattr(data_service, "recover_clinical_writes", None)
        if recover is None:
            return
        from rem_card.ui.shared.clinical_recovery_dialogs import show_recovered_writes
        session_id = self.session_id

        def current():
            return (self.container is container and self.session_id == session_id
                    and not self._is_closing and not self._leaving)

        def refresh(admission_id=None):
            if self.role_window is None:
                return
            service = getattr(container, "remcard_service", None)
            prepare = getattr(service, "prepare_clinical_conflict_refresh", None)
            workplace = self.role_window.doctor_main if self.role == "doctor" else self.role_window.nurse_main
            if prepare is not None:
                # The workplace sends the full-refresh notification after invalidation.
                prepare(admission_id, notify_monitor=workplace is None)
            if workplace is not None:
                workplace.auto_refresh(force=True)

        def show(records):
            if current():
                show_recovered_writes(self, data_service, records, current, refresh)

        def show_error(exc):
            from rem_card.app.clinical_write_journal import is_sqlite_busy
            from rem_card.ui.shared.custom_message_box import CustomMessageBox

            if not current():
                return
            if not is_sqlite_busy(exc):
                show([{"state": "unreadable"}])
                return
            dialog = CustomMessageBox(
                "Локальный журнал занят",
                "Не удалось проверить записи с прошлого входа. Повторите проверку, когда журнал освободится. "
                "До сверки не вводите эти действия заново.",
                parent=self, action_buttons=[("Повторить проверку", CustomMessageBox.Retry),
                                             ("Отложить", CustomMessageBox.Ok)],
            )
            dialog.setAttribute(Qt.WA_DeleteOnClose)

            def decided(choice):
                if choice == CustomMessageBox.Retry and current():
                    recover(on_success=show, on_error=show_error)

            dialog.finished.connect(decided)
            dialog.open()

        recover(on_success=show, on_error=show_error)

    def request_role_exit(self, force=False):
        if self._pending_exit:
            if self._defer_clinical_intake_exit(lambda: self.request_role_exit(force=force)):
                return
            self._begin_application_exit()
        if self._entry_setup_active:
            if self._entry_cancel is not None:
                self._entry_cancel.set()
            return
        if self.container is None and self._entry_cancel is not None:
            self.cancel_role_entry()
            return
        if self._leaving:
            return
        if self._role_exit_dialog is not None:
            if not force:
                self._role_exit_dialog.raise_()
                return
            dialog = self._role_exit_dialog
            self._role_exit_dialog = None
            dialog.reject()
        interrupted_transition = self._transition.running
        if interrupted_transition:
            if not force:
                return
            self._transition.cancel()
        if self.container is None:
            self.show_roles()
            return
        if not force:
            from rem_card.ui.shared.custom_message_box import CustomMessageBox
            dialog = CustomMessageBox("Выход из роли", "Вернуться к выбору ролей? Несохранённый ввод будет потерян.",
                                      "warning", parent=self,
                                      action_buttons=[("Вернуться к ролям", QMessageBox.Yes), ("Остаться", QMessageBox.No)])
            buttons = dialog.findChildren(QPushButton, "DialogOkBtn")
            for button in buttons:
                button.setAutoDefault(False)
            if buttons:
                buttons[-1].setDefault(True)
                buttons[-1].setFocus()
            self._role_exit_dialog = dialog
            session, container = self.session_id, self.container
            def answered(reply):
                current = self._role_exit_dialog is dialog
                if current:
                    self._role_exit_dialog = None
                dialog.deleteLater()
                if not current or self._leaving or self.session_id != session or self.container is not container:
                    return
                if reply == QMessageBox.Yes:
                    self.request_role_exit(force=True)
                else:
                    self._pending_exit = False
                    self._restart = False
                    self._update_requested = False
            dialog.finished.connect(answered)
            lifecycle_event("role_leave_confirmation_open", session_id=self.session_id, role=self.role)
            dialog.open()
            return
        defer_outage_exit = getattr(self.role_window, "defer_role_exit_for_runtime_outage", None)
        if callable(defer_outage_exit) and defer_outage_exit(self._finish_runtime_outage):
            return
        if self._defer_clinical_intake_exit(lambda: self.request_role_exit(force=True)):
            return
        if self._defer_role_exit_for_order_save():
            return
        self._leaving = True
        if self._network_logs is not None:
            self._network_logs.stop()
            self._network_logs = None
        self._busy = True
        if self._local_operblock:
            self._request_opblock_sync()
        self.welcome.set_preparing()
        if not interrupted_transition:
            self._save_geometry(self.role)
        lifecycle_event("role_leave_requested", session_id=self.session_id, role=self.role, forced=bool(force))
        containers = list(self._owned_containers)
        containers.extend(self.role_window.iter_runtime_containers() if self.role_window else [self.container])
        for container in containers:
            data_service = getattr(container, "data_service", None)
            if data_service is not None:
                data_service.set_shutting_down()
        if self.role_window:
            self._capture_role_threads()
            self.role_window._is_closing = True
            for widget in (self.role_window.doctor_main, self.role_window.nurse_main, self.role_window.operblock_main):
                if widget is not None and hasattr(widget, "shutdown"):
                    widget.shutdown()
            for timer in self.role_window.findChildren(QTimer):
                timer.stop()
            watchdog = getattr(self.role_window, "_hard_ui_watchdog", None)
            if watchdog:
                watchdog.stop(timeout_sec=0.5)
        # Close modal input forms without applying their values. Preserve the runtime until drain.
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QDialog) and widget is not self:
                widget.reject()
        if self._pending_exit:
            # The hidden runtime remains alive while accepted writes drain.
            self.stack.setEnabled(False)
            self._set_exit_stage("draining", "Завершение сохранений и освобождение базы…")
        else:
            self.welcome.set_access_state("Завершение сохранений и освобождение базы…", True)
            self._animate_page(self.welcome, "shell", False, lambda: None)
        self._shutdown = SessionShutdown(containers, session_id=self.session_id, role=self.role)
        self._wait_before_drain()

    def _defer_clinical_intake_exit(self, resume):
        from rem_card.ui.shared.clinical_write_dialog import defer_clinical_intake_exit

        session = self.session_id

        def resume_current():
            if self.session_id == session and not self._leaving:
                resume()

        def stay():
            if self.session_id != session or self._leaving:
                return
            if self._central_unavailable and self._suppress_exit_update and self._pending_exit and self.role == "nurse":
                # An ordinary close was already waiting when the nurse's outage
                # transition claimed the rejected input and stopped the service.
                self.request_role_exit(force=True)
                return
            self._pending_exit = self._restart = self._update_requested = False
            if self._exit_started is not None:
                self._cancel_exit_deadline()
                self.stack.setEnabled(True)
                self._status_timer.start()
                self.show()

        containers = list(self._owned_containers)
        containers.append(self.container)
        role_containers = getattr(self.role_window, "iter_runtime_containers", None)
        if callable(role_containers):
            containers.extend(role_containers())
        return defer_clinical_intake_exit(self, containers, resume_current, stay)

    def _defer_role_exit_for_order_save(self):
        if self._orders_exit_waiting:
            return True
        lookup = getattr(self.role_window, "_doctor_orders_widget_for_close", None)
        orders = lookup() if callable(lookup) else None
        if not getattr(orders, "has_unjournaled_followup", lambda: False)():
            return False
        self._orders_exit_waiting = True
        session = self.session_id

        def finish(success):
            orders.localDraftResolutionFinished.disconnect(finish)
            self._orders_exit_waiting = False
            if self.session_id != session:
                return
            if success:
                QTimer.singleShot(0, self, lambda: self.request_role_exit(force=True))
            elif self._pending_exit:
                self._pending_exit = self._restart = self._update_requested = False
                self._cancel_exit_deadline()
                self.stack.setEnabled(True)
                self._status_timer.start()
                self.show()

        orders.localDraftResolutionFinished.connect(finish)
        return True

    def _capture_role_threads(self):
        # Capture parentless workers too, before widget.shutdown clears its attributes.
        for root in [self.role_window, *self._retired_widgets]:
            if root is None:
                continue
            for owner in [root, *root.findChildren(QObject)]:
                for value in [owner, *vars(owner).values()]:
                    if isinstance(value, QThread) and value not in self._role_threads:
                        self._role_threads.append(value)

    def _role_threads_running(self):
        from shiboken6 import isValid
        return any(isValid(thread) and thread.isRunning() for thread in self._role_threads)

    def _wait_before_drain(self):
        if self._shutdown is None:
            return
        # Keep shutdown/backup work out of the short live resize. The runtime
        # and its lease remain owned until both animation and writes finish.
        if self._transition.running:
            QTimer.singleShot(40, self._wait_before_drain)
            return
        # Settings saves and detached UI reads must finish before closing their DB.
        if self._workers or any(w.isRunning() for w in AsyncCallThread._keepalive_threads):
            QTimer.singleShot(100, self._wait_before_drain)
            return
        if self._role_threads_running():
            self.welcome.set_access_state("Ожидание завершения фоновой задачи. База ещё не освобождена.", True)
            QTimer.singleShot(100, self._wait_before_drain)
            return
        self._start_drain()

    def _start_drain(self):
        if self._shutdown is None or self._drain_in_flight:
            return
        self._drain_in_flight = True
        shutdown, application_exit = self._shutdown, self._pending_exit
        if application_exit:
            record_exit_stage("resource_shutdown", role=self.role, session_id=self.session_id)
        self._async(lambda: shutdown.run(application_exit=application_exit), self._drained, self._drain_failed)

    def _drain_failed(self, exc):
        self._drain_in_flight = False
        lifecycle_event("role_drain_failed", session_id=self.session_id, role=self.role,
                        error_class=type(exc).__name__)
        self.welcome.set_access_state("Не удалось завершить освобождение базы. Для выхода нажмите крестик.", True)
        QTimer.singleShot(2000, self._retry_drain)

    def _drained(self, result):
        self._drain_in_flight = False
        if self._shutdown is None or self._lease_release_pending:
            return
        if self._transition.running:
            QTimer.singleShot(40, lambda: self._drained(result))
            return
        if not result["ok"]:
            self.welcome.set_access_state("; ".join(result["blocked"]), True)
            QTimer.singleShot(2000, self._retry_drain)
            return
        # Workers belonging to the role may still own an archive/read connection.
        active = list(AsyncCallThread._keepalive_threads)
        own = self._workers
        if any(w not in own and w.isRunning() for w in active):
            self.welcome.set_access_state("Ожидание завершения чтения данных…", True)
            QTimer.singleShot(500, lambda: self._drained(result))
            return
        if self._role_threads_running():
            self.welcome.set_access_state("Ожидание фоновых задач рабочего места…", True)
            QTimer.singleShot(500, lambda: self._drained(result))
            return
        self._release_session_lease(self._finish_drained)

    def _release_session_lease(self, done):
        if self._lease_release_pending:
            return
        lease = self.lease
        if lease is None:
            done()
            return
        self._busy = True
        self._lease_release_pending = True
        self._set_exit_stage("release_session", "Освобождение сетевой сессии…")

        def finished(error=None):
            self._lease_release_pending = False
            self.lease = None
            if error is not None:
                self._release_failed(error)
            done()

        self._async(lease.release, lambda _: finished(), finished)

    def _release_failed(self, exc):
        # Never reuse a runtime after uncertain OS-lock cleanup. The descriptor
        # close was attempted by the lease; finish this process instead.
        self._central_unavailable = self._suppress_exit_update = True
        self._restart = self._update_requested = False
        self._candidate = None
        self._begin_application_exit()
        lifecycle_event("session_release_failed", session_id=self.session_id, role=self.role,
                        release_step=getattr(exc, "release_step", "unknown"),
                        release_ms=getattr(exc, "release_ms", None),
                        error_class=type(exc).__name__, winerror=getattr(exc, "winerror", None))

    def _finish_drained(self):
        local_runtime_state = dict(getattr(self, "_local_only_runtime_state", None) or {})
        leaving_local_operblock = self._local_operblock
        failures = []
        for container in self._shutdown.containers:
            data = getattr(container, "data_service", None)
            outcomes = getattr(data, "write_outcomes", lambda: [])()
            failures.extend(item for item in outcomes if item.get("state") == "failed")
        if failures:
            self._leave_notice = f"Не выполнено сохранений: {len(failures)}. Результаты записаны в журнал диагностики. Проверьте данные после входа."
        if self._control_page is not None and self.role_window and self.role_window.isAncestorOf(self._control_page):
            self._control_page = None
        if self.role_window:
            self.stack.removeWidget(self.role_window)
            self.role_window.deleteLater()
            self.role_window = None
        for widget in self._retired_widgets:
            widget.deleteLater()
        self._retired_widgets.clear()
        self._owned_containers.clear()
        self._role_threads.clear()
        self.container = None
        self._entry_cancel = None
        fresh_runtime_required = local_runtime_state.get(
            "fresh_runtime_required_after_drain",
            self._local_only and not leaving_local_operblock,
        )
        if self._local_only and fresh_runtime_required:
            self._suppress_exit_update = True
            self._requires_fresh_runtime = True
        self._local_only = False
        self._local_operblock = False
        self._local_only_runtime_state = None
        self.setProperty("remcard_local_only_runtime", None)
        self._restore_role_environment()
        self.role = ""
        self._shutdown = None
        self._leaving = self._busy = False
        if leaving_local_operblock:
            self._request_opblock_sync()
        if self._pending_exit:
            self.close()
        elif self._return_to_control and self._control_page is not None:
            self.stack.setCurrentWidget(self._control_page)
            self.refresh_access()
        else:
            self.show_roles()
            if self._requires_fresh_runtime:
                self.welcome.set_access_state(
                    self._leave_notice or "Локальная сессия сохранена. Для перехода к основной базе требуется перезапуск.", False)

    def _retry_drain(self):
        if self._shutdown:
            self._start_drain()

    def show_roles(self):
        if self._pending_exit:
            return
        if self.container is not None:
            self.request_role_exit()
            return
        self.stack.setCurrentWidget(self.welcome)
        self.refresh_access()

    def open_settings(self):
        if not self.root:
            self.change_database(first_run=True)
        elif (self._maintenance_state.get("state", "open") != "open" and not self._local_administrator) or self._compatibility_error:
            self.open_maintenance()
        else:
            self.enter_role("settings")

    def refresh_access(self, *_):
        if self._local_only or self._requires_fresh_runtime or self._closing or self.store is None or self._last_state_request:
            return
        self._last_state_request = True
        store = self.store
        control = str(store.control_dir)
        needs_watch = control not in self._watcher.directories()

        def read_access():
            state = store.read()
            # Only the background reader may probe SMB. An existing watch
            # needs no extra stat on every refresh.
            try:
                watch = needs_watch and state.get("state") != "unknown" and store.control_dir.is_dir()
            except OSError:
                # The independent periodic refresh stays active without notifications.
                watch = False
            return state, watch

        def received(result):
            if self.store is not store or self._closing:
                return
            state, watch = result
            self._access_received(state)
            if (watch and self.store is store and not self._closing and not self._local_only
                    and control not in self._watcher.directories()):
                self._watcher.addPath(control)

        def failure(exc):
            if self.store is not store or self._closing:
                return
            self._last_state_request = False
            self._set_welcome_access_state("Состояние доступа неизвестно. Проверьте соединение.", True)
            self._central_unavailable = True
            if self._network_logs is not None:
                self._network_logs.stop()
            if self._entry_cancel is not None:
                self.cancel_role_entry()
            if self.container and not self._leaving and not self._local_only:
                self.request_role_exit(force=True)
        self._async(read_access, received, failure)

    def _route_unreachable_access(self, state):
        if state.get("state") == "unknown" and state.get("error") == "root_unavailable":
            if self._entry_cancel is not None:
                self.cancel_role_entry()
            self._central_unavailable = True
            self._set_welcome_access_state(
                self._compatibility_error or "Общая база недоступна. Выберите роль для продолжения.",
                bool(self._compatibility_error),
            )
            if self.container and not self._leaving and not self._local_only:
                data = getattr(self.container, "data_service", None)
                handler = getattr(data, "_handle_database_access_failure", None)
                if callable(handler):
                    handler(OSError("Сетевая папка базы недоступна"), source="unified_access")
                else:
                    self.request_role_exit(force=True)
            return True
        return False

    def _show_access_state(self, state, blocked, admission_blocked):
        message = self._compatibility_error or ("Идут технические работы. Попробуйте позже." if blocked else self._leave_notice)
        if state.get("state") == "unknown" and not self._compatibility_error:
            message = "Не удалось подтвердить состояние доступа к базе. Проверьте связь и служебные файлы."
        if blocked and not admission_blocked:
            message = "Идут технические работы. Для этого ПК разрешён доступ администратора."
        entry_blocked = admission_blocked or bool(self._compatibility_error)
        if self._central_unavailable and state.get("state") not in {"draining", "maintenance"} and not self._compatibility_error:
            message = "Общая база недоступна. Выберите роль для локального аварийного режима."
            entry_blocked = False
        self._set_welcome_access_state(message, entry_blocked)

    def _access_received(self, state):
        self._last_state_request = False
        if self._closing:
            return
        generation = state.get("generation")
        if isinstance(generation, int):
            if generation < self._last_generation:
                return
            self._last_generation = generation
        self._maintenance_state = state
        if self._network_logs is not None:
            self._network_logs.on_access(
                state.get("state") == "open" and self.role == "doctor"
                and not (self._local_only or self._central_unavailable or self._pending_exit or self._leaving)
                and not getattr(self.role_window, "_runtime_outage_handling", False)
                and getattr(self.lease, "held", False)
            )
        if self._route_unreachable_access(state):
            return
        blocked = state.get("state") != "open"
        admission_blocked = blocked and not (self._local_administrator and state.get("state") in {"draining", "maintenance"})
        if admission_blocked and self._entry_cancel is not None:
            self.cancel_role_entry()
        if not self._leaving:
            self._show_access_state(state, blocked, admission_blocked)
        if admission_blocked and self.container and not self._leaving:
            if state.get("state") == "unknown":
                if not self._local_only:
                    self.request_role_exit(force=True)
                return
            operation = state.get("operation_id", "")
            if operation != self._maintenance_operation:
                self._maintenance_operation = operation
                self._maintenance_deadline = time.monotonic() + 60
                self._countdown.start()
                self._show_maintenance_warning()
                lifecycle_event("maintenance_received", session_id=self.session_id, role=self.role,
                                operation_id=operation)
        elif not admission_blocked:
            self._maintenance_deadline = None
            self._maintenance_operation = ""
            if self._maintenance_warning is not None:
                self._maintenance_warning.reject()
            self._countdown.stop()
            if not self._local_only:
                self.statusBar().hide()
        if self._control_page is not None:
            text = ("Доступ открыт" if not blocked else
                    "Техработы включены. Обычные рабочие места завершают работу в течение минуты. "
                    "Вход разрешён только администраторам. Для исключительных операций закройте все роли, включая администраторские.")
            if self.exclusive and state.get("state") == "maintenance":
                text = ("Сеансы единого входа завершены, доступ к базе удерживается для обслуживания. "
                        "Старые версии RemCard должны быть закрыты на всех ПК: они не поддерживают этот режим.")
            elif state.get("state") == "unknown":
                text = "Состояние базы неизвестно. Обслуживание не подтверждено."
            self._maintenance_label.setText(text)
            self._maintenance_button.setText("Включить технические работы" if not blocked else "Завершить технические работы")
            self._maintenance_button.setEnabled(
                self._local_administrator and state.get("state") != "unknown" and not self._maintenance_mutating)
            self._control_page.admin_label.setText(
                "Доступ администратора включён. Это рабочее место не будет отключено."
                if self._local_administrator else "Доступ администратора не включён. Сначала предоставьте его этому ПК.")
            self._control_page.admin_button.setEnabled(not blocked or not self._local_administrator)
            self._control_page.admin_button.setText(
                "Отключить доступ администратора на этом ПК" if self._local_administrator
                else "Предоставить этому ПК доступ администратора")

    def _exclusive_failed(self, exc):
        self._exclusive_pending = False
        lifecycle_event("maintenance_exclusive_failed", error_class=type(exc).__name__)
        self._maintenance_label.setText("Не удалось подтвердить освобождение базы. Повторная проверка…")

    def _exclusive_ready(self, lease):
        self._exclusive_pending = False
        self.exclusive = lease
        if lease:
            self.refresh_access()
        else:
            QTimer.singleShot(1500, self.refresh_access)

    def _tick_maintenance(self):
        if self._maintenance_deadline is None:
            return
        seconds = max(0, int(self._maintenance_deadline - time.monotonic()) + 1)
        self.statusBar().show()
        self.statusBar().showMessage(f"Технические работы через {seconds} с. Сохраните изменения. Несохранённый ввод будет потерян.")
        if seconds <= 0:
            self._countdown.stop()
            self.request_role_exit(force=True)

    def _show_maintenance_warning(self):
        if self._maintenance_warning is not None:
            return
        from rem_card.ui.shared.custom_message_box import CustomMessageBox
        dialog = CustomMessageBox(
            "Скоро начнутся технические работы",
            "Через одну минуту программа вернётся к выбору ролей.\n\n"
            "Сохраните изменения и завершите ввод. Несохранённый ввод будет потерян.\n"
            "Кнопка «ОК» закрывает только это предупреждение; отсчёт продолжится.",
            msg_type="warning", parent=self, action_buttons=[("ОК", QMessageBox.Ok)])
        dialog.setMinimumWidth(520)
        self._maintenance_warning = dialog
        def dismissed(_result):
            if self._maintenance_warning is dialog:
                self._maintenance_warning = None
            dialog.deleteLater()
        dialog.finished.connect(dismissed)
        dialog.open()
        dialog.raise_()

    def _finish_runtime_outage(self):
        self._suppress_exit_update = True
        # Only the nurse's handler launches a replacement process.
        self._pending_exit = self.role == "nurse"
        self._central_unavailable = True
        self.request_role_exit(force=True)

    def _request_emergency_reconnect(self):
        reply = QMessageBox.question(
            self, "Проверка основной базы",
            "Перезапустить RemCard для проверки основной базы?\n\n"
            "Сохранённые аварийные данные останутся на этом ПК. Несохранённый ввод будет потерян. "
            "После входа завершите аварийный режим "
            "через проверку и перенос данных; автоматического переключения базы не будет.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self._restart_emergency_to_network()

    def _restart_emergency_to_network(self):
        self._restart_resume_role = self.role if self.role in {"doctor", "nurse"} else None
        self._restart = True
        self._pending_exit = True
        self._suppress_exit_update = True
        self.request_role_exit(force=True)

    def request_emergency_mode_action(self):
        if self._local_only:
            self._request_emergency_reconnect()
        elif self._emergency_workflow is not None:
            self._emergency_workflow.begin_wait()

    def open_maintenance(self, center=None):
        if self._local_only or self._requires_fresh_runtime:
            QMessageBox.information(self, "Локальный режим", "Для обслуживания общей базы завершите локальную роль и повторно подключитесь через выбор ролей.")
            return
        from rem_card.ui.admin_view.unified_maintenance_page import UnifiedMaintenancePage
        if self._control_page is None:
            page = UnifiedMaintenancePage(self, center or self)
            self._control_page = page
            self._maintenance_label = page.status_label
            self._maintenance_button = page.maintenance_button
            if center is None:
                page.btn_back.clicked.connect(self._back_from_control)
                self.stack.addWidget(page)
        if center is not None:
            self.stack.removeWidget(self._control_page)
            center._show_maintenance_page(self._control_page)
        else:
            self.stack.setCurrentWidget(self._control_page)
        self._access_received(self._maintenance_state or {"state": "unknown"})
        self.refresh_access()

    def _toggle_local_administrator(self):
        if self._maintenance_mutating or (self._local_administrator and self._maintenance_state.get("state") != "open"):
            return
        from rem_card.app.local_administrator import set_local_administrator
        try:
            set_local_administrator(not self._local_administrator)
        except OSError as exc:
            self._maintenance_label.setText("Не удалось сохранить локальный доступ: " + str(exc))
            return
        self._local_administrator = not self._local_administrator
        lifecycle_event("local_administrator_changed", enabled=self._local_administrator)
        self._access_received(self._maintenance_state)

    def _back_from_control(self):
        if self.role_window and not self._leaving:
            self.stack.setCurrentWidget(self.role_window)
        else:
            self.show_roles()

    def _toggle_maintenance(self):
        if self._local_only or self._requires_fresh_runtime or not self._local_administrator:
            return
        if self._exclusive_pending or self._maintenance_mutating:
            return
        self._maintenance_mutating = True
        state = self._maintenance_state
        if state.get("state") == "open":
            self._async(lambda: self.store.begin(expected_generation=state.get("generation")), self._maintenance_started, self._maintenance_change_failed)
        else:
            def finish():
                current = state
                if current.get("state") == "maintenance":
                    lease = self.store.try_exclusive(expected_generation=current.get("generation"),
                        operation_id=current.get("operation_id"), owner_token=current.get("owner_token"))
                    if lease is None:
                        raise RuntimeError("База удерживается другим сеансом обслуживания. Дождитесь его завершения.")
                    current = self.store.read()
                return self.store.finish(expected_generation=current.get("generation"),
                    operation_id=current.get("operation_id"), owner_token=current.get("owner_token"))
            self._async(finish, self._maintenance_finished, self._maintenance_change_failed)

    def _maintenance_change_failed(self, exc):
        self._maintenance_mutating = False
        self._maintenance_label.setText("Изменение не подтверждено: " + str(exc))
        self.refresh_access()

    def _maintenance_finished(self, state):
        self._maintenance_mutating = False
        self.exclusive = None
        self._access_received(state)

    def _maintenance_started(self, state):
        self._maintenance_mutating = False
        self._access_received(state)

    def change_database(self, first_run=False):
        if self._local_only or (self._requires_fresh_runtime and self.container is not None):
            QMessageBox.information(self, "Локальный режим", "Завершите локальную роль перед изменением пути к общей базе.")
            return
        from rem_card.ui.shared.unified_settings_dialogs import DatabasePathDialog
        from rem_card.app.runtime_paths import write_configured_baza_dir, is_compiled, save_dev_baza_dir
        dialog = DatabasePathDialog(self.root, self)
        try:
            accepted = dialog.exec() == QDialog.Accepted
            raw_path = dialog.path_edit.text().strip() if accepted else ""
        finally:
            # Dispose Qt widgets on the GUI thread before background schema
            # creation can trigger Python cyclic garbage collection.
            QApplication.instance().removeEventFilter(dialog.chrome)
            dialog.deleteLater()
        if not accepted:
            if first_run:
                self._set_welcome_access_state(
                    "Выберите врача, медсестру или настройки, чтобы подключить общую базу. "
                    "Оперблок доступен локально.",
                    False,
                )
                self.stack.setCurrentWidget(self.welcome)
            return
        if not raw_path:
            QMessageBox.warning(self, "Путь к базе", "Укажите папку базы данных.")
            return
        selected = str(Path(raw_path).absolute())
        def validate():
            from rem_card.app.unified_database_setup import prepare_database_root
            ok, message = prepare_database_root(selected)
            if not ok:
                raise RuntimeError(message)
            check_client_compatibility(selected, APP_VERSION)
            if is_compiled():
                write_configured_baza_dir(selected)
            else:
                save_dev_baza_dir(selected)
            return selected
        def saved(path):
            if first_run:
                self.root = path
                if self._requires_fresh_runtime:
                    self._restart = True
                    self._restart_resume_role = None
                    self._suppress_exit_update = True
                    self.close()
                    return
                self.stack.setCurrentWidget(self.loading)
                self.loading.complete_stage(0)
                os.environ["REMCARD_BAZA_DIR"] = path
                from rem_card.app.runtime_paths import DEV_RUNTIME_BAZA_PIN_ENV
                os.environ[DEV_RUNTIME_BAZA_PIN_ENV] = str(os.getpid())
                self._configure_store()
                self._initial_compatible(None)
            elif QMessageBox.question(self, "Путь сохранён", "Перезапустить RemCard для подключения к выбранной базе?") == QMessageBox.Yes:
                self._restart = True
                self.close()
        self._async(validate, saved, lambda exc: self._error(exc, database_setup=first_run))

    def edit_institution(self):
        if self.container is None or self._leaving:
            return
        from rem_card.ui.shared.unified_settings_dialogs import InstitutionDialog
        dialog = InstitutionDialog(**self._institution, parent=self)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            value = {"full_name": dialog.full_name.text().strip(), "short_name": dialog.short_name.text().strip()}
        finally:
            QApplication.instance().removeEventFilter(dialog.chrome)
            dialog.deleteLater()
        service = self.container.settings_service
        # Pass only plain data to the worker, after disposing the modal UI.
        def saved(_):
            self._set_institution(value)
            lifecycle_event("unified_institution_saved", session_id=self.session_id, role=self.role)
        self._async(lambda: service.set_app_setting("institution", "identity", value), saved)

    def edit_startup_announcement(self):
        if (self.role not in {"settings", "doctor"} or self.container is None or not self.root
                or self._leaving or self._closing or self._announcement_editor_open):
            return
        if self._local_only or self._requires_fresh_runtime:
            QMessageBox.information(
                self, "Объявления при запуске", "Подключитесь к общей базе RemCard, чтобы изменить объявление.",
            )
            return
        from rem_card.services.settings.startup_announcement import (
            is_announcement_suppressed, read_announcement, save_announcement,
        )
        from rem_card.ui.shared.startup_announcement_dialog import StartupAnnouncementEditor

        root, session, role = self.root, self.session_id, self.role
        service = self.container.settings_service
        self._announcement_editor_open = True

        def loaded(announcement):
            if self.role != role or self.session_id != session or self._leaving or self._closing:
                self._announcement_editor_open = False
                return

            def save(editor, value):
                if value == announcement:
                    editor.accept()
                    return
                self._async(
                    lambda: save_announcement(
                        root, value, settings_service=service,
                        changed_by_role="doctor" if role == "doctor" else "administrator",
                    ),
                    lambda _: editor.accept(),
                    lambda exc: editor.save_failed(f"Не удалось сохранить объявление. {exc}"),
                )

            def reset_suppression():
                self.settings.remove(self._announcement_suppression_key())
                self.settings.sync()
                return self.settings.status() == QSettings.Status.NoError

            editor = StartupAnnouncementEditor(
                self, announcement, on_save=save,
                on_reset_suppression=reset_suppression,
                suppressed=is_announcement_suppressed(announcement, *self._announcement_suppression()),
            )
            try:
                editor.exec()
            finally:
                editor.deleteLater()
                self._announcement_editor_open = False

        def load_failed(exc):
            self._announcement_editor_open = False
            if self.role == role and self.session_id == session and not self._leaving and not self._closing:
                QMessageBox.warning(self, "Объявления при запуске", f"Не удалось загрузить объявление. {exc}")

        self._async(lambda: read_announcement(root), loaded, load_failed)

    def about(self):
        from rem_card.ui.shared.unified_settings_dialogs import EntryInformationDialog
        dialog = EntryInformationDialog(
            "О программе",
            f"РЕМКАРТА\nРеанимационная карта\nВерсия {APP_VERSION}\n\n"
            "Единое приложение для врачей, медсестёр и специалистов оперблока.\n\n"
            "Ведение пациентов, назначения, мониторинг и операционные карты.",
            self, theme=self.welcome.theme_switch.mode,
        )
        try:
            dialog.exec()
        finally:
            QApplication.instance().removeEventFilter(dialog.chrome)
            dialog.deleteLater()

    def update_application(self):
        if self._local_only or self._requires_fresh_runtime:
            return
        if self._candidate is None:
            return
        self._pending_exit = True
        self._update_requested = True
        self.close()

    def _exit_update_found(self, candidate):
        self._exit_update_checked = True
        self._update_found(candidate)
        if candidate is not None:
            # Waiting for an answer is not a stuck shutdown.
            self._cancel_exit_deadline()
            from rem_card.ui.shared.update_dialogs import UpdatePromptDialog
            self._update_requested = UpdatePromptDialog.ask(self, candidate.version)
            self._begin_application_exit()
        self.close()

    def _start_update_launch(self):
        from rem_card.app.update_launcher import launch_unified_update
        from rem_card.ui.shared.update_dialogs import UpdateLaunchDialog

        self._update_launch_in_flight = True
        candidate = self._candidate
        self._update_launch_dialog = UpdateLaunchDialog(candidate.version, self)
        self._update_launch_dialog.show()
        self._update_launch_dialog.raise_()
        self._set_exit_stage("update_launcher", "Запуск программы обновления…")

        def completed(launched):
            self._update_launch_in_flight = False
            self._update_launch_ready = bool(launched)
            if not launched:
                self._update_launch_failed()
                return
            self.close()

        def failed(exc):
            lifecycle_event("unified_update_launch_failed", error_class=type(exc).__name__)
            completed(False)

        launch_options = {"breakaway": True} if getattr(self._exit_guard, "handoff_breakaway", False) else {}
        self._async(lambda: launch_unified_update(candidate, wait_for_parent=True, wait_for_window=True,
                                                 **launch_options), completed, failed)

    def _hide_update_launch_dialog(self):
        if self._update_launch_dialog is not None:
            self._update_launch_dialog.hide()
            self._update_launch_dialog.deleteLater()
            self._update_launch_dialog = None

    def _update_launch_failed(self):
        self._hide_update_launch_dialog()
        self._cancel_exit_deadline()
        self._closing = self._restart = self._update_requested = self._pending_exit = False
        self._update_launch_ready = False
        self.stack.setEnabled(True)
        self.entry_chrome.set_role_mode(False)
        self._status_timer.start()
        self.show_roles()
        self.show()
        from rem_card.ui.shared.custom_message_box import CustomMessageBox
        dialog = CustomMessageBox(
            "Обновление RemCard",
            "Не удалось запустить обновление. Программа остаётся открытой. Повторите попытку позже.",
            parent=self,
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _exit_update_failed(self, exc):
        lifecycle_event("unified_exit_update_check_failed", error_class=type(exc).__name__)
        self._exit_update_checked = True
        self.close()

    def _save_geometry(self, key):
        if self._transition.running:
            return
        self.settings.setValue(key + "/geometry", self.saveGeometry())
        self.settings.setValue(key + "/maximized", self.isMaximized() or getattr(self, '_is_custom_maximized', False))
        normal = (getattr(self, '_custom_normal_geometry', self.normalGeometry())
                  if getattr(self, '_is_custom_maximized', False) else self.normalGeometry())
        self.settings.setValue(key + "/normal_rect", normal)

    def _animate_page(self, page, key, role_mode, finished, maximize_default=False, defer_page=False):
        from PySide6.QtCore import QRect
        normal = self.settings.value(key + "/normal_rect")
        if not isinstance(normal, QRect) or not normal.isValid():
            probe = QWidget()
            geometry = self.settings.value(key + "/geometry")
            restored = bool(geometry) and probe.restoreGeometry(geometry)
            normal = probe.normalGeometry() if restored else QRect()
            probe.deleteLater()
        screen = QApplication.screenAt(normal.center()) if normal.isValid() else self.screen()
        available = (screen or self.screen()).availableGeometry()
        if not normal.isValid():
            normal = QRect(0, 0, min(1360, available.width()), min(820, available.height()))
            normal.moveCenter(available.center())
        normal.setWidth(min(available.width(), max(self.minimumWidth(), normal.width())))
        normal.setHeight(min(available.height(), max(self.minimumHeight(), normal.height())))
        normal.moveLeft(max(available.left(), min(normal.left(), available.right() - normal.width() + 1)))
        normal.moveTop(max(available.top(), min(normal.top(), available.bottom() - normal.height() + 1)))
        maximized = self.settings.value(key + "/maximized", maximize_default, type=bool)

        # QStackedLayout resizes hidden pages too. Keep the clinical page
        # outside the stack during the live chooser resize, while retaining
        # its QObject parent and runtime ownership until admission/drain ends.
        if self.role_window is not None:
            self.stack.removeWidget(self.role_window)
            self.role_window.hide()

        def prepare():
            if defer_page:
                return
            self.entry_chrome.set_role_mode(role_mode)
            if self.stack.indexOf(page) < 0:
                self.stack.addWidget(page)
            self.stack.setCurrentWidget(page)

        self._transition.start(available if maximized else normal, prepare, finished,
                               maximized=maximized, normal_rect=normal,
                               prepare_before_resize=not role_mode)

    def _restore_geometry(self, key, maximize_default=False):
        self._is_custom_maximized = False
        maximized = self.settings.value(key + "/maximized", maximize_default, type=bool)
        geometry = self.settings.value(key + "/geometry")
        if geometry:
            self.restoreGeometry(geometry)
        else:
            screen = self.screen().availableGeometry()
            self.resize(min(1360, screen.width()), min(820, screen.height()))
        if maximized:
            self.showMaximized()
        else:
            self.showNormal()

    def _set_exit_stage(self, stage, message):
        if self._exit_started is not None:
            record_exit_stage(stage, role=self.role, session_id=self.session_id)
        if self._exit_guard is not None:
            self._exit_guard.set_stage(stage)

    @property
    def _is_closing(self):
        # The single-instance server addresses this shell, not the embedded role.
        return self._pending_exit or self._closing

    def _begin_application_exit(self):
        self._pending_exit = True
        if self._exit_started is not None:
            return
        self._exit_started = time.monotonic()
        record_exit_stage("exit_started", role=self.role, session_id=self.session_id)
        if self._exit_guard is not None:
            self._exit_guard.arm("shutdown")
        self._status_timer.stop()
        if self._network_logs is not None:
            self._network_logs.on_access(False)
        # Hide immediately, but keep the event loop and runtime alive until
        # accepted writes, leases and background workers finish. The next launch
        # can observe the shutdown independently of this event loop.
        self._transition.cancel()
        self.hide()
        self.stack.setEnabled(False)
        self._set_exit_stage("shutdown", "Закрытие RemCard…")

    def _cancel_exit_deadline(self):
        record_exit_stage("deadline_disarmed")
        if self._exit_guard is not None:
            self._exit_guard.disarm()
        self._exit_started = None
        self.statusBar().clearMessage()
        self.statusBar().hide()

    def request_application_exit(self, confirmed=False):
        if self._exit_started is not None and not confirmed:
            return
        if not confirmed:
            record_exit_stage("requested", role=self.role, session_id=self.session_id)
        if self._leaving:
            self._begin_application_exit()
            return
        if not confirmed:
            from rem_card.ui.shared.custom_message_box import CustomMessageBox
            record_exit_stage("confirmation_open", role=self.role, session_id=self.session_id)
            if CustomMessageBox.question(self, "Выход из программы",
                                         "Вы действительно хотите выйти из программы?") != QMessageBox.Yes:
                record_exit_stage("cancelled")
                self._pending_exit = False
                return
            record_exit_stage("confirmation_accepted", role=self.role, session_id=self.session_id)
        if self.container is not None:
            if self._defer_clinical_intake_exit(lambda: self.request_application_exit(confirmed=True)):
                return
            self._begin_application_exit()
            self.request_role_exit(force=True)
        else:
            self._begin_application_exit()
            self.close()

    def closeEvent(self, event):
        if self._exit_started is not None and getattr(event, "spontaneous", lambda: False)():
            event.ignore()
            return
        if self._entry_cancel is not None and self.container is None:
            event.ignore()
            self._begin_application_exit()
            self.cancel_role_entry()
            return
        if self.container is not None:
            event.ignore()
            self.request_application_exit()
            return
        if self._busy or self._leaving:
            event.ignore()
            self._begin_application_exit()
            return
        self._begin_application_exit()
        if self._update_launch_in_flight:
            event.ignore()
            return
        if (self.root and not self._exit_update_checked and not self._update_requested
                and not self._restart and not self._suppress_exit_update and not self._central_unavailable):
            event.ignore()
            self._closing = True
            self._status_timer.stop()
            self._exit_update_checked = True
            record_exit_stage("update_check")
            from rem_card.app.main import _find_startup_update_candidate
            self._async(_find_startup_update_candidate, self._exit_update_found, self._exit_update_failed)
            return
        self._status_timer.stop()
        self._closing = True
        if self._workers or self._exclusive_pending:
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        if not self.entry_chrome.role_mode:
            self._save_geometry("shell")
        self._status_timer.stop()
        if self.exclusive:
            self._release_exclusive_for_exit()
            event.ignore()
            return
        if self._opblock_sync is not None and not self._opblock_sync_close_pending:
            event.ignore()
            self._opblock_sync_close_pending = True

            def sync_closed():
                self._opblock_sync = None
                self._opblock_sync_close_pending = False
                self.close()

            self._opblock_sync.begin_close(lambda: QTimer.singleShot(0, self, sync_closed))
            return
        if self._restart:
            from rem_card.app.main import _launch_requested_restart
            launch_options = {"breakaway": True} if getattr(self._exit_guard, "handoff_breakaway", False) else {}
            if self._restart_resume_role:
                launch_options["resume_role"] = self._restart_resume_role
            launched = _launch_requested_restart(**launch_options)
        elif self._candidate and self._update_requested:
            if not self._update_launch_ready:
                event.ignore()
                self._start_update_launch()
                return
            launched = True
        else:
            launched = True
        if not launched:
            event.ignore()
            self._cancel_exit_deadline()
            self._closing = self._restart = self._update_requested = self._pending_exit = False
            self.stack.setEnabled(True)
            self.entry_chrome.set_role_mode(False)
            self._status_timer.start()
            self.show_roles()
            self.show()
            QMessageBox.warning(self, "RemCard", "Не удалось запустить перезапуск или обновление. Программа остаётся открытой.")
            return
        self._hide_update_launch_dialog()
        record_exit_stage("quit_requested", restart=self._restart, update_requested=self._update_requested,
                          update_suppressed=self._suppress_exit_update, central_unavailable=self._central_unavailable)
        event.accept()
        QApplication.quit()

    def _release_exclusive_for_exit(self):
        if self._exclusive_release_pending:
            return
        self._exclusive_release_pending = True
        lease = self.exclusive
        self._set_exit_stage("release_exclusive", "Освобождение доступа обслуживания…")

        def finished(error=None):
            self._exclusive_release_pending = False
            self.exclusive = None
            if error is not None:
                self._release_failed(error)
            self.close()

        self._async(lease.release, lambda _: finished(), finished)
