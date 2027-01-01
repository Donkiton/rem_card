"""Serializable clinical commands and reconciliation with shared receipts."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
import threading
import uuid
import zlib
from contextlib import closing
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from time import monotonic, perf_counter, sleep

from rem_card.app.clinical_write_journal import (
    database_generation, is_sqlite_busy, protect_bytes, unprotect_bytes, unprotect_payload,
)
from rem_card.app.logger import logger
from rem_card.app.write_operation_diagnostics import transaction_body_step, safe_write_metric, write_diagnostic_fields
from rem_card.app.sqlite_shared import (
    QueuedWriteDeadlineExceeded, SQLiteBeginBusyError, clinical_writer_intent, db_writer_busy,
)
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.data.dto import lab_orders_dto, procedures_dto, remcard_dto
from rem_card.services.clinical_validation import ClinicalValidationError
from rem_card.services.concurrency import EXPECTED_ABSENT, DataConflictError
from rem_card.services.shift_service import ShiftService


_METHODS = {
    "facade": frozenset({
        "add_vital", "add_vital_from_card", "undo_vital_change", "undo_latest_vital", "delete_last_vital",
        "save_vital_settings", "create_empty_card", "create_plan_card", "save_emergency_notice",
        "set_nurse_order_mark", "cancel_nurse_order_mark",
        "set_doctor_order_mark", "cancel_doctor_order_mark", "mark_lab_order_completed",
        "commit_local_order_draft_for_refresh", "commit_local_order_followup",
        "commit_local_order_draft", "finalize_order_card", "clear_order_drafts",
        "create_case", "add_event", "replace_tube", "close_case",
        "rollback_last_ventilation_action", "edit_ventilation_event",
        "save_cvc_procedure", "save_lumbar_puncture_procedure", "save_transfusion_procedure",
        "create_empty_cvc_procedure", "create_empty_lumbar_puncture_procedure",
        "create_empty_transfusion_procedure", "cancel_procedure", "delete_procedure",
        "create_lab_order", "create_lab_orders", "update_lab_order_details", "delete_lab_orders",
        "replace_lab_orders_from_date",
        "create_oral_intake_fact", "update_oral_intake_fact", "delete_oral_intake_fact",
        "upsert_diet_plan", "delete_diet_plan", "assign_diet_version", "delete_diet_version",
        "delete_oral_intake_event", "upsert_oral_intake_event", "apply_oral_intake_changes",
        "undo_oral_intake_changes", "clear_oral_intake_facts", "undo_last_oral_intake_action",
        "undo_latest_oral_intake",
    }),
    "fluid": frozenset({
        "upsert_hourly_output", "undo_hourly_output", "undo_latest_hourly_output",
        "restore_hourly_output", "delete_fluid_by_id",
    }),
    "status": frozenset({
        "change_status", "change_status_with_outcome_details", "record_cpr_recovery",
        "rollback_last_status", "update_event_bounds",
    }),
}
_TYPES = {
    value.__name__: value
    for module in (remcard_dto, lab_orders_dto, procedures_dto)
    for value in vars(module).values()
    if isinstance(value, type) and value.__module__ == module.__name__
    and (is_dataclass(value) or issubclass(value, Enum))
}
_SCALARS = {cls.__name__: cls for cls in (datetime, date, time, Decimal)}
_ADMISSION_METHODS = frozenset({
    "save_emergency_notice",
    "save_vital_settings", "create_empty_card", "create_plan_card", "delete_last_vital",
    "commit_local_order_draft_for_refresh", "commit_local_order_followup", "commit_local_order_draft", "finalize_order_card",
    "clear_order_drafts", "create_case", "create_empty_cvc_procedure", "create_empty_lumbar_puncture_procedure",
    "create_empty_transfusion_procedure", "create_lab_orders", "delete_lab_orders", "replace_lab_orders_from_date",
    "create_oral_intake_fact", "upsert_diet_plan", "delete_diet_plan", "assign_diet_version",
    "apply_oral_intake_changes", "undo_oral_intake_changes", "clear_oral_intake_facts",
    "undo_last_oral_intake_action", "change_status", "change_status_with_outcome_details",
    "record_cpr_recovery", "rollback_last_status", "upsert_hourly_output",
    "undo_latest_vital", "undo_latest_hourly_output", "undo_latest_oral_intake",
})
_ENTITY_ADMISSION = {
    **dict.fromkeys(("set_nurse_order_mark", "cancel_nurse_order_mark", "set_doctor_order_mark", "cancel_doctor_order_mark"),
                    "SELECT o.admission_id FROM administrations AS a JOIN orders AS o ON o.id=a.order_id WHERE a.id=?"),
    **dict.fromkeys(("mark_lab_order_completed", "update_lab_order_details"), "SELECT admission_id FROM lab_orders WHERE id=?"),
    **dict.fromkeys(("add_event", "replace_tube", "close_case", "rollback_last_ventilation_action"),
                    "SELECT admission_id FROM ivl_episodes WHERE id=?"),
    **dict.fromkeys(("update_oral_intake_fact", "delete_oral_intake_fact"), "SELECT admission_id FROM oral_intake_events WHERE id=?"),
    "edit_ventilation_event": "SELECT admission_id FROM clinical_events WHERE id=?",
    "update_event_bounds": "SELECT admission_id FROM patient_status_events WHERE id=?",
    "cancel_procedure": "SELECT admission_id FROM procedures WHERE id=?",
    "undo_hourly_output": "SELECT admission_id FROM fluids WHERE id=?",
}
_BALANCE_FIELDS = {
    "urine": "Диурез", "drain_output": "Дренажи", "ng_output": "Зонд",
    "stool": "Стул", "other_output": "Прочее выведение",
}


def clinical_action_label(description: str) -> str:
    code = description.partition(":")[0].lower()
    domains = (
        (("emergency_notice",), "Номер экстренного извещения"),
        (("balance", "fluid"), "Баланс жидкости"),
        (("vital",), "Витальные показатели"),
        (("ivl", "ventilation"), "ИВЛ"),
        (("lab",), "Лабораторные анализы"),
        (("diet", "oral_intake"), "Питание"),
        (("procedure", "transfusion"), "Процедуры"),
        (("status", "cpr"), "Статус пациента"),
        (("order", "mark", "administration"), "Назначения и отметки"),
    )
    for parts, label in domains:
        if any(part in code for part in parts):
            return label
    return "Запись в медицинскую карту"


def clinical_action_context(method, args, kwargs):
    """UI details available without a journal row or a database connection."""
    first = args[0] if args else None
    admission_id = kwargs.get("admission_id")
    if admission_id is None and method in _ADMISSION_METHODS:
        admission_id = first
    if admission_id is None:
        admission_id = first.get("admission_id") if isinstance(first, dict) else getattr(first, "admission_id", None)
    if method == "undo_hourly_output" and isinstance(first, tuple):
        first = first[1]
    entity_id = first if isinstance(first, int) and method in _ENTITY_ADMISSION else None
    context = {}
    when = getattr(first, "timestamp", None) or next((
        kwargs[key] for key in ("event_time", "marked_at", "completed_at", "submitted_at", "shift_date", "timestamp")
        if isinstance(kwargs.get(key), datetime)
    ), None)
    if when is None and method in _ADMISSION_METHODS:
        time_arg = 2 if method == "change_status_with_outcome_details" else 1
        if len(args) > time_arg and isinstance(args[time_arg], datetime):
            when = args[time_arg]
    hour = None
    if method == "upsert_hourly_output":
        hour = kwargs.get("hour", args[2] if len(args) > 2 else None)
        if hour is not None and isinstance(when, datetime):
            when = ShiftService.resolve_datetime(f"{int(hour):02d}:00", when)
    details = []
    if isinstance(when, datetime):
        details.append(when.strftime("%d.%m.%Y" if hour is not None else "%d.%m.%Y %H:%M"))
    if hour is not None:
        details.append(f"{int(hour):02d}:00")
        field = _BALANCE_FIELDS.get(kwargs.get("row_key", args[3] if len(args) > 3 else None))
        if field:
            details.append(field)
    if entity_id is not None:
        details.append(f"Запись №{entity_id}")
    if details:
        context["detail"] = " · ".join(details)
    if isinstance(admission_id, int):
        context["admission_id"] = admission_id
    return context, entity_id


class ClinicalJournalUnavailable(RuntimeError):
    """The input could not be durably accepted on this computer."""


class ClinicalJournalBusy(ClinicalJournalUnavailable):
    """A temporary contention in the local journal permits an explicit retry."""


class ClinicalWriteRejected(RuntimeError):
    """The clinical operation explicitly declined to apply the input."""


class ClinicalDatabaseChanged(DataConflictError):
    """The addressed database is no longer the same file."""


class ClinicalIntentUnreadable(ClinicalJournalUnavailable):
    """The stored command cannot be interpreted by this installation."""


class ClinicalOrderDependencyPending(RuntimeError):
    """The preceding save has not reached the shared database."""


class ClinicalOrderDependencyAbandoned(DataConflictError):
    """The preceding save has no receipt or retained journal command."""


_RECOVERY_READ_BUDGET_SEC = 1.0
_RECOVERY_SQLITE_BUSY_SEC = 0.1
_RECOVERY_READ_UNAVAILABLE = object()
_SET_MARK_METHODS = {"set_nurse_order_mark", "set_doctor_order_mark"}
_CANCEL_MARK_METHODS = {"cancel_nurse_order_mark", "cancel_doctor_order_mark"}
_CLOSED_INTENTS = {"confirmed", "superseded"}
_CURRENT_MARK_CELL = """
    SELECT COALESCE(a.version, 0), a.actual_time, o.is_committed
    FROM administrations a JOIN orders o ON o.id=a.order_id
    WHERE a.id=? AND a.is_committed=1 AND COALESCE(a.status, '') NOT IN ('cancelled', 'deleted')
      AND COALESCE(o.status, '') NOT IN ('cancelled', 'deleted')
      AND a.id=(SELECT MAX(id) FROM administrations
                WHERE order_id=a.order_id AND is_committed=1
                  AND DATETIME(planned_time)=DATETIME(a.planned_time))
