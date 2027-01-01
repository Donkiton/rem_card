"""Bounded process-local incident history. Keep numeric measures and machine labels only."""
from __future__ import annotations

from collections import Counter, deque
from contextvars import ContextVar
from datetime import datetime, timedelta
from functools import wraps
import os
import re
import sys
import sqlite3
import threading
import time
import uuid

_PROCESS = uuid.uuid4().hex
_ACCESS = ContextVar("access_measurement", default=None)
_LOCK = threading.Lock()
_HISTORY = deque(maxlen=192)
_COUNTS = Counter()
_DAY = ""
_LAST_REPORT = 0.0
_LAST_FINAL = None
_PREVIOUS = deque(maxlen=2)
_LAST_CPU = (time.perf_counter_ns() / 1e9, time.process_time())
_INCIDENTS = frozenset({
    "clinical_write_timeline", "clinical_receipt_probe", "ui_pause_sample",
    "replica_worker_interrupted", "session_release_failed", "central_read_journal_recovery_ms",
    "local_replica_sync_failed", "ui_hard_hang_stack_dump",
})
_DURATIONS = frozenset({
    "write_queue_diagnostic", "sqlite_write_transaction_diagnostic",
    "network_write_client_diagnostic", "network_write_worker_diagnostic",
    "central_connection_summary", "local_replica_sync_duration_ms", "event_loop_pause_ms",
    "sqlite_db_lock_slow_acquire", "sqlite_db_lock_slow_release", "network_path_ms",
    "clinical_write_timeline", "role_entry_duration_ms", "role_entry_transition_ms",
    "replica_copy_summary", "local_replica_sync_deferred", "local_replica_sync_recovered",
    "role_resources_released", "role_leave_blocked", "session_release_ms", "daily_backup_stage",
    "session_shutdown_ms", "card_view_ms", "accepted_write_outcome", "sqlite_write_lock_acquired",
    "sqlite_write_lock_wait_retry", "sqlite_write_lock_released", "startup_diagnostic", "daily_central_backup_result",
    "daily_backup_diagnostic", "clinical_receipt_probe", "ui_pause_sample",
})
_ERRORS = {"unknown", "failure", "failed", "error", "timeout", "deferred", "rolled_back",
           "callback_failed", "unavailable", "budget_exhausted"}
_STATES = _ERRORS | {"ok", "success", "succeeded", "committed", "pending", "unchanged", "confirmed",
                     "absent", "begin", "end", "progress", "started", "completed", "snapshot_ready", "verified"}


def token(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_./-]{1,80}", value) else "other"


def fallback_fields(payload):
    """Do not mirror arbitrary fields, paths or patient identifiers to the text log."""
    if payload["metric"] in {"central_connection_summary", "daily_backup_diagnostic"}:
        return payload  # Existing text references require the original full record.
    fields = {k: payload[k] for k in ("ts", "pid", "host", "incident") if k in payload}
    name = payload["metric"]
    fields["metric"] = name if name in _DURATIONS or name in _INCIDENTS else "other_error"
    for k in ("value", "errno", "winerror", "sqlite_errorcode", "elapsed_ms", "budget_ms",
              "worker_pid", "worker_exitcode", "total_wait_ms", "queue_wait_ms", "held_ms"):
        if isinstance(payload.get(k), (int, float)):
            fields[k] = payload[k]
    for k in ("accepted_write_id", "operation_id", "diagnostic_operation_id", "request_id",
              "sync_id", "attempt_id", "lock_holder_operation_id", "lock_token"):
        if re.fullmatch(r"[a-fA-F0-9]{32}|[a-fA-F0-9-]{36}", str(payload.get(k, ""))):
            fields[k] = payload[k]
    for k in ("result", "outcome", "database_outcome"):
        if isinstance(payload.get(k), str) and payload[k] in _STATES:
            fields[k] = payload[k]
    if name in _DURATIONS or name in _INCIDENTS:
        for k in ("phase", "step", "stage", "failure_stage", "release_step", "error_class"):
            if payload.get(k):
                fields[k] = token(payload[k])
    return fields


