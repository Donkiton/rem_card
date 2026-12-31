import json
import logging
import os
import queue
import random
import re
import hashlib
import shutil
import socket
import sqlite3
import threading
import time
import uuid
import weakref
from contextlib import closing, contextmanager
from contextlib import nullcontext
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, ContextManager, Optional

from rem_card.app.db_wait_diagnostics import observe, mark_stage, mark_retry, current_context, current_operation
from rem_card.app.startup_diagnostics import measured
from rem_card.app.connection_diagnostics import connection_phase
from rem_card.app import sqlite_connection_diagnostics as connection_diagnostics
from rem_card.app.local_metrics import record_metric
from rem_card.app.db_availability import DatabaseClosedError
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.app.unified_access import _ByteLock
from rem_card.app.write_operation_diagnostics import (
    WriteOperationDiagnostics, current_write_diagnostic_context, transaction_cursor,
    write_diagnostic_fields, write_diagnostic_scope, write_operation_family,
)

NETWORK_SAFE_DB_PROFILE = "network_safe_v1"
SQLITE_BUSY_TIMEOUT_MS = max(100, int(os.environ.get("REMCARD_SQLITE_BUSY_TIMEOUT_MS", "10000")))
OPBLOCK_INTERACTIVE_WRITE_LOCK_TIMEOUT_MS = min(
    8000,
    max(5000, int(float(os.environ.get("REMCARD_OPBLOCK_INTERACTIVE_WRITE_LOCK_TIMEOUT_MS", "7000")))),
)
_SQLITE_ALLOWED_CONNECTION_PROFILES = {"network", "local_replica", "local_outbox"}
_SQLITE_ALLOWED_JOURNAL_MODES = {"DELETE", "TRUNCATE", "PERSIST", "MEMORY", "WAL", "OFF"}
_SQLITE_ALLOWED_SYNCHRONOUS = {"OFF", "NORMAL", "FULL", "EXTRA"}
_SQLITE_ALLOWED_TEMP_STORE = {"DEFAULT", "FILE", "MEMORY"}
_LOCK_READ_UNAVAILABLE = object()
_SLOW_DB_LOCK_MS = 1000.0
_SQLITE_NATIVE_MAINTENANCE_LOCK = threading.RLock()
_SQLITE_DIAGNOSTICS_LOCK = threading.Lock()
_ACTIVE_SQLITE_OPERATIONS: dict[int, dict[str, Any]] = {}
_LOCAL_PRIORITY_LOCK = threading.Lock()
_LOCAL_PRIORITIES: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


class _LocalWriterPriority:
    """Pause new local reads while an existing clinical write proceeds normally."""

    def __init__(self):
        self.condition = threading.Condition()
        self.writers: dict[int, int] = {}
        self.readers: dict[int, int] = {}

    @contextmanager
    def write(self):
        thread_id = threading.get_ident()
        with self.condition:
            self.writers[thread_id] = self.writers.get(thread_id, 0) + 1
        try:
            yield
        finally:
            with self.condition:
                self.writers[thread_id] -= 1
                if not self.writers[thread_id]:
                    del self.writers[thread_id]
                self.condition.notify_all()

    def _enter_read(self, thread_id, cancel_check, already_active):
        deadline = time.perf_counter() + SQLITE_BUSY_TIMEOUT_MS / 1000.0
        diagnostic = None
        previous_stage = None
        try:
            while True:
                if cancel_check is not None and cancel_check():
                    raise RuntimeError("SQLite read cancelled")
                with self.condition:
                    if already_active or not self.writers or thread_id in self.readers or thread_id in self.writers:
                        self.readers[thread_id] = self.readers.get(thread_id, 0) + 1
                        return
                    if diagnostic is None:
                        diagnostic = current_operation()
                        if diagnostic is not None:
                            previous_stage = diagnostic.payload["stage"]
                            diagnostic.stage("local_writer_wait")
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        raise sqlite3.OperationalError("database is locked: waiting for a local writer")
                    self.condition.wait(timeout=min(0.05, remaining))
        finally:
            if previous_stage is not None:
                diagnostic.stage(previous_stage)

    @contextmanager
    def read(self, *, cancel_check=None, already_active=False):
        thread_id = threading.get_ident()
        self._enter_read(thread_id, cancel_check, already_active)
        try:
            yield
        finally:
            with self.condition:
                self.readers[thread_id] -= 1
                if not self.readers[thread_id]:
                    del self.readers[thread_id]


def _local_writer_priority(database):
    # Pure string normalization. No realpath, stat or network identity probe.
    key = os.path.normcase(os.path.abspath(database))
    with _LOCAL_PRIORITY_LOCK:
        priority = _LOCAL_PRIORITIES.get(key)
        if priority is None:
            priority = _LocalWriterPriority()
            _LOCAL_PRIORITIES[key] = priority
        return priority


@dataclass(frozen=True)
class _LockFileSnapshot:
    exists: bool
    readable: bool
    reason: str
    payload: dict[str, Any] | None = None
    content_hash: str = ""
    size: int | None = None
    mtime_ns: int | None = None
    inode: int | None = None
    error_class: str = ""
    error_message_sanitized: str = ""


def _remove_unchanged_windows_lock(path: str, snapshot: _LockFileSnapshot) -> bool:
    """Verify contents and delete through the same handle, even on an SMB share."""
    import ctypes
    from ctypes import wintypes

    if snapshot.size is None:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    read_file = kernel32.ReadFile
    read_file.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    read_file.restype = wintypes.BOOL
    set_file_info = kernel32.SetFileInformationByHandle
    set_file_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    set_file_info.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    read_and_delete = 0x80000000 | 0x00010000  # GENERIC_READ | DELETE
    share_read, open_existing, open_reparse_point = 1, 3, 0x00200000
    handle = create_file(path, read_and_delete, share_read, None, open_existing, open_reparse_point, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # Deny concurrent writes and renames while comparing the opened file.
        content = ctypes.create_string_buffer(snapshot.size + 1)
        read_size = wintypes.DWORD()
        if not read_file(handle, content, len(content), ctypes.byref(read_size), None):
            raise ctypes.WinError(ctypes.get_last_error())
        contents_match = hashlib.sha256(content.raw[:read_size.value]).hexdigest() == snapshot.content_hash
        if read_size.value != snapshot.size or not contents_match:
            return False
        delete_file = wintypes.BOOLEAN(True)
        file_disposition_info = 4
        if not set_file_info(handle, file_disposition_info, ctypes.byref(delete_file), ctypes.sizeof(delete_file)):
            raise ctypes.WinError(ctypes.get_last_error())
        return True
    finally:
        close_handle(handle)


def _timestamp_ms() -> int:
    return int(time.time() * 1000.0)


def _payload_age_ms(payload: dict[str, Any]) -> Optional[float]:
    ts = payload.get("timestamp")
    if not isinstance(ts, (int, float)):
        return None
    return max(0.0, (time.time() - float(ts)) * 1000.0)


def _payload_created_at(payload: dict[str, Any]) -> str:
    ts = payload.get("timestamp")
    if not isinstance(ts, (int, float)):
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="milliseconds")
    except Exception:
        return ""


def describe_sqlite_lock_holder(lock_path: str) -> dict[str, Any]:
    """Read db.lock holder data for diagnostics without changing lock state."""
    path = str(lock_path or "")
    base = {
        "lock_path": path,
        "readable": False,
        "reason": "unknown",
        "holder_pid": None,
        "holder_host": "",
        "holder_user_id": "",
        "holder_source": "",
        "holder_created_at": "",
        "holder_age_ms": None,
    }
    if not path:
        base["reason"] = "missing"
        return base
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if is_persistent_db_lock(path) and not db_writer_busy(path):
                base["reason"] = "unlocked"
                return base
            payload = json.load(fh)
    except FileNotFoundError:
        base["reason"] = "missing"
        return base
    except PermissionError:
        base["reason"] = "permission_denied"
        return base
    except json.JSONDecodeError:
        base["reason"] = "parse_error"
        return base
    except Exception:
        base["reason"] = "unknown"
        return base
    if not isinstance(payload, dict):
        base["reason"] = "parse_error"
        return base
    base.update(
        {
            "readable": True,
            "reason": "ok",
            "holder_pid": payload.get("pid"),
            "holder_host": str(payload.get("host") or ""),
            "holder_user_id": str(payload.get("user_id") or ""),
            "holder_source": str(payload.get("source") or ""),
            "holder_lock_token": _diagnostic_lock_token(payload.get("lock_token")),
            "holder_created_at": _payload_created_at(payload),
            "holder_age_ms": _payload_age_ms(payload),
            **{f"holder_{key}": payload.get(key) for key in
               ("role", "thread_id", "session_id", "connection_id", "operation_id")},
        }
    )
    return base


