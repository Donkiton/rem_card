from datetime import datetime
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QTimer, Signal, Qt, Slot

from rem_card.app.db_availability import (
    DirectCentralFailureEvent,
    set_database_unavailable_warnings_suppressed,
    subscribe_direct_central_failure,
)
from rem_card.app.db_access_classifier import classify_database_access, classify_database_access_error
from rem_card.app.foreground_activity import should_defer_for_foreground_resume
from rem_card.app.logger import logger
from rem_card.app.local_metrics import record_metric
from rem_card.app.network_write_worker import NetworkWriteWorkerTimeout
from rem_card.app.clinical_timing import ClinicalTiming, mark_outcome_fields
from rem_card.app.sqlite_shared import LocalWriteQueue, OPBLOCK_INTERACTIVE_WRITE_LOCK_TIMEOUT_MS
from rem_card.app.write_operation_diagnostics import (
    current_write_diagnostic_context, write_diagnostic_fields, write_diagnostic_scope,
    note_accepted_outcome, safe_write_metric, write_error_fields, write_operation_family,
)
from rem_card.app.runtime_outage import (
    RuntimeNetworkOutageWriteBlockedError,
    runtime_outage_transition_allowed,
)
from rem_card.services.clinical_validation import ClinicalValidationError
from rem_card.services.data_update_monitor import DataUpdateMonitor
from rem_card.services.clinical_write import (
    ClinicalJournalUnavailable, ClinicalWrite, ClinicalWriteCoordinator,
    clinical_action_context, clinical_action_label, is_retryable_clinical_failure,
)
from rem_card.services.sync_coordinator import SyncCoordinator
from rem_card.data.dao.patient_status_dao import InitialStatusOutcome


OPBLOCK_SHADOW_MIRROR_MAX_ATTEMPTS = 3
OPBLOCK_SHADOW_MIRROR_RETRY_DELAYS_MS = (1000, 5000)


class EmergencyWorkPausedError(RuntimeError):
    pass


def _sanitize_diagnostic_message(exc: Exception, *, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(exc or "")).strip()
    return text[:limit]