def identity():
    version = getattr(sys.modules.get("rem_card.app.version"), "APP_VERSION", None)
    if not version:
        from rem_card.app.version import APP_VERSION
        version = APP_VERSION
    return dict(app_version=version, build_id=token(os.getenv("REMCARD_BUILD_ID") or f"{version}-diag3"),
                diagnostic_schema=3, process_session=_PROCESS,
                python_version=sys.version.split()[0], sqlite_version=sqlite3.sqlite_version)


def stacks(thread_ids):
    frames = sys._current_frames()
    result = {}
    for tid in list(dict.fromkeys(thread_ids))[:8]:
        frame = frames.get(tid)
        stack = []
        while frame is not None and len(stack) < 12:
            stack.append(f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}:{frame.f_code.co_name}")
            frame = frame.f_back
        if stack:
            result[str(tid)] = stack
    return result


def process_sample():
    """Constant-size counters. No heap traversal or references to Qt objects."""
    sample = {}
    try:
        sample["allocated_blocks"] = sys.getallocatedblocks()
        sample["python_threads"] = threading.active_count()
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            # PROCESS_MEMORY_COUNTERS_EX: two DWORDs followed by nine SIZE_Ts.
            offset = 8 // ctypes.sizeof(ctypes.c_size_t)
            counters = (ctypes.c_size_t * (offset + 9))()
            size = ctypes.sizeof(counters)
            process = ctypes.c_void_p(ctypes.windll.kernel32.GetCurrentProcess())
            if ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), size):
                sample["working_set_bytes"] = counters[offset + 1]
                sample["private_bytes"] = counters[offset + 8]
            count = wintypes.DWORD()
            if ctypes.windll.kernel32.GetProcessHandleCount(process, ctypes.byref(count)):
                sample["process_handles"] = count.value
        else:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            sample["peak_rss_bytes"] = rss * (1 if sys.platform == "darwin" else 1024)
    except Exception:
        pass
    return sample


def context(now=None):
    global _LAST_CPU
    now = tick_ns() / 1e9 if now is None else now
    cpu = time.process_time()
    if not _LOCK.acquire(blocking=False):
        return dict(**identity(), **process_sample(), recent=[], recent_truncated=True, history_skipped=True)
    try:
        events = [(round((now-t)*1000), name, state, elapsed) for t, name, state, elapsed in _HISTORY
                  if 0 <= now-t <= 30]
        wall, used = _LAST_CPU
        if now-wall >= 0.1:
            _LAST_CPU = now, cpu
    finally:
        _LOCK.release()
    result = dict(**identity(), recent=events[-32:], recent_truncated=len(events) > 32 or
                  (len(events) == _HISTORY.maxlen), cpu_window_ms=round((now-wall)*1000, 1),
                  process_cpu_ms=round((cpu-used)*1000, 1))
    result.update(process_sample())
    waits = sys.modules.get("rem_card.app.db_wait_diagnostics")
    if waits is not None:
        skipped = object()
        snapshot = waits.active_summary(unavailable=skipped)
        result["active_db_skipped"] = snapshot is skipped
        result["active_db"] = [] if snapshot is skipped else snapshot
    return result


def count(key, amount=1):
    with _LOCK:
        _COUNTS[key] += amount


def _roll_day(day):
    global _DAY
    if day > _DAY:
        if _DAY and _COUNTS:
            _PREVIOUS.append(dict(day=_DAY, counters=dict(_COUNTS)))
            _COUNTS.clear()
        _DAY = day


def health(stamp, *, force=False):
    """Cumulative per process/day. Last snapshot wins, even after a short session."""
    global _LAST_REPORT, _LAST_FINAL
    day = stamp[:10]
    now = time.monotonic()
    with _LOCK:
        _roll_day(day)
        if _PREVIOUS:
            report = _PREVIOUS.popleft()
        else:
            if not _COUNTS or (not force and now - _LAST_REPORT < 3600):
                return None
            key = (day, _COUNTS["observations"], _COUNTS["dropped"], _COUNTS["db_wait_events"])
            if force and _LAST_FINAL == key:
                return None
            if force:
                _LAST_FINAL = key
            report = dict(day=day, counters=dict(_COUNTS))
            _LAST_REPORT = now
    return dict(metric="diagnostic_health", ts=stamp, host=os.getenv("COMPUTERNAME", ""), pid=os.getpid(),
                **identity(), **report)