"""


def _mark_identity(decoded):
    """Keep the original version guard even for cancellations without a click time."""
    target, method, args, kwargs = decoded
    if target != "facade" or method not in _SET_MARK_METHODS | _CANCEL_MARK_METHODS or not args:
        return None
    admin_id, version = args[0], kwargs.get("expected_version")
    if type(admin_id) is not int or admin_id <= 0 or type(version) is not int or version < 0:
        return None
    if method in _CANCEL_MARK_METHODS:
        return method, admin_id, None, version, None
    if len(args) != 2 or set(kwargs) - {"marked_at", "expected_version", "performer_id"}:
        return None
    from rem_card.services.order_domain_service import NURSE_MARK_EXECUTED, NURSE_MARK_NOT_EXECUTED

    mark, performer = args[1], kwargs.get("performer_id")
    if performer is not None and type(performer) is not int:
        return None
    if mark not in (NURSE_MARK_EXECUTED, NURSE_MARK_NOT_EXECUTED):
        return None
    return method, admin_id, mark, version, performer


def _mark_request_id(generation, identity, marked_at):
    # The receipt retains its unique operation_id. Index an opaque fingerprint of
    # the exact second command so its time and target can be checked after restart.
    payload = json.dumps([generation, identity, marked_at], separators=(",", ":"))
    return "clinical-mark-v1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


class _ClinicalRecoveryProbe:
    """Read central receipts and optional labels without joining the writer queue."""

    def __init__(self, path, lock_path, generation, is_cancelled):
        self.path = path
        self.lock_path = lock_path
        self.generation = generation
        self.is_cancelled = is_cancelled
        self.deadline = monotonic() + _RECOVERY_READ_BUDGET_SEC
        self.connection = None
        self.unavailable = False
        self.wrong_database = False

    def _remaining(self):
        return 0.0 if self.is_cancelled() else max(0.0, self.deadline - monotonic())

    def close(self):
        if self.connection is not None:
            self.connection.close()

    def fetch_one(self, query, params):
        if self.unavailable or not self._remaining():
            return _RECOVERY_READ_UNAVAILABLE
        try:
            if self.connection is None:
                if database_generation(self.path) != self.generation:
                    self.wrong_database = True
                    self.unavailable = True
                    return _RECOVERY_READ_UNAVAILABLE
                self.connection = sqlite3.connect(
                    build_sqlite_file_uri(self.path, mode="ro"), uri=True, isolation_level=None,
                    timeout=min(self._remaining(), _RECOVERY_SQLITE_BUSY_SEC),
                )
                self.connection.set_progress_handler(lambda: int(not self._remaining()), 1000)
            busy_ms = int(min(self._remaining(), _RECOVERY_SQLITE_BUSY_SEC) * 1000)
            self.connection.execute(f"PRAGMA busy_timeout={busy_ms}")
            with closing(self.connection.execute(query, params)) as cursor:
                result = cursor.fetchone()
            self.wrong_database = database_generation(self.path) != self.generation
        except (sqlite3.Error, OSError, ValueError):
            self.unavailable = True
            return _RECOVERY_READ_UNAVAILABLE
        if self.wrong_database or not self._remaining():
            self.unavailable = True
            return _RECOVERY_READ_UNAVAILABLE
        return result

    def receipt(self, operation_id):
        writer_active = self._shared_writer_active()
        result = self.fetch_one("SELECT 1 FROM runtime_write_receipts WHERE operation_id=?", (operation_id,))
        if result is _RECOVERY_READ_UNAVAILABLE:
            return None
        if result is not None:
            return True
        # A committed receipt is conclusive. A missing receipt is ambiguous
        # if a shared writer could still commit it during this read.
        return None if writer_active or self._shared_writer_active() or not self._remaining() else False

    def _shared_writer_active(self):
        if self.lock_path is None or self.unavailable or not self._remaining():
            return False
        try:
            return db_writer_busy(self.lock_path)
        except OSError:
            # A failed SMB probe cannot establish that a missing receipt is final.
            return True

    def reconcile_mark(self, row, identity, original_time, node_id):
        method, admin_id, mark, version, performer = identity
        current = self.fetch_one(_CURRENT_MARK_CELL, (admin_id,))
        if current is _RECOVERY_READ_UNAVAILABLE:
            return "unknown", False
        if current is None:
            return "conflict", False
        # A doctor's edit can temporarily revert a published order to a draft.
        if current[2] != 1:
            return "unknown", False
        if current[0] == version:
            return "failed", True
        if mark is None or not isinstance(original_time, datetime) or not node_id or node_id.startswith("legacy-"):
            return "conflict", False
        try:
            if current[0] != version + 1 or datetime.fromisoformat(current[1]) <= original_time:
                return "conflict", False
        except (ValueError, TypeError):
            return "conflict", False
        # Verify the indexed receipt and the still-current, committed cell in
        # one read. A cancelled, replaced or subsequently edited mark cannot match.
        proof = self.fetch_one(
            _CURRENT_MARK_CELL + """
              AND a.version=? AND a.actual_time=? AND a.comment=? AND a.performer_id IS ?
              AND EXISTS (SELECT 1 FROM runtime_write_receipts r
                          WHERE r.request_id=? AND r.request_id<>'' AND r.operation_id<>?
                            AND r.source=? AND r.role=? AND r.node_id=?
                            AND r.committed_at > STRFTIME('%Y-%m-%d %H:%M:%f', ?, 'unixepoch'))""",
            (admin_id, version + 1, current[1], mark, performer,
             _mark_request_id(self.generation, identity, current[1]), row["operation_id"],
             f"clinical:{method}", row["role"], node_id, row["accepted_at"]),
        )
        if proof is _RECOVERY_READ_UNAVAILABLE or (proof and proof[2] != 1):
            return "unknown", False
        return ("superseded" if proof else "conflict"), False


def _pack(value):
    if isinstance(value, Enum) and _TYPES.get(type(value).__name__) is type(value):
        return ["enum", type(value).__name__, _pack(value.value)]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if type(value) in _SCALARS.values():
        return ["scalar", type(value).__name__, str(value)]
    if isinstance(value, timedelta):
        return ["timedelta", value.days, value.seconds, value.microseconds]
    if type(value) in (tuple, list, set, frozenset):
        return [type(value).__name__, [_pack(item) for item in value]]
    if isinstance(value, dict):
        return ["dict", [[_pack(key), _pack(item)] for key, item in value.items()]]
    if _TYPES.get(type(value).__name__) is type(value):
        return ["dto", type(value).__name__, {field.name: _pack(getattr(value, field.name)) for field in fields(value)}]
    raise TypeError(f"Unsupported clinical command data type: {type(value).__name__}")


def _unpack(value):
    if not isinstance(value, list):
        return value
    kind, *items = value
    if kind == "enum":
        return _TYPES[items[0]](_unpack(items[1]))
    if kind == "dto":
        return _TYPES[items[0]](**{key: _unpack(item) for key, item in items[1].items()})
    if kind == "scalar":
        cls = _SCALARS[items[0]]
        return cls(items[1]) if cls is Decimal else cls.fromisoformat(items[1])
    if kind == "timedelta":
        return timedelta(days=items[0], seconds=items[1], microseconds=items[2])
    if kind == "dict":
        return {_unpack(key): _unpack(item) for key, item in items[0]}
    collection = {"tuple": tuple, "list": list, "set": set, "frozenset": frozenset}[kind]
    return collection(_unpack(item) for item in items[0])


def _validate_method(target: str, method: str) -> None:
    if method not in _METHODS.get(target, ()):
        raise ValueError(f"Unregistered clinical command: {target}.{method}")


class ClinicalWrite:
    def __init__(self, service, target: str, method: str, args: tuple, kwargs: dict):
        self.service = service
        self.target = target
        self.method = method
        self.args = args
        self.kwargs = kwargs
        self.operation_id = uuid.uuid4().hex
        self._owner = None
        self._frozen_payload = None
        self.local_predecessor = None
        self.on_journaled = None

    def __call__(self):
        return getattr(self.service, self.method)(*self.args, **self.kwargs)

    @property
    def is_journaled(self):
        return self._owner is not None

    def discard(self) -> bool:
        return self._owner is not None and self._owner.discard(self.operation_id)

    def freeze_payload(self) -> str:
        if self._frozen_payload is None:
            self._frozen_payload = self.payload()
        return self._frozen_payload

    def payload(self) -> str:
        _validate_method(self.target, self.method)
        return json.dumps([1, self.target, self.method, _pack(self.args), _pack(self.kwargs)],
                          ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def clinical_write(service, method: str, *args, target: str = "facade", **kwargs) -> ClinicalWrite:
    return ClinicalWrite(service, target, method, args, kwargs)


def is_retryable_clinical_failure(exc: Exception) -> bool:
    if isinstance(exc, (QueuedWriteDeadlineExceeded, SQLiteBeginBusyError, ClinicalOrderDependencyPending,
                        ClinicalJournalBusy)):
        return True
    return is_sqlite_busy(exc)


class ClinicalWriteCoordinator:
    def __init__(self, db, facade, journal, generation: str, role: str, terminal_state):
        self.db = db
        self.facade = facade
        self.journal = journal
        self.generation = generation
        self.role = role
        self.terminal_state = terminal_state
        self._active: set[str] = set()
        # A local lock can prevent persisting a known outcome. Permission to
        # discard that command does not imply permission to replay it.
        self._unrecorded_failures: dict[str, tuple[str, bool]] = {}
        self._active_lock = threading.Lock()

    def _service(self, target: str):
        if target == "fluid":
            return self.facade.fluid_service
        if target == "status":
            return self.facade.status_service
        return self.facade

    def prepare(self, action: ClinicalWrite, description: str):
        try:
            with self._active_lock:
                if action.operation_id in self._active:
                    raise ClinicalJournalUnavailable("Эта запись уже обрабатывается.")
                if action._owner is None:
                    predecessor = action.local_predecessor
                    if predecessor is not None and not predecessor.is_journaled:
                        raise ClinicalOrderDependencyPending("Сначала завершите предыдущее сохранение назначений.")
                    payload = action.freeze_payload()
                    self.journal.record(action.operation_id, self.generation, description, payload)
                    action._owner = self
                elif action._owner is not self or not self.journal.retry_failed(
                    action.operation_id,
                    allow_pending=self._unrecorded_failures.get(action.operation_id) == ("failed", True),
                ):
                    raise ClinicalJournalUnavailable("Эту запись сейчас нельзя повторить.")
                self._unrecorded_failures.pop(action.operation_id, None)
                self._active.add(action.operation_id)
        except (ClinicalJournalUnavailable, ClinicalOrderDependencyPending):
            raise
        except Exception as exc:
            if isinstance(exc, sqlite3.Error) and is_retryable_clinical_failure(exc):
                raise ClinicalJournalBusy("Локальный журнал RemCard занят.") from exc
            raise ClinicalJournalUnavailable("Не удалось принять действие в локальный журнал RemCard.") from exc
        return lambda: self.apply(action.operation_id)

    def discard(self, operation_id: str, *, recovered: bool = False) -> bool:
        with self._active_lock:
            if operation_id in self._active:
                return False
            removed = self.journal.remove(
                operation_id, only_resolved=True,
                allow_pending=not recovered and operation_id in self._unrecorded_failures,
            )
            if removed:
                self._unrecorded_failures.pop(operation_id, None)
            return removed

    def _standard_clinical_budget(self, options):
        return (self.role in {"doctor", "nurse"} and not options.get("interactive")
                and options.get("write_deadline_monotonic") is None
                and options.get("write_budget_ms", 10000) == 10000)

    def _run_against_current_database(self, row: dict, operation, *, clinical_transaction=False):
        def guarded(cursor):
            if row["generation"] != database_generation(self.db.db_path):
                raise ClinicalDatabaseChanged("Рабочая база была заменена. Проверьте карту перед новым вводом.")
            return operation(cursor)

        options = self.db._current_thread_write_metadata()
        options.setdefault("write_budget_ms", 10000)
        if clinical_transaction:
            options["clinical_transaction"] = True
            if self._standard_clinical_budget(options):
                # Include the advisory SMB call in the same access budget.
                started = perf_counter()
                options["write_deadline_monotonic"] = started + 10.0
                options["clinical_body_budget_ms"] = 11000
                options["clinical_attempt_deadline"] = started + 15.0
            begin_timeouts = options.get("begin_busy_timeouts_ms", {})
            if row["description"].startswith("status_outcome:") and "status_outcome_details" in begin_timeouts:
                options["begin_busy_timeouts_ms"] = {**begin_timeouts, row["description"]: begin_timeouts["status_outcome_details"]}
        # No network access on the GUI thread. Announce after durable intake,
        # before the central I/O mutex. Only the exclusive lock permits writes.
        path = getattr(self.db, "medical_db_lock_path", None) if clinical_transaction else None
        with clinical_writer_intent(path):
            return self.db.run_write_operation(guarded, source=row["description"], write_options=options)

    @staticmethod
    def _has_receipt(cursor, operation_id: str) -> bool:
        cursor.execute("SELECT 1 FROM runtime_write_receipts WHERE operation_id=?", (operation_id,))
        return cursor.fetchone() is not None

    @staticmethod
    def _order_receipt(cursor, operation_id: str):
        return cursor.execute(
            "SELECT result_json FROM runtime_write_receipts WHERE operation_id=?", (operation_id,),
        ).fetchone()

    @staticmethod
    def _encode_order_projection(result: dict) -> str:
        packed = json.dumps(_pack(result), allow_nan=False, separators=(",", ":")).encode("utf-8")
        protected = protect_bytes(zlib.compress(packed, level=1))
        return json.dumps({"clinical_order_projection_v1": base64.b64encode(protected).decode("ascii")})

    @staticmethod
    def _decode_order_projection(receipt, legacy_projection):
        result = json.loads(receipt[0])
        encoded = result.get("clinical_order_projection_v1") if isinstance(result, dict) else None
        if encoded:
            protected = base64.b64decode(encoded, validate=True)
            return _unpack(json.loads(zlib.decompress(unprotect_bytes(protected))))
        return _unpack(json.loads(legacy_projection)) if legacy_projection is not None else None

    def _execute(self, row: dict):
        operation_id = row["operation_id"]
        decoded = self._decode_row(row)
        _target, method, _args, kwargs = decoded
        identity = _mark_identity(decoded) if method in _SET_MARK_METHODS else None
        request_id = None
        if identity and isinstance(kwargs.get("marked_at"), datetime):
            request_id = _mark_request_id(row["generation"], identity, kwargs["marked_at"].isoformat())
        parent = kwargs.get("parent_operation_id") if method == "commit_local_order_followup" else None
        # Older receipts stored their projection in the local journal. Resolve
        # the fallback before taking the shared DB lock, including for retries.
        try:
            own_legacy = self.journal.read_order_projection(operation_id, row["generation"]) if method in {
                "commit_local_order_draft_for_refresh", "commit_local_order_followup",
            } else None
            parent_legacy = self.journal.read_order_projection(parent, row["generation"]) if parent else None
            parent_pending = bool(parent and self.journal.read(parent))
        except sqlite3.Error as exc:
            if is_retryable_clinical_failure(exc):
                raise ClinicalJournalBusy("Локальный журнал RemCard занят.") from exc
            raise

        def mutate(cursor):
            with transaction_body_step("receipt_lookup"):
                receipt = self._order_receipt(cursor, operation_id)
            if receipt is not None:
                return self._decode_order_projection(receipt, own_legacy)
            target, method, args, kwargs = self._validated_command(row, decoded=decoded)
            preceding = None
            if method == "commit_local_order_followup":
                receipt = self._order_receipt(cursor, parent)
                if receipt is None:
                    if not parent_pending:
                        raise ClinicalOrderDependencyAbandoned("Предыдущее сохранение отменено. Проверьте лист назначений.")
                    raise ClinicalOrderDependencyPending("Сначала завершите предыдущее сохранение назначений.")
                previous = self._decode_order_projection(receipt, parent_legacy)
                if previous is None:
                    raise DataConflictError("Проверьте лист назначений. Данные предыдущего сохранения недоступны.")
                preceding = previous
                projection = previous["draft_projection"]
                if (projection["admission_id"], projection["shift_date"]) != args:
                    raise DataConflictError("Изменился контекст предыдущего сохранения назначений.")
                from rem_card.services.order_draft_followup import rebase_followup_draft

                kwargs, _ = rebase_followup_draft(
                    kwargs["submitted"], kwargs["desired"], projection, previous["order_id_map"],
                )
                method = "commit_local_order_draft_for_refresh"
            result = getattr(self._service(target), method)(*args, **kwargs)
            if result is False:
                if method == "create_empty_card":
                    raise DataConflictError("Карта уже создана. Обновите данные карты.")
                raise ClinicalWriteRejected("Действие не применено. Проверьте данные в карте перед повторным вводом.")
            # A dependent save needs the exact projection that was committed.
            # Keep it atomic with the receipt without touching pending.db here.
            with transaction_body_step("receipt_encode"):
                result_json = self._encode_order_projection(result) if (
                    method == "commit_local_order_draft_for_refresh" and isinstance(result, dict) and "draft_projection" in result
                ) else "null"
            with transaction_body_step("receipt_insert"):
                cursor.execute(
                    "INSERT INTO runtime_write_receipts (operation_id, source, node_id, role, result_json, request_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (operation_id, f"clinical:{method}", self.db._node_id, self.role, result_json, request_id),
                )
            if preceding is not None:
                result = dict(result, preceding_projection=preceding)
            return result

        result = self._run_against_current_database(row, mutate, clinical_transaction=True)
        try:
            if isinstance(result, dict) and "draft_projection" in result:
                self.journal.prune_order_projections(operation_id)
        except Exception as exc:
            logger.warning("Clinical order projection cleanup failed (%s, %s)", operation_id, type(exc).__name__)
        try:
            self.journal.remove(operation_id)
        except Exception as exc:
            # The central receipt already confirms the write. A restart can
            # remove the leftover local row with its original operation ID.
            logger.warning("Clinical write receipt cleanup failed (%s, %s)", operation_id, type(exc).__name__)
        return result

    @staticmethod
    def _decode_row(row: dict):
        try:
            version, target, method, args, kwargs = json.loads(unprotect_payload(row["payload"]))
            if version != 1:
                raise ValueError("Unsupported clinical command version")
            _validate_method(target, method)
            return target, method, _unpack(args), _unpack(kwargs)
        except Exception as exc:
            raise ClinicalIntentUnreadable("Не удалось прочитать действие из локального журнала RemCard.") from exc

    @classmethod
    def _validated_command(cls, row: dict, *, decoded=None):
        target, method, args, kwargs = decoded if decoded is not None else cls._decode_row(row)
        refresh_message = "В сохранённом действии не хватает исходных данных. Обновите карту перед повторным вводом."

        def guarded_status(event_id_key, revision_key):
            event_id = kwargs.get(event_id_key)
            return event_id == EXPECTED_ABSENT or (event_id is not None and kwargs.get(revision_key) is not None)

        def dated(key, position):
            return isinstance(kwargs.get(key, args[position] if len(args) > position else None), datetime)

        if target == "status" and method in {
            "change_status", "change_status_with_outcome_details", "record_cpr_recovery", "rollback_last_status",
        }:
            if not guarded_status("expected_active_event_id", "expected_active_revision"):
                raise DataConflictError(refresh_message)
            if method == "change_status" and not isinstance(kwargs.get("event_time"), datetime):
                raise DataConflictError(refresh_message)
            if method == "change_status_with_outcome_details" and not dated("event_time", 2):
                raise DataConflictError(refresh_message)
            if method == "record_cpr_recovery" and not (dated("clinical_time", 1) and dated("recovery_time", 2)):
                raise DataConflictError(refresh_message)
            if method == "rollback_last_status" and not guarded_status("expected_latest_event_id", "expected_latest_revision"):
                raise DataConflictError(refresh_message)

        if method == "save_emergency_notice" and (
            not isinstance(kwargs.get("expected_number"), str) or not isinstance(kwargs.get("submitted_at"), datetime)
            or type(kwargs.get("expected_revision")) is not int
        ):
            raise DataConflictError(refresh_message)
        if target == "facade" and method == "assign_diet_version" and kwargs.get("expected_version") is None:
            if kwargs.get("version_id") is not None:
                raise DataConflictError(refresh_message)
            kwargs["expected_version"] = EXPECTED_ABSENT
        if method == "commit_local_order_followup" and (
            len(args) != 2 or not isinstance(args[1], datetime)
            or not isinstance(kwargs.get("parent_operation_id"), str)
            or not isinstance(kwargs.get("submitted"), dict)
            or not isinstance(kwargs.get("desired"), dict)
        ):
            raise ClinicalIntentUnreadable("Не удалось прочитать зависимое сохранение назначений.")
        if target == "facade" and method in {"commit_local_order_draft", "commit_local_order_draft_for_refresh"}:
            if kwargs.get("deleted_order_ids") is None:
                # Previously stored drafts cannot distinguish an existing order from its removed copy.
                if any(int(getattr(order, "id", None) or 0) > 0 for order in kwargs.get("orders") or ()):
                    raise DataConflictError(refresh_message)
                kwargs["deleted_order_ids"] = ()
        return target, method, args, kwargs

    def _apply_with_retry(self, row):
        # Re-decode the frozen command on retry. Do not retain mutable DTOs or
        # replay the queue callback. _execute checks generation and receipt first.
        options = self.db._current_thread_write_metadata()
        if not self._standard_clinical_budget(options):
            return self._execute(row)
        try:
            return self._execute(row)
        except QueuedWriteDeadlineExceeded as exc:
            if (exc.database_outcome not in {"rolled_back", "not_started"}
                    or getattr(exc, "outcome_unknown", False) or self.terminal_state(exc) != "failed"):
                raise
            safe_write_metric("clinical_write_deadline_retry", 1, role=self.role,
                              operation_id=row["operation_id"], database_outcome=exc.database_outcome)
        sleep(0.35)
        return self._execute(row)

    def apply(self, operation_id: str):
        try:
            rows = self.journal.read(operation_id)
            if not rows:
                raise ClinicalJournalUnavailable("Запись отсутствует в локальном журнале RemCard.")
        except sqlite3.Error as exc:
            if is_retryable_clinical_failure(exc):
                raise ClinicalJournalBusy("Локальный журнал RemCard занят.") from exc
            raise
        result = self._apply_with_retry(rows[0])
        with self._active_lock:
            self._active.discard(operation_id)
        return result

    def failed(self, operation_id: str, exc: Exception) -> str:
        if isinstance(exc, ClinicalDatabaseChanged):
            state = "wrong_database"
        elif isinstance(exc, ClinicalOrderDependencyAbandoned):
            state = "dependency_abandoned"
        elif isinstance(exc, ClinicalIntentUnreadable):
            state = "unreadable"
        elif isinstance(exc, DataConflictError) or type(exc).__name__ == "OrderConflictError":
            state = "conflict"
        else:
            state = self.terminal_state(exc)
            # A failed rollback still needs receipt reconciliation, even for invalid input.
            if state == "failed" and isinstance(exc, ClinicalValidationError):
                state = "validation_rejected"
        retryable = state == "failed" and is_retryable_clinical_failure(exc)
        transition_failed = False
        try:
            self.journal.transition(operation_id, state, retryable=retryable)
        except Exception as journal_error:
            transition_failed = True
            logger.warning("Clinical write status update failed (%s, %s)", operation_id, type(journal_error).__name__)
        finally:
            with self._active_lock:
                if transition_failed and state in {"failed", "validation_rejected", "conflict", "dependency_abandoned"}:
                    self._unrecorded_failures[operation_id] = (state, retryable)
                self._active.discard(operation_id)
        return state

    def _report_context(self, row: dict, probe=None) -> dict:
        try:
            _target, method, args, kwargs = self._decode_row(row)
        except ClinicalIntentUnreadable:
            return {}
        context, entity_id = clinical_action_context(method, args, kwargs)
        if method in _SET_MARK_METHODS:
            context["label"] = "Установка отметки по назначению"
        elif method in _CANCEL_MARK_METHODS:
            context["label"] = "Снятие отметки по назначению"
        if method == "commit_local_order_followup":
            context["parent_operation_id"] = kwargs.get("parent_operation_id")
        if probe is None or row["generation"] != self.generation:
            return context

        target_admission = context.get("admission_id")
        if target_admission is None and entity_id is not None:
            entity = probe.fetch_one(_ENTITY_ADMISSION[method], (entity_id,))
            if entity is not None and entity is not _RECOVERY_READ_UNAVAILABLE:
                target_admission = int(entity[0])
        if target_admission is None:
            return context
        patient = probe.fetch_one(
            "SELECT a.id, a.history_number, p.full_name FROM admissions AS a "
            "JOIN patients AS p ON p.id=a.patient_id WHERE a.id=?",
            (target_admission,),
        )
        if patient is not None and patient is not _RECOVERY_READ_UNAVAILABLE:
            context["admission_id"] = int(patient[0])
            context["patient_label"] = " · ".join(value for value in (
                str(patient[2] or "").strip(), f"История №{patient[1]}" if patient[1] else "",
            ) if value)
        return context

    def _recover_retryable(self, row, probe, receipt_absent):
        try:
            decoded = self._validated_command(row)
            _target, method, _args, kwargs = decoded
        except ClinicalIntentUnreadable:
            return "unreadable", False
        except DataConflictError:
            return "conflict", False
        identity = _mark_identity(decoded)
        if identity:
            if not receipt_absent:
                return "unknown", False
            return probe.reconcile_mark(row, identity, kwargs.get("marked_at"), self.db._node_id)
        if method != "commit_local_order_followup":
            return "failed", True
        parent = kwargs["parent_operation_id"]
        if self.journal.read(parent):
            return "failed", True
        confirmed = probe.receipt(parent)
        if confirmed is None:
            return "unknown", False
        if confirmed:
            return "failed", True
        return "dependency_abandoned", False

    def _recovery_state(self, row, probe):
        if row["generation"] != self.generation:
            return "wrong_database", False
        state = row["state"]
        retryable = bool(row["retryable"])
        if state in {"pending", "unknown", "failed", "validation_rejected"}:
            started = monotonic()
            confirmed = probe.receipt(row["operation_id"])
            safe_write_metric("clinical_receipt_probe", round((monotonic()-started)*1000, 3),
                              result="confirmed" if confirmed else "unavailable" if confirmed is None else "absent",
                              **write_diagnostic_fields({"operation_id": row["operation_id"]}))
            if confirmed:
                return "confirmed", False
            if state in {"pending", "unknown"} and confirmed is None:
                return "unknown", False
            if state == "pending":
                with self._active_lock:
                    resolved = self._unrecorded_failures.get(row["operation_id"])
                if resolved is not None and not resolved[1]:
                    return resolved
            if state in {"pending", "unknown"} or retryable:
                return self._recover_retryable(row, probe, confirmed is False)
        return state, retryable

    def _settle_recovery_row(self, row, state, retryable, is_cancelled):
        operation_id = row["operation_id"]
        with self._active_lock:
            if is_cancelled() or operation_id in self._active or self.journal.read(operation_id) != [row]:
                return False
            if state in _CLOSED_INTENTS:
                self.journal.remove(operation_id)
                self._unrecorded_failures.pop(operation_id, None)
                return False
            if state not in {"unknown", "wrong_database"} and (state, retryable) != (row["state"], bool(row["retryable"])):
                self.journal.transition(operation_id, state, retryable=retryable)
                self._unrecorded_failures.pop(operation_id, None)
            return True

    def recover(self, *, is_cancelled=lambda: False) -> list[dict]:
        report = []
        probe = _ClinicalRecoveryProbe(
            self.db.db_path, getattr(self.db, "medical_db_lock_path", None), self.generation, is_cancelled,
        )
        with closing(probe):
            for row in self.journal.read():
                if is_cancelled():
                    return []
                operation_id = row["operation_id"]
                with self._active_lock:
                    if operation_id in self._active:
                        continue
                state, retryable = self._recovery_state(row, probe)
                context = self._report_context(row, probe) if state not in _CLOSED_INTENTS else {}
                if probe.wrong_database:
                    state, retryable = "wrong_database", False
                if self._settle_recovery_row(row, state, retryable, is_cancelled):
                    report.append({
                        "operation_id": operation_id, "description": row["description"],
                        "label": clinical_action_label(row["description"]), "accepted_at": row["accepted_at"],
                        "state": state, "retryable": retryable, **context,
                    })
        return report

    def recovered_action(self, operation_id: str) -> ClinicalWrite | None:
        rows = self.journal.read(operation_id)
        if not rows or rows[0]["generation"] != self.generation:
            return None
        target, method, args, kwargs = self._decode_row(rows[0])
        action = clinical_write(self._service(target), method, *args, target=target, **kwargs)
        action.operation_id = operation_id
        action._owner = self
        return action