def _diagnostic_lock_token(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{32}", value) else None


def _lock_holder_metric_fields(holder: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(holder or {})
    return {
        "lock_holder_pid": data.get("holder_pid"),
        "lock_holder_host": data.get("holder_host"),
        "lock_holder_source": data.get("holder_source"),
        "lock_holder_token": data.get("holder_lock_token"),
        "lock_holder_age_ms": data.get("holder_age_ms"),
        "lock_holder_read_reason": data.get("reason", "unknown"),
        "lock_holder_kind": "file_lock",
        "lock_holder_confidence": "reported" if data.get("readable") and data.get("holder_pid") and data.get("holder_host") else "unknown",
        **{f"lock_holder_{key}": data.get(f"holder_{key}") for key in
           ("role", "thread_id", "session_id", "connection_id", "operation_id")},
    }


def _sanitize_sqlite_error_message(exc: object, *, limit: int = 240) -> str:
    text = " ".join(str(exc or "").split())
    return text[:limit]


def _coerce_lock_pid(value: object) -> int | None:
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _same_host(left: object, right: object) -> bool:
    return str(left or "").strip().lower() == str(right or "").strip().lower()


def is_local_pid_alive(pid: int) -> bool | None:
    """Return False only when the local PID is definitely gone; None means unknown."""
    try:
        checked_pid = int(pid)
    except (TypeError, ValueError):
        return None
    if checked_pid <= 0:
        return None
    if checked_pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            process_query_limited_information = 0x1000
            process_synchronize = 0x00100000
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(
                process_query_limited_information | process_synchronize,
                False,
                checked_pid,
            )
            if not handle:
                error = ctypes.get_last_error()
                if error == 87:  # ERROR_INVALID_PARAMETER: PID does not exist.
                    return False
                return None
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return None
                return int(exit_code.value) == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(checked_pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return None
    except OSError:
        return None


def _bounded_opblock_interactive_timeout_ms(value: object = None) -> int:
    try:
        raw = int(float(value if value is not None else OPBLOCK_INTERACTIVE_WRITE_LOCK_TIMEOUT_MS))
    except Exception:
        raw = OPBLOCK_INTERACTIVE_WRITE_LOCK_TIMEOUT_MS
    return min(8000, max(5000, raw))


class OpBlockInteractiveWriteBusyTimeout(RuntimeError):
    def __init__(
        self,
        *,
        operation_name: str,
        source: str,
        timeout_ms: int,
        total_wait_ms: float,
        phase: str,
        holder: dict[str, Any] | None = None,
        sqlite_error_class: str = "",
        sqlite_error_message_sanitized: str = "",
        request_id: str = "",
        foreground_lease_id: str = "",
    ):
        self.operation_name = str(operation_name or "")
        self.source = str(source or "")
        self.timeout_ms = int(timeout_ms)
        self.total_wait_ms = float(total_wait_ms or 0.0)
        self.phase = str(phase or "")
        self.holder = dict(holder or {})
        self.sqlite_error_class = str(sqlite_error_class or "")
        self.sqlite_error_message_sanitized = str(sqlite_error_message_sanitized or "")
        self.request_id = str(request_id or "")
        self.foreground_lease_id = str(foreground_lease_id or "")
        super().__init__(self._build_message())

    def _build_message(self) -> str:
        holder_pid = self.holder.get("holder_pid")
        holder_host = str(self.holder.get("holder_host") or "")
        holder_source = str(self.holder.get("holder_source") or "")
        if holder_pid or holder_host or holder_source:
            return (
                "База занята процессом"
                f"{(' PID ' + str(holder_pid)) if holder_pid else ''}"
                f"{(' на ' + holder_host) if holder_host else ''}.\n"
                f"Операция: {holder_source or 'неизвестно'}.\n\n"
                "Действие не выполнено.\n"
                "Подождите несколько секунд и повторите.\n\n"
                "Если сообщение повторяется — закройте лишние окна RemCard на этом рабочем месте."
            )
        return (
            "База данных сейчас занята другой операцией.\n\n"
            "Действие не выполнено.\n"
            "Подождите несколько секунд и повторите.\n\n"
            "Если сообщение повторяется — закройте лишние окна RemCard на этом рабочем месте."
        )


def _set_active_sqlite_operation(thread_id: int, payload: dict[str, Any]) -> None:
    with _SQLITE_DIAGNOSTICS_LOCK:
        _ACTIVE_SQLITE_OPERATIONS[int(thread_id)] = dict(payload)


def _clear_active_sqlite_operation(thread_id: int) -> None:
    with _SQLITE_DIAGNOSTICS_LOCK:
        _ACTIVE_SQLITE_OPERATIONS.pop(int(thread_id), None)


def active_sqlite_operation_snapshot(*, limit: int = 4) -> dict[str, Any]:
    now = time.perf_counter()
    max_items = max(1, int(limit or 1))
    with _SQLITE_DIAGNOSTICS_LOCK:
        items = [dict(item) for item in _ACTIVE_SQLITE_OPERATIONS.values()]
    items.sort(key=lambda item: float(item.get("started_monotonic") or 0.0), reverse=True)
    compact: list[dict[str, Any]] = []
    for item in items[:max_items]:
        holder = dict(item.get("lock_holder") or {})
        compact.append(
            {
                "operation_name": str(item.get("operation_name") or ""),
                "source": str(item.get("source") or ""),
                "status": str(item.get("status") or ""),
                "db_path": str(item.get("db_path") or ""),
                "lock_path": str(item.get("lock_path") or ""),
                "attempt": item.get("attempt"),
                "age_sec": round(max(0.0, now - float(item.get("started_monotonic") or now)), 3),
                "lock_holder_pid": holder.get("holder_pid"),
                "lock_holder_host": holder.get("holder_host"),
                "lock_holder_source": holder.get("holder_source"),
                "lock_holder_age_ms": holder.get("holder_age_ms"),
            }
        )
    return {"active_count": len(items), "active": compact}


def _safe_env_int(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(float(raw))
    except Exception:
        return None


def _resolve_sqlite_profile_settings(profile: str = "network") -> dict[str, Any]:
    normalized_profile = str(profile or "network").strip().lower()
    if normalized_profile not in _SQLITE_ALLOWED_CONNECTION_PROFILES:
        normalized_profile = "network"

    settings_by_profile: dict[str, dict[str, Any]] = {
        "network": {
            "profile": "network",
            "journal_mode": "DELETE",
            "synchronous": "EXTRA",
            "temp_store": "MEMORY",
            "cache_kb": 8 * 1024,
            "mmap_mb": 0,
        },
        "local_replica": {
            "profile": "local_replica",
            "journal_mode": "WAL",
            "synchronous": "NORMAL",
            "temp_store": "MEMORY",
            "cache_kb": 32 * 1024,
            "mmap_mb": 128,
        },
        "local_outbox": {
            "profile": "local_outbox",
            "journal_mode": "WAL",
            "synchronous": "NORMAL",
            "temp_store": "MEMORY",
            "cache_kb": 16 * 1024,
            "mmap_mb": 64,
        },
    }
    settings = dict(settings_by_profile[normalized_profile])

    env_prefix = f"REMCARD_SQLITE_{normalized_profile.upper()}"
    journal_override = str(
        os.environ.get(f"{env_prefix}_JOURNAL_MODE", os.environ.get("REMCARD_SQLITE_JOURNAL_MODE", ""))
    ).strip().upper()
    if journal_override in _SQLITE_ALLOWED_JOURNAL_MODES:
        settings["journal_mode"] = journal_override

    synchronous_override = str(
        os.environ.get(f"{env_prefix}_SYNCHRONOUS", os.environ.get("REMCARD_SQLITE_SYNCHRONOUS", ""))
    ).strip().upper()
    if synchronous_override in _SQLITE_ALLOWED_SYNCHRONOUS:
        settings["synchronous"] = synchronous_override

    temp_store_override = str(
        os.environ.get(f"{env_prefix}_TEMP_STORE", os.environ.get("REMCARD_SQLITE_TEMP_STORE", ""))
    ).strip().upper()
    if temp_store_override in _SQLITE_ALLOWED_TEMP_STORE:
        settings["temp_store"] = temp_store_override

    cache_override = _safe_env_int(f"{env_prefix}_CACHE_KB")
    if cache_override is None:
        cache_override = _safe_env_int("REMCARD_SQLITE_CACHE_KB")
    if cache_override and cache_override > 0:
        settings["cache_kb"] = cache_override

    mmap_override = _safe_env_int(f"{env_prefix}_MMAP_MB")
    if mmap_override is None:
        mmap_override = _safe_env_int("REMCARD_SQLITE_MMAP_MB")
    if mmap_override and mmap_override >= 0:
        settings["mmap_mb"] = mmap_override

    if normalized_profile == "network":
        settings["journal_mode"] = "DELETE"
        settings["synchronous"] = "EXTRA"
        settings["mmap_mb"] = 0

    return settings


def configure_connection(
    conn: sqlite3.Connection,
    *,
    readonly: bool = False,
    profile: str = "network",
    preserve_journal_mode: bool = False,
):
    settings = _resolve_sqlite_profile_settings(profile)
    with connection_phase("configure_mutex_wait") as waiting:
        with _SQLITE_NATIVE_MAINTENANCE_LOCK:
            waiting.finish()
            with connection_phase("row_factory"):
                conn.row_factory = sqlite3.Row
            with connection_phase("casefold_function"):
                conn.create_function(
                    "CASEFOLD",
                    1,
                    lambda value: "" if value is None else str(value).casefold(),
                    deterministic=True,
                )
            with connection_phase("pragma_foreign_keys"):
                conn.execute("PRAGMA foreign_keys = ON")
            if readonly:
                with connection_phase("pragma_query_only"):
                    conn.execute("PRAGMA query_only = ON")
            else:
                if not preserve_journal_mode:
                    with connection_phase("pragma_journal_mode"):
                        conn.execute(f"PRAGMA journal_mode = {settings['journal_mode']}")
                with connection_phase("pragma_synchronous"):
                    conn.execute(f"PRAGMA synchronous = {settings['synchronous']}")
                _configure_connection_cache(conn, settings)
    if readonly:
        # This connection remains private to its opening thread. These settings
        # do not alter the database profile, but cache_size can read its schema
        # and wait on a remote writer. Keep that wait outside global native init.
        _configure_connection_cache(conn, settings)


def _configure_connection_cache(conn: sqlite3.Connection, settings: dict[str, Any]) -> None:
    if settings["temp_store"] != "DEFAULT":
        with connection_phase("pragma_temp_store"):
            conn.execute(f"PRAGMA temp_store = {settings['temp_store']}")
    if settings["cache_kb"]:
        with connection_phase("pragma_cache_size"):
            conn.execute(f"PRAGMA cache_size = {-int(settings['cache_kb'])}")
    if settings["mmap_mb"] is not None:
        with connection_phase("pragma_mmap_size"):
            conn.execute(f"PRAGMA mmap_size = {int(settings['mmap_mb']) * 1024 * 1024}")
    with connection_phase("pragma_busy_timeout"):
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")


def run_integrity_check(conn: sqlite3.Connection) -> tuple[bool, str]:
    started = time.perf_counter()
    ok = False
    try:
        # Keep long DB scans outside _SQLITE_NATIVE_MAINTENANCE_LOCK; UI connection setup uses it.
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row:
            return False, "integrity_check returned no result"
        result = row[0]
        ok = result == "ok"
        return ok, str(result)
    finally:
        record_metric(
            "integrity_check_duration_ms",
            round((time.perf_counter() - started) * 1000.0, 3),
            result="ok" if ok else "error",
            force_flush=not ok,
        )

@measured("sqlite_quick_check")
def run_quick_check(conn: sqlite3.Connection) -> tuple[bool, str]:
    started = time.perf_counter()
    ok = False
    try:
        # Keep long DB scans outside _SQLITE_NATIVE_MAINTENANCE_LOCK; UI connection setup uses it.
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row:
            return False, "quick_check returned no result"
        result = row[0]
        ok = result == "ok"
        return ok, str(result)
    finally:
        record_metric(
            "quick_check_duration_ms",
            round((time.perf_counter() - started) * 1000.0, 3),
            result="ok" if ok else "error",
            force_flush=not ok,
        )


def _move_invalid_backup(candidate_path: str, invalid_dir: Optional[str], reason: str) -> Optional[str]:
    if not candidate_path or not os.path.exists(candidate_path):
        return None
    if not invalid_dir:
        try:
            os.remove(candidate_path)
        except Exception:
            pass
        return None

    os.makedirs(invalid_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = os.path.basename(candidate_path)
    invalid_path = os.path.join(invalid_dir, f"invalid_{timestamp}_{base_name}")
    counter = 1
    while os.path.exists(invalid_path):
        invalid_path = os.path.join(invalid_dir, f"invalid_{timestamp}_{counter}_{base_name}")
        counter += 1
    try:
        os.replace(candidate_path, invalid_path)
        try:
            with open(f"{invalid_path}.reason.txt", "w", encoding="utf-8") as fh:
                fh.write(f"time={datetime.now().isoformat()}\n")
                fh.write(f"reason={reason}\n")
        except Exception:
            pass
        return invalid_path
    except Exception:
        try:
            os.remove(candidate_path)
        except Exception:
            pass
        return None


def _infer_baza_dir_for_audit(path: str) -> Optional[str]:
    try:
        current = os.path.abspath(os.path.dirname(path))
        while current and os.path.dirname(current) != current:
            if (
                os.path.isfile(os.path.join(current, "archiv", "rao_journal.db"))
                or (
                    os.path.isdir(os.path.join(current, "archiv"))
                    and os.path.isdir(os.path.join(current, "backups"))
                    and os.path.isdir(os.path.join(current, "settings"))
                )
            ):
                return current
            current = os.path.dirname(current)
    except Exception:
        return None
    return None


def _write_backup_audit(event: str, backup_path: str, details: dict[str, Any]):
    try:
        from rem_card.app.jsonl_audit_log import write_audit_event

        write_audit_event(
            event,
            baza_dir=_infer_baza_dir_for_audit(backup_path),
            details={"backup_path": backup_path, **details},
        )
    except Exception:
        pass


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_backup_meta(meta_path: str, backup_path: str, sha256: str, *, size_bytes: int):
    payload = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "backup_path": backup_path,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "quick_check": "ok",
        "integrity_check": "ok",
        "db_profile": NETWORK_SAFE_DB_PROFILE,
    }
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def backup_meta_path(backup_path: str) -> str:
    default_path = f"{backup_path}.meta.json"
    if os.name != "nt" or len(os.path.abspath(default_path)) < 240:
        return default_path
    backup_dir = os.path.dirname(os.path.abspath(backup_path))
    digest = hashlib.sha1(os.path.basename(backup_path).encode("utf-8", errors="replace")).hexdigest()[:16]
    return os.path.join(backup_dir, f".{digest}.meta.json")


class SQLiteBackupDeferred(RuntimeError):
    """A background backup yielded before committing its snapshot."""


@contextmanager
def _backup_file_lock(lock_path, owner_id, source, lock_wait_sec, logger, check_cancelled):
    if not lock_path:
        yield
        return

    lock = FileWriteLock(lock_path, stale_timeout_sec=10 * 60, logger=logger)
    lock_owner = owner_id or f"{socket.gethostname()}:{os.getpid()}:sqlite_backup"
    deadline = time.monotonic() + max(1.0, lock_wait_sec)
    while True:
        check_cancelled()
        if lock.acquire(lock_owner, source):
            break
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError(f"Could not acquire db lock for backup: {lock_path}")
        time.sleep(0.25)
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _backup_phase(phase: str, source: str):
    started = time.perf_counter()
    result = "error"
    try:
        yield
        result = "ok"
    except SQLiteBackupDeferred:
        result = "deferred"
        raise
    finally:
        record_metric(f"backup_{phase}_duration_ms", round((time.perf_counter() - started) * 1000, 3),
                      source=source, result=result)


def _remove_backup_candidate(path: str, logger: logging.Logger):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Failed to clean up backup staging file %s: %s", path, exc)


def _publish_new_validated_backup(candidate, backup_path, meta_path, sha256, check_cancelled, logger):
    # Recovery scans for .db files. Publish the .db only after its sidecar is ready.
    if os.path.lexists(backup_path) or os.path.lexists(meta_path):
        raise FileExistsError(f"Backup destination already exists: {backup_path}")
    meta_candidate = f"{candidate}.meta"
    metadata_publishing = False
    try:
        _write_backup_meta(meta_candidate, backup_path, sha256, size_bytes=os.path.getsize(candidate))
        check_cancelled()
        metadata_publishing = True
        os.replace(meta_candidate, meta_path)
        check_cancelled()
        os.replace(candidate, backup_path)
    except BaseException:
        # A failed SMB response can follow a successful rename. Keep the
        # already-complete pair in that case, and discard metadata otherwise.
        if metadata_publishing:
            try:
                os.stat(backup_path)
            except FileNotFoundError:
                _remove_backup_candidate(meta_path, logger)
            except OSError as exc:
                logger.warning("Could not check backup publication at %s: %s", backup_path, exc)
        raise
    finally:
        _remove_backup_candidate(meta_candidate, logger)


def backup_new_database_snapshot(
    connection_scope: ContextManager[sqlite3.Connection],
    backup_path: str,
    *,
    invalid_dir: str,
    logger: logging.Logger,
    lock_path: str,
    source: str,
    check_cancelled: Callable[[], None],
) -> str:
    """Capture under the source guards, then publish to a unique destination."""

    @contextmanager
    def locked_source():
        with connection_scope as conn, _backup_file_lock(lock_path, None, source, 60.0, logger, check_cancelled):
            check_cancelled()
            yield conn

    def progress(_status, _remaining, _total):
        check_cancelled()

    return _backup_snapshot(
        locked_source(), backup_path, invalid_dir=invalid_dir, logger=logger, validate=True,
        source=source, pages=-1, progress=progress, check_cancelled=check_cancelled,
        new_destination=True,
    )


def _matches_validated_snapshot(previous: str, candidate: str, digest: str) -> bool:
    """Compare only closed snapshots. Never hash the live SQLite database."""
    try:
        if os.path.islink(previous) or not os.path.isfile(previous):
            return False
        with open(backup_meta_path(previous), encoding="utf-8") as fh:
            meta = json.load(fh)
        # Two workstations can reach the same directory through different
        # UNC aliases. Only open the local directory entry, never the meta path.
        if not isinstance(meta, dict) or os.path.basename(str(meta.get("backup_path"))) != os.path.basename(previous):
            return False
        expected = {
            "size_bytes": os.path.getsize(candidate), "sha256": digest,
            "quick_check": "ok", "integrity_check": "ok", "db_profile": NETWORK_SAFE_DB_PROFILE,
        }
        if any(meta.get(k) != v for k, v in expected.items()):
            return False
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                os.lstat(previous + suffix)
            except FileNotFoundError:
                continue
            return False
        return _sha256_file(previous) == digest
    except (OSError, ValueError):
        return False


def backup_connection(
    conn: sqlite3.Connection,
    backup_path: str,
    *,
    invalid_dir: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
    validate: bool = True,
    lock_path: Optional[str] = None,
    owner_id: Optional[str] = None,
    source: str = "backup",
    lock_wait_sec: float = 60.0,
    pages: int = -1,
    progress: Optional[Callable[[int, int, int], None]] = None,
    reuse_identical_to: Optional[str] = None,
):
    logger = logger or logging.getLogger(__name__)

    def check_cancelled():
        pass

    with _backup_file_lock(lock_path, owner_id, source, lock_wait_sec, logger, check_cancelled):
        return _backup_snapshot(
            nullcontext(conn), backup_path, invalid_dir=invalid_dir, logger=logger, validate=validate,
            source=source, pages=pages, progress=progress, check_cancelled=check_cancelled,
            new_destination=False, reuse_identical_to=reuse_identical_to,
        )


def _backup_snapshot(
    connection_scope, backup_path, *, invalid_dir, logger, validate, source, pages, progress,
    check_cancelled, new_destination, reuse_identical_to=None,
) -> str:
    started = time.perf_counter()
    backup_result = "error"
    temp_path = None
    try:
        check_cancelled()
        backup_dir = os.path.dirname(os.path.abspath(backup_path))
        os.makedirs(backup_dir, exist_ok=True)
        candidate_path = os.path.join(backup_dir, f".backup_{uuid.uuid4().hex[:16]}.tmp")
        # Match the access mode of a file created by SQLite, subject to the umask.
        fd = os.open(candidate_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        temp_path = candidate_path
        os.close(fd)
        with _backup_phase("copy", source), connection_scope as conn:
            with closing(sqlite3.connect(temp_path)) as backup_conn:
                conn.backup(backup_conn, pages=pages, progress=progress)

        check_cancelled()
        sha256 = ""
        if validate:
            with _backup_phase("validation", source):
                ok, reason = validate_sqlite_file(temp_path)
                if not ok:
                    invalid_path = _move_invalid_backup(temp_path, invalid_dir, reason)
                    logger.warning(
                        "SQLite backup validation failed for %s: %s%s",
                        backup_path,
                        reason,
                        f" | moved to {invalid_path}" if invalid_path else "",
                    )
                    _write_backup_audit(
                        "backup_invalid",
                        backup_path,
                        {"reason": reason, "invalid_path": invalid_path},
                    )
                    raise sqlite3.DatabaseError(f"backup validation failed: {reason}")
                check_cancelled()
                sha256 = _sha256_file(temp_path)

        check_cancelled()
        if validate and reuse_identical_to and _matches_validated_snapshot(reuse_identical_to, temp_path, sha256):
            backup_path = reuse_identical_to
            _write_backup_audit("backup_reused", backup_path, {"sha256": sha256, "source": source})
            backup_result = "ok"
            return backup_path
        meta_path = backup_meta_path(backup_path)
        with _backup_phase("publication", source):
            if new_destination:
                _publish_new_validated_backup(temp_path, backup_path, meta_path, sha256, check_cancelled, logger)
            else:
                os.replace(temp_path, backup_path)
                if validate:
                    _write_backup_meta(meta_path, backup_path, sha256, size_bytes=os.path.getsize(backup_path))
        _write_backup_audit(
            "backup_validated",
            backup_path,
            {
                "quick_check": "ok",
                "integrity_check": "ok",
                "sha256": sha256,
                "meta_path": meta_path if validate else None,
            },
        )
        backup_result = "ok"
        return backup_path
    except SQLiteBackupDeferred:
        backup_result = "deferred"
        raise
    finally:
        if temp_path:
            _remove_backup_candidate(temp_path, logger)
        record_metric(
            "backup_duration_ms",
            round((time.perf_counter() - started) * 1000.0, 3),
            result=backup_result,
            source=source,
            backup_path=backup_path,
            force_flush=True,
        )
        record_metric("backup_result", backup_result, source=source, backup_path=backup_path, force_flush=True)


def restore_database(db_path: str, backup_path: str, *, db_lock: Optional["FileWriteLock"] = None):
    if db_lock is not None:
        db_lock.assert_owned()
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    temp_path = f"{db_path}.restore_tmp_{uuid.uuid4().hex}"
    try:
        shutil.copy2(backup_path, temp_path)
        ok, reason = validate_sqlite_file(temp_path)
        if not ok:
            raise sqlite3.DatabaseError(f"restore source failed validation: {reason}")
        # A long copy or validation can outlive the original SMB handle.
        if db_lock is not None:
            db_lock.assert_owned()
        os.replace(temp_path, db_path)
    except BaseException:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise
    ok, reason = validate_sqlite_file(db_path)
    if not ok:
        raise sqlite3.DatabaseError(f"restored database failed validation: {reason}")


def find_latest_backup(backup_dir: str, prefix: Optional[str] = None) -> Optional[str]:
    candidates = list_backup_candidates(backup_dir=backup_dir, prefix=prefix)
    return candidates[0] if candidates else None


def list_backup_candidates(backup_dir: str, prefix: Optional[str] = None) -> list[str]:
    if not os.path.isdir(backup_dir):
        return []

    candidates = []
    scan_dirs = [backup_dir]
    valid_dir = os.path.join(backup_dir, "valid")
    if os.path.isdir(valid_dir):
        scan_dirs.append(valid_dir)
    for directory in scan_dirs:
        for name in os.listdir(directory):
            if not name.endswith(".db"):
                continue
            if prefix and not name.startswith(prefix):
                continue
            full_path = os.path.join(directory, name)
            if os.path.isfile(full_path):
                candidates.append(full_path)

    candidates.sort(key=os.path.getmtime, reverse=True)
    return candidates


def validate_sqlite_file(
    file_path: str, *, progress_handler: Callable[[], int] | None = None,
) -> tuple[bool, str]:
    if not file_path:
        return False, "empty file path"
    if not os.path.exists(file_path):
        return False, "file does not exist"
    if os.path.getsize(file_path) <= 0:
        return False, "file size is zero"

    conn = None
    try:
        uri = build_sqlite_file_uri(file_path, mode="ro")
        conn = sqlite3.connect(
            uri,
            uri=True,
            check_same_thread=False,
            isolation_level=None,
            timeout=5.0,
        )
        configure_connection(conn, readonly=True)

        if progress_handler is not None:
            conn.set_progress_handler(progress_handler, 10000)
        ok, result = run_quick_check(conn)
        if not ok:
            return False, f"quick_check failed: {result}"

        ok, result = run_integrity_check(conn)
        if not ok:
            return False, f"integrity_check failed: {result}"

        return True, "ok"
    except Exception as exc:
        return False, str(exc)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def quarantine_corrupted_db_file(
    db_path: str,
    logger: Optional[logging.Logger] = None,
    *,
    quarantine_dir: Optional[str] = None,
    reason: Optional[str] = None,
) -> Optional[str]:
    if not db_path or not os.path.exists(db_path):
        return None

    logger = logger or logging.getLogger(__name__)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if quarantine_dir:
        os.makedirs(quarantine_dir, exist_ok=True)
        quarantine_path = os.path.join(quarantine_dir, f"{os.path.basename(db_path)}.corrupt_{timestamp}")
    else:
        quarantine_path = f"{db_path}.corrupt_{timestamp}"
    counter = 1
    while os.path.exists(quarantine_path):
        if quarantine_dir:
            quarantine_path = os.path.join(quarantine_dir, f"{os.path.basename(db_path)}.corrupt_{timestamp}_{counter}")
        else:
            quarantine_path = f"{db_path}.corrupt_{timestamp}_{counter}"
        counter += 1

    try:
        os.replace(db_path, quarantine_path)
    except Exception as exc:
        logger.warning("Failed to move corrupted DB to quarantine (%s): %s", db_path, exc)
        return None

    for suffix in ("-journal", "-wal", "-shm"):
        src = f"{db_path}{suffix}"
        if not os.path.exists(src):
            continue
        try:
            os.replace(src, f"{quarantine_path}{suffix}")
        except Exception as exc:
            logger.warning("Failed to move DB sidecar %s to quarantine: %s", src, exc)

    if reason:
        meta_path = f"{quarantine_path}.reason.txt"
        try:
            with open(meta_path, "w", encoding="utf-8") as fh:
                fh.write(f"time={datetime.now().isoformat()}\n")
                fh.write(f"original_path={db_path}\n")
                fh.write(f"quarantined_path={quarantine_path}\n")
                fh.write(f"reason={reason}\n")
        except Exception as exc:
            logger.warning("Failed to write quarantine metadata %s: %s", meta_path, exc)

    return quarantine_path


def restore_from_best_available_source(
    *,
    db_path: str,
    backup_dir: str,
    preferred_sources: Optional[list[str]] = None,
    backup_prefix: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
    quarantine_dir: Optional[str] = None,
    failure_reason: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    logger = logger or logging.getLogger(__name__)

    def _norm(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    candidates: list[str] = []
    seen: set[str] = set()
    primary_norm = _norm(db_path)

    for source in preferred_sources or []:
        if not source:
            continue
        if not os.path.exists(source):
            continue
        source_norm = _norm(source)
        if source_norm == primary_norm or source_norm in seen:
            continue
        seen.add(source_norm)
        candidates.append(source)

    for source in list_backup_candidates(backup_dir=backup_dir, prefix=backup_prefix):
        source_norm = _norm(source)
        if source_norm == primary_norm or source_norm in seen:
            continue
        seen.add(source_norm)
        candidates.append(source)

    if not candidates:
        raise RuntimeError(f"No recovery candidates found in backup dir: {backup_dir}")

    selected_source: Optional[str] = None
    for candidate in candidates:
        ok, reason = validate_sqlite_file(candidate)
        if ok:
            selected_source = candidate
            break
        logger.warning("Recovery candidate skipped (invalid): %s | %s", candidate, reason)

    if not selected_source:
        raise RuntimeError("No healthy recovery source found (all candidates failed validation)")

    quarantined_path = quarantine_corrupted_db_file(
        db_path,
        logger=logger,
        quarantine_dir=quarantine_dir,
        reason=failure_reason,
    )
    restore_database(db_path, selected_source)
    return selected_source, quarantined_path


@dataclass
class _DbLockTiming:
    source: str
    metric_context: dict[str, Any] | None
    started: float = field(default_factory=lambda: time.perf_counter())
    phases_ms: dict[str, float] = field(default_factory=dict)
    existing_lock_seen: bool = False
    existing_payload: dict[str, Any] | None = None
    lock_token: str | None = None
    published: float | None = None
    published_at_epoch: float | None = None
    slow_acquire: bool = False

    def published_lock(self, token: str):
        self.lock_token = token
        self.published = time.perf_counter()
        self.published_at_epoch = round(time.time(), 3)

    def _metric_fields(self) -> dict[str, Any]:
        return {
            "source": write_operation_family(self.source),
            "lock_token": self.lock_token,
            "published_at_epoch": self.published_at_epoch,
            **write_diagnostic_fields(self.metric_context),
        }

    def report_acquire(self, acquired: bool):
        elapsed_ms = (time.perf_counter() - self.started) * 1000.0
        self.slow_acquire = elapsed_ms >= _SLOW_DB_LOCK_MS
        if not self.slow_acquire:
            return
        try:
            owner = self.existing_payload or {}
            host = owner.get("host")
            _write_metric(
                "sqlite_db_lock_slow_acquire",
                round(elapsed_ms, 3),
                acquired=acquired,
                existing_lock_seen=self.existing_lock_seen,
                lock_holder_pid=_coerce_lock_pid(owner.get("pid")),
                lock_holder_host=host if isinstance(host, str) and re.fullmatch(r"[\w.-]{1,253}", host) else None,
                lock_holder_source=write_operation_family(owner.get("source")) if owner else None,
                lock_holder_token=_diagnostic_lock_token(owner.get("lock_token")),
                lock_holder_operation_id=_diagnostic_lock_token(owner.get("operation_id")),
                lock_holder_role=write_operation_family(owner.get("role")),
                lock_holder_confidence="reported" if owner.get("lock_token") else "unknown",
                phases_ms={name: round(ms, 3) for name, ms in self.phases_ms.items()},
                **self._metric_fields(),
            )
        except Exception:
            pass

    def report_release(self, started: float, released: bool):
        if self.published is None:
            return
        held_ms = (started - self.published) * 1000.0
        release_ms = (time.perf_counter() - started) * 1000.0
        if not self.slow_acquire and held_ms + release_ms < _SLOW_DB_LOCK_MS:
            return
        try:
            _write_metric(
                "sqlite_db_lock_slow_release",
                round(held_ms + release_ms, 3),
                held_ms=round(held_ms, 3),
                release_ms=round(release_ms, 3),
                released=released,
                **self._metric_fields(),
            )
        except Exception:
            pass


def _time_db_lock_call(timing: _DbLockTiming | None, phase: str, function, /, *args, **kwargs):
    if timing is None:
        return function(*args, **kwargs)
    started = time.perf_counter()
    try:
        return function(*args, **kwargs)
    finally:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        timing.phases_ms[phase] = timing.phases_ms.get(phase, 0.0) + elapsed_ms


def is_persistent_db_lock(path: str | os.PathLike) -> bool:
    return os.path.basename(path).casefold() == "db.lock"


class _DatabaseGate(_ByteLock):
    """Keep the Windows byte lock on the same handle for the entire write.

    Lock beyond EOF so readers can still inspect the JSON owner. The stable
    prefix distinguishes a crashed writer from a pre-upgrade marker, whose
    owner never participated in the byte-lock protocol.
    """

    # A tab is valid JSON whitespace. Old markers always started with '{',
    # so even a short first write can be recognized after a power loss.
    PREFIX = b'\t{"db_lock_format":2,'
    MAX_METADATA = 65536

    def __init__(self, path, *, shared=False):
        super().__init__(Path(path), shared=shared, offset=self.MAX_METADATA)

    def _read(self, size):
        if self._fd is None:
            raise OSError("Database lock handle is closed")
        os.lseek(self._fd, 0, os.SEEK_SET)
        return os.read(self._fd, size)

    def legacy_busy(self) -> bool:
        """Only an exclusive writer may retire a proven abandoned marker."""
        prefix = self._read(len(self.PREFIX))
        if self.PREFIX.startswith(prefix):
            return False
        # A legacy process may still hold the old publication-based lock.
        # Never decide on the basis of its age or a remote PID.
        raw = self._read(self.MAX_METADATA + 1)
        if len(raw) > self.MAX_METADATA:
            return True
        try:
            owner = json.loads(raw)
        except ValueError:
            return True
        if not isinstance(owner, dict) or not _same_host(owner.get("host"), socket.gethostname()):
            return True
        # A coercion or a narrowing DWORD conversion could check a different
        # process and incorrectly retire an unidentifiable marker.
        pid = owner.get("pid")
        if type(pid) is not int or not 1 <= pid <= 0xFFFFFFFF:
            return True
        if is_local_pid_alive(pid) is not False or self._read(self.MAX_METADATA + 1) != raw:
            return True
        if not self.shared:
            # Keep the byte lock on this handle. Persist the empty v2 starting
            # state first, so a torn first write cannot retain a legacy suffix.
            os.ftruncate(self._fd, 0)
            os.fsync(self._fd)
        return False

    def publish(self, payload):
        raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        raw = self.PREFIX + raw[1:]
        if len(raw) > self.MAX_METADATA:
            raise ValueError("Database lock metadata too large")
        os.lseek(self._fd, 0, os.SEEK_SET)
        written = os.write(self._fd, raw)
        if written != len(raw):
            raise OSError("Incomplete database lock metadata")
        os.ftruncate(self._fd, written)

    def verify(self, token):
        # Use the original SMB handle. Reopening the path could silently
        # connect a resumed client to a different writer's lock.
        raw = self._read(self.MAX_METADATA)
        if not raw.startswith(self.PREFIX):
            raise OSError("Database lock identity lost")
        try:
            owner = json.loads(raw)
        except ValueError as exc:
            raise OSError("Database lock metadata unavailable") from exc
        if not isinstance(owner, dict) or owner.get("lock_token") != token:
            raise OSError("Database lock ownership changed")
        if os.name != "nt" and not os.path.samestat(os.fstat(self._fd), os.stat(self.path)):
            raise OSError("Database lock file replaced")


@contextmanager
def clinical_writer_intent(path):
    """Advisory Windows byte beside the write lock, released even on client death.

    Multiple waiting writers may announce together. This never grants access
    to SQLite. POSIX flock cannot lock a separate byte on the same file.
    """
    if os.name != "nt" or not path or not is_persistent_db_lock(path):
        yield
        return
    intent = _ByteLock(Path(path), shared=True, offset=_DatabaseGate.MAX_METADATA + 1)
    try:
        try:
            # A simultaneous exclusive probe can briefly own the signalling
            # byte. Retry only the announcement, never the clinical command.
            for attempt in range(3):
                if intent.acquire(blocking=False):
                    break
                if attempt < 2:
                    time.sleep(0.005)
            else:
                _write_metric("clinical_writer_intent_unavailable", 1)
        except OSError:
            # The normal exclusive lock is still mandatory.
            _write_metric("clinical_writer_intent_unavailable", 1)
        yield
    finally:
        try:
            intent.release()
        except OSError:
            _write_metric("clinical_writer_intent_release_failed", 1)


@contextmanager
def outcome_release_slot(path):
    """Elect one maintenance client without taking the clinical write lock."""
    if not path or not is_persistent_db_lock(path):
        yield True
        return
    # flock covers an entire file, so keep its election off the main DB gate.
    target = Path(path) if os.name == "nt" else Path(path).with_name("outcome_release.lock")
    slot = _ByteLock(target, shared=False, offset=_DatabaseGate.MAX_METADATA + 2)
    try:
        yield slot.acquire(blocking=False) and not clinical_writer_waiting(path)
    finally:
        slot.release()


def replica_writer_busy(path):
    return db_writer_busy(path) or clinical_writer_waiting(path)


def clinical_writer_waiting(path):
    """Probe only the advisory byte, even while we own the exclusive DB gate."""
    if os.name != "nt" or not path or not is_persistent_db_lock(path):
        return False
    probe = _ByteLock(Path(path), shared=False, offset=_DatabaseGate.MAX_METADATA + 1)
    try:
        return not probe.acquire(blocking=False)
    finally:
        probe.release()


def db_writer_busy(path: str | os.PathLike) -> bool:
    """A momentary probe, never permission to write. Propagate I/O failures."""
    if not is_persistent_db_lock(path):
        try:
            os.stat(path)
        except FileNotFoundError:
            return False
        return True
    gate = _DatabaseGate(path, shared=True)
    if not gate.acquire(blocking=False):
        return True
    try:
        return gate.legacy_busy()
    finally:
        gate.release()


class FileWriteLock:
    _AUDITED_SOURCES = {
        "db_rotation",
        "db_rotation_undo",
        "local_replica_snapshot",
        "local_replica_snapshot_gate",
    }

    def __init__(
        self,
        lock_path: str,
        stale_timeout_sec: float = 60.0,
        logger: Optional[logging.Logger] = None,
        *,
        lease_duration_sec: float | None = None,
        allow_expired_lease_cleanup: bool = False,
        allow_legacy_replica_cleanup: bool = False,
        allow_malformed_cleanup: bool = False,
        malformed_grace_sec: float = 5.0,
        malformed_quarantine_dir: str | None = None,
    ):
        self.lock_path = lock_path
        self.stale_timeout_sec = stale_timeout_sec
        self.logger = logger or logging.getLogger(__name__)
        self.lease_duration_sec = (
            None
            if lease_duration_sec is None
            else max(1.0, float(lease_duration_sec))
        )
        # Retained for callers using the old constructor. Expiry is diagnostic
        # metadata, never proof that a local or remote SQLite reader has stopped.
        self.allow_expired_lease_cleanup = bool(allow_expired_lease_cleanup)
        self.allow_legacy_replica_cleanup = bool(allow_legacy_replica_cleanup)
        self.allow_malformed_cleanup = bool(allow_malformed_cleanup)
        self.malformed_grace_sec = max(0.25, float(malformed_grace_sec))
        self.malformed_quarantine_dir = (
            os.path.abspath(os.path.normpath(malformed_quarantine_dir))
            if malformed_quarantine_dir
            else ""
        )
        self._owner_token = None
        self._owner_thread_id = None
        self._owner_timing: _DbLockTiming | None = None
        self._persistent = is_persistent_db_lock(lock_path)
        self._gate: _DatabaseGate | None = None
        self._reentrancy = 0
        self._mutex = threading.Lock()

    def _build_payload(self, owner_id: str, source: str) -> dict[str, Any]:
        timestamp = time.time()
        payload = {
            "timestamp": timestamp,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "user_id": owner_id,
            "source": source,
            "thread_id": threading.get_ident(),
            "lock_token": uuid.uuid4().hex,
            **current_context(),
        }
        if self.lease_duration_sec is not None:
            payload["lease_expires_at"] = timestamp + self.lease_duration_sec
        return payload

    def _staged_payload_path(self) -> str:
        directory = os.path.dirname(self.lock_path)
        base_name = os.path.basename(self.lock_path)
        host = "".join(
            char if char.isalnum() or char in "_.-" else "_"
            for char in socket.gethostname()
        )[:80] or "host"
        return os.path.join(
            directory,
            f".{base_name}.{host}.{os.getpid()}.{uuid.uuid4().hex}.tmp",
        )

    def _write_staged_payload(self, raw: bytes) -> str:
        """Persist a complete payload without exposing it as the live lock."""
        staged_path = self._staged_payload_path()
        fd = None
        try:
            fd = os.open(staged_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            written = 0
            while written < len(raw):
                chunk_size = os.write(fd, raw[written:])
                if chunk_size <= 0:
                    raise OSError("lock payload write returned no progress")
                written += int(chunk_size)
            os.fsync(fd)
            os.close(fd)
            fd = None
            return staged_path
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            try:
                os.remove(staged_path)
            except FileNotFoundError:
                pass
            except Exception:
                pass
            raise

    @staticmethod
    def _discard_staged_payload(staged_path: str) -> None:
        if not staged_path:
            return
        try:
            os.remove(staged_path)
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def _publish_staged_payload_exclusive(self, staged_path: str) -> None:
        """Publish a complete payload only when no lock currently exists."""
        if os.name == "nt":
            try:
                # MoveFile on Windows is atomic and does not replace an existing
                # destination. This is the production path for Windows SMB.
                os.rename(staged_path, self.lock_path)
            except OSError as exc:
                if os.path.exists(self.lock_path):
                    raise FileExistsError(self.lock_path) from exc
                raise
            return

        # POSIX rename replaces an existing destination, so use an atomic hard
        # link publication instead. If the filesystem cannot provide it, fail
        # closed rather than overwrite another owner's lock.
        os.link(staged_path, self.lock_path)
        self._discard_staged_payload(staged_path)

    def _recover_existing_for_acquire(
        self,
        *,
        owner_id: str,
        source: str,
        thread_id: int,
        metric_context: dict[str, Any] | None,
        timing: _DbLockTiming | None = None,
    ) -> bool:
        """Return True only when the caller should retry exclusive publication."""
        existing = self._try_read_payload()
        if timing is not None:
            timing.existing_lock_seen = True
            if isinstance(existing, dict):
                timing.existing_payload = existing
        if existing is _LOCK_READ_UNAVAILABLE:
            return self.cleanup_abandoned(
                source=source,
                metric_context=metric_context,
            )
        if existing is None and not os.path.exists(self.lock_path):
            return True
        if self._is_self_orphan(existing, owner_id, thread_id):
            try:
                os.remove(self.lock_path)
                self.logger.warning(
                    "Removed orphan self-owned db lock at %s",
                    self.lock_path,
                )
                return True
            except FileNotFoundError:
                return True
            except Exception as exc:
                self.logger.warning(
                    "Failed to remove orphan self-owned db lock %s: %s",
                    self.lock_path,
                    exc,
                )
        if self._cleanup_local_dead_pid_lock(
            source=source,
            metric_context=metric_context,
        ):
            return True
        if self._is_stale(existing):
            self.logger.warning(
                "Observed stale db lock at %s; age-only cleanup is disabled",
                self.lock_path,
            )
        return False

    def _try_read_payload(self) -> Optional[dict[str, Any]]:
        try:
            with open(self.lock_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return None
        except Exception as exc:
            self.logger.warning("Failed to read db lock %s: %s", self.lock_path, exc)
            return _LOCK_READ_UNAVAILABLE

    def _read_lock_snapshot(self) -> _LockFileSnapshot:
        try:
            stat_before = os.stat(self.lock_path)
            with open(self.lock_path, "rb") as fh:
                content = fh.read()
            payload = json.loads(content.decode("utf-8"))
            if not isinstance(payload, dict):
                return _LockFileSnapshot(
                    exists=True,
                    readable=False,
                    reason="parse_error",
                    content_hash=hashlib.sha256(content).hexdigest(),
                    size=stat_before.st_size,
                    mtime_ns=getattr(stat_before, "st_mtime_ns", None),
                    inode=getattr(stat_before, "st_ino", None),
                )
            return _LockFileSnapshot(
                exists=True,
                readable=True,
                reason="ok",
                payload=payload,
                content_hash=hashlib.sha256(content).hexdigest(),
                size=stat_before.st_size,
                mtime_ns=getattr(stat_before, "st_mtime_ns", None),
                inode=getattr(stat_before, "st_ino", None),
            )
        except FileNotFoundError:
            return _LockFileSnapshot(exists=False, readable=False, reason="missing")
        except PermissionError as exc:
            return _LockFileSnapshot(
                exists=True,
                readable=False,
                reason="permission_denied",
                error_class=type(exc).__name__,
                error_message_sanitized=_sanitize_sqlite_error_message(exc),
            )
        except json.JSONDecodeError as exc:
            content_hash = ""
            size = None
            mtime_ns = None
            inode = None
            try:
                stat_result = os.stat(self.lock_path)
                with open(self.lock_path, "rb") as fh:
                    content = fh.read()
                content_hash = hashlib.sha256(content).hexdigest()
                size = int(stat_result.st_size)
                mtime_ns = getattr(stat_result, "st_mtime_ns", None)
                inode = getattr(stat_result, "st_ino", None)
            except Exception:
                pass
            return _LockFileSnapshot(
                exists=True,
                readable=False,
                reason="parse_error",
                content_hash=content_hash,
                size=size,
                mtime_ns=mtime_ns,
                inode=inode,
                error_class=type(exc).__name__,
                error_message_sanitized=_sanitize_sqlite_error_message(exc),
            )
        except Exception as exc:
            return _LockFileSnapshot(
                exists=True,
                readable=False,
                reason="unreadable",
                error_class=type(exc).__name__,
                error_message_sanitized=_sanitize_sqlite_error_message(exc),
            )

    @staticmethod
    def _same_lock_snapshot(left: _LockFileSnapshot, right: _LockFileSnapshot) -> bool:
        return (
            left.exists
            and right.exists
            and left.readable
            and right.readable
            and left.content_hash == right.content_hash
            and left.size == right.size
            and left.mtime_ns == right.mtime_ns
            and left.inode == right.inode
        )

    @staticmethod
    def _same_file_snapshot(left: _LockFileSnapshot, right: _LockFileSnapshot) -> bool:
        return (
            left.exists
            and right.exists
            and left.readable == right.readable
            and left.reason == right.reason
            and left.content_hash == right.content_hash
            and left.size == right.size
            and left.mtime_ns == right.mtime_ns
            and left.inode == right.inode
        )

    def _cleanup_metric_fields(
        self,
        snapshot: _LockFileSnapshot,
        *,
        source: str,
        metric_context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        payload = dict(snapshot.payload or {})
        fields = {
            "lock_path": self.lock_path,
            "holder_pid": payload.get("pid"),
            "holder_host": str(payload.get("host") or ""),
            "holder_source": str(payload.get("source") or ""),
            "holder_age_ms": _payload_age_ms(payload),
            "current_pid": os.getpid(),
            "current_host": socket.gethostname(),
            "operation_name": source,
            "source": source,
        }
        for key, value in dict(metric_context or {}).items():
            if key not in fields:
                fields[key] = value
        return fields

    def _record_cleanup_skipped(
        self,
        reason: str,
        snapshot: _LockFileSnapshot,
        *,
        source: str,
        metric_context: dict[str, Any] | None,
    ) -> None:
        record_metric(
            "sqlite_write_lock_stale_cleanup_skipped",
            1,
            reason=reason,
            **self._cleanup_metric_fields(snapshot, source=source, metric_context=metric_context),
        )

    def _record_cleanup_failed(
        self,
        reason: str,
        snapshot: _LockFileSnapshot,
        *,
        source: str,
        metric_context: dict[str, Any] | None,
        exc: Exception,
    ) -> None:
        record_metric(
            "sqlite_write_lock_stale_cleanup_failed",
            1,
            reason=reason,
            error_class=type(exc).__name__,
            error_message_sanitized=_sanitize_sqlite_error_message(exc),
            **self._cleanup_metric_fields(snapshot, source=source, metric_context=metric_context),
        )

    def _cleanup_local_dead_pid_lock(
        self,
        *,
        source: str,
        metric_context: dict[str, Any] | None = None,
        expected_owner_pid: int | None = None,
        expected_owner_source: str | None = None,
    ) -> bool:
        if self._persistent:
            return False
        started = time.perf_counter()
        snapshot = self._read_lock_snapshot()
        if not snapshot.exists:
            return False
        if not snapshot.readable:
            self._record_cleanup_skipped(snapshot.reason or "unreadable", snapshot, source=source, metric_context=metric_context)
            return False

        payload = dict(snapshot.payload or {})
        holder_pid = _coerce_lock_pid(payload.get("pid"))
        holder_host = str(payload.get("host") or "")
        current_host = socket.gethostname()
        if expected_owner_pid is not None and (
            holder_pid != expected_owner_pid
            or str(payload.get("source") or "") != expected_owner_source
        ):
            return False
        if holder_pid is None:
            self._record_cleanup_skipped("missing_pid", snapshot, source=source, metric_context=metric_context)
            return False
        if not holder_host:
            self._record_cleanup_skipped("missing_host", snapshot, source=source, metric_context=metric_context)
            return False
        if not _same_host(holder_host, current_host):
            self._record_cleanup_skipped("other_host", snapshot, source=source, metric_context=metric_context)
            return False

        pid_alive = is_local_pid_alive(holder_pid)
        if pid_alive is True:
            self._record_cleanup_skipped("pid_alive", snapshot, source=source, metric_context=metric_context)
            return False
        if pid_alive is None:
            self._record_cleanup_skipped("pid_unknown", snapshot, source=source, metric_context=metric_context)
            return False

        record_metric(
            "sqlite_write_lock_local_dead_pid_detected",
            1,
            **self._cleanup_metric_fields(snapshot, source=source, metric_context=metric_context),
        )
        latest = self._read_lock_snapshot()
        if not self._same_lock_snapshot(snapshot, latest):
            self._record_cleanup_skipped(
                "changed_during_cleanup_check",
                latest if latest.exists else snapshot,
                source=source,
                metric_context=metric_context,
            )
            return False
        try:
            if os.name == "nt":
                if not _remove_unchanged_windows_lock(self.lock_path, latest):
                    self._record_cleanup_skipped(
                        "changed_during_cleanup_check",
                        latest,
                        source=source,
                        metric_context=metric_context,
                    )
                    return False
            else:
                os.remove(self.lock_path)
        except FileNotFoundError:
            self._record_cleanup_skipped(
                "changed_during_cleanup_check",
                snapshot,
                source=source,
                metric_context=metric_context,
            )
            return False
        except Exception as exc:
            self._record_cleanup_failed(
                "delete_failed",
                snapshot,
                source=source,
                metric_context=metric_context,
                exc=exc,
            )
            return False

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        record_metric(
            "sqlite_write_lock_stale_removed",
            1,
            old_pid=holder_pid,
            old_host=holder_host,
            old_source=str(payload.get("source") or ""),
            reason="local_dead_pid",
            lock_content_hash=snapshot.content_hash,
            elapsed_ms=elapsed_ms,
            **self._cleanup_metric_fields(snapshot, source=source, metric_context=metric_context),
        )
        self.logger.warning("Removed local dead-PID db lock at %s (pid=%s host=%s)", self.lock_path, holder_pid, holder_host)
        return True

    def _malformed_quarantine_path(self, snapshot: _LockFileSnapshot) -> str:
        target_dir = self.malformed_quarantine_dir or os.path.dirname(self.lock_path)
        os.makedirs(target_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        digest = str(snapshot.content_hash or "empty")[:12]
        base_name = os.path.basename(self.lock_path)
        return os.path.join(
            target_dir,
            f"{base_name}.{stamp}.{digest}.{uuid.uuid4().hex[:8]}.malformed",
        )

    def _cleanup_malformed_lock(
        self,
        *,
        source: str,
        metric_context: dict[str, Any] | None = None,
    ) -> bool:
        if self._persistent or not self.allow_malformed_cleanup:
            return False
        started = time.perf_counter()
        snapshot = self._read_lock_snapshot()
        if not snapshot.exists or snapshot.readable or snapshot.reason != "parse_error":
            return False
        try:
            stat_result = os.stat(self.lock_path)
            age_sec = max(0.0, time.time() - float(stat_result.st_mtime))
        except OSError:
            return False
        if age_sec < self.malformed_grace_sec:
            self._record_cleanup_skipped(
                "malformed_grace_period",
                snapshot,
                source=source,
                metric_context=metric_context,
            )
            return False

        # A second identical observation prevents cleanup while another process
        # is still publishing the JSON payload over SMB.
        time.sleep(0.03)
        latest = self._read_lock_snapshot()
        if not self._same_file_snapshot(snapshot, latest):
            self._record_cleanup_skipped(
                "changed_during_malformed_cleanup",
                latest if latest.exists else snapshot,
                source=source,
                metric_context=metric_context,
            )
            return False

        quarantine_path = self._malformed_quarantine_path(snapshot)
        try:
            os.replace(self.lock_path, quarantine_path)
        except FileNotFoundError:
            return False
        except Exception as exc:
            self._record_cleanup_failed(
                "malformed_quarantine_failed",
                snapshot,
                source=source,
                metric_context=metric_context,
                exc=exc,
            )
            return False

        record_metric(
            "sqlite_write_lock_malformed_quarantined",
            1,
            reason=snapshot.reason,
            quarantine_path=quarantine_path,
            lock_content_hash=snapshot.content_hash,
            lock_size=snapshot.size,
            elapsed_ms=round((time.perf_counter() - started) * 1000.0, 3),
            **self._cleanup_metric_fields(
                snapshot,
                source=source,
                metric_context=metric_context,
            ),
        )
        self.logger.warning(
            "Quarantined malformed db lock %s -> %s",
            self.lock_path,
            quarantine_path,
        )
        return True

    def cleanup_stopped_local_owner(self, *, owner_pid: int, owner_source: str) -> bool:
        """Clean only this dead local owner's lock, never a replacement owner."""
        return self._cleanup_local_dead_pid_lock(
            source="local_replica_worker_shutdown",
            expected_owner_pid=owner_pid,
            expected_owner_source=owner_source,
        )

    def stopped_local_owner_absent(self, *, owner_pid: int, owner_source: str) -> bool:
        """A missing/replaced lock is safe. An unreadable owner is inconclusive."""
        snapshot = self._read_lock_snapshot()
        if not snapshot.exists:
            return snapshot.reason == "missing"
        if not snapshot.readable:
            return False
        payload = snapshot.payload or {}
        pid = _coerce_lock_pid(payload.get("pid"))
        host = str(payload.get("host") or "")
        source = str(payload.get("source") or "")
        if pid is None or not host or not source:
            return False
        return pid != owner_pid or source != owner_source or not _same_host(host, socket.gethostname())

    def cleanup_abandoned(
        self,
        *,
        source: str,
        metric_context: dict[str, Any] | None = None,
    ) -> bool:
        """Safely recover only locks with independently provable abandonment."""
        if self._cleanup_malformed_lock(
            source=source,
            metric_context=metric_context,
        ):
            return True
        return self._cleanup_local_dead_pid_lock(
            source=source,
            metric_context=metric_context,
        )

    def cleanup_malformed(
        self,
        *,
        source: str,
        metric_context: dict[str, Any] | None = None,
    ) -> bool:
        return self._cleanup_malformed_lock(
            source=source,
            metric_context=metric_context,
        )

    def _is_stale(self, payload: Optional[dict[str, Any]]) -> bool:
        if payload is _LOCK_READ_UNAVAILABLE:
            # Ошибка чтения lock-файла не означает "stale".
            # В этой ситуации безопаснее считать lock занятым.
            return False
        if not payload:
            return True
        ts = payload.get("timestamp")
        if not isinstance(ts, (int, float)):
            return True
        return (time.time() - ts) > self.stale_timeout_sec

    @staticmethod
    def _is_self_orphan(payload: Optional[dict[str, Any]], owner_id: str, thread_id: int) -> bool:
        if not payload:
            return False
        try:
            return (
                payload.get("user_id") == owner_id
                and int(payload.get("pid")) == os.getpid()
                and int(payload.get("thread_id")) == int(thread_id)
            )
        except Exception:
            return False

    def acquire(self, owner_id: str, source: str, metric_context: Optional[dict[str, Any]] = None) -> bool:
        thread_id = threading.get_ident()
        with self._mutex:
            if self._owner_thread_id == thread_id and self._owner_token is not None:
                if self._persistent:
                    self._gate.verify(self._owner_token["lock_token"])
                self._reentrancy += 1
                return True

        timing = _DbLockTiming(source, metric_context) if self._persistent else None
        acquired = False
        try:
            acquired = self._acquire(owner_id, source, thread_id, metric_context, timing)
            return acquired
        finally:
            if timing is not None:
                timing.report_acquire(acquired)

    def _acquire_gate(self, payload, thread_id, timing):
        gate = _DatabaseGate(self.lock_path)
        try:
            try:
                locked = _time_db_lock_call(timing, "system_lock", gate.acquire, blocking=False)
            except FileNotFoundError:
                # The DB directory normally already exists. Avoid a synchronous
                # mkdir/stat round trip on the SMB share for every transaction.
                _time_db_lock_call(timing, "prepare_directory", self._ensure_directory)
                locked = _time_db_lock_call(timing, "system_lock", gate.acquire, blocking=False)
            if not locked or _time_db_lock_call(timing, "check_existing", gate.legacy_busy):
                timing.existing_lock_seen = True
                owner = _time_db_lock_call(timing, "inspect_existing", self._try_read_payload)
                timing.existing_payload = owner if isinstance(owner, dict) else None
                return False
            _time_db_lock_call(timing, "publish", gate.publish, payload)
            timing.published_lock(payload["lock_token"])
            with self._mutex:
                self._owner_token = payload
                self._owner_thread_id = thread_id
                self._owner_timing = timing
                self._reentrancy = 1
                self._gate = gate
                gate = None
            if payload["source"] in self._AUDITED_SOURCES:
                _write_metric("sqlite_write_lock_acquired", 1, lock_path=self.lock_path,
                              operation_name=payload["source"], source=payload["source"],
                              lock_token=payload["lock_token"])
            return True
        finally:
            if gate is not None:
                gate.release()

    def assert_owned(self):
        """Stop the operation if the original SMB handle or owner was lost."""
        if not self._persistent:
            return
        with self._mutex:
            if self._gate is None or self._owner_thread_id != threading.get_ident():
                raise OSError("Database write lock is not held by this thread")
            self._gate.verify(self._owner_token["lock_token"])

    def _ensure_directory(self):
        os.makedirs(os.path.dirname(self.lock_path) or ".", exist_ok=True)

    def _acquire(self, owner_id, source, thread_id, metric_context, timing) -> bool:
        if not self._persistent:
            self._ensure_directory()
        payload = self._build_payload(owner_id, source)
        if self._persistent:
            return self._acquire_gate(payload, thread_id, timing)
        raw = json.dumps(payload, ensure_ascii=True).encode("utf-8")

        while True:
            if _time_db_lock_call(timing, "check_existing", os.path.exists, self.lock_path):
                if _time_db_lock_call(
                    timing, "inspect_existing", self._recover_existing_for_acquire,
                    owner_id=owner_id,
                    source=source,
                    thread_id=thread_id,
                    metric_context=metric_context,
                    timing=timing,
                ):
                    continue
                return False

            staged_path = ""
            created_here = False
            try:
                staged_path = _time_db_lock_call(timing, "stage_file", self._write_staged_payload, raw)
                _time_db_lock_call(timing, "publish", self._publish_staged_payload_exclusive, staged_path)
                staged_path = ""
                created_here = True
                if timing is not None:
                    timing.published_lock(payload["lock_token"])
                with self._mutex:
                    self._owner_token = payload
                    self._owner_thread_id = thread_id
                    self._owner_timing = timing
                    self._reentrancy = 1
                if source in self._AUDITED_SOURCES:
                    record_metric(
                        "sqlite_write_lock_acquired",
                        1,
                        lock_path=self.lock_path,
                        operation_name=source,
                        source=source,
                        lock_token=str(payload.get("lock_token") or ""),
                    )
                return True
            except FileExistsError:
                self._discard_staged_payload(staged_path)
                if _time_db_lock_call(
                    timing, "inspect_existing", self._recover_existing_for_acquire,
                    owner_id=owner_id,
                    source=source,
                    thread_id=thread_id,
                    metric_context=metric_context,
                    timing=timing,
                ):
                    continue
                return False
            except Exception as exc:
                self._discard_staged_payload(staged_path)
                if created_here:
                    try:
                        os.remove(self.lock_path)
                    except FileNotFoundError:
                        pass
                    except Exception as cleanup_exc:
                        self.logger.warning(
                            "Failed to remove incomplete db lock %s after create error: %s",
                            self.lock_path,
                            cleanup_exc,
                        )
                record_metric(
                    "sqlite_write_lock_create_failed",
                    1,
                    lock_path=self.lock_path,
                    operation_name=source,
                    source=source,
                    error_class=type(exc).__name__,
                    error_message_sanitized=_sanitize_sqlite_error_message(exc),
                )
                self.logger.warning(
                    "Failed to create complete db lock %s: %s",
                    self.lock_path,
                    exc,
                )
                return False

    def refresh(self, *, metadata: Optional[dict[str, Any]] = None) -> bool:
        """Refresh a held lock without discarding its ownership token."""
        with self._mutex:
            if self._owner_token is None:
                return False
            owner_token = dict(self._owner_token)
            if self._persistent:
                try:
                    self._gate.verify(owner_token["lock_token"])
                    owner_token["timestamp"] = time.time()
                    for key, value in (metadata or {}).items():
                        if key not in {"lock_token", "pid", "host", "user_id", "thread_id", "db_lock_format"}:
                            owner_token[key] = value
                    self._gate.publish(owner_token)
                    self._owner_token = owner_token
                    return True
                except OSError:
                    self.logger.warning("Database lock refresh failed: %s", self.lock_path, exc_info=True)
                    return False

        expected_token = str(owner_token.get("lock_token") or "")
        if not expected_token:
            return False

        staged_path = ""
        try:
            snapshot = self._read_lock_snapshot()
            if not snapshot.readable:
                return False
            payload = dict(snapshot.payload or {})
            current_token = str(payload.get("lock_token") or "")
            if not current_token or current_token != expected_token:
                return False

            payload["timestamp"] = time.time()
            if self.lease_duration_sec is not None:
                payload["lease_expires_at"] = payload["timestamp"] + self.lease_duration_sec
            for key, value in dict(metadata or {}).items():
                if key not in {"lock_token", "pid", "host", "user_id", "thread_id"}:
                    payload[key] = value

            raw = json.dumps(payload, ensure_ascii=True).encode("utf-8")
            staged_path = self._write_staged_payload(raw)

            # Recheck ownership after the potentially slow SMB staging write.
            latest = self._read_lock_snapshot()
            latest_token = str((latest.payload or {}).get("lock_token") or "")
            if not latest.readable or latest_token != expected_token:
                return False

            os.replace(staged_path, self.lock_path)
            staged_path = ""
            with self._mutex:
                if str((self._owner_token or {}).get("lock_token") or "") == expected_token:
                    self._owner_token = dict(payload)
            return True
        except FileNotFoundError:
            return False
        except Exception as exc:
            self.logger.warning("Failed to refresh db lock %s: %s", self.lock_path, exc)
            return False
        finally:
            self._discard_staged_payload(staged_path)

    def release(self) -> bool:
        thread_id = threading.get_ident()
        owner_token = None
        with self._mutex:
            if self._owner_thread_id != thread_id or self._owner_token is None:
                return False

            self._reentrancy -= 1
            if self._reentrancy > 0:
                return True

            owner_token = dict(self._owner_token)
            timing = self._owner_timing
            gate, self._gate = self._gate, None
            self._owner_token = None
            self._owner_thread_id = None
            self._owner_timing = None
            self._reentrancy = 0

        if not self._persistent:
            return self._release_owned_lock(owner_token)
        started = time.perf_counter()
        released = False
        try:
            gate.release()
            released = True
            if owner_token["source"] in self._AUDITED_SOURCES:
                _write_metric("sqlite_write_lock_released", 1, lock_path=self.lock_path,
                              source=owner_token["source"], lock_token=owner_token["lock_token"])
            return released
        except OSError:
            self.logger.warning("Database lock release failed: %s", self.lock_path, exc_info=True)
            return False
        finally:
            timing.report_release(started, released)

    def _release_owned_lock(self, owner_token: dict[str, Any]) -> bool:
        try:
            for attempt in range(10):
                try:
                    snapshot = self._read_lock_snapshot()
                    if not snapshot.exists:
                        return True
                    current_token = str(
                        (snapshot.payload or {}).get("lock_token") or ""
                    )
                    expected_token = str(
                        (owner_token or {}).get("lock_token") or ""
                    )
                    if not snapshot.readable:
                        if attempt < 9:
                            time.sleep(0.03)
                            continue
                        reason = snapshot.reason or "unreadable"
                    else:
                        reason = "ownership_changed"
                    if (
                        not snapshot.readable
                        or not current_token
                        or current_token != expected_token
                    ):
                        record_metric(
                            "sqlite_write_lock_release_skipped",
                            1,
                            lock_path=self.lock_path,
                            reason=reason,
                            expected_token=expected_token,
                            current_token=current_token,
                        )
                        self.logger.warning(
                            "Skipped db lock release after ownership changed: %s",
                            self.lock_path,
                        )
                        return False
                    os.remove(self.lock_path)
                    released_source = str((owner_token or {}).get("source") or "")
                    if released_source in self._AUDITED_SOURCES:
                        record_metric(
                            "sqlite_write_lock_released",
                            1,
                            lock_path=self.lock_path,
                            source=released_source,
                            lock_token=expected_token,
                        )
                    return True
                except FileNotFoundError:
                    return True
                except PermissionError:
                    if attempt >= 9:
                        raise
                    time.sleep(0.03)
                except OSError as exc:
                    # На Windows возможен sharing violation (WinError 32) на короткое время.
                    if getattr(exc, "winerror", None) == 32 and attempt < 9:
                        time.sleep(0.03)
                        continue
                    raise
        except FileNotFoundError:
            return True
        except Exception as exc:
            self.logger.warning("Failed to remove db lock %s: %s", self.lock_path, exc)
            record_metric(
                "sqlite_write_lock_release_failed",
                1,
                lock_path=self.lock_path,
                error_class=type(exc).__name__,
                error_message_sanitized=_sanitize_sqlite_error_message(exc),
            )
            return False


def _write_metric(name, value=None, **fields):
    try:
        record_metric(name, value, **fields)
    except Exception:
        pass


def _write_phase(state, stage):
    diagnostics = getattr(state, "diagnostics", None)
    return diagnostics.phase(stage) if diagnostics is not None else nullcontext()


def _note_write_retry(state):
    diagnostics = getattr(state, "diagnostics", None)
    if diagnostics is not None:
        diagnostics.retry_count += 1


@dataclass
class _WriteTransactionState:
    source: str
    options: dict[str, Any]
    lock_wait_started: float
    thread_id: int
    is_interactive_write: bool
    timeout_ms: int
    deadline: float | None
    metric_context: dict[str, Any]
    attempt: int = 0
    last_exc: Exception | None = None
    lock_acquired: bool = False
    lock_held_started: float | None = None
    released_file_lock_owner: dict[str, Any] = field(default_factory=dict)
    diagnostics: WriteOperationDiagnostics | None = None

    @property
    def is_bounded_write(self) -> bool:
        return self.deadline is not None


class QueuedWriteDeadlineExceeded(sqlite3.OperationalError):
    """Only the owning clinical command can retry a confirmed safe outcome."""

    database_outcome = "unknown"

    @classmethod
    def before_transaction(cls, message):
        error = cls(message)
        error.database_outcome = "not_started"
        return error


class SQLiteTransactionCleanupError(sqlite3.DatabaseError):
    """An owned transaction could not be rolled back; replay is unsafe."""

    outcome_unknown = True
    database_outcome = "unknown"


class SQLiteBeginBusyError(sqlite3.DatabaseError):
    """Native BEGIN never started; its exhausted operation must not be replayed."""

    outcome_unknown = False
    database_outcome = "not_started"


class SQLiteWriteController:
    def __init__(
        self,
        db_path: str,
        lock_path: str,
        owner_id: str,
        logger: Optional[logging.Logger] = None,
        max_retries: int = 20,
        retry_delay_ms: int = 200,
        stale_timeout_sec: float = 60.0,
        on_connection_quarantined: Optional[Callable[[Any, bool], None]] = None,
    ):
        self.db_path = db_path
        self.lock_path = lock_path
        self.owner_id = owner_id
        self.logger = logger or logging.getLogger(__name__)
        self.max_retries = max_retries
        self.retry_delay_sec = retry_delay_ms / 1000.0
        self.lock = FileWriteLock(lock_path, stale_timeout_sec=stale_timeout_sec, logger=self.logger)
        self._conn_locks: dict[int, threading.RLock] = {}
        self._conn_locks_mutex = threading.Lock()
        self._read_priority = _local_writer_priority(db_path)
        self._quarantined_connections: dict[int, Any] = {}
        self._on_connection_quarantined = on_connection_quarantined

    def is_connection_quarantined(self, conn) -> bool:
        with self._conn_locks_mutex:
            return self._quarantined_connections.get(id(conn)) is conn

    def close_pending_quarantined_connections(self) -> None:
        """One cleanup pass before a fresh owner-thread write; never replay SQL."""
        with self._conn_locks_mutex:
            connections = tuple(self._quarantined_connections.values())
        for conn in connections:
            try:
                self.close_quarantined_connection(conn, raise_on_error=True)
            except Exception as exc:
                raise SQLiteTransactionCleanupError("Previous SQLite transaction cleanup remains incomplete") from exc

    def close_quarantined_connection(self, conn, *, raise_on_error: bool = False) -> bool:
        """Retry failed native cleanup without making the connection reusable."""
        with self._conn_locks_mutex:
            if self._quarantined_connections.get(id(conn)) is not conn:
                return True
        try:
            conn.close()
        except Exception as exc:
            connection_diagnostics.cleanup_failed(conn, phase="close", error_class=type(exc).__name__)
            if raise_on_error:
                raise
            return False
        connection_diagnostics.connection_closed(conn)
        with self._conn_locks_mutex:
            self._quarantined_connections.pop(id(conn), None)
            self._conn_locks.pop(id(conn), None)
        return True

    def _quarantine_owned_connection(self, conn, *, reason="cleanup_failed") -> None:
        with self._conn_locks_mutex:
            self._quarantined_connections[id(conn)] = conn
        connection_diagnostics.quarantine_connection(conn, reason=reason)
        closed = self.close_quarantined_connection(conn)
        if self._on_connection_quarantined is not None:
            # Notification cannot change the original uncertain write result.
            try:
                self._on_connection_quarantined(conn, closed)
            except Exception:
                pass

    def _retire_after_native_begin_busy(self, conn, state, trace, exc) -> None:
        native_code = getattr(state.last_exc, "sqlite_errorcode", None)
        if trace.database_outcome != "not_started" or type(native_code) is not int or native_code & 255 != sqlite3.SQLITE_BUSY:
            return
        if exc is not state.last_exc and not isinstance(exc, (QueuedWriteDeadlineExceeded, OpBlockInteractiveWriteBusyTimeout)):
            return
        # This is reached only after the whole outer acquisition failed. Never
        # recycle between retries or close a caller-owned/nested transaction.
        self._quarantine_owned_connection(conn, reason="begin_busy_not_started")
        if not isinstance(exc, (QueuedWriteDeadlineExceeded, OpBlockInteractiveWriteBusyTimeout)):
            raise SQLiteBeginBusyError("SQLite BEGIN remained busy; the operation was not started") from exc

    @staticmethod
    def _close_transaction_cursor(conn, cursor) -> bool:
        if cursor is None:
            return True
        try:
            cursor.close()
        except Exception as exc:
            connection_diagnostics.cleanup_failed(conn, phase="cursor_close", error_class=type(exc).__name__)
            return False
        connection_diagnostics.cursor_closed(conn, cursor)
        return True

    def read_guard(self, *, cancel_check=None, already_active=False):
        return self._read_priority.read(cancel_check=cancel_check, already_active=already_active)

    def _is_retryable(self, exc: Exception) -> bool:
        message = str(exc).lower()
        return "database is locked" in message or "database table is locked" in message

    def _get_conn_lock(self, conn: sqlite3.Connection) -> threading.RLock:
        if conn is None:
            raise DatabaseClosedError("SQLite connection is closed")
        key = id(conn)
        with self._conn_locks_mutex:
            lock = self._conn_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._conn_locks[key] = lock
            return lock

    @contextmanager
    def connection_guard(self, conn: sqlite3.Connection, *, deadline: float | None = None):
        if conn is None:
            raise DatabaseClosedError("SQLite connection is closed")
        lock = self._get_conn_lock(conn)
        with observe("connection_guard", resource=f"{self.db_path}:{id(conn)}", database=self.db_path,
                     connection=conn, mutex=lock, stage="connection_guard_wait") as diagnostic:
            acquired = lock.acquire() if deadline is None else lock.acquire(timeout=max(0.0, deadline - time.perf_counter()))
            if not acquired:
                raise QueuedWriteDeadlineExceeded.before_transaction("Write budget exhausted waiting for the connection")
            try:
                diagnostic.stage("connection_guard_held")
                yield
            finally:
                lock.release()

    @staticmethod
    def _write_metric_context(options: dict[str, Any], *, interactive: bool) -> dict[str, Any]:
        diagnostic = current_context()
        correlation = write_diagnostic_fields(options)
        return {
            **{f"diagnostic_{key}": value for key, value in diagnostic.items()},
            "request_id": str(options.get("request_id") or ""),
            "role": str(options.get("role") or diagnostic["role"]),
            "idle_before_action_ms": options.get("idle_before_action_ms"),
            "foreground_lease_id": str(options.get("foreground_lease_id") or ""),
            "admission_id": options.get("admission_id"),
            "operation_case_id": options.get("operation_case_id"),
            "table_code": str(options.get("table_code") or ""),
            "interactive": bool(interactive),
            "accepted_write_id": correlation.get("accepted_write_id", ""),
            "queue_task_id": correlation.get("task_id", ""),
        }

    @staticmethod
    def _remaining_ms(deadline: float | None) -> float:
        if deadline is None:
            return float("inf")
        return max(0.0, (deadline - time.perf_counter()) * 1000.0)

    def _sleep_before_retry(self, deadline: float | None) -> None:
        if deadline is None:
            time.sleep(self.retry_delay_sec)
            return
        delay_sec = min(self.retry_delay_sec, max(0.0, self._remaining_ms(deadline) / 1000.0))
        if delay_sec > 0:
            time.sleep(delay_sec)

    def _raise_interactive_timeout(
        self,
        *,
        source: str,
        timeout_ms: int,
        lock_wait_started: float,
        thread_id: int,
        attempt: int,
        phase: str,
        holder: dict[str, Any] | None,
        metric_context: dict[str, Any],
        options: dict[str, Any],
        exc: Exception | None = None,
    ) -> None:
        total_wait_ms = round((time.perf_counter() - lock_wait_started) * 1000.0, 3)
        sqlite_error_class = type(exc).__name__ if exc is not None else ""
        sqlite_error_message_sanitized = _sanitize_sqlite_error_message(exc)
        _write_metric(
            "sqlite_write_lock_timeout",
            1,
            operation_name=source,
            source=source,
            db_path=self.db_path,
            lock_path=self.lock_path,
            pid=os.getpid(),
            thread=thread_id,
            attempt=attempt,
            wait_ms=round(max(0.0, total_wait_ms), 3),
            total_wait_ms=total_wait_ms,
            timeout_ms=timeout_ms,
            phase=phase,
            sqlite_holder_confidence="unknown" if phase.startswith("begin_immediate") else None,
            sqlite_error_class=sqlite_error_class,
            sqlite_error_message_sanitized=sqlite_error_message_sanitized,
            timestamp_ms=_timestamp_ms(),
            **metric_context,
            **_lock_holder_metric_fields(holder),
        )
        if options.get("write_budget_ms") is not None:
            raise QueuedWriteDeadlineExceeded(f"Write budget exhausted before commit ({source}, {phase})") from exc
        raise OpBlockInteractiveWriteBusyTimeout(
            operation_name=source,
            source=source,
            timeout_ms=timeout_ms,
            total_wait_ms=total_wait_ms,
            phase=phase,
            holder=holder,
            sqlite_error_class=sqlite_error_class,
            sqlite_error_message_sanitized=sqlite_error_message_sanitized,
            request_id=str(options.get("request_id") or ""),
            foreground_lease_id=str(options.get("foreground_lease_id") or ""),
        ) from exc

    def _make_write_transaction_state(
        self,
        source: str,
        write_options: Optional[dict[str, Any]],
    ) -> _WriteTransactionState:
        lock_wait_started = time.perf_counter()
        options = dict(write_options or {})
        role = str(options.get("role") or "").strip().lower()
        metadata_source = str(options.get("source") or "")
        interactive = bool(options.get("interactive"))
        is_interactive_opblock = interactive and role.startswith("operblock")
        is_interactive_clinical_write = interactive and (
            (role == "doctor" and metadata_source.startswith("ivl_"))
            or (
                role == "nurse"
                and metadata_source.startswith("nurse_order_mark:")
            )
        )
        is_interactive_write = (
            is_interactive_opblock or is_interactive_clinical_write
        )
        timeout_ms = (
            _bounded_opblock_interactive_timeout_ms(options.get("timeout_ms"))
            if is_interactive_write
            else SQLITE_BUSY_TIMEOUT_MS
        )
        deadline = (
            lock_wait_started + (timeout_ms / 1000.0)
            if is_interactive_write
            else None
        )
        budget_ms = options.get("write_budget_ms")
        if budget_ms is not None:
            budget_ms = max(1, min(30000, int(budget_ms)))
            timeout_ms = min(timeout_ms, budget_ms) if is_interactive_write else budget_ms
            budget_deadline = lock_wait_started + timeout_ms / 1000.0
            absolute_deadline = options.get("write_deadline_monotonic")
            if isinstance(absolute_deadline, (int, float)):
                budget_deadline = min(budget_deadline, absolute_deadline)
            deadline = min(deadline, budget_deadline) if deadline is not None else budget_deadline
        return _WriteTransactionState(
            source=source,
            options=options,
            lock_wait_started=lock_wait_started,
            thread_id=threading.get_ident(),
            is_interactive_write=is_interactive_write,
            timeout_ms=timeout_ms,
            deadline=deadline,
            metric_context=self._write_metric_context(
                options,
                interactive=is_interactive_write,
            ),
        )

    def _override_interactive_busy_timeout(
        self,
        conn: sqlite3.Connection,
        state: _WriteTransactionState,
    ) -> tuple[int | None, bool]:
        begin_only_timeout_ms = state.options.get("begin_busy_timeouts_ms", {}).get(state.source)
        if not state.is_bounded_write and begin_only_timeout_ms is None:
            return None, False
        try:
            row = conn.execute("PRAGMA busy_timeout").fetchone()
            original_busy_timeout_ms = int(row[0]) if row else SQLITE_BUSY_TIMEOUT_MS
        except Exception:
            original_busy_timeout_ms = SQLITE_BUSY_TIMEOUT_MS
        if state.is_bounded_write:
            begin_busy_timeout_ms = min(
                max(100, int(self.retry_delay_sec * 1000.0)),
                state.timeout_ms, max(0, int(self._remaining_ms(state.deadline))),
            )
        else:
            begin_busy_timeout_ms = min(original_busy_timeout_ms, max(0, int(begin_only_timeout_ms)))
        conn.execute(f"PRAGMA busy_timeout = {begin_busy_timeout_ms}")
        return original_busy_timeout_ms, True

    def _restore_busy_timeout(
        self,
        conn: sqlite3.Connection,
        original_busy_timeout_ms: int | None,
        busy_timeout_overridden: bool,
    ) -> None:
        if not busy_timeout_overridden or original_busy_timeout_ms is None:
            return
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(original_busy_timeout_ms)}")
        except Exception:
            pass

    def _raise_if_interactive_deadline_expired(
        self,
        state: _WriteTransactionState,
    ) -> None:
        if (
            not state.is_bounded_write
            or self._remaining_ms(state.deadline) > 0
        ):
            return
        holder = describe_sqlite_lock_holder(self.lock_path)
        phase = (
            "begin_immediate_timeout"
            if state.last_exc is not None and self._is_retryable(state.last_exc)
            else "file_lock_timeout"
        )
        self._raise_interactive_timeout(
            source=state.source,
            timeout_ms=state.timeout_ms,
            lock_wait_started=state.lock_wait_started,
            thread_id=state.thread_id,
            attempt=state.attempt,
            phase=phase,
            holder=holder,
            metric_context=state.metric_context,
            options=state.options,
            exc=state.last_exc,
        )

    def _record_lock_wait_started(
        self,
        state: _WriteTransactionState,
    ) -> tuple[dict[str, Any], float]:
        total_wait_ms = round(
            (time.perf_counter() - state.lock_wait_started) * 1000.0,
            3,
        )
        active_payload = {
            "operation_name": state.source,
            "source": state.source,
            "status": "waiting_for_file_lock",
            "db_path": self.db_path,
            "lock_path": self.lock_path,
            "attempt": state.attempt,
            "started_monotonic": state.lock_wait_started,
            "thread": state.thread_id,
            **state.metric_context,
        }
        _set_active_sqlite_operation(state.thread_id, active_payload)
        _write_metric(
            "sqlite_write_lock_wait_started",
            1,
            operation_name=state.source,
            source=state.source,
            db_path=self.db_path,
            lock_path=self.lock_path,
            pid=os.getpid(),
            thread=state.thread_id,
            attempt=state.attempt,
            timeout_ms=state.timeout_ms,
            timestamp_ms=_timestamp_ms(),
            **state.metric_context,
        )
        # A persistent marker can contain the previous writer's diagnostics.
        # Probe its owner only after an actual conflict, off the fast path.
        if is_persistent_db_lock(self.lock_path):
            return active_payload, total_wait_ms
        holder = describe_sqlite_lock_holder(self.lock_path)
        if holder.get("readable"):
            active_payload["lock_holder"] = holder
            _set_active_sqlite_operation(state.thread_id, active_payload)
        holder_age_ms = (
            holder.get("holder_age_ms") if isinstance(holder, dict) else None
        )
        if (
            isinstance(holder_age_ms, (int, float))
            and holder_age_ms >= self.lock.stale_timeout_sec * 1000.0
        ):
            _write_metric(
                "sqlite_write_lock_stale_observed",
                1,
                lock_path=self.lock_path,
                holder_pid=holder.get("holder_pid"),
                holder_host=holder.get("holder_host"),
                holder_source=holder.get("holder_source"),
                holder_age_ms=holder_age_ms,
                current_pid=os.getpid(),
                current_host=socket.gethostname(),
                decision="no_cleanup_in_stage3",
            )
        return active_payload, total_wait_ms

    def _retry_wait_ms(self, state: _WriteTransactionState) -> float:
        if state.is_bounded_write:
            return round(
                min(
                    self.retry_delay_sec * 1000.0,
                    self._remaining_ms(state.deadline),
                ),
                3,
            )
        return round(self.retry_delay_sec * 1000.0, 3)

    def _try_acquire_file_lock(
        self,
        state: _WriteTransactionState,
    ) -> dict[str, Any] | None:
        active_payload, total_wait_ms = self._record_lock_wait_started(state)
        mark_stage("file_lock_wait")
        if self.lock.acquire(
            self.owner_id,
            state.source,
            metric_context=state.metric_context,
        ):
            state.lock_acquired = True
            state.lock_held_started = time.perf_counter()
            _write_metric(
                "db_lock_wait_ms",
                round(
                    (time.perf_counter() - state.lock_wait_started) * 1000.0,
                    3,
                ),
                source=state.source,
                attempt=state.attempt,
            )
            return active_payload

        holder = describe_sqlite_lock_holder(self.lock_path)
        active_payload["lock_holder"] = holder
        mark_retry()
        _note_write_retry(state)
        _set_active_sqlite_operation(state.thread_id, active_payload)
        _write_metric(
            "sqlite_write_lock_wait_retry",
            1,
            operation_name=state.source,
            source=state.source,
            attempt=state.attempt,
            wait_ms=self._retry_wait_ms(state),
            total_wait_ms=total_wait_ms,
            timeout_ms=state.timeout_ms,
            phase="file_lock",
            **state.metric_context,
            **_lock_holder_metric_fields(holder),
        )
        if (
            state.is_bounded_write
            and self._remaining_ms(state.deadline) <= 0
        ):
            self._raise_interactive_timeout(
                source=state.source,
                timeout_ms=state.timeout_ms,
                lock_wait_started=state.lock_wait_started,
                thread_id=state.thread_id,
                attempt=state.attempt,
                phase="file_lock_timeout",
                holder=holder,
                metric_context=state.metric_context,
                options=state.options,
                exc=state.last_exc,
            )
        self._sleep_before_retry(state.deadline)
        return None

    def _release_failed_begin_lock(
        self,
        conn: sqlite3.Connection,
        state: _WriteTransactionState,
    ) -> None:
        # This is our own service lock, not the owner of SQLite's native lock.
        # Capture its in-memory signature before release; no extra SMB read.
        with self.lock._mutex:
            token = dict(self.lock._owner_token or {})
        state.released_file_lock_owner = {
            key: token.get(key) for key in
            ("pid", "host", "role", "thread_id", "session_id", "connection_id", "operation_id")
        }
        if conn.in_transaction:
            conn.execute("ROLLBACK")
            connection_diagnostics.transaction_finished(conn, "rolled_back")
        _write_metric(
            "sqlite_write_lock_released",
            1,
            operation_name=state.source,
            source=state.source,
            held_ms=(
                None
                if state.lock_held_started is None
                else round(
                    (time.perf_counter() - state.lock_held_started) * 1000.0,
                    3,
                )
            ),
            committed=False,
            timeout_ms=state.timeout_ms,
            **state.metric_context,
        )
        self.lock.release()
        state.lock_acquired = False
        state.lock_held_started = None

    def _record_begin_retry(
        self,
        state: _WriteTransactionState,
        exc: sqlite3.OperationalError,
    ) -> dict[str, Any]:
        holder = describe_sqlite_lock_holder(self.lock_path)
        mark_retry()
        _note_write_retry(state)
        _write_metric(
            "sqlite_write_lock_wait_retry",
            1,
            operation_name=state.source,
            source=state.source,
            attempt=state.attempt,
            wait_ms=self._retry_wait_ms(state),
            total_wait_ms=round(
                (time.perf_counter() - state.lock_wait_started) * 1000.0,
                3,
            ),
            timeout_ms=state.timeout_ms,
            phase="begin_immediate",
            sqlite_holder_confidence="unknown",
            released_file_lock_owner=state.released_file_lock_owner,
            sqlite_error_class=type(exc).__name__,
            sqlite_error_message_sanitized=_sanitize_sqlite_error_message(exc),
            **state.metric_context,
            **_lock_holder_metric_fields(holder),
        )
        return holder

    def _try_begin_immediate(
        self,
        conn: sqlite3.Connection,
        state: _WriteTransactionState,
        active_payload: dict[str, Any],
        before_begin: Optional[Callable[[], None]],
    ) -> sqlite3.Cursor | None:
        try:
            active_payload["status"] = "begin_immediate"
            _set_active_sqlite_operation(state.thread_id, active_payload)
            if before_begin is not None:
                before_begin()
                self.lock.assert_owned()
            mark_stage("sqlite_begin_wait")
            conn.execute("BEGIN IMMEDIATE")
            connection_diagnostics.transaction_started(conn, "write", source=state.source)
            mark_stage("transaction_body")
            cursor = transaction_cursor(conn)
            _write_metric(
                "sqlite_write_lock_acquired",
                1,
                operation_name=state.source,
                source=state.source,
                db_path=self.db_path,
                lock_path=self.lock_path,
                pid=os.getpid(),
                thread=state.thread_id,
                total_wait_ms=round(
                    (time.perf_counter() - state.lock_wait_started) * 1000.0,
                    3,
                ),
                attempts=state.attempt,
                timeout_ms=state.timeout_ms,
                **state.metric_context,
            )
            active_payload["status"] = "transaction_active"
            _set_active_sqlite_operation(state.thread_id, active_payload)
            return cursor
        except sqlite3.OperationalError as exc:
            state.last_exc = exc
            retryable = self._is_retryable(exc)
            if retryable:
                _write_metric(
                    "sqlite_locked_count",
                    1,
                    source=state.source,
                    phase="begin_immediate",
                )
            self._release_failed_begin_lock(conn, state)
            if retryable and (
                state.is_bounded_write or state.attempt < self.max_retries
            ):
                holder = self._record_begin_retry(state, exc)
                if (
                    state.is_bounded_write
                    and self._remaining_ms(state.deadline) <= 0
                ):
                    self._raise_interactive_timeout(
                        source=state.source,
                        timeout_ms=state.timeout_ms,
                        lock_wait_started=state.lock_wait_started,
                        thread_id=state.thread_id,
                        attempt=state.attempt,
                        phase="begin_immediate_timeout",
                        holder=holder,
                        metric_context=state.metric_context,
                        options=state.options,
                        exc=exc,
                    )
                self._sleep_before_retry(state.deadline)
                return None
            if state.is_bounded_write and retryable:
                holder = describe_sqlite_lock_holder(self.lock_path)
                self._raise_interactive_timeout(
                    source=state.source,
                    timeout_ms=state.timeout_ms,
                    lock_wait_started=state.lock_wait_started,
                    thread_id=state.thread_id,
                    attempt=state.attempt,
                    phase="begin_immediate_timeout",
                    holder=holder,
                    metric_context=state.metric_context,
                    options=state.options,
                    exc=exc,
                )
            _write_metric(
                "sqlite_write_lock_timeout",
                1,
                operation_name=state.source,
                source=state.source,
                total_wait_ms=round(
                    (time.perf_counter() - state.lock_wait_started) * 1000.0,
                    3,
                ),
                timeout_ms=SQLITE_BUSY_TIMEOUT_MS,
                sqlite_holder_confidence="unknown",
                released_file_lock_owner=state.released_file_lock_owner,
                **state.metric_context,
                sqlite_error_class=type(exc).__name__,
                sqlite_error_message_sanitized=_sanitize_sqlite_error_message(exc),
                **_lock_holder_metric_fields(None),
            )
            raise

    def _raise_transaction_lock_exhausted(
        self,
        state: _WriteTransactionState,
    ) -> None:
        holder = describe_sqlite_lock_holder(self.lock_path)
        if state.is_bounded_write:
            phase = (
                "begin_immediate_timeout"
                if state.last_exc is not None and self._is_retryable(state.last_exc)
                else "file_lock_timeout"
            )
            self._raise_interactive_timeout(
                source=state.source,
                timeout_ms=state.timeout_ms,
                lock_wait_started=state.lock_wait_started,
                thread_id=state.thread_id,
                attempt=state.attempt,
                phase=phase,
                holder=holder,
                metric_context=state.metric_context,
                options=state.options,
                exc=state.last_exc,
            )
        _write_metric(
            "sqlite_write_lock_timeout",
            1,
            operation_name=state.source,
            source=state.source,
            total_wait_ms=round(
                (time.perf_counter() - state.lock_wait_started) * 1000.0,
                3,
            ),
            timeout_ms=round(
                self.max_retries * self.retry_delay_sec * 1000.0,
                3,
            ),
            sqlite_error_class=type(state.last_exc).__name__ if state.last_exc else "",
            sqlite_error_message_sanitized=_sanitize_sqlite_error_message(
                state.last_exc or "sequential write lock unavailable"
            ),
            **_lock_holder_metric_fields(holder),
        )
        if state.last_exc:
            raise state.last_exc
        raise sqlite3.OperationalError(
            "Could not acquire sequential write lock for SQLite"
        )

    def _acquire_transaction_cursor(
        self,
        conn: sqlite3.Connection,
        state: _WriteTransactionState,
        before_begin: Optional[Callable[[], None]],
    ) -> sqlite3.Cursor:
        while True:
            state.attempt += 1
            if (
                not state.is_bounded_write
                and state.attempt > self.max_retries
            ):
                break
            self._raise_if_interactive_deadline_expired(state)
            with _write_phase(state, "file_lock"):
                active_payload = self._try_acquire_file_lock(state)
            if active_payload is None:
                continue
            if state.options.get("clinical_transaction") and self._remaining_ms(state.deadline) <= 0:
                raise QueuedWriteDeadlineExceeded("Write budget exhausted before BEGIN")
            with _write_phase(state, "begin"):
                cursor = self._try_begin_immediate(
                    conn,
                    state,
                    active_payload,
                    before_begin,
                )
            if cursor is not None:
                return cursor
        self._raise_transaction_lock_exhausted(state)

    def _record_transaction_lock_released(
        self,
        state: _WriteTransactionState,
        *,
        committed: bool,
    ) -> None:
        if not state.lock_acquired:
            return
        _write_metric(
            "sqlite_write_lock_released",
            1,
            operation_name=state.source,
            source=state.source,
            held_ms=(
                None
                if state.lock_held_started is None
                else round(
                    (time.perf_counter() - state.lock_held_started) * 1000.0,
                    3,
                )
            ),
            committed=bool(committed),
            timeout_ms=state.timeout_ms,
            **state.metric_context,
        )
        self.lock.release()

    @staticmethod
    def _start_clinical_body_budget(state):
        # The request deadline (if supplied by the caller) always wins.
        if not state.options.get("clinical_body_budget_ms") or not state.options.get("clinical_transaction"):
            return
        now = time.perf_counter()
        if now >= min(state.deadline, state.options["clinical_attempt_deadline"]):
            raise QueuedWriteDeadlineExceeded("Write budget exhausted at BEGIN")
        state.deadline = min(now + state.options["clinical_body_budget_ms"] / 1000,
                             state.options["clinical_attempt_deadline"])
        state.diagnostics.deadline = state.deadline

    def _commit_transaction(
        self,
        conn: sqlite3.Connection,
        state: _WriteTransactionState,
    ) -> None:
        if not state.is_bounded_write:
            self.lock.assert_owned()
            conn.execute("COMMIT")
            return

        commit_started = time.perf_counter()
        retry_count = 0
        last_exc: sqlite3.OperationalError | None = None
        while True:
            if state.is_bounded_write:
                remaining_ms = self._remaining_ms(state.deadline)
                if remaining_ms <= 0:
                    _write_metric(
                        "sqlite_write_commit_timeout",
                        1,
                        source=state.source,
                        attempts=retry_count,
                        total_wait_ms=round(
                            (time.perf_counter() - commit_started) * 1000.0,
                            3,
                        ),
                        timeout_ms=state.timeout_ms,
                        sqlite_error_class=type(last_exc).__name__ if last_exc else "",
                        sqlite_error_message_sanitized=(
                            _sanitize_sqlite_error_message(last_exc)
                        ),
                        **state.metric_context,
                    )
                    if getattr(state, "options", {}).get("write_budget_ms") is not None or last_exc is None:
                        raise QueuedWriteDeadlineExceeded("Write budget exhausted at commit") from last_exc
                    raise last_exc

                # The outer transaction restores the original value. Bounding
                # every retry prevents SQLite's own busy wait from extending a
                # clinical write past the remaining operation budget.
                retry_busy_timeout_ms = max(
                    0,
                    min(
                        int(self.retry_delay_sec * 1000.0),
                        int(remaining_ms),
                    ),
                )
                conn.execute(
                    f"PRAGMA busy_timeout = {retry_busy_timeout_ms}"
                )
                if self._remaining_ms(state.deadline) <= 0:
                    continue
            self.lock.assert_owned()
            if self._remaining_ms(state.deadline) <= 0:
                continue
            try:
                conn.execute("COMMIT")
                if retry_count:
                    _write_metric(
                        "sqlite_write_commit_wait_ms",
                        round((time.perf_counter() - commit_started) * 1000.0, 3),
                        source=state.source,
                        retries=retry_count,
                        timeout_ms=state.timeout_ms,
                        **state.metric_context,
                    )
                return
            except sqlite3.OperationalError as exc:
                if not self._is_retryable(exc):
                    raise
                last_exc = exc
                retry_count += 1
                mark_retry()
                _note_write_retry(state)
                remaining_ms = self._remaining_ms(state.deadline)
                _write_metric(
                    "sqlite_write_commit_retry",
                    1,
                    source=state.source,
                    attempt=retry_count,
                    sqlite_holder_confidence="unknown",
                    wait_ms=round(
                        min(self.retry_delay_sec * 1000.0, remaining_ms),
                        3,
                    ),
                    total_wait_ms=round(
                        (time.perf_counter() - commit_started) * 1000.0,
                        3,
                    ),
                    timeout_ms=state.timeout_ms,
                    sqlite_error_class=type(exc).__name__,
                    sqlite_error_message_sanitized=_sanitize_sqlite_error_message(exc),
                    **state.metric_context,
                )
                if remaining_ms <= 0:
                    _write_metric(
                        "sqlite_write_commit_timeout",
                        1,
                        source=state.source,
                        attempts=retry_count,
                        total_wait_ms=round(
                            (time.perf_counter() - commit_started) * 1000.0,
                            3,
                        ),
                        timeout_ms=state.timeout_ms,
                        sqlite_error_class=type(exc).__name__,
                        sqlite_error_message_sanitized=_sanitize_sqlite_error_message(exc),
                        **state.metric_context,
                    )
                    if getattr(state, "options", {}).get("write_budget_ms") is not None:
                        raise QueuedWriteDeadlineExceeded("Write budget exhausted at commit") from exc
                    raise
                self._sleep_before_retry(state.deadline)

    @contextmanager
    def transaction(
        self,
        conn: sqlite3.Connection,
        source: str = "unknown",
        before_begin: Optional[Callable[[], None]] = None,
        write_options: Optional[dict[str, Any]] = None,
        _retain_cursor_on_success: bool = False,
    ):
        if conn is None:
            raise DatabaseClosedError(f"SQLite connection is closed for {source}")
        connection_diagnostics.register_connection(conn, self.db_path, source=source)
        started = time.perf_counter()
        status = "error"
        state = self._make_write_transaction_state(source, write_options)
        trace = WriteOperationDiagnostics(source, state.options, clock=time.perf_counter, deadline=state.deadline)
        state.diagnostics = trace
        with trace.summary("sqlite_write_transaction_diagnostic"), self._read_priority.write(), observe(
            source, resource=f"{self.db_path}:{id(conn)}", database=self.db_path,
            connection=conn, stage="connection_guard_wait"
        ) as diagnostic, ExitStack() as guards:
            trace.context["diagnostic_operation_id"] = diagnostic.id
            with trace.phase("connection_guard"):
                guards.enter_context(self.connection_guard(conn, deadline=state.deadline))
            with self._conn_locks_mutex:
                if self._quarantined_connections.get(id(conn)) is conn:
                    raise SQLiteTransactionCleanupError("SQLite connection remains quarantined after failed cleanup")
            diagnostic.stage("connection_guard_acquired")
            # Deadline starts before mutex acquisition; diagnostic ownership is
            # bound only once the observed connection scope has been entered.
            state.metric_context = self._write_metric_context(state.options, interactive=state.is_interactive_write)
            if conn.in_transaction:
                trace.nested = True
                trace.database_outcome = "unknown"
                cursor = transaction_cursor(conn)
                if not _retain_cursor_on_success:
                    connection_diagnostics.cursor_opened(conn, cursor, source=source)
                try:
                    with trace.body(diagnostic):
                        yield cursor
                    status = "ok"
                    return
                finally:
                    if not _retain_cursor_on_success or status != "ok":
                        self._close_transaction_cursor(conn, cursor)
                    _write_metric(
                        "write_duration_ms",
                        round((time.perf_counter() - started) * 1000.0, 3),
                        source=source,
                        status=status,
                        nested=True,
                    )

            committed = False
            original_busy_timeout_ms = None
            busy_timeout_overridden = False
            cursor = None

            try:
                with trace.phase("busy_timeout_setup"):
                    (
                        original_busy_timeout_ms,
                        busy_timeout_overridden,
                    ) = self._override_interactive_busy_timeout(conn, state)
                diagnostic.stage("transaction_begin_wait")
                cursor = self._acquire_transaction_cursor(
                    conn,
                    state,
                    before_begin,
                )
                trace.database_outcome = "unknown"
                self._start_clinical_body_budget(state)
                if not _retain_cursor_on_success:
                    connection_diagnostics.cursor_opened(conn, cursor, source=source)
                if busy_timeout_overridden and not state.is_bounded_write:
                    # The short wait only limits how long a failed BEGIN can hold the file lock.
                    self._restore_busy_timeout(conn, original_busy_timeout_ms, busy_timeout_overridden)
                    busy_timeout_overridden = False
                diagnostic.stage("transaction_body")
                with trace.body(diagnostic):
                    yield cursor
                if state.options.get("write_budget_ms") is not None and self._remaining_ms(state.deadline) <= 0:
                    raise QueuedWriteDeadlineExceeded("Write budget exhausted before commit")
                diagnostic.stage("commit")
                with trace.phase("commit"):
                    self._commit_transaction(conn, state)
                connection_diagnostics.transaction_finished(conn, "committed")
                trace.database_outcome = "committed"
                diagnostic.stage("committed")
                status = "ok"
                committed = True
            except BaseException as exc:
                trace.note_error(exc)
                if conn.in_transaction:
                    trace.database_outcome = "unknown"
                    diagnostic.stage("rollback")
                    try:
                        with trace.phase("rollback"):
                            conn.execute("ROLLBACK")
                    except BaseException as cleanup_exc:
                        connection_diagnostics.cleanup_failed(conn, phase="rollback", error_class=type(cleanup_exc).__name__)
                        self._close_transaction_cursor(conn, cursor)
                        cursor = None
                        self._quarantine_owned_connection(conn)
                        if isinstance(exc, Exception):
                            raise SQLiteTransactionCleanupError("SQLite write outcome is unknown after failed rollback") from exc
                        raise exc
                    connection_diagnostics.transaction_finished(conn, "rolled_back")
                    trace.database_outcome = "rolled_back"
                    diagnostic.stage("rolled_back")
                else:
                    self._retire_after_native_begin_busy(conn, state, trace, exc)
                if isinstance(exc, QueuedWriteDeadlineExceeded):
                    exc.database_outcome = trace.database_outcome
                raise
            finally:
                if cursor is not None and (not _retain_cursor_on_success or not committed):
                    if not self._close_transaction_cursor(conn, cursor):
                        self._quarantine_owned_connection(conn, reason="cursor_close_failed")
                with trace.phase("busy_timeout_restore"):
                    self._restore_busy_timeout(
                        conn,
                        original_busy_timeout_ms,
                        busy_timeout_overridden,
                    )
                _write_metric(
                    "write_duration_ms",
                    round((time.perf_counter() - started) * 1000.0, 3),
                    source=source,
                    status=status,
                    nested=False,
                )
                with trace.phase("lock_release"):
                    self._record_transaction_lock_released(
                        state,
                        committed=committed,
                    )
                _clear_active_sqlite_operation(state.thread_id)

    def execute(self, conn: sqlite3.Connection, query: str, params: tuple = (), source: str = "unknown", write_options: Optional[dict[str, Any]] = None):
        with self.transaction(conn, source=source, write_options=write_options, _retain_cursor_on_success=True) as cursor:
            cursor.execute(query, params)
            return cursor


@dataclass
class QueuedWriteTask:
    func: Callable[[], Any]
    description: str
    on_success: Optional[Callable[[Any], None]] = None
    on_error: Optional[Callable[[Exception], None]] = None
    retryable: bool = True
    retries_left: int = 10
    enqueued_at: float = field(default_factory=time.perf_counter)
    diagnostic_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    deadline: float | None = None
    diagnostic_context: dict[str, Any] = field(default_factory=current_write_diagnostic_context)
    _start_lock: Any = field(default=None, repr=False, compare=False)
    _start_state: str = field(default="queued", repr=False, compare=False)
    _deadline_timer: Any = field(default=None, repr=False, compare=False)


class LocalWriteQueue:
    _SHUTDOWN_TASK_DESCRIPTION = "__shutdown__"

    def __init__(self, logger: Optional[logging.Logger] = None):
        self.logger = logger or logging.getLogger(__name__)
        self._queue: queue.Queue[QueuedWriteTask] = queue.Queue()
        self._accepting = True
        self._accepting_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_count = 0
        self._thread = threading.Thread(target=self._worker, name="SQLiteLocalWriteQueue", daemon=True)
        self._thread.start()

    def submit(
        self,
        func: Callable[[], Any],
        description: str,
        on_success: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        retryable: bool = True,
        retries_left: int = 10,
        deadline: float | None = None,
        cancel_before_start: bool = False,
    ):
        with self._accepting_lock:
            if not self._accepting:
                exc = RuntimeError("SQLite write queue is shutting down")
                if on_error:
                    on_error(exc)
                    return
                raise exc

            task = QueuedWriteTask(
                    func=func,
                    description=description,
                    on_success=on_success,
                    on_error=on_error,
                    retryable=retryable,
                    retries_left=retries_left,
                    deadline=deadline,
                )
            if cancel_before_start and deadline is not None:
                task._start_lock = threading.Lock()
                task._deadline_timer = threading.Timer(
                    max(0.0, deadline - time.perf_counter()), self._expire_queued_task, args=(task,),
                )
                task._deadline_timer.daemon = True
                # Thread creation can fail. Complete fallible setup before
                # publishing func: submission failure must prove no execution.
                # Expiry before publication is safe; dequeue skips that task.
                task._deadline_timer.start()
            self._queue.put(task)

    @staticmethod
    def _claim_queued_task(task: QueuedWriteTask) -> bool:
        if task._start_lock is None:
            return True
        with task._start_lock:
            if task._start_state != "queued":
                return False
            task._start_state = "running"
            timer = task._deadline_timer
        if timer is not None:
            timer.cancel()
        return True

    def _expire_queued_task(self, task: QueuedWriteTask) -> None:
        with task._start_lock:
            if task._start_state != "queued":
                return
            task._start_state = "expired"
        # The queued->expired CAS proves that func never started and will be
        # skipped at dequeue. Never settle an already running mutation here.
        exc = QueuedWriteDeadlineExceeded("Queued write budget exhausted before execution")
        if task.on_error:
            try:
                task.on_error(exc)
            except Exception:
                self.logger.exception("Queued expiry notification failed for %s", task.description)
        else:
            self.logger.error("Queued SQLite write expired for %s", task.description)

    def shutdown(self, timeout: float = 1.0) -> bool:
        with self._accepting_lock:
            if self._accepting:
                self._accepting = False
                self._queue.put(
                    QueuedWriteTask(
                        func=lambda: None,
                        description=self._SHUTDOWN_TASK_DESCRIPTION,
                        retryable=False,
                    )
                )

        # Send the stop marker once, but let each caller wait for the worker
        # to finish callbacks and exit after an earlier shutdown timed out.
        if threading.current_thread() is self._thread:
            return False
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            self.logger.warning(
                "SQLite write queue did not drain within %.1fs; pending writes may still be running.",
                timeout,
            )
            return False
        return True

    def is_idle(self) -> bool:
        with self._active_lock:
            active_count = int(self._active_count)
        return active_count <= 0 and self._queue.empty()

    def pending_count(self) -> int:
        return int(self._queue.qsize())

    def active_count(self) -> int:
        with self._active_lock:
            return int(self._active_count)

    def is_accepting(self) -> bool:
        with self._accepting_lock:
            return bool(self._accepting)

    def _worker(self):
        while True:
            task = self._queue.get()
            active_marked = False
            try:
                if task.description == self._SHUTDOWN_TASK_DESCRIPTION:
                    return
                if not self._claim_queued_task(task):
                    continue
                with self._active_lock:
                    self._active_count += 1
                    active_marked = True
                correlation = {**task.diagnostic_context, "task_id": task.diagnostic_id}
                trace = WriteOperationDiagnostics(task.description, correlation, clock=time.perf_counter,
                                                  deadline=task.deadline)
                trace.queue_wait_ms = round((time.perf_counter() - task.enqueued_at) * 1000.0, 3)
                _write_metric(
                    "write_queue_wait_ms",
                    trace.queue_wait_ms,
                    description=write_operation_family(task.description),
                    diagnostic_id=task.diagnostic_id,
                    **trace.context,
                )

                with trace.summary("write_queue_diagnostic"), write_diagnostic_scope(correlation), observe(
                    task.description, resource=f"queue:{id(self)}", stage="task_execute"
                ) as diagnostic:
                    trace.context["diagnostic_operation_id"] = diagnostic.id
                    diagnostic.payload["task_id"] = task.diagnostic_id
                    diagnostic.payload["queue_wait_ms"] = round((time.perf_counter() - task.enqueued_at) * 1000)
                    diagnostic.payload["pending_at_start"] = self.pending_count()
                    while True:
                        try:
                            diagnostic.stage("task_execute")
                            if task.deadline is not None and time.perf_counter() >= task.deadline:
                                raise QueuedWriteDeadlineExceeded("Queued write budget exhausted before execution")
                            trace.database_outcome = "unobserved"
                            trace.queue_outcome = "running"
                            with trace.phase("execute"):
                                result = task.func()
                            trace.queue_outcome = "succeeded"
                            diagnostic.stage("success_callback")
                            if task.on_success:
                                try:
                                    task.on_success(result)
                                except Exception:
                                    # The transaction has already succeeded. A UI/notification
                                    # failure must never retry the committed mutation.
                                    self.logger.exception("Committed write notification failed for %s", task.description)
                            break
                        except sqlite3.OperationalError as exc:
                            if task.retryable and task.retries_left > 0 and self._is_retryable_operational_error(exc):
                                # A retry is not the terminal queue outcome.
                                trace.error = {}
                                trace.failure_stage = ""
                                trace.retry_count += 1
                                diagnostic.retry()
                                diagnostic.stage("task_retry_backoff")
                                task.retries_left -= 1
                                delay = random.uniform(0.10, 0.30)
                                if task.deadline is not None:
                                    delay = min(delay, max(0.0, task.deadline - time.perf_counter()))
                                time.sleep(delay)
                                continue
                            trace.queue_outcome = "failed"
                            diagnostic.stage("task_failed")
                            trace.note_error(exc, stage="execute")
                            if task.on_error:
                                try:
                                    task.on_error(exc)
                                except Exception:
                                    self.logger.exception("Write failure notification failed for %s", task.description)
                            else:
                                self.logger.error("Queued SQLite write failed for %s: %s", task.description, exc)
                            break
                        except Exception as exc:
                            trace.queue_outcome = "failed"
                            diagnostic.stage("task_failed")
                            trace.note_error(exc, stage="execute")
                            if task.on_error:
                                try:
                                    task.on_error(exc)
                                except Exception:
                                    self.logger.exception("Write failure notification failed for %s", task.description)
                            else:
                                self.logger.error("Queued SQLite write failed for %s: %s", task.description, exc)
                            break
            finally:
                if active_marked:
                    with self._active_lock:
                        self._active_count = max(0, self._active_count - 1)
                self._queue.task_done()

    @staticmethod
    def _is_retryable_operational_error(exc: Exception) -> bool:
        if isinstance(exc, QueuedWriteDeadlineExceeded):
            return False
        message = str(exc).lower()
        if "database is locked" in message or "database table is locked" in message:
            return True
        if "could not acquire sequential write lock" in message:
            return True
        if "busy" in message and "sqlite" in message:
            return True
        return False