_SCHEDULED_BACKUP_DEFERRALS = {
    "startup_grace", "maintenance_cooldown", "write_queue_not_idle", "shared_backoff",
    "clinical_writer_waiting", "reservation_busy", "snapshot_lease_busy", "central_database_lock_busy",
    "stopping", "closed",
}


def _scheduled_backup_deferral(payload):
    if payload["metric"] not in {"daily_central_backup_result", "daily_backup_diagnostic"}:
        return False
    if (payload.get("stop_errors") or payload.get("cleanup_error_class") or payload.get("cleanup_failure_stage")
            or payload.get("failure_error_class") not in (None, "", "DailyBackupDeferred")):
        return False
    if payload.get("failure_stage") and payload.get("failure_error_class") != "DailyBackupDeferred":
        return False
    if payload.get("event") == "worker_failure":
        return payload.get("failure_error_class") == "DailyBackupDeferred"
    # A worker may yield normally but fail during final cleanup. Preserve both outcomes.
    deferred = False
    for prefix in ("", "attempt_", "final_"):
        status = payload.get(prefix + "status")
        if not status:
            continue
        reason = str(payload.get(prefix + "reason") or "")
        if status != "deferred" or not (
            reason in _SCHEDULED_BACKUP_DEFERRALS or reason.startswith("foreground_activity:")
        ):
            return False
        deferred = True
    return deferred


def _validation_rejection(payload, state):
    if (payload.get("outcome_unknown") or payload.get("cleanup_error") or payload.get("attempt_error")
            or payload.get("recovered_error") or payload.get("database_outcome") == "unknown"
            or state in {"unknown", "callback_failed"}):
        return False
    if payload["metric"] == "clinical_write_timeline":
        return state == "failed" and payload.get("validation_rejected") is True
    return (payload["metric"] in {"accepted_write_outcome", "write_queue_diagnostic",
                                  "sqlite_write_transaction_diagnostic"}
            and payload.get("error_class") == "ClinicalValidationError")


def _is_failure(name, payload, state):
    return bool(payload.get("error_class") or payload.get("outcome_unknown")
                  or name.endswith(("_failed", "_timeout"))
                  or payload.get("state") == "budget_exhausted" or payload.get("fsync_errno")
                  or ((state in _ERRORS or payload.get("failure_stage")
                       or payload.get("attempt_status") in ("failure", "deferred"))
                      and not _scheduled_backup_deferral(payload)))