def _operblock_description_context(description: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    text = str(description or "")
    payload = dict(metadata or {})
    numbers = [int(match) for match in re.findall(r":(\d+)", text)]
    operation_case_id = payload.get("operation_case_id")
    admission_id = payload.get("admission_id")
    if operation_case_id in ("", 0):
        operation_case_id = None
    if admission_id in ("", 0):
        admission_id = None
    if operation_case_id is None:
        operation_case_id = numbers[0] if numbers and "operation_case" in text else None
    if admission_id is None:
        admission_id = numbers[0] if numbers and "admission" in text else None
    if operation_case_id is None and text.startswith(("operblock_undo_last:", "operblock_release_operation_table:")):
        operation_case_id = numbers[0] if numbers else None
    return {
        "operation_case_id": operation_case_id,
        "admission_id": admission_id,
        "table_code": str(payload.get("table_code") or ""),
        "request_id": str(payload.get("request_id") or ""),
    }


class DataService(QObject):
    write_failed = Signal(str)
    write_finished = Signal(str)
    changes_detected = Signal(dict)
    network_outage_detected = Signal(dict)
    local_replica_sync_failed = Signal()
    restore_probe_status = Signal(dict)
    _success_callback_requested = Signal(object, object)
    _error_callback_requested = Signal(object, object)

    def __init__(self, db_manager, *, monitor_enabled: bool = True):
        super().__init__()
        self.db = db_manager
        self._queue = LocalWriteQueue(logger=logger)
        self._monitor_enabled = bool(monitor_enabled)
        self._monitor = DataUpdateMonitor(self, enabled=self._monitor_enabled)
        self._sync_coordinator = SyncCoordinator()
        self._poll_maintenance_tasks: list[Callable[[], Any]] = []
        self._emergency_standby_scheduler = None
        self._emergency_restore_probe_scheduler = None
        self._shutting_down = False
        self._runtime_role = None
        self._network_outage_detected = False
        self._network_outage_info: dict[str, Any] = {}
        self._last_failure_category = ""
        self._unconfirmed_write_count = 0
        self._unknown_active_write = False
        self._opblock_shadow_mirror_lock = threading.Lock()
        self._opblock_shadow_mirror_active: dict[str, Any] | None = None
        self._opblock_shadow_mirror_deferred_lock = threading.Lock()
        self._opblock_shadow_mirror_deferred: list[dict[str, Any]] = []
        self._outage_signal_emitted = False
        self._last_runtime_outage_shutdown_result = ""
        self._last_runtime_outage_queue_settled = None
        self._direct_central_failure_unsubscribe = None
        self._emergency_pause_lock = threading.RLock()
        self._emergency_pause_state: dict[str, Any] | None = None
        self._emergency_write_submissions = 0
        self._poll_maintenance_active = 0
        self._write_outcome_lock = threading.RLock()
        self._write_outcome_condition = threading.Condition(self._write_outcome_lock)
        self._write_outcome_registry: dict[str, dict[str, Any]] = {}
        self._active_write_submissions = 0
        self._write_admission_open = True
        self._runtime_session_id = uuid.uuid4().hex
        self._clinical_writes = None
        self._clinical_journal_error = None
        self._clinical_intake = None
        self._clinical_submission_lock = threading.Lock()
        self._clinical_intake_pending = 0
        self._clinical_intake_notices: dict[int, str] = {}
        self._clinical_intake_failures = 0
        self._clinical_recovery_cancel = threading.Event()
        self._clinical_recovery_lock = threading.Lock()
        self._clinical_recovery_waiters = []
        self._monitor.changes_detected.connect(self._emit_coordinated_changes, Qt.QueuedConnection)
        self._monitor.monitor_error.connect(self._handle_monitor_error, Qt.QueuedConnection)
        self._success_callback_requested.connect(self._dispatch_success_callback, Qt.QueuedConnection)
        self._error_callback_requested.connect(self._dispatch_error_callback, Qt.QueuedConnection)
        if self._uses_direct_central_runtime():
            set_database_unavailable_warnings_suppressed(False)
            self._direct_central_failure_unsubscribe = subscribe_direct_central_failure(
                self._handle_direct_central_failure
            )
        self._monitor.start()
        if hasattr(self.db, "set_local_replica_failure_callback"):
            self.db.set_local_replica_failure_callback(
                self._handle_local_replica_sync_failure
            )

    def set_runtime_role(self, role: str | None):
        self._runtime_role = str(role or "").strip().lower() or None

    def configure_clinical_writes(self, facade, role: str, *, journal_path=None) -> None:
        if role not in {"doctor", "nurse"} or not self._uses_direct_central_runtime():
            return
        from pathlib import Path

        from rem_card.app.clinical_write_journal import ClinicalWriteJournal, database_generation
        from rem_card.app.runtime_paths import get_local_cache_dir

        try:
            path = journal_path or Path(get_local_cache_dir()).parent / "clinical-writes" / "pending.db"
            generation = database_generation(self.db.db_path)
            journal = ClinicalWriteJournal(path, self.db.db_path, role, defer_if_busy=True)
            self._clinical_writes = ClinicalWriteCoordinator(self.db, facade, journal, generation, role, self._terminal_write_state)
            if self._clinical_intake is None:
                self._clinical_intake = ThreadPoolExecutor(max_workers=1, thread_name_prefix="RemCardClinicalIntake")
            self._clinical_journal_error = None
        except Exception as exc:
            self._clinical_journal_error = ClinicalJournalUnavailable("Локальный журнал записей RemCard недоступен.")
            logger.warning("Clinical write journal initialization failed (%s)", type(exc).__name__)

    def recover_clinical_writes(self, on_success=None, on_error=None) -> bool:
        coordinator = self._clinical_writes
        if coordinator is None:
            if self._clinical_journal_error is not None and on_error:
                self._error_callback_requested.emit(on_error, self._clinical_journal_error)
            return False
        cancel = self._clinical_recovery_cancel
        with self._clinical_recovery_lock:
            if self._shutting_down or cancel.is_set():
                return False
            self._clinical_recovery_waiters.append((on_success, on_error))
            if len(self._clinical_recovery_waiters) > 1:
                return True

        def verify_interrupted_writes():
            result = None
            error = None
            try:
                result = coordinator.recover(is_cancelled=cancel.is_set)
            except Exception as exc:
                error = exc
            finally:
                with self._clinical_recovery_lock:
                    waiters, self._clinical_recovery_waiters = self._clinical_recovery_waiters, []
            for success, failure in waiters:
                if cancel.is_set():
                    return
                if error is None and success is not None:
                    self._success_callback_requested.emit(success, result)
                elif error is not None and failure is not None:
                    self._error_callback_requested.emit(failure, error)

        threading.Thread(target=verify_interrupted_writes, daemon=True, name="RemCardClinicalRecovery").start()
        return True

    def retry_recovered_clinical_write(self, operation_id, on_success=None, on_error=None) -> bool:
        coordinator = self._clinical_writes
        if coordinator is None:
            return False
        try:
            action = coordinator.recovered_action(operation_id)
            if action is None:
                raise ClinicalJournalUnavailable("Эту запись сейчас нельзя повторить.")
        except Exception as exc:
            if on_error:
                self._error_callback_requested.emit(on_error, exc)
            return False
        return self.enqueue_write(f"clinical_retry:{action.method}", action, on_success, on_error)

    def discard_recovered_clinical_write(self, operation_id: str) -> bool:
        coordinator = self._clinical_writes
        return coordinator is not None and coordinator.discard(operation_id, recovered=True)

    def set_runtime_session(self, session_id: str, role: str | None = None) -> None:
        """Attach shell identity to future write diagnostics."""
        DataService._ensure_write_registry(self)
        with self._write_outcome_condition:
            normalized = str(session_id or "").strip()
            if normalized:
                self._runtime_session_id = normalized
            if role is not None:
                self._runtime_role = str(role or "").strip().lower() or None

    def _ensure_write_registry(self) -> None:
        # A few focused legacy tests use a SimpleNamespace harness instead of
        # calling __init__.  Lazy initialization keeps those method-level tests
        # representative without weakening the real constructor path.
        if hasattr(self, "_write_outcome_condition"):
            return
        lock = threading.RLock()
        self._write_outcome_lock = lock
        self._write_outcome_condition = threading.Condition(lock)
        self._write_outcome_registry = {}
        self._active_write_submissions = 0
        self._write_admission_open = not bool(getattr(self, "_shutting_down", False))
        self._runtime_session_id = uuid.uuid4().hex

    def _begin_write_submission(self) -> bool:
        DataService._ensure_write_registry(self)
        with self._write_outcome_condition:
            if bool(getattr(self, "_shutting_down", False)) or not self._write_admission_open:
                return False
            self._active_write_submissions += 1
            return True

    def _finish_write_submission(self) -> None:
        DataService._ensure_write_registry(self)
        with self._write_outcome_condition:
            self._active_write_submissions = max(0, self._active_write_submissions - 1)
            self._write_outcome_condition.notify_all()

    def _register_accepted_write(self, description: str, metadata: dict | None = None) -> str:
        DataService._ensure_write_registry(self)
        operation_id = uuid.uuid4().hex
        now = datetime.now().astimezone().isoformat(timespec="milliseconds")
        with self._write_outcome_condition:
            self._write_outcome_registry[operation_id] = {
                "operation_id": operation_id,
                "description": str(description or ""),
                "state": "pending",
                "session_id": str(getattr(self, "_runtime_session_id", "") or ""),
                "role": str(getattr(self, "_runtime_role", "") or ""),
                "accepted_at": now,
                "completed_at": None,
                "error_class": "",
                "diagnostic_started": time.perf_counter(),
                "diagnostic_context": write_diagnostic_fields({
                    "session_id": str(getattr(self, "_runtime_session_id", "") or ""),
                    "role": str(getattr(self, "_runtime_role", "") or ""),
                    **(metadata or {}), "accepted_write_id": operation_id}),
            }
        DataService._record_write_outcome_metric(self, operation_id, "pending")
        return operation_id

    def _record_write_outcome_metric(self, operation_id: str, state: str, *, mark_fields=None) -> None:
        try:
            with self._write_outcome_condition:
                outcome = dict(self._write_outcome_registry.get(operation_id) or {})
            fields = dict(outcome.get("diagnostic_context") or {})
            current = current_write_diagnostic_context()
            if current.get("accepted_write_id") == operation_id:
                fields.update(current)
            if fields.get("operation_id"):
                fields["clinical_operation_id"] = fields["operation_id"]
            fields["operation_id"] = operation_id  # Preserve the accepted-outcome event's identity.
            fields["accepted_write_id"] = operation_id
            fields.update(outcome.get("diagnostic_error") or {})
            fields.update(mark_fields or {})
            started = outcome.get("diagnostic_started")
            record_metric(
                "accepted_write_outcome",
                1,
                force_flush=state == "unknown",
                **fields,
                operation_name=write_operation_family(outcome.get("description")),
                elapsed_ms=round((time.perf_counter() - started) * 1000.0, 3) if started is not None else None,
                result=state,
            )
        except Exception:
            pass

    def _set_write_outcome(self, operation_id: str, state: str, exc: Exception | None = None, *, mark_fields=None) -> None:
        if state not in {"committed", "failed", "unknown"}:
            raise ValueError(f"Unsupported terminal write state: {state}")
        DataService._ensure_write_registry(self)
        changed = False
        with self._write_outcome_condition:
            current = self._write_outcome_registry.get(operation_id)
            if current is None:
                logger.error("Accepted-write outcome is missing for operation_id=%s", operation_id)
                return
            # Unknown is deliberately sticky.  A later timeout retry or UI
            # callback cannot silently turn an unconfirmed write into success.
            if current.get("state") != "pending":
                return
            current["state"] = state
            current["completed_at"] = datetime.now().astimezone().isoformat(timespec="milliseconds")
            current["error_class"] = type(exc).__name__ if exc is not None else ""
            current["diagnostic_error"] = write_error_fields(exc)
            changed = True
            if state == "unknown":
                self._unknown_active_write = True
            self._write_outcome_condition.notify_all()
        if changed:
            note_accepted_outcome(operation_id, state)
            DataService._record_write_outcome_metric(self, operation_id, state, mark_fields=mark_fields)

    @staticmethod
    def _terminal_write_state(exc: Exception) -> str:
        if getattr(exc, "outcome_unknown", None) is True:
            # A failed rollback/acknowledgement is not a confirmed failure.
            return "unknown"
        if isinstance(exc, NetworkWriteWorkerTimeout):
            return "unknown" if bool(exc.outcome_unknown) else "failed"
        classification = classify_database_access(exc)
        if runtime_outage_transition_allowed(classification.category):
            # Once execution has reached the database, loss of the network can
            # hide the commit acknowledgement.  Treat that as unknown even
            # when an older database adapter did not raise the richer worker
            # timeout type.
            return "unknown"
        return "failed"

    def write_outcomes(self) -> list[dict[str, Any]]:
        DataService._ensure_write_registry(self)
        with self._write_outcome_condition:
            return [dict(outcome) for outcome in self._write_outcome_registry.values()]

    def unsettled_writes(self) -> list[dict[str, Any]]:
        return [
            outcome
            for outcome in DataService.write_outcomes(self)
            if outcome.get("state") in {"pending", "unknown"}
        ]

    def has_unsettled_writes(self) -> bool:
        return bool(self.unsettled_writes())

    def _wait_for_write_submissions(self, timeout: float) -> bool:
        DataService._ensure_write_registry(self)
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        with self._write_outcome_condition:
            while self._active_write_submissions > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._write_outcome_condition.wait(remaining)
            return True

    def clinical_intake_exit_state(self) -> tuple[bool, bool, int]:
        with self._write_outcome_condition:
            # Shutdown suppresses both queued and future Qt callbacks. The outage
            # dialog takes ownership of all notices that were not yet displayed.
            waiting = bool(self._clinical_intake_notices) and not self._shutting_down
            return bool(self._clinical_intake_pending), waiting, self._clinical_intake_failures

    def take_shutdown_intake_notices(self) -> tuple[str, ...]:
        with self._write_outcome_condition:
            if not self._shutting_down:
                return ()
            notices = tuple(item for item in self._clinical_intake_notices.values() if item)
            self._clinical_intake_notices.clear()
            return notices

    def _notify_clinical_intake_error(self, callback, exc, action, description) -> None:
        # Never read the unavailable database, or retain the payload or callback
        # in the shutdown report. A rejected retry can already be journaled.
        label = clinical_action_label(str(description or ""))
        try:
            context, _ = clinical_action_context(action.method, action.args, action.kwargs)
            if "admission_id" in context:
                label += f" · Карта №{context['admission_id']}"
            if context.get("detail"):
                label += f" · {context['detail']}"
        except Exception:
            logger.warning("Clinical intake notice details unavailable")
        status = "Повтор не принят" if getattr(action, "is_journaled", False) else "Не попало в журнал"
        with self._write_outcome_condition:
            self._clinical_intake_failures += 1
            notice_id = self._clinical_intake_failures
            self._clinical_intake_notices[notice_id] = f"{status} — {label}"
            if self._shutting_down:
                return

        def display(error):
            with self._write_outcome_condition:
                if self._shutting_down:
                    return
                # The modal callback may itself process an outage signal.
                self._clinical_intake_notices[notice_id] = ""
            try:
                if callback is not None:
                    callback(error)
            finally:
                with self._write_outcome_condition:
                    self._clinical_intake_notices.pop(notice_id, None)

        self._error_callback_requested.emit(display, exc)

    def _uses_direct_central_runtime(self) -> bool:
        runtime_context = getattr(self.db, "runtime_context", None)
        return str(getattr(runtime_context, "mode", "") or "") == "network"

    def _handle_direct_central_failure(self, event: DirectCentralFailureEvent) -> bool:
        """Route direct central failures even when a caller later swallows them."""
        if not self._uses_direct_central_runtime():
            return False
        if event.runtime_mode and event.runtime_mode != "network":
            return False
        own_path = str(getattr(self.db, "db_path", "") or "")
        if own_path and event.database_path:
            import os

            if os.path.normcase(os.path.abspath(own_path)) != os.path.normcase(os.path.abspath(event.database_path)):
                return False
        if self._shutting_down or self._network_outage_detected:
            return True
        self._handle_database_access_failure(
            event.wrapped,
            source=f"direct_central:{event.context}",
        )
        return True

    def _handle_local_replica_sync_failure(
        self,
        snapshot: dict[str, Any] | None,
    ) -> None:
        if self._shutting_down or self._network_outage_detected:
            return
        payload = dict(snapshot or {})
        failure_count = int(payload.get("consecutive_failures") or 0)
        if failure_count != 3:
            return
        # Локальная реплика — необязательный кэш чтения. Только прямая ошибка
        # центральной БД может переводить работающую программу в аварийный режим.
        error = str(payload.get("last_sync_error") or "")
        error_class = str(payload.get("last_sync_error_class") or "")
        record_metric(
            "local_replica_failure_did_not_trigger_network_outage",
            1,
            force_flush=True,
            error_class=error_class or "unknown",
            consecutive_failures=failure_count,
            error_message_sanitized=_sanitize_diagnostic_message(
                RuntimeError(error or error_class or "неизвестная ошибка")
            ),
        )
        logger.warning(
            "Local replica is degraded after %s consecutive failures; "
            "keeping central database runtime active until a direct central "
            "access failure is observed: %s",
            failure_count,
            error or error_class or "unknown error",
        )
        self.local_replica_sync_failed.emit()

    def get_data_version(self) -> int:
        return self.db.get_data_version()

    def get_latest_change_id(self, admission_id: Optional[int] = None, include_global: bool = True) -> int:
        return self.db.get_latest_change_id(admission_id=admission_id, include_global=include_global)

    def get_observed_change_state(self) -> Optional[dict[str, Any]]:
        if not self._monitor:
            return None
        return self._monitor.get_change_state()

    def set_change_monitor_enabled(self, enabled: bool):
        enabled = bool(enabled)
        if enabled and bool(getattr(self, "_network_outage_detected", False)):
            return
        self._monitor_enabled = enabled
        if self._monitor:
            self._monitor.set_enabled(self._monitor_enabled)

    def is_change_monitor_enabled(self) -> bool:
        if self._monitor:
            return bool(self._monitor.is_enabled())
        return bool(self._monitor_enabled)

    def pause_for_database_rotation(self, timeout_sec: float = 5.0) -> dict[str, Any]:
        if self._shutting_down:
            return {
                "ok": False,
                "reason": "data_service_shutting_down",
            }
        if not self.is_write_queue_idle():
            return {
                "ok": False,
                "reason": "write_queue_busy",
                "write_queue": self.get_write_queue_state(),
            }

        monitor_was_enabled = self.is_change_monitor_enabled()
        if monitor_was_enabled and self._monitor:
            paused = self._monitor.pause_and_wait(timeout_sec)
            if not paused:
                self.set_change_monitor_enabled(True)
                return {
                    "ok": False,
                    "reason": "monitor_pause_timeout",
                    "timeout_sec": float(timeout_sec),
                }
        return {
            "ok": True,
            "monitor_was_enabled": bool(monitor_was_enabled),
        }

    def resume_after_database_rotation(self, token: dict[str, Any] | None = None) -> None:
        if self._shutting_down or self._network_outage_detected:
            return
        if bool(dict(token or {}).get("monitor_was_enabled")):
            self.set_change_monitor_enabled(True)
            self.request_immediate_refresh(
                force_emit=True,
                source="database_rotation_resume",
            )

    def is_network_outage_detected(self) -> bool:
        return bool(self._network_outage_detected)

    def get_write_queue_state(self) -> dict[str, Any]:
        queue = self._queue
        pending_count = getattr(queue, "pending_count", lambda: 0)
        active_count = getattr(queue, "active_count", lambda: 0)
        accepting = getattr(queue, "is_accepting", lambda: True)
        outcomes = DataService.write_outcomes(self)
        unsettled = [outcome for outcome in outcomes if outcome.get("state") in {"pending", "unknown"}]
        DataService._ensure_write_registry(self)
        with self._write_outcome_condition:
            submission_count = int(self._active_write_submissions)
        return {
            "idle": bool(queue.is_idle()),
            "shutting_down": bool(self._shutting_down),
            "pending_count": int(pending_count()),
            "active_write_in_progress": int(active_count()) > 0,
            "active_count": int(active_count()),
            "accepting": bool(accepting()),
            "last_failure_category": str(self._last_failure_category or ""),
            "network_outage_detected": bool(self._network_outage_detected),
            "unconfirmed_write_count": int(self._unconfirmed_write_count),
            "unknown_active_write": bool(self._unknown_active_write),
            "queue_shutdown_result": str(self._last_runtime_outage_shutdown_result or ""),
            "queue_settled": self._last_runtime_outage_queue_settled,
            "accepted_write_count": len(outcomes),
            "unsettled_write_count": len(unsettled),
            "write_submission_count": submission_count,
        }

    def fetch_changes_since(self, last_change_id: int, admission_id: Optional[int] = None, include_global: bool = True):
        return self.db.fetch_changes_since(
            last_change_id=last_change_id,
            admission_id=admission_id,
            include_global=include_global,
        )

    def get_latest_settings_change_id(self) -> int:
        from rem_card.services.settings.settings_service import get_settings_service

        return get_settings_service().latest_change_id()

    def fetch_settings_changes_since(self, last_change_id: int) -> list[dict[str, Any]]:
        from rem_card.services.settings.settings_service import get_settings_service

        return get_settings_service().fetch_changes_since(last_change_id, refresh_app_settings=True)

    def get_changed_entities_since(
        self,
        last_change_id: int,
        admission_id: Optional[int] = None,
        include_global: bool = True,
    ) -> set[str]:
        return self.db.get_changed_entities_since(
            last_change_id=last_change_id,
            admission_id=admission_id,
            include_global=include_global,
        )

    def add_poll_maintenance_task(self, task: Callable[[], Any]):
        if task not in self._poll_maintenance_tasks:
            self._poll_maintenance_tasks.append(task)

    def set_emergency_standby_scheduler(self, scheduler):
        self._emergency_standby_scheduler = scheduler
        if scheduler is None:
            return
        self.write_finished.connect(self._request_emergency_standby_after_write, Qt.QueuedConnection)
        self.changes_detected.connect(self._request_emergency_standby_after_changes, Qt.QueuedConnection)
        self.add_poll_maintenance_task(self._request_emergency_standby_on_idle)

    def set_emergency_restore_probe_scheduler(self, scheduler):
        self._emergency_restore_probe_scheduler = scheduler
        if scheduler is None:
            return
        self.write_finished.connect(self._request_emergency_restore_probe_after_write, Qt.QueuedConnection)

    def emit_restore_probe_status(self, payload: dict[str, Any]):
        if self._shutting_down:
            return
        self.restore_probe_status.emit(dict(payload or {}))

    def run_poll_maintenance_tasks(self):
        with self._emergency_pause_lock:
            if (
                self._emergency_pause_state is not None
                or self._shutting_down
                or bool(getattr(self, "_network_outage_detected", False))
            ):
                return
            self._poll_maintenance_active += 1
        try:
            for task in list(self._poll_maintenance_tasks):
                if self._shutting_down or bool(getattr(self, "_network_outage_detected", False)):
                    break
                task_name = str(getattr(task, "__name__", "") or "poll_maintenance")
                decision = should_defer_for_foreground_resume(
                    task_name,
                    source="data_service_poll",
                    write_queue_idle=self.is_write_queue_idle(),
                    active_foreground_action=False,
                )
                if decision.get("defer"):
                    continue
                try:
                    task()
                except Exception as exc:
                    logger.warning("DataService poll maintenance task failed: %s", exc, exc_info=True)
        finally:
            with self._emergency_pause_lock:
                self._poll_maintenance_active = max(0, self._poll_maintenance_active - 1)

    def run_write(self, description: str, operation: Callable):
        nested_clinical = getattr(self.db, "has_active_clinical_transaction", None)
        if callable(nested_clinical) and nested_clinical() is True:
            # The journaled command already owns admission, its deadline, and the final outcome.
            return self.db.run_write_operation(operation, source=description)
        if not DataService._begin_write_submission(self):
            raise RuntimeError("Application is shutting down; synchronous write rejected")
        accepted_write_id: str | None = None
        try:
            with self._emergency_write_submission_scope():
                if self._reject_write_if_emergency_paused(description):
                    raise EmergencyWorkPausedError(
                        "Аварийные фоновые записи временно приостановлены до завершения подтверждения."
                    )
                if self._reject_write_if_outage(description):
                    raise RuntimeNetworkOutageWriteBlockedError(
                        "Сетевая база недоступна; запись заблокирована до перезапуска."
                    )
                operation_uuid = self._record_operblock_write_intent(description)
                metadata = self._opblock_interactive_write_metadata(description)
                accepted_write_id = DataService._register_accepted_write(self, description, metadata)
                metadata["accepted_write_id"] = accepted_write_id
                metadata.setdefault("session_id", str(getattr(self, "_runtime_session_id", "") or ""))
                metadata.setdefault("role", str(getattr(self, "_runtime_role", "") or ""))
                if operation_uuid:
                    metadata["operation_id"] = operation_uuid
                try:
                    with self._write_metadata_context(metadata):
                        result = self.db.run_write_operation(operation, source=description)
                except Exception as exc:
                    DataService._set_write_outcome(
                        self,
                        accepted_write_id,
                        DataService._terminal_write_state(exc),
                        exc,
                    )
                    self._mark_operblock_write_outcome(operation_uuid, description, exc)
                    self._handle_database_access_failure(exc, source=description, write_description=description)
                    raise
                # Terminal registry state precedes Qt signals, refresh requests,
                # local mirrors, and every user callback.
                DataService._set_write_outcome(self, accepted_write_id, "committed")
                self._mark_operblock_write_remote_committed(operation_uuid, description)
                if not DataService._is_initial_status_noop(description, result):
                    self.write_finished.emit(description)
                if DataService._should_refresh_after_write(description, result):
                    self.request_immediate_refresh(force_emit=True, source=description)
                self._mirror_operblock_write_after_commit(
                    description,
                    operation_uuid=operation_uuid,
                    context=_operblock_description_context(description, metadata),
                )
                return result
        finally:
            DataService._finish_write_submission(self)

    def is_write_queue_idle(self) -> bool:
        return bool(self._queue.is_idle())

    def _is_emergency_runtime(self) -> bool:
        runtime_context = getattr(self.db, "runtime_context", None)
        return str(getattr(runtime_context, "mode", "") or "") == "emergency"

    @contextmanager
    def _emergency_write_submission_scope(self):
        # Cover the interval between passing the pause gate and actually
        # submitting to the queue (and the whole synchronous write).
        with self._emergency_pause_lock:
            self._emergency_write_submissions = getattr(self, "_emergency_write_submissions", 0) + 1
        try:
            yield
        finally:
            with self._emergency_pause_lock:
                self._emergency_write_submissions -= 1

    def _reject_write_if_emergency_paused(self, description: str) -> bool:
        with self._emergency_pause_lock:
            paused = self._emergency_pause_state is not None
        if not paused:
            return False
        exc = EmergencyWorkPausedError(
            "Аварийные фоновые записи временно приостановлены до завершения подтверждения."
        )
        logger.info("Write rejected during reversible emergency pause for %s", description)
        self.write_failed.emit(f"{description}: {exc}")
        return True

    def pause_emergency_work(self, timeout_sec: float = 5.0) -> dict[str, Any]:
        """Pause emergency background work and drain accepted clinical writes."""
        if not self._is_emergency_runtime():
            return {"ok": False, "reason": "runtime_not_emergency"}
        if self._shutting_down:
            return {"ok": False, "reason": "shutting_down"}

        timeout = max(0.0, float(timeout_sec or 0.0))
        started = time.monotonic()
        with self._emergency_pause_lock:
            if self._emergency_pause_state is not None:
                existing = dict(self._emergency_pause_state)
                return {
                    "ok": bool(existing.get("ready")),
                    "reason": "already_paused" if existing.get("ready") else "pause_in_progress",
                    "token": existing["token"],
                    "queue_idle": self.is_write_queue_idle(),
                }
            monitor_was_enabled = bool(
                self._monitor is not None
                and getattr(self._monitor, "is_enabled", lambda: False)()
            )
            token = uuid.uuid4().hex
            self._emergency_pause_state = {
                "token": token,
                "monitor_was_enabled": monitor_was_enabled,
                "ready": False,
            }

        monitor_paused = True
        if self._monitor is not None and monitor_was_enabled:
            remaining = max(0.0, timeout - (time.monotonic() - started))
            pause_and_wait = getattr(self._monitor, "pause_and_wait", None)
            if callable(pause_and_wait):
                monitor_paused = bool(pause_and_wait(remaining))
            else:
                self._monitor.set_enabled(False)

        deadline = started + timeout
        while monitor_paused and time.monotonic() < deadline:
            with self._emergency_pause_lock:
                maintenance_idle = (self._poll_maintenance_active <= 0
                                    and getattr(self, "_emergency_write_submissions", 0) == 0)
            if self.is_write_queue_idle() and maintenance_idle:
                break
            time.sleep(0.01)
        queue_idle = self.is_write_queue_idle()
        with self._emergency_pause_lock:
            maintenance_idle = (self._poll_maintenance_active <= 0
                                and getattr(self, "_emergency_write_submissions", 0) == 0)
        if monitor_paused and queue_idle and maintenance_idle:
            with self._emergency_pause_lock:
                self._emergency_pause_state["ready"] = True
            return {
                "ok": True,
                "reason": "paused",
                "token": token,
                "monitor_paused": True,
                "maintenance_paused": True,
                "queue_idle": True,
                "pending_count": 0,
                "active_count": 0,
            }

        self.resume_emergency_work(token)
        return {
            "ok": False,
            "reason": (
                "monitor_pause_timeout"
                if not monitor_paused
                else "write_queue_not_drained"
                if not queue_idle
                else "maintenance_not_quiescent"
            ),
            "monitor_paused": bool(monitor_paused),
            "maintenance_paused": bool(maintenance_idle),
            "queue_idle": bool(queue_idle),
            "pending_count": int(getattr(self._queue, "pending_count", lambda: 0)()),
            "active_count": int(getattr(self._queue, "active_count", lambda: 0)()),
        }

    def resume_emergency_work(self, token: str | dict[str, Any]) -> dict[str, Any]:
        """Resume the exact reversible emergency pause identified by *token*.

        The workflow controller keeps the complete pause result so it can show
        drain diagnostics.  Accept that result as well as its raw token value.
        """
        provided_token = token.get("token") if isinstance(token, dict) else token
        with self._emergency_pause_lock:
            state = self._emergency_pause_state
            if state is None:
                return {"ok": False, "reason": "not_paused"}
            if str(provided_token or "") != str(state.get("token") or ""):
                return {"ok": False, "reason": "token_mismatch"}
            monitor_was_enabled = bool(state.get("monitor_was_enabled"))
            self._emergency_pause_state = None

        monitor_resumed = False
        if (
            monitor_was_enabled
            and self._monitor is not None
            and self._monitor_enabled
            and not self._shutting_down
        ):
            self._monitor.set_enabled(True)
            monitor_resumed = True
        return {
            "ok": True,
            "reason": "resumed",
            "monitor_resumed": monitor_resumed,
            "maintenance_resumed": True,
        }

    def block_new_writes_for_runtime_outage(self, info: dict[str, Any] | None = None) -> None:
        self.quiesce_runtime_outage_background_work(info)

    def quiesce_runtime_outage_background_work(self, info: dict[str, Any] | None = None) -> None:
        """Stop admitting recurring network work without waiting for workers."""
        already_detected = bool(self._network_outage_detected)
        self._network_outage_detected = True
        if info:
            self._network_outage_info = dict(info)
        elif not already_detected:
            self._network_outage_info = {}

        # This phase must never wait for the GUI or for a worker.  Pausing the
        # monitor is thread-safe and wakes its event loop; accepted writes stay
        # in LocalWriteQueue and retain their normal terminal outcome handling.
        monitor = getattr(self, "_monitor", None)
        if monitor is not None:
            try:
                monitor.set_enabled(False)
            except Exception as exc:
                logger.warning("Runtime outage monitor quiesce failed: %s", exc, exc_info=True)

        for attr, label in (
            ("_emergency_standby_scheduler", "Emergency standby scheduler"),
            ("_emergency_restore_probe_scheduler", "Emergency restore probe scheduler"),
        ):
            scheduler = getattr(self, attr, None)
            if scheduler is None:
                continue
            try:
                scheduler.stop(timeout=0.0)
            except Exception as exc:
                logger.warning("%s runtime outage quiesce failed: %s", label, exc, exc_info=True)

        if not already_detected:
            logger.warning("Runtime network outage detected; background work and new writes are blocked: %s",
                           self._network_outage_info)

    def _reject_write_if_outage(self, description: str) -> bool:
        if not self._network_outage_detected:
            return False
        exc = RuntimeNetworkOutageWriteBlockedError("Сетевая база недоступна; запись заблокирована до перезапуска.")
        logger.warning("Queued write rejected after runtime network outage for %s", description)
        self.write_failed.emit(f"{description}: {exc}")
        return True

    def _is_operblock_network_write(self, description: str) -> bool:
        role = str(self._runtime_role or "").strip().lower()
        if not role.startswith("operblock"):
            return False
        if not str(description or "").startswith("operblock_"):
            return False
        runtime_context = getattr(self.db, "runtime_context", None)
        return str(getattr(runtime_context, "mode", "") or "") == "network"

    def _is_interactive_opblock_write(self, description: str) -> bool:
        role = str(self._runtime_role or "").strip().lower()
        return bool(role.startswith("operblock") and str(description or "").startswith("operblock_"))

    def _opblock_interactive_write_metadata(
        self,
        description: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(metadata or {})
        if not payload.get("interactive") and not self._is_interactive_opblock_write(description):
            return payload
        role = str(payload.get("role") or self._runtime_role or "").strip().lower()
        payload.update(
            {
                "interactive": True,
                "role": role or "operblock",
                "source": str(description or ""),
                "operation_name": str(description or ""),
                "timeout_ms": int(payload.get("timeout_ms") or OPBLOCK_INTERACTIVE_WRITE_LOCK_TIMEOUT_MS),
                "isolated_worker": True,
            }
        )
        return payload

    @contextmanager
    def _write_metadata_context(self, metadata: dict[str, Any] | None):
        with write_diagnostic_scope(metadata):
            if metadata and hasattr(self.db, "write_metadata_context"):
                with self.db.write_metadata_context(metadata):
                    yield
                return
            yield

    def _record_operblock_write_intent(self, description: str) -> str | None:
        if not self._is_operblock_network_write(description):
            return None
        try:
            from rem_card.app.operblock_offline_store import record_operblock_write_intent

            return record_operblock_write_intent(self.db, description=str(description or ""))
        except Exception as exc:
            logger.warning("Operblock pre-commit local journal failed for %s: %s", description, exc, exc_info=True)
            raise RuntimeError("Не удалось сохранить локальный журнал записи оперблока.") from exc

    def _mark_operblock_write_failed(self, operation_uuid: str | None, description: str, exc: Exception) -> None:
        if not operation_uuid:
            return
        try:
            from rem_card.app.operblock_offline_store import mark_operblock_write_failed

            mark_operblock_write_failed(
                operation_uuid=operation_uuid,
                description=str(description or ""),
                error=exc,
            )
        except Exception as journal_exc:
            logger.warning("Operblock failed-write local journal failed for %s: %s", description, journal_exc, exc_info=True)

    def _mark_operblock_write_outcome(
        self,
        operation_uuid: str | None,
        description: str,
        exc: Exception,
    ) -> None:
        if not operation_uuid:
            return
        if isinstance(exc, NetworkWriteWorkerTimeout) and exc.outcome_unknown:
            self._unknown_active_write = True
            try:
                from rem_card.app.operblock_offline_store import mark_operblock_write_outcome_unknown

                mark_operblock_write_outcome_unknown(
                    operation_uuid=operation_uuid,
                    description=str(description or ""),
                    error=exc,
                    phase=exc.phase,
                )
                record_metric(
                    "operblock_write_outcome_unknown",
                    1,
                    force_flush=True,
                    operation_id=operation_uuid,
                    operation_name=str(description or ""),
                    phase=exc.phase,
                )
            except Exception as journal_exc:
                logger.critical(
                    "Operblock unknown-write local journal failed for %s operation_uuid=%s: %s",
                    description,
                    operation_uuid,
                    journal_exc,
                    exc_info=True,
                )
            return
        self._mark_operblock_write_failed(operation_uuid, description, exc)

    def _mark_operblock_write_remote_committed(self, operation_uuid: str | None, description: str) -> bool:
        if not operation_uuid:
            return True
        try:
            from rem_card.app.operblock_offline_store import mark_operblock_write_remote_committed

            mark_operblock_write_remote_committed(
                self.db,
                operation_uuid=operation_uuid,
                description=str(description or ""),
            )
            return True
        except Exception as journal_exc:
            self._unknown_active_write = True
            self._unconfirmed_write_count = max(1, int(self._unconfirmed_write_count or 0))
            logger.critical(
                "Committed operblock write could not be confirmed in local journal for %s operation_uuid=%s: %s",
                description,
                operation_uuid,
                journal_exc,
                exc_info=True,
            )
            return False

    def get_opblock_shadow_mirror_snapshot(self) -> dict[str, Any]:
        with self._opblock_shadow_mirror_lock:
            active = dict(self._opblock_shadow_mirror_active or {})
        if not active:
            return {"active": False}
        active["active"] = True
        active["age_ms"] = round((time.perf_counter() - float(active.get("started_monotonic") or time.perf_counter())) * 1000.0, 3)
        return active

    def _opblock_shadow_mirror_metric_fields(
        self,
        description: str,
        *,
        operation_uuid: str | None,
        context: dict[str, Any],
        attempt: int,
        duration_ms: float | None = None,
        retry_delay_ms: int | None = None,
        exc: Exception | None = None,
    ) -> dict[str, Any]:
        fields = {
            "source": str(description or ""),
            "operation_name": str(description or ""),
            "attempt": int(attempt or 1),
            **dict(context or {}),
        }
        if operation_uuid:
            fields["operation_uuid"] = str(operation_uuid)
        if not fields.get("request_id") and operation_uuid:
            fields["request_id"] = str(operation_uuid)
        if "table_code" not in fields:
            fields["table_code"] = ""
        if duration_ms is not None:
            fields["duration_ms"] = round(float(duration_ms), 3)
        if retry_delay_ms is not None:
            fields["retry_delay_ms"] = int(retry_delay_ms)
        if exc is not None:
            fields["error_class"] = type(exc).__name__
            fields["error_message_sanitized"] = _sanitize_diagnostic_message(exc)
        return fields

    def _schedule_deferred_opblock_shadow_mirror(self, defer_ms: float) -> None:
        delay_sec = max(1.0, float(defer_ms or 0.0) / 1000.0)

        def submit_deferred():
            if self._shutting_down:
                return
            try:
                self._queue.submit(
                    func=self._drain_deferred_opblock_shadow_mirror,
                    description="opblock_shadow_mirror_deferred_resume",
                    retryable=False,
                )
            except Exception as exc:
                logger.warning("Failed to schedule deferred operblock shadow mirror: %s", exc, exc_info=True)

        timer = threading.Timer(delay_sec, submit_deferred)
        timer.daemon = True
        timer.start()

    def _defer_opblock_shadow_mirror_if_needed(
        self,
        description: str,
        *,
        operation_uuid: str | None,
        context: dict[str, Any],
        attempt: int,
    ) -> bool:
        decision = should_defer_for_foreground_resume(
            "opblock_shadow_mirror",
            source="data_service",
            write_queue_idle=self.is_write_queue_idle(),
            active_foreground_action=False,
            admission_id=context.get("admission_id"),
            operation_case_id=context.get("operation_case_id"),
        )
        if not decision.get("defer"):
            return False
        item = {
            "description": str(description or ""),
            "operation_uuid": operation_uuid,
            "attempt": int(attempt or 1),
            "deferred_at": time.perf_counter(),
            "foreground_lease_id": str(decision.get("foreground_lease_id") or ""),
            **context,
        }
        with self._opblock_shadow_mirror_deferred_lock:
            self._opblock_shadow_mirror_deferred.append(item)
        record_metric(
            "opblock_shadow_mirror_deferred_for_foreground_resume",
            1,
            source=str(description or ""),
            reason="foreground_resume_lease",
            foreground_lease_id=str(decision.get("foreground_lease_id") or ""),
            defer_ms=decision.get("defer_ms"),
            **context,
        )
        self._schedule_deferred_opblock_shadow_mirror(float(decision.get("defer_ms") or 0.0))
        return True

    def _drain_deferred_opblock_shadow_mirror(self) -> None:
        with self._opblock_shadow_mirror_deferred_lock:
            items = list(self._opblock_shadow_mirror_deferred)
            self._opblock_shadow_mirror_deferred.clear()
        for item in items:
            if self._shutting_down:
                return
            description = str(item.get("description") or "")
            context = _operblock_description_context(description, item)
            decision = should_defer_for_foreground_resume(
                "opblock_shadow_mirror",
                source="data_service",
                write_queue_idle=self.is_write_queue_idle(),
                active_foreground_action=False,
                admission_id=context.get("admission_id"),
                operation_case_id=context.get("operation_case_id"),
            )
            if decision.get("defer"):
                with self._opblock_shadow_mirror_deferred_lock:
                    self._opblock_shadow_mirror_deferred.append(item)
                self._schedule_deferred_opblock_shadow_mirror(float(decision.get("defer_ms") or 0.0))
                return
            record_metric(
                "maintenance_resume_after_foreground",
                1,
                task="opblock_shadow_mirror",
                foreground_lease_id=str(item.get("foreground_lease_id") or ""),
                deferred_for_ms=round(max(0.0, (time.perf_counter() - float(item.get("deferred_at") or time.perf_counter())) * 1000.0), 3),
                reason="shadow_mirror_deferred_drain",
                timestamp_ms=int(time.time() * 1000.0),
            )
            self._run_opblock_shadow_mirror_after_commit(
                description,
                operation_uuid=str(item.get("operation_uuid") or "") or None,
                context=context,
                attempt=int(item.get("attempt") or 1),
            )

    def _mirror_operblock_write_after_commit(
        self,
        description: str,
        *,
        operation_uuid: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        if not self._is_operblock_network_write(description):
            return
        context = dict(context or _operblock_description_context(description))
        record_metric(
            "opblock_shadow_mirror_decoupled_from_write",
            1,
            **self._opblock_shadow_mirror_metric_fields(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=1,
            ),
        )
        if self._shutting_down:
            self._run_opblock_shadow_mirror_after_commit(
                description,
                operation_uuid=None,
                context=context,
                attempt=1,
            )
            return
        self._submit_opblock_shadow_mirror_post_commit(
            description,
            operation_uuid=operation_uuid,
            context=context,
            attempt=1,
        )

    def _submit_opblock_shadow_mirror_post_commit(
        self,
        description: str,
        *,
        operation_uuid: str | None,
        context: dict[str, Any],
        attempt: int,
    ) -> None:
        if self._shutting_down:
            return
        attempt = max(1, int(attempt or 1))

        def run_shadow_mirror() -> None:
            self._execute_opblock_shadow_mirror_after_commit(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=attempt,
            )

        try:
            self._queue.submit(
                func=run_shadow_mirror,
                description="opblock_shadow_mirror_post_commit" if attempt <= 1 else "opblock_shadow_mirror_retry",
                retryable=False,
            )
        except Exception as exc:
            self._record_opblock_shadow_mirror_failure(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=attempt,
                duration_ms=0.0,
                exc=exc,
                schedule_retry=not self._shutting_down,
            )

    def _execute_opblock_shadow_mirror_after_commit(
        self,
        description: str,
        *,
        operation_uuid: str | None,
        context: dict[str, Any],
        attempt: int,
    ) -> None:
        if self._shutting_down:
            return
        context = dict(context or _operblock_description_context(description))
        if self._defer_opblock_shadow_mirror_if_needed(
            description,
            operation_uuid=operation_uuid,
            context=context,
            attempt=attempt,
        ):
            return
        self._run_opblock_shadow_mirror_after_commit(
            description,
            operation_uuid=operation_uuid,
            context=context,
            attempt=attempt,
        )

    def _schedule_opblock_shadow_mirror_retry(
        self,
        description: str,
        *,
        operation_uuid: str | None,
        context: dict[str, Any],
        failed_attempt: int,
        exc: Exception | None = None,
    ) -> None:
        if self._shutting_down:
            return
        next_attempt = int(failed_attempt or 1) + 1
        if next_attempt > OPBLOCK_SHADOW_MIRROR_MAX_ATTEMPTS:
            record_metric(
                "opblock_shadow_mirror_retry_exhausted",
                1,
                force_flush=True,
                **self._opblock_shadow_mirror_metric_fields(
                    description,
                    operation_uuid=operation_uuid,
                    context=context,
                    attempt=int(failed_attempt or 1),
                    exc=exc,
                ),
            )
            return
        delay_index = min(
            max(0, next_attempt - 2),
            max(0, len(OPBLOCK_SHADOW_MIRROR_RETRY_DELAYS_MS) - 1),
        )
        retry_delay_ms = int(OPBLOCK_SHADOW_MIRROR_RETRY_DELAYS_MS[delay_index])
        record_metric(
            "opblock_shadow_mirror_retry_scheduled",
            1,
            **self._opblock_shadow_mirror_metric_fields(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=next_attempt,
                retry_delay_ms=retry_delay_ms,
                exc=exc,
            ),
        )

        def submit_retry() -> None:
            self._submit_opblock_shadow_mirror_post_commit(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=next_attempt,
            )

        timer = threading.Timer(max(0.0, retry_delay_ms / 1000.0), submit_retry)
        timer.daemon = True
        timer.start()

    def _record_opblock_shadow_mirror_failure(
        self,
        description: str,
        *,
        operation_uuid: str | None,
        context: dict[str, Any],
        attempt: int,
        duration_ms: float,
        exc: Exception,
        schedule_retry: bool,
    ) -> None:
        fields = self._opblock_shadow_mirror_metric_fields(
            description,
            operation_uuid=operation_uuid,
            context=context,
            attempt=attempt,
            duration_ms=duration_ms,
            exc=exc,
        )
        record_metric("opblock_shadow_mirror_failed", duration_ms, **fields)
        record_metric("opblock_shadow_mirror_post_commit_failed", duration_ms, **fields)
        record_metric("opblock_shadow_mirror_failure_did_not_fail_network_write", 1, **fields)
        logger.warning("Operblock local shadow mirror failed after %s: %s", description, exc, exc_info=True)
        if schedule_retry:
            if int(attempt or 1) >= OPBLOCK_SHADOW_MIRROR_MAX_ATTEMPTS:
                record_metric("opblock_shadow_mirror_retry_exhausted", 1, force_flush=True, **fields)
            else:
                self._schedule_opblock_shadow_mirror_retry(
                    description,
                    operation_uuid=operation_uuid,
                    context=context,
                    failed_attempt=attempt,
                    exc=exc,
                )

    def _run_opblock_shadow_mirror_after_commit(
        self,
        description: str,
        *,
        operation_uuid: str | None = None,
        context: dict[str, Any] | None = None,
        attempt: int = 1,
    ) -> None:
        started = time.perf_counter()
        attempt = max(1, int(attempt or 1))
        context = dict(context or _operblock_description_context(description))
        with self._opblock_shadow_mirror_lock:
            self._opblock_shadow_mirror_active = {
                "source": str(description or ""),
                "reason": str(description or ""),
                "started_monotonic": started,
                "attempt": attempt,
                **context,
            }
        start_fields = self._opblock_shadow_mirror_metric_fields(
            description,
            operation_uuid=operation_uuid,
            context=context,
            attempt=attempt,
        )
        record_metric(
            "opblock_shadow_mirror_started",
            1,
            reason=str(description or ""),
            **start_fields,
        )
        record_metric(
            "opblock_shadow_mirror_post_commit_started",
            1,
            reason=str(description or ""),
            **start_fields,
        )
        try:
            from rem_card.app.operblock_offline_store import mirror_active_operblock_cases_from_network_db

            mirror_active_operblock_cases_from_network_db(self.db, reason=str(description or ""))
            duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
            success_fields = self._opblock_shadow_mirror_metric_fields(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=attempt,
                duration_ms=duration_ms,
            )
            record_metric(
                "opblock_shadow_mirror_finished",
                duration_ms,
                result="success",
                **success_fields,
            )
            record_metric(
                "opblock_shadow_mirror_post_commit_succeeded",
                duration_ms,
                result="success",
                **success_fields,
            )
            if attempt > 1:
                record_metric(
                    "opblock_shadow_mirror_retry_succeeded",
                    duration_ms,
                    result="success",
                    **success_fields,
                )
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
            self._record_opblock_shadow_mirror_failure(
                description,
                operation_uuid=operation_uuid,
                context=context,
                attempt=attempt,
                duration_ms=duration_ms,
                exc=exc,
                schedule_retry=True,
            )
        finally:
            with self._opblock_shadow_mirror_lock:
                self._opblock_shadow_mirror_active = None

    def enqueue_write(
        self,
        description: str,
        operation: Callable[[], Any],
        on_success: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        write_metadata: Optional[dict[str, Any]] = None,
        on_settled: Optional[Callable[[str, Any], None]] = None,
    ):
        # Internal lifecycle callback: no Qt access, runs on the terminal owner
        # thread, including shutdown when UI callbacks are deliberately skipped.
        submitted_at = time.perf_counter()
        settled_lock = threading.Lock()
        settled = False

        def settle(state, payload):
            nonlocal settled
            with settled_lock:
                if settled:
                    return
                settled = True
            if on_settled:
                try:
                    on_settled(state, payload)
                except Exception:
                    logger.exception("Write lifecycle callback failed for %s", description)

        if not DataService._begin_write_submission(self):
            exc = RuntimeError("Application is shutting down; queued write rejected")
            settle("failed", exc)
            logger.info("Queued write rejected during shutdown for %s", description)
            self.write_failed.emit(f"{description}: {exc}")
            if on_error:
                try:
                    on_error(exc)
                except Exception as callback_exc:
                    logger.error("DataService shutdown rejection callback failed: %s", callback_exc, exc_info=True)
            return False
        try:
            with self._emergency_write_submission_scope():
                if self._reject_write_if_emergency_paused(description):
                    exc = EmergencyWorkPausedError(
                        "Аварийные фоновые записи временно приостановлены до завершения подтверждения."
                    )
                    settle("failed", exc)
                    if on_error:
                        self._error_callback_requested.emit(on_error, exc)
                    return False
                if self._network_outage_detected:
                    exc = RuntimeNetworkOutageWriteBlockedError(
                        "Сетевая база недоступна; запись заблокирована до перезапуска."
                    )
                    settle("failed", exc)
                    logger.warning("Queued write rejected after runtime network outage for %s", description)
                    self.write_failed.emit(f"{description}: {exc}")
                    if on_error:
                        self._error_callback_requested.emit(on_error, exc)
                    return False

                try:
                    operation_uuid = self._record_operblock_write_intent(description)
                except Exception as exc:
                    settle("failed", exc)
                    self.write_failed.emit(f"{description}: {exc}")
                    if on_error:
                        self._error_callback_requested.emit(on_error, exc)
                    return False

                metadata = self._opblock_interactive_write_metadata(description, write_metadata)
                clinical_action = None
                coordinator = getattr(self, "_clinical_writes", None)
                if isinstance(operation, ClinicalWrite):
                    journal_error = getattr(self, "_clinical_journal_error", None)
                    try:
                        if journal_error is not None:
                            raise journal_error
                        if coordinator is not None:
                            clinical_action = operation
                            if not clinical_action.is_journaled:
                                clinical_action.freeze_payload()
                            metadata["operation_id"] = clinical_action.operation_id
                            metadata.setdefault("write_budget_ms", 10000)
                            metadata["queue_retryable"] = False
                    except Exception as exc:
                        settle("failed", exc)
                        if on_error:
                            self._error_callback_requested.emit(on_error, exc)
                        return False
                queue_deadline = None
                if metadata.get("queue_deadline_sec") is not None:
                    queue_deadline = time.perf_counter() + max(0.001, min(60.0, float(metadata["queue_deadline_sec"])))
                    metadata["write_deadline_monotonic"] = queue_deadline
                accepted_write_id = DataService._register_accepted_write(self, description, metadata)
                metadata["accepted_write_id"] = accepted_write_id
                metadata.setdefault("session_id", str(getattr(self, "_runtime_session_id", "") or ""))
                metadata.setdefault("role", str(getattr(self, "_runtime_role", "") or ""))
                if operation_uuid:
                    metadata["operation_id"] = operation_uuid

                prepared_clinical = None
                timing = ClinicalTiming(clinical_action, metadata, submitted_at, self._queue) if clinical_action else None
                # Each retry gets its own timeline around the original callback.
                retry_success = on_success
                if timing:
                    on_success = timing.callback(on_success, "committed")

                def run_operation_with_metadata():
                    if timing:
                        timing.stamp("dequeued_ms")
                    with self._write_metadata_context(metadata):
                        execute = operation if prepared_clinical is None else prepared_clinical.result()
                        if timing:
                            timing.stamp("execution_start_ms")
                        return execute()

                def handle_success(result):
                    DataService._set_write_outcome(
                        self, accepted_write_id, "committed",
                        mark_fields=mark_outcome_fields(clinical_action, result=result),
                    )
                    if timing:
                        timing.finish("committed")
                    settle("committed", result)
                    self._mark_operblock_write_remote_committed(operation_uuid, description)
                    if self._shutting_down:
                        logger.info("Queued write success callbacks skipped during shutdown for %s", description)
                        self._mirror_operblock_write_after_commit(
                            description,
                            operation_uuid=operation_uuid,
                            context=_operblock_description_context(description, metadata),
                        )
                        return
                    if self._network_outage_detected:
                        logger.info("Queued write success callbacks skipped after runtime outage for %s", description)
                        self._mirror_operblock_write_after_commit(
                            description,
                            operation_uuid=operation_uuid,
                            context=_operblock_description_context(description, metadata),
                        )
                        return
                    if not DataService._is_initial_status_noop(description, result):
                        self.write_finished.emit(description)
                    if DataService._should_refresh_after_write(description, result):
                        self.request_immediate_refresh(force_emit=True, source=description)
                    self._success_callback_requested.emit(on_success, result)
                    self._mirror_operblock_write_after_commit(
                        description,
                        operation_uuid=operation_uuid,
                        context=_operblock_description_context(description, metadata),
                    )

                def handle_error(exc: Exception, *, rejected_intake=False):
                    if prepared_clinical is not None and not prepared_clinical.done():
                        prepared_clinical.add_done_callback(lambda _future: handle_error(exc))
                        return
                    if prepared_clinical is not None and prepared_clinical.exception() is not None and not rejected_intake:
                        # The intake worker reports this failure even when central writes are waiting.
                        return
                    local_failure = isinstance(exc, ClinicalJournalUnavailable)
                    state = "failed" if local_failure or rejected_intake else DataService._terminal_write_state(exc)
                    if clinical_action is not None:
                        local_state = state
                        if prepared_clinical is not None and not rejected_intake:
                            local_state = coordinator.failed(clinical_action.operation_id, exc)
                        exc.discard_clinical_write = clinical_action.discard
                        if local_state == "failed" and is_retryable_clinical_failure(exc):
                            exc.retry_clinical_write = lambda: self.enqueue_write(
                                description, clinical_action, retry_success, on_error,
                                write_metadata=write_metadata, on_settled=on_settled,
                            )
                    DataService._set_write_outcome(
                        self,
                        accepted_write_id,
                        state,
                        exc,
                        mark_fields=mark_outcome_fields(clinical_action, error=exc),
                    )
                    validation = state == "failed" and isinstance(exc, ClinicalValidationError)
                    if timing:
                        if validation:
                            timing.fields["validation_rejected"] = True
                        timing.finish(state)
                    settle(state, exc)
                    if validation:
                        logger.info("validation_rejected operation=%s", write_operation_family(description))
                    else:
                        logger.error("Queued write failed for %s: %s", description, exc)
                    self._mark_operblock_write_outcome(operation_uuid, description, exc)
                    if not local_failure and not rejected_intake:
                        self._handle_database_access_failure(exc, source=description, write_description=description)
                    self.write_failed.emit(f"{description}: {exc}")
                    failure = timing.callback(on_error, state) if timing else on_error
                    if rejected_intake:
                        self._notify_clinical_intake_error(failure, exc, clinical_action, description)
                    else:
                        self._error_callback_requested.emit(failure, exc)

                def intake_finished(future):
                    try:
                        error = future.exception()
                        if error is not None:
                            handle_error(error, rejected_intake=True)
                        elif clinical_action.on_journaled is not None:
                            self._success_callback_requested.emit(clinical_action.on_journaled, None)
                    finally:
                        with self._write_outcome_condition:
                            self._clinical_intake_pending -= 1
                        DataService._finish_write_submission(self)

                try:
                    intake_order = self._clinical_submission_lock if clinical_action is not None else nullcontext()
                    with intake_order, write_diagnostic_scope(metadata):
                        if clinical_action is not None:
                            # Admission can finish while an earlier operation waits on the shared DB.
                            # Reserve the central FIFO slot in the same order as local submissions.
                            with self._write_outcome_condition:
                                self._active_write_submissions += 1
                                self._clinical_intake_pending += 1
                            try:
                                prepared_clinical = self._clinical_intake.submit(
                                    timing.prepare, coordinator.prepare, clinical_action, description,
                                )
                            except Exception:
                                with self._write_outcome_condition:
                                    self._clinical_intake_pending -= 1
                                DataService._finish_write_submission(self)
                                raise
                        if timing:
                            timing.stamp("queued_ms")
                        self._queue.submit(
                            func=run_operation_with_metadata,
                            description=description,
                            on_success=handle_success,
                            on_error=handle_error,
                            retryable=bool(metadata.get("queue_retryable", True)),
                            retries_left=max(0, int(metadata.get("queue_retries_left", 10))),
                            **({"deadline": queue_deadline} if queue_deadline is not None else {}),
                            **({"cancel_before_start": True} if metadata.get("queue_cancel_before_start") else {}),
                        )
                except Exception as exc:
                    handle_error(exc)
                    return False
                finally:
                    if prepared_clinical is not None:
                        prepared_clinical.add_done_callback(intake_finished)
                return True
        finally:
            DataService._finish_write_submission(self)

    @staticmethod
    def _is_initial_status_noop(description: str, result: Any) -> bool:
        return (
            str(description or "").startswith("ensure_initial_patient_status:")
            and isinstance(result, InitialStatusOutcome)
            and not result.changed
        )

    @staticmethod
    def _should_refresh_after_write(description: str, result: Any) -> bool:
        """Refresh only when the operation could have changed visible data."""
        if DataService._is_initial_status_noop(description, result):
            return False
        return not (description == "auto_release_outcome_beds" and result == 0)

    def deliver_background_read_result(self, callback: Callable[[Any], None], result: Any) -> None:
        self._success_callback_requested.emit(callback, result)

    @Slot(object, object)
    def _dispatch_success_callback(self, callback: Optional[Callable[[Any], None]], result: Any):
        if self._shutting_down or not callback:
            return
        QTimer.singleShot(0, lambda cb=callback, res=result: self._run_success_callback(cb, res))

    def _run_success_callback(self, callback: Callable[[Any], None], result: Any):
        if self._shutting_down or not callback:
            return
        try:
            callback(result)
        except Exception as exc:
            logger.error("DataService success callback failed: %s", exc, exc_info=True)

    @Slot(object, object)
    def _dispatch_error_callback(self, callback: Optional[Callable[[Exception], None]], exc: Exception):
        if self._shutting_down or not callback:
            return
        QTimer.singleShot(0, lambda cb=callback, err=exc: self._run_error_callback(cb, err))

    def _run_error_callback(self, callback: Callable[[Exception], None], exc: Exception):
        if self._shutting_down or not callback:
            return
        try:
            callback(exc)
        except Exception as callback_exc:
            logger.error("DataService error callback failed: %s", callback_exc, exc_info=True)

    def set_shutting_down(self):
        DataService._ensure_write_registry(self)
        with self._write_outcome_condition:
            self._shutting_down = True
            self._write_admission_open = False
            self._write_outcome_condition.notify_all()
        recovery_cancel = getattr(self, "_clinical_recovery_cancel", None)
        if recovery_cancel is not None:
            recovery_cancel.set()
        unsubscribe = self._direct_central_failure_unsubscribe
        self._direct_central_failure_unsubscribe = None
        if callable(unsubscribe):
            unsubscribe()
        if self._uses_direct_central_runtime():
            set_database_unavailable_warnings_suppressed(True)

    def prepare_runtime_outage_shutdown(self, timeout: float = 5.0) -> bool:
        logger.info("Runtime outage shutdown: stopping schedulers, monitor and write queue")
        self.set_shutting_down()
        submissions_finished = self._wait_for_write_submissions(timeout)
        schedulers_stopped = self._stop_emergency_schedulers(timeout=timeout)
        monitor_stopped = self.stop_data_update_monitor(timeout=timeout)
        queue_drained = submissions_finished and DataService._shutdown_write_queues(self, timeout)
        if not queue_drained:
            logger.warning("Runtime outage shutdown retained pending queued writes for retry")
        unsettled = self.unsettled_writes()
        self._last_runtime_outage_queue_settled = bool(queue_drained)
        if queue_drained and submissions_finished and not unsettled and schedulers_stopped and monitor_stopped:
            self._last_runtime_outage_shutdown_result = "settled"
        elif not queue_drained or not submissions_finished:
            self._last_runtime_outage_shutdown_result = "timeout"
        else:
            self._last_runtime_outage_shutdown_result = "failed"
        try:
            from rem_card.app.local_metrics import flush_metrics

            flush_metrics(timeout=1.0)
        except Exception:
            pass
        return bool(
            schedulers_stopped
            and monitor_stopped
            and queue_drained
            and submissions_finished
            and not unsettled
        )

    def stop_data_update_monitor(self, timeout: float = 5.0) -> bool:
        if not self._monitor or not self._monitor.isRunning():
            return True
        self._monitor.stop()
        return bool(self._monitor.wait(max(0, int(float(timeout or 0.0) * 1000))))

    def shutdown(self, timeout: float = 5.0, *, application_exit: bool = False) -> bool:
        logger.info("DataService shutdown: stopping monitor and write queue")
        self.set_shutting_down()
        timeout = max(0.0, float(timeout or 0.0))
        started = time.monotonic()
        submissions_finished = self._wait_for_write_submissions(timeout)
        submitted = time.monotonic()
        schedulers_stopped = self._stop_emergency_schedulers(timeout=timeout)
        scheduled = time.monotonic()
        monitor_stopped = True
        if self._monitor and self._monitor.isRunning():
            self._monitor.stop()
            monitor_stopped = bool(self._monitor.wait(max(0, int(timeout * 1000))))
            if not monitor_stopped:
                logger.warning("DataUpdateMonitor did not stop before DataService shutdown timeout")
        monitored = time.monotonic()
        # A submission can still be persisting its intent before it reaches the queue.
        drained = submissions_finished and DataService._shutdown_write_queues(self, timeout)
        finished = time.monotonic()
        safe_write_metric(
            "session_shutdown_ms", round((finished - started) * 1000, 3),
            role=getattr(self, "_runtime_role", ""), session_id=getattr(self, "_runtime_session_id", ""),
            submissions_ms=round((submitted - started) * 1000, 3), submissions_finished=submissions_finished,
            schedulers_ms=round((scheduled - submitted) * 1000, 3), schedulers_stopped=schedulers_stopped,
            monitor_ms=round((monitored - scheduled) * 1000, 3), monitor_stopped=monitor_stopped,
            queue_ms=round((finished - monitored) * 1000, 3) if submissions_finished else None,
            queue_drained=drained,
        )
        unsettled = self.unsettled_writes()
        # A lost commit acknowledgement is historical uncertainty, not a live
        # worker. Preserve it for diagnostics while allowing process exit.
        # Role switches still require every accepted write to be confirmed.
        blocking_writes = [
            item for item in unsettled
            if not application_exit or item.get("state") != "unknown"
        ]
        if application_exit and (self._unknown_active_write or unsettled):
            logger.warning("Application exit with unconfirmed writes; outcomes remain unchanged")
        try:
            from rem_card.app.local_metrics import flush_metrics

            flush_metrics(timeout=1.0)
        except Exception:
            pass
        logger.info(
            "DataService shutdown result schedulers_stopped=%s monitor_stopped=%s "
            "queue_drained=%s submissions_finished=%s unsettled_writes=%s",
            schedulers_stopped,
            monitor_stopped,
            drained,
            submissions_finished,
            len(unsettled),
        )
        return bool(
            schedulers_stopped
            and monitor_stopped
            and drained
            and submissions_finished
            and not blocking_writes
        )

    def _shutdown_write_queues(self, timeout: float) -> bool:
        intake = getattr(self, "_clinical_intake", None)
        if intake is not None:
            intake.shutdown(wait=False)
        return self._queue.shutdown(timeout=timeout)

    def request_immediate_refresh(self, *, force_emit: bool = False, source: str = ""):
        if self._monitor and self._monitor_enabled and not self._shutting_down and not self._network_outage_detected:
            self._monitor.request_refresh(force_emit=force_emit, source=source)

    @Slot(dict)
    def _emit_coordinated_changes(self, payload: dict):
        if self._shutting_down or self._network_outage_detected:
            return
        if any((change or {}).get("settings_change") for change in (payload or {}).get("changes", [])):
            try:
                from rem_card.services.settings.settings_service import get_settings_service

                settings = get_settings_service()
                settings_change_id = int((payload or {}).get("last_settings_change_id") or 0)
                if settings_change_id <= 0 or not settings.app_setting_cache_covers(settings_change_id):
                    settings.invalidate_cache()
                else:
                    # A GUI catalog getter may have completed an old read after
                    # the worker prepared app_settings. Retire those catalogs
                    # at notification time while keeping the complete values.
                    settings.invalidate_cache(app_settings=False)
            except Exception as exc:
                logger.warning("Не удалось инвалидировать кэш settings DB: %s", exc, exc_info=True)
        self.changes_detected.emit(self._sync_coordinator.classify(payload or {}))

    @Slot(str)
    def _request_emergency_standby_after_write(self, description: str):
        if self._shutting_down:
            return
        scheduler = getattr(self, "_emergency_standby_scheduler", None)
        if scheduler is not None:
            scheduler.request_refresh_after_write("after_write_commit")

    @Slot(dict)
    def _request_emergency_standby_after_changes(self, payload: dict):
        if self._shutting_down:
            return
        scheduler = getattr(self, "_emergency_standby_scheduler", None)
        if scheduler is None:
            return
        payload = payload or {}
        previous_change_id = int(payload.get("previous_change_id") or 0)
        last_change_id = int(payload.get("last_change_id") or 0)
        previous_settings_change_id = int(payload.get("previous_settings_change_id") or 0)
        last_settings_change_id = int(payload.get("last_settings_change_id") or 0)
        has_settings_change = any((change or {}).get("settings_change") for change in payload.get("changes", []))
        if has_settings_change or last_settings_change_id > previous_settings_change_id:
            scheduler.request_refresh("settings_changed")
        elif last_change_id > previous_change_id:
            scheduler.request_refresh("change_log_advanced")

    def _request_emergency_standby_on_idle(self):
        if self._shutting_down:
            return
        scheduler = getattr(self, "_emergency_standby_scheduler", None)
        if scheduler is not None:
            scheduler.request_refresh_on_idle("idle_periodic")
            self._check_standby_scheduler_outage_status(scheduler)

    @Slot(str)
    def _request_emergency_restore_probe_after_write(self, description: str):
        if self._shutting_down:
            return
        scheduler = getattr(self, "_emergency_restore_probe_scheduler", None)
        if scheduler is not None:
            scheduler.request_probe("after_local_write")

    def _stop_emergency_schedulers(self, *, timeout: float = 5.0) -> bool:
        stopped = True
        for attr, label in (
            ("_emergency_standby_scheduler", "Emergency standby scheduler"),
            ("_emergency_restore_probe_scheduler", "Emergency restore probe scheduler"),
        ):
            scheduler = getattr(self, attr, None)
            if scheduler is None:
                continue
            try:
                stopped = bool(scheduler.stop(timeout=timeout)) and stopped
            except Exception as exc:
                stopped = False
                logger.warning("%s shutdown failed: %s", label, exc, exc_info=True)
        return stopped

    @Slot(str)
    def _handle_monitor_error(self, message: str):
        self._handle_database_access_failure(RuntimeError(str(message or "")), source="data_update_monitor")

    def _handle_database_access_failure(
        self,
        exc: Exception,
        *,
        source: str,
        write_description: str | None = None,
    ) -> str:
        classification = classify_database_access(exc)
        category = classification.category
        worker_timeout = exc if isinstance(exc, NetworkWriteWorkerTimeout) else None
        if worker_timeout is not None and worker_timeout.phase == "local_coordination":
            category = "locked_busy"
        self._last_failure_category = category
        if category in {"corruption", "schema_incompatible", "policy_block"} or runtime_outage_transition_allowed(category):
            from rem_card.app.role_admission import invalidate_role_admission
            invalidate_role_admission()
        transition_allowed = runtime_outage_transition_allowed(category)
        outcome_unknown = bool(worker_timeout is None or worker_timeout.outcome_unknown)
        if write_description and transition_allowed and outcome_unknown:
            self._unconfirmed_write_count += 1
        if not transition_allowed:
            return category

        active_count = int(getattr(self._queue, "active_count", lambda: 0)())
        pending_count = int(getattr(self._queue, "pending_count", lambda: 0)())
        info = {
            "category": category,
            "reason": classification.reason,
            "source": str(source or ""),
            "role": str(self._runtime_role or ""),
            "detected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "write_description": str(write_description or ""),
            "pending_count": pending_count,
            "active_write_in_progress": active_count > 0,
            "unconfirmed_write_count": int(self._unconfirmed_write_count),
        }
        # A concurrent read failure cannot determine a queued write's outcome.
        # The registry still tracks pending and genuinely unknown operations.
        if active_count > 0 and outcome_unknown and (write_description or worker_timeout is not None):
            self._unknown_active_write = True
        self.block_new_writes_for_runtime_outage(info)
        if not self._outage_signal_emitted:
            self._outage_signal_emitted = True
            self.network_outage_detected.emit(dict(info))
        return category

    def _check_standby_scheduler_outage_status(self, scheduler) -> None:
        try:
            status = scheduler.get_status()
        except Exception:
            return
        if int(status.get("consecutive_failures") or 0) < 3:
            return
        text = f"{status.get('last_status', '')} {status.get('last_reason', '')} {status.get('last_error', '')}"
        category = classify_database_access_error(RuntimeError(text))
        if runtime_outage_transition_allowed(category):
            self._handle_database_access_failure(RuntimeError(text), source="emergency_standby_scheduler")