def enrich(payload):
    name = payload["metric"]
    if (name not in _DURATIONS and name not in _INCIDENTS and not name.endswith(("_failed", "_timeout"))
            and not payload.get("error_class")):
        return
    elapsed = next((payload[key] for key in ("elapsed_ms", "total_wait_ms", "held_ms", "total_ms", "duration_ms",
                                             "attempt_elapsed_ms") if payload.get(key) is not None), payload["value"])
    elapsed = round(elapsed, 2) if isinstance(elapsed, (int, float)) else 0
    state = next((token(payload[k]) for k in ("outcome", "result", "status", "event", "phase")
                  if isinstance(payload.get(k), str)), "ok")
    failed = _is_failure(name, payload, state)
    validation = _validation_rejection(payload, state)
    if validation:
        failed = False
        payload["validation_rejected"] = True
    threshold = 250 if name in {"card_view_ms", "event_loop_pause_ms"} else 500
    if name.startswith(("local_replica_", "replica_")):
        threshold = 1000
    slow = elapsed >= threshold
    now = tick_ns() / 1e9
    incident = (failed or slow or name in _INCIDENTS or bool(payload.get("full_reason"))
                or bool(payload.get("recovered_error")))
    if incident:
        evidence = context(now)
        evidence.update(incident_id=uuid.uuid4().hex, thread_id=threading.get_ident(),
                        role=token(payload.get("role") or os.getenv("REMCARD_UI_ROLE", "unknown")),
                        ended_at=payload["ts"], failed=failed, slow=slow)
        if elapsed > 0 and (name.endswith("_ms") or "elapsed_ms" in payload or "phases" in payload):
            evidence["started_at_estimate"] = (datetime.fromisoformat(payload["ts"])
                                               - timedelta(milliseconds=elapsed)).isoformat(timespec="milliseconds")
        payload["incident"] = evidence
    if not _LOCK.acquire(blocking=False):
        # The event itself still goes to the writer. Skip only the shared summary.
        payload["history_update_skipped"] = True
        return
    try:
        _roll_day(payload["ts"][:10])
        _HISTORY.append((now, name if name in _DURATIONS or name in _INCIDENTS else "error",
                         state if state in _STATES else "other", elapsed))
        _COUNTS["observations"] += 1
        if validation and name == "accepted_write_outcome":
            _COUNTS["validation_rejections"] += 1
        if failed:
            _COUNTS["errors"] += 1
        if slow:
            _COUNTS["slow"] += 1
        if incident:
            _COUNTS["incidents"] += 1
        if name == "accepted_write_outcome" and state == "pending":
            _COUNTS["accepted_writes"] += 1
        if name == "local_replica_sync_duration_ms":
            _COUNTS["replica_syncs"] += 1
    finally:
        _LOCK.release()


def tick_ns():
    try:
        return time.perf_counter_ns()
    except Exception:
        return 0


def clock_seconds():
    return tick_ns() / 1e9


def measured(metric, step, *, role=None):
    """Measure existing work without taking another filesystem sample."""
    def decorate(function):
        @wraps(function)
        def wrapper(*args, **kwargs):
            return timed_call(metric, step, function, args, kwargs, role)
        return wrapper
    return decorate


def timed_call(metric, step, function, args=(), kwargs=None, role=None):
    started = tick_ns()
    error = result = None
    access = {} if metric in {"network_path_ms", "session_release_ms"} else None
    reset = _ACCESS.set(access) if access is not None else None
    try:
        result = function(*args, **(kwargs or {}))
        return result
    except BaseException as exc:
        error = exc
        raise
    finally:
        try:
            if reset is not None:
                _ACCESS.reset(reset)
                if error is None and "error" in access:
                    error = access["error"]
                    step = access["step"]
            elapsed = round((tick_ns()-started)/1e6, 3)
            failed = error is not None or (metric == "network_path_ms" and
                     ((result is False and step == "root_directory") or isinstance(result, dict) and result.get("state") == "unknown"))
            if failed or metric == "session_release_ms" or elapsed >= (250 if metric == "card_view_ms" else 500):
                from rem_card.app.local_metrics import record_metric
                record_metric(metric, elapsed, step=step, role=role or os.getenv("REMCARD_UI_ROLE", "unknown"),
                              outcome="error" if failed else "ok", error_class=type(error).__name__ if error else "",
                              winerror=getattr(error, "winerror", None), errno=getattr(error, "errno", None),
                              release_step=getattr(error, "release_step", None),
                              **(access or {}).get("phases", {}))
        except Exception:
            pass


def access_error(step, error):
    """Preserve native codes for failures translated to an unavailable state by the caller."""
    access = _ACCESS.get()
    if access is not None:
        access.update(step=step, error=error)


def access_details(**fields):
    """Attach diagnostic-only metadata without affecting release of the lock."""
    try:
        access = _ACCESS.get()
        if access is not None:
            access.setdefault("phases", {}).update(fields)
    except Exception:
        pass


def access_phase(step, started):
    """Attach guard timing to the outer access event after the lock is released."""
    try:
        access_details(**{step: round((tick_ns() - started) / 1e6, 3)})
    except Exception:
        pass  # Timing must never interrupt the descriptor close or gate release.
