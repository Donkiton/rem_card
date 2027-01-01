from __future__ import annotations

import ctypes
import faulthandler
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from rem_card.app.runtime_paths import (
    CRASH_REPORT_RETENTION_DAYS,
    get_legacy_crash_spool_dir,
    get_writable_runtime_logs_dir,
    is_compiled,
)


SCHEMA_VERSION = 1
EVENT_TYPES = {
    "unhandled_python_exception",
    "unhandled_thread_exception",
    "native_crash",
    "ui_hang",
    "previous_session_unclean",
    "database_corruption",
    "database_unavailable_startup",
    "database_unavailable_runtime",
    "local_replica_stale",
}
CRASH_SUBDIR_PARTS = ("logs", "diagnostics", "crashes")
SHARED_DIR_NAMES = ("incoming", "processed", "summaries", "quarantine")
MAX_NATIVE_TRACE_CHARS = 16_000
MAX_NATIVE_TRACE_LINES = 80
DATABASE_DEDUP_SECONDS = 30 * 60

_STATE_LOCK = threading.RLock()
_FAULT_FILE = None
_CURRENT_SESSION_ID = ""
_CURRENT_MARKER_PATH: Path | None = None
_CURRENT_NATIVE_PATH: Path | None = None
_CURRENT_ROLE = ""
_DATABASE_LAST_REPORTED: dict[str, float] = {}
_UI_HANG_LAST_DUMP_MONO = 0.0
_UI_HANG_STARTED_MONO = 0.0
_UI_HANG_TOTAL_CAPTURED = 0
_UI_HANG_SIGNATURES: dict[str, dict[str, int]] = {}

UI_HANG_INCIDENT_RESET_SEC = 120.0
UI_HANG_MAX_DUMPS = 5
UI_HANG_MAX_DUMPS_PER_SIGNATURE = 2
UI_HANG_MAX_NATIVE_BYTES = 2 * 1024 * 1024
THREAD_DUMP_CAPTURED = "captured"
THREAD_DUMP_SUPPRESSED = "suppressed"
THREAD_DUMP_UNAVAILABLE = "unavailable"

_WINDOWS_PATH_RE = re.compile(r"(?i)(?:[a-z]:\\|\\\\)[^\r\n\t\"<>|]+")
_UNIX_PATH_RE = re.compile(r"(?<![\w.])/(?:[^\s/:]+/)+[^\s:]+")


def _now_iso() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def get_local_crash_spool_dir() -> Path:
    override = str(os.environ.get("REMCARD_CRASH_OUTBOX_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(get_writable_runtime_logs_dir()).joinpath("crashes").resolve()


def get_shared_crash_root(data_root: str | os.PathLike[str] | None = None) -> Path:
    if data_root is None:
        from rem_card.app.runtime_paths import resolve_baza_dir

        data_root = resolve_baza_dir()
    return Path(data_root).expanduser().resolve().joinpath(*CRASH_SUBDIR_PARTS)


def ensure_shared_crash_directories(data_root: str | os.PathLike[str] | None = None) -> dict[str, Path]:
    root = get_shared_crash_root(data_root)
    result = {"root": root}
    for name in SHARED_DIR_NAMES:
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        result[name] = path
    return result


def _replace_with_retry(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    last_error: OSError | None = None
    for attempt in range(8):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            last_error = exc
            if attempt >= 7:
                break
            time.sleep(0.02 * (attempt + 1))
    if last_error is not None:
        raise last_error


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except Exception:
            pass


def _atomic_copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with source.open("rb") as source_fh, os.fdopen(fd, "wb") as target_fh:
            while True:
                chunk = source_fh.read(1024 * 1024)
                if not chunk:
                    break
                target_fh.write(chunk)
            target_fh.flush()
            os.fsync(target_fh.fileno())
        _replace_with_retry(tmp_name, target)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except Exception:
            pass


def _sanitize_text(value: Any, *, max_chars: int = 2000) -> str:
    text = str(value or "").replace("\x00", "")
    text = _WINDOWS_PATH_RE.sub("<path>", text)
    text = _UNIX_PATH_RE.sub("<path>", text)
    return text[:max_chars]


def _normalize_source_path(filename: str) -> str:
    normalized = str(filename or "").replace("\\", "/")
    lowered = normalized.lower()
    for marker in ("/app/", "/services/", "/ui/", "/data/", "/scripts/"):
        index = lowered.rfind(marker)
        if index >= 0:
            return normalized[index + 1 :]
    return os.path.basename(normalized) or "unknown"


def _traceback_frames(tb) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for frame in traceback.extract_tb(tb)[-40:] if tb is not None else ():
        frames.append(
            {
                "file": _normalize_source_path(frame.filename),
                "function": _sanitize_text(frame.name, max_chars=160),
                "line": int(frame.lineno or 0),
            }
        )
    return frames


_FATAL_HEADER = re.compile(r"^(Windows fatal exception|Fatal Python error):[^\r\n]*", re.MULTILINE)


def _safe_fatal_header(match: re.Match) -> str:
    # Never promote arbitrary exception messages into a shared report.
    kind = match.group(1)
    reason = match.group(0).partition(":")[2].strip().lower()
    if reason in {"access violation", "stack overflow", "illegal instruction", "integer divide by zero",
                  "segmentation fault", "aborted", "bus error", "floating point exception"}:
        return f"{kind}: {reason}"
    if re.fullmatch(r"code 0x[0-9a-f]{1,8}", reason):
        return f"{kind}: {reason}"
    return kind


def _native_trace_payload(content: str) -> list[str]:
    lines = []
    for raw_line in _FATAL_HEADER.sub(_safe_fatal_header, content).splitlines()[-MAX_NATIVE_TRACE_LINES:]:
        line = _sanitize_text(raw_line, max_chars=1000).strip()
        if line:
            lines.append(line)
    while lines and sum(len(line) for line in lines) > MAX_NATIVE_TRACE_CHARS:
        lines.pop(0)
    return lines


def _native_trace_event_type(content: str) -> str:
    # A fatal exception can follow a watchdog dump in the same session file.
    if "=== REMCARD_THREAD_DUMP" in content and not _FATAL_HEADER.search(content):
        return "ui_hang"
    return "native_crash"


def _capture_native_trace(content, path, *, role, session_id, subject=None):
    event = _native_trace_event_type(content)
    fatal = _FATAL_HEADER.search(content) if event == "native_crash" else None
    details = _native_trace_details(content)
    if subject is not None:
        details["previous_session_unclean"] = True
    if event == "native_crash":
        # The file can include several dumps. mtime is not the time of the first fault.
        try:
            details["native_trace_last_write_at"] = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
        except (OSError, ValueError, OverflowError):
            pass
    return capture_crash_event(event, role=role, session_id=session_id, subject=subject, details=details,
                               exception_type=re.sub(r"[: ]+", "_", _safe_fatal_header(fatal)) if fatal else "")


def _iso_timestamp(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[+-]\d{2}:\d{2}|Z)", value,
    ):
        return ""
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return ""
    return value


def _native_trace_details(content: str) -> dict[str, Any]:
    details: dict[str, Any] = {"native_trace": _native_trace_payload(content)}
    first_dump = re.search(r"^=== REMCARD_THREAD_DUMP reason=[^\r\n]* ts=(\S+) ===$", content, re.MULTILINE)
    if first_dump is not None:
        details["first_dump_at"] = _iso_timestamp(first_dump.group(1))
        resumed_marker = re.compile(r"^=== REMCARD_THREAD_DUMP_RESUMED ts=(\S+) ===$", re.MULTILINE)
        resumed = resumed_marker.search(content, first_dump.end())
        if resumed is not None:
            details["ui_resumed_at"] = _iso_timestamp(resumed.group(1))
    return details


def _fingerprint(event_type: str, exception_type: str, frames: list[dict[str, Any]], details: dict[str, Any]) -> str:
    stable_details = {
        key: details.get(key)
        for key in ("failure_kind", "phase", "check_result")
        if details.get(key) not in (None, "")
    }
    raw = json.dumps(
        {
            "event_type": event_type,
            "exception_type": exception_type,
            "frames": frames,
            "details": stable_details,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _runtime_metadata(role: str | None = None) -> tuple[str, str]:
    effective_role = str(role or "").strip()
    version = ""
    try:
        from rem_card.app.version import APP_VERSION

        version = str(APP_VERSION or "")
    except Exception:
        pass
    if not effective_role:
        try:
            from rem_card.app.runtime_paths import get_log_file_prefix

            effective_role = get_log_file_prefix()
        except Exception:
            effective_role = "unknown"
    return version, effective_role or "unknown"


def _allowed_details(details: dict[str, Any] | None) -> dict[str, Any]:
    source = details if isinstance(details, dict) else {}
    result: dict[str, Any] = {}
    for key in (
        "failure_kind",
        "phase",
        "check_result",
        "thread_name",
        "previous_session_unclean",
        "database_key",
        "client_id",
        "actual_copy_installed_at",
        "last_unchanged_verified_at",
        "confirmed_age_sec",
        "never_confirmed",
        "local_copy_valid",
        "error_class",
        "error",
    ):
        value = source.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, bool):
            result[key] = value
        else:
            result[key] = _sanitize_text(value, max_chars=500)
    for key in ("sqlite_errorcode", "winerror", "errno"):
        value = source.get(key)
        if type(value) is int and -(2 ** 31) <= value < 2 ** 32:
            result[key] = value
    for key, pattern in (
        ("sqlite_errorname", r"SQLITE_[A-Z0-9_]{1,64}"),
        ("failure_phase", r"[a-z_]{1,64}"),
        ("failure_source", r"[a-z_]{1,64}"),
        ("diagnostic_operation_id", r"[0-9a-f]{32}"),
        ("diagnostic_session_id", r"[0-9a-f]{32}"),
    ):
        value = source.get(key)
        if isinstance(value, str) and re.fullmatch(pattern, value):
            result[key] = value
    for key in ("first_dump_at", "ui_resumed_at", "native_trace_last_write_at"):
        value = _iso_timestamp(source.get(key))
        if value:
            result[key] = value
    native_trace = source.get("native_trace")
    if isinstance(native_trace, list):
        result["native_trace"] = [_sanitize_text(line, max_chars=1000) for line in native_trace[:MAX_NATIVE_TRACE_LINES]]
    return result


def capture_crash_event(
    event_type: str,
    *,
    role: str | None = None,
    exception_type: str = "",
    frames: list[dict[str, Any]] | None = None,
    details: dict[str, Any] | None = None,
    session_id: str | None = None,
    subject: dict[str, Any] | None = None,
) -> Path | None:
    if event_type not in EVENT_TYPES:
        return None
    try:
        report_id = uuid.uuid4().hex
        clean_frames = list(frames or [])[-40:]
        clean_details = _allowed_details(details)
        subject_metadata = subject if isinstance(subject, dict) else {}
        default_role = role if role is not None else (_CURRENT_ROLE or None)
        app_version, effective_role = _runtime_metadata(default_role)
        if "app_version" in subject_metadata:
            app_version = _sanitize_text(subject_metadata.get("app_version"), max_chars=100) or "unknown"
        try:
            subject_pid = int(subject_metadata["pid"]) if "pid" in subject_metadata else os.getpid()
        except (TypeError, ValueError):
            subject_pid = 0
        subject_host = (
            _sanitize_text(subject_metadata.get("host"), max_chars=255) or "unknown"
            if "host" in subject_metadata
            else socket.gethostname()
        )
        reported_at = _now_iso()
        first_dump_at = clean_details.get("first_dump_at") if event_type == "ui_hang" else None
        timestamp_source = "detected_on_next_start" if subject is not None else "captured"
        if first_dump_at:
            timestamp_source = "first_watchdog_dump"
        payload = {
            "schema_version": SCHEMA_VERSION,
            "id": report_id,
            "event_type": event_type,
            "occurred_at": first_dump_at or reported_at,
            "reported_at": reported_at,
            "timestamp_source": timestamp_source,
            "reporter_pid": os.getpid(),
            "app_version": app_version,
            "role": effective_role,
            "host": subject_host,
            "pid": subject_pid,
            "session_id": str(session_id or _CURRENT_SESSION_ID or ""),
            "exception_type": _sanitize_text(exception_type, max_chars=200),
            "frames": clean_frames,
            "details": clean_details,
        }
        if subject is not None:
            payload["subject_session_started_at"] = _sanitize_text(subject_metadata.get("started_at"), max_chars=100)
        payload["fingerprint"] = _fingerprint(
            event_type,
            str(payload["exception_type"]),
            clean_frames,
            clean_details,
        )
        target = get_local_crash_spool_dir() / "outbox" / f"{payload['occurred_at'][:10]}_{report_id}.json"
        _atomic_write_json(target, payload)
        return target
    except Exception:
        return None


def capture_exception(
    event_type: str,
    exc_type,
    exc_value,
    exc_traceback,
    *,
    role: str | None = None,
    thread_name: str = "",
) -> Path | None:
    del exc_value  # Exception messages can contain patient or SQL data.
    return capture_crash_event(
        event_type,
        role=role,
        exception_type=getattr(exc_type, "__name__", str(exc_type or "Unknown")),
        frames=_traceback_frames(exc_traceback),
        details={"thread_name": thread_name},
    )


def capture_database_failure(
    failure_kind: str,
    *,
    role: str | None = None,
    phase: str = "",
    check_result: str = "",
    diagnostic_details: dict[str, Any] | None = None,
) -> Path | None:
    event_type = "database_corruption" if failure_kind == "corruption" else (
        "database_unavailable_runtime" if phase == "runtime" else "database_unavailable_startup"
    )
    details = {
        "failure_kind": failure_kind,
        "phase": phase,
        "check_result": check_result,
    }
    diagnostics = diagnostic_details or {}
    details.update({
        key: diagnostics[key]
        for key in ("sqlite_errorcode", "sqlite_errorname", "winerror", "errno", "failure_phase",
                    "failure_source", "diagnostic_operation_id", "diagnostic_session_id")
        if key in diagnostics
    })
    error_class = diagnostics.get("error_class")
    if isinstance(error_class, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", error_class):
        details["error_class"] = error_class
    fingerprint = _fingerprint(event_type, "", [], _allowed_details(details))
    now = time.monotonic()
    with _STATE_LOCK:
        last_reported = _DATABASE_LAST_REPORTED.get(fingerprint)
        if last_reported is not None and now - last_reported < DATABASE_DEDUP_SECONDS:
            return None
        _DATABASE_LAST_REPORTED[fingerprint] = now
    report_path = capture_crash_event(event_type, role=role, details=details)
    if report_path is None:
        with _STATE_LOCK:
            if _DATABASE_LAST_REPORTED.get(fingerprint) == now:
                _DATABASE_LAST_REPORTED.pop(fingerprint, None)
    return report_path


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def migrate_legacy_crash_spool() -> dict[str, int]:
    """Import pending AppData crashes once, retaining every legacy source file."""
    result = {"outbox": 0, "sessions": 0, "native": 0, "failed": 0}
    if (
        not is_compiled()
        or str(os.environ.get("REMCARD_CRASH_OUTBOX_DIR") or "").strip()
    ):
        return result

    legacy = Path(get_legacy_crash_spool_dir()).expanduser().resolve()
    target = get_local_crash_spool_dir()
    if os.path.normcase(str(legacy)) == os.path.normcase(str(target)):
        return result
    marker_path = target / ".appdata-import-v1.json"
    if marker_path.is_file() or not legacy.is_dir():
        return result

    for source in sorted((legacy / "outbox").glob("*.json")):
        destination = target / "outbox" / source.name
        if destination.is_file():
            continue
        try:
            payload = _read_json(source)
            if payload is None:
                continue
            _atomic_write_json(destination, payload)
            result["outbox"] += 1
        except Exception:
            result["failed"] += 1

    for source_marker in sorted((legacy / "sessions").glob("*.json")):
        target_marker = target / "sessions" / source_marker.name
        if target_marker.is_file():
            continue
        try:
            marker = _read_json(source_marker)
            if marker is None:
                continue
            source_native = legacy / "native" / f"{source_marker.stem}.log"
            target_native = target / "native" / f"{source_marker.stem}.log"
            if source_native.is_file():
                _atomic_copy_file(source_native, target_native)
                marker["native_path"] = str(target_native)
                result["native"] += 1
            else:
                marker["native_path"] = ""
            _atomic_write_json(target_marker, marker)
            result["sessions"] += 1
        except Exception:
            result["failed"] += 1

    if result["failed"] == 0:
        _atomic_write_json(
            marker_path,
            {
                "version": 1,
                "imported_at": _now_iso(),
                "legacy_source": str(legacy),
                "source_files_retained": True,
                **result,
            },
        )
    return result


def cleanup_old_local_crash_reports(
    retention_days: int = CRASH_REPORT_RETENTION_DAYS,
) -> int:
    """Remove only delivered local reports; pending and session data are retained."""
    sent_dir = get_local_crash_spool_dir() / "sent"
    if not sent_dir.is_dir():
        return 0
    cutoff_ts = time.time() - (max(1, int(retention_days)) * 86400)
    removed = 0
    for path in sent_dir.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff_ts:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _remove_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def _trusted_marker_native_path(marker_path: Path, marker: dict[str, Any]) -> Path | None:
    """Accept only the native trace paired with this marker inside crash-spool."""
    raw_path = marker.get("native_path")
    if not raw_path:
        return None
    try:
        native_dir = (get_local_crash_spool_dir() / "native").resolve()
        expected = (native_dir / f"{marker_path.stem}.log").resolve()
        candidate = Path(str(raw_path)).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        candidate.relative_to(native_dir)
    except ValueError:
        return None
    if os.path.normcase(str(candidate)) != os.path.normcase(str(expected)):
        return None
    return candidate


def _process_stale_sessions() -> None:
    sessions_dir = get_local_crash_spool_dir() / "sessions"
    if not sessions_dir.is_dir():
        return
    for marker_path in sorted(sessions_dir.glob("*.json")):
        marker = _read_json(marker_path)
        if not marker:
            _remove_file(marker_path)
            continue
        try:
            marker_pid = int(marker.get("pid") or 0)
        except (TypeError, ValueError):
            marker_pid = 0
        if _pid_is_running(marker_pid):
            continue
        native_path = _trusted_marker_native_path(marker_path, marker)
        native_content = ""
        if native_path is not None:
            try:
                native_content = native_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                native_content = ""
        subject = {
            "pid": marker_pid,
            "app_version": marker.get("app_version") or "unknown",
            "host": marker.get("host") or "unknown",
            "started_at": marker.get("started_at") or "",
        }
        if native_content.strip():
            report_path = _capture_native_trace(
                native_content, native_path, role=str(marker.get("role") or "unknown"),
                session_id=str(marker.get("session_id") or ""), subject=subject,
            )
        else:
            report_path = capture_crash_event(
                "previous_session_unclean",
                role=str(marker.get("role") or "unknown"),
                details={"previous_session_unclean": True},
                session_id=str(marker.get("session_id") or ""),
                subject=subject,
            )
        if report_path is not None:
            _remove_file(native_path)
            _remove_file(marker_path)


def current_crash_session_id() -> str:
    return _CURRENT_SESSION_ID


def update_crash_session_role(role: str) -> bool:
    """Atomically bind the active crash marker to the selected UI role."""
    global _CURRENT_ROLE
    effective_role = str(role or "").strip()
    if not effective_role:
        return False
    with _STATE_LOCK:
        marker_path = _CURRENT_MARKER_PATH
        if marker_path is None:
            return False
        marker = _read_json(marker_path)
        if not marker or str(marker.get("session_id") or "") != _CURRENT_SESSION_ID:
            return False
        marker["role"] = effective_role
        marker["role_updated_at"] = _now_iso()
        try:
            _atomic_write_json(marker_path, marker)
        except Exception:
            return False
        _CURRENT_ROLE = effective_role
        return True


def initialize_crash_session(role: str | None = None) -> str:
    global _FAULT_FILE, _CURRENT_MARKER_PATH, _CURRENT_NATIVE_PATH, _CURRENT_SESSION_ID, _CURRENT_ROLE
    with _STATE_LOCK:
        migrate_legacy_crash_spool()
        cleanup_old_local_crash_reports()
        _process_stale_sessions()
        session_id = uuid.uuid4().hex
        spool = get_local_crash_spool_dir()
        marker_path = spool / "sessions" / f"{session_id}.json"
        native_path = spool / "native" / f"{session_id}.log"
        native_path.parent.mkdir(parents=True, exist_ok=True)
        fault_file = open(native_path, "w", encoding="utf-8")
        app_version, effective_role = _runtime_metadata(role)
        _atomic_write_json(
            marker_path,
            {
                "schema_version": 1,
                "session_id": session_id,
                "started_at": _now_iso(),
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "role": effective_role,
                "app_version": app_version,
                "native_path": str(native_path),
            },
        )
        try:
            if is_compiled() and sys.platform == "win32" and sys.version_info[:3] == (3, 11, 0):
                # This Windows build can crash while dumping other threads
                # from the native exception handler invoked by UI Automation.
                faulthandler.disable()
            else:
                faulthandler.enable(file=fault_file)
        except Exception:
            fault_file.close()
            _remove_file(native_path)
            _remove_file(marker_path)
            raise
        _FAULT_FILE = fault_file
        _CURRENT_SESSION_ID = session_id
        _CURRENT_MARKER_PATH = marker_path
        _CURRENT_NATIVE_PATH = native_path
        _CURRENT_ROLE = effective_role
        _reset_ui_hang_state_locked()
        return session_id


def _positive_int_env(name: str, default: int, *, maximum: int) -> int:
    try:
        return min(maximum, max(1, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


def _reset_ui_hang_state_locked() -> None:
    global _UI_HANG_LAST_DUMP_MONO, _UI_HANG_STARTED_MONO, _UI_HANG_TOTAL_CAPTURED
    _UI_HANG_LAST_DUMP_MONO = 0.0
    _UI_HANG_STARTED_MONO = 0.0
    _UI_HANG_TOTAL_CAPTURED = 0
    _UI_HANG_SIGNATURES.clear()


def _ui_hang_stack_signature() -> str:
    frames = []
    try:
        for thread_id, frame in sorted(sys._current_frames().items()):
            stack = traceback.extract_stack(frame, limit=16)
            frames.append((thread_id, tuple((Path(item.filename).name, item.lineno, item.name) for item in stack)))
    except Exception:
        frames = []
    return hashlib.sha256(repr(frames).encode("utf-8", errors="replace")).hexdigest()[:24]


def _write_ui_hang_summary_locked(fault_file, *, status: str, now: float) -> None:
    if _UI_HANG_TOTAL_CAPTURED <= 0 and not _UI_HANG_SIGNATURES:
        return
    payload = {
        "status": status,
        "duration_ms": round(max(0.0, now - _UI_HANG_STARTED_MONO) * 1000.0, 3),
        "attempted": _UI_HANG_TOTAL_CAPTURED + sum(
            item.get("suppressed", 0) for item in _UI_HANG_SIGNATURES.values()
        ),
        "captured": _UI_HANG_TOTAL_CAPTURED,
        "suppressed": sum(item.get("suppressed", 0) for item in _UI_HANG_SIGNATURES.values()),
        "signatures": [
            {"fingerprint": key, **value}
            for key, value in sorted(_UI_HANG_SIGNATURES.items())
        ][:16],
    }
    fault_file.write(
        "\n=== REMCARD_THREAD_DUMP_SUMMARY "
        + json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        + " ===\n"
    )
    fault_file.flush()


def dump_current_thread_stacks(*, reason: str = "ui_hang") -> str:
    """Append every Python thread stack to the current local native log."""
    global _UI_HANG_LAST_DUMP_MONO, _UI_HANG_STARTED_MONO, _UI_HANG_TOTAL_CAPTURED
    dump_at = _now_iso()
    if not _STATE_LOCK.acquire(timeout=0.1):
        return THREAD_DUMP_UNAVAILABLE
    try:
        fault_file = _FAULT_FILE
        if fault_file is None:
            return THREAD_DUMP_UNAVAILABLE
        if os.environ.get("REMCARD_TEXT_LOG_COMPACTION_ENABLED", "1") != "0":
            now = time.monotonic()
            if _UI_HANG_LAST_DUMP_MONO and now - _UI_HANG_LAST_DUMP_MONO >= UI_HANG_INCIDENT_RESET_SEC:
                _write_ui_hang_summary_locked(fault_file, status="quiet", now=now)
                _reset_ui_hang_state_locked()
            if _UI_HANG_STARTED_MONO <= 0:
                _UI_HANG_STARTED_MONO = now
            _UI_HANG_LAST_DUMP_MONO = now
            signature = _ui_hang_stack_signature()
            if signature not in _UI_HANG_SIGNATURES and len(_UI_HANG_SIGNATURES) >= 15:
                signature = "overflow"
            item = _UI_HANG_SIGNATURES.setdefault(signature, {"captured": 0, "suppressed": 0})
            max_dumps = _positive_int_env(
                "REMCARD_UI_HANG_MAX_DUMPS", UI_HANG_MAX_DUMPS, maximum=10,
            )
            max_per_signature = min(
                max_dumps,
                _positive_int_env(
                    "REMCARD_UI_HANG_MAX_DUMPS_PER_SIGNATURE",
                    UI_HANG_MAX_DUMPS_PER_SIGNATURE,
                    maximum=5,
                ),
            )
            max_bytes = _positive_int_env(
                "REMCARD_UI_HANG_MAX_NATIVE_BYTES",
                UI_HANG_MAX_NATIVE_BYTES,
                maximum=8 * 1024 * 1024,
            )
            try:
                current_bytes = int(fault_file.tell())
            except Exception:
                current_bytes = 0
            if (
                _UI_HANG_TOTAL_CAPTURED >= max_dumps
                or item["captured"] >= max_per_signature
                or current_bytes >= max_bytes
            ):
                item["suppressed"] += 1
                suppressed = sum(value["suppressed"] for value in _UI_HANG_SIGNATURES.values())
                if suppressed in {1, 10, 100, 1000} or (suppressed > 1000 and suppressed % 1000 == 0):
                    _write_ui_hang_summary_locked(fault_file, status="active", now=now)
                return THREAD_DUMP_SUPPRESSED
        fault_file.write(
            f"\n=== REMCARD_THREAD_DUMP reason={_sanitize_text(reason or 'ui_hang', max_chars=80)} "
            f"ts={dump_at} ===\n"
        )
        fault_file.flush()
        faulthandler.dump_traceback(file=fault_file, all_threads=True)
        fault_file.flush()
        if os.environ.get("REMCARD_TEXT_LOG_COMPACTION_ENABLED", "1") != "0":
            _UI_HANG_TOTAL_CAPTURED += 1
            item["captured"] += 1
        return THREAD_DUMP_CAPTURED
    finally:
        _STATE_LOCK.release()


def record_ui_hang_resumed(resumed_at: str) -> None:
    """Append the first heartbeat after a captured dump from the watchdog thread."""
    if not _iso_timestamp(resumed_at) or not _STATE_LOCK.acquire(timeout=0.1):
        return
    try:
        if _FAULT_FILE is not None:
            _FAULT_FILE.write(f"\n=== REMCARD_THREAD_DUMP_RESUMED ts={resumed_at} ===\n")
            _FAULT_FILE.flush()
    finally:
        _STATE_LOCK.release()


def finalize_crash_session(exit_code: int | None = None, *, crash_recorded: bool = False) -> None:
    global _FAULT_FILE, _CURRENT_MARKER_PATH, _CURRENT_NATIVE_PATH, _CURRENT_SESSION_ID, _CURRENT_ROLE
    with _STATE_LOCK:
        fault_file = _FAULT_FILE
        marker_path = _CURRENT_MARKER_PATH
        native_path = _CURRENT_NATIVE_PATH
        session_id = _CURRENT_SESSION_ID
        role = _CURRENT_ROLE
        _FAULT_FILE = None
        _CURRENT_MARKER_PATH = None
        _CURRENT_NATIVE_PATH = None
        _CURRENT_SESSION_ID = ""
        _CURRENT_ROLE = ""
        try:
            faulthandler.disable()
        except Exception:
            pass
        try:
            if fault_file is not None:
                if os.environ.get("REMCARD_TEXT_LOG_COMPACTION_ENABLED", "1") != "0":
                    _write_ui_hang_summary_locked(fault_file, status="shutdown", now=time.monotonic())
                    _reset_ui_hang_state_locked()
                fault_file.flush()
                fault_file.close()
        except Exception:
            pass

    native_content = ""
    if native_path is not None:
        try:
            native_content = native_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            native_content = ""
    report_required = False
    report_path = None
    if native_content.strip():
        report_required = True
        report_path = _capture_native_trace(native_content, native_path, role=role, session_id=session_id)
    elif exit_code not in (None, 0) and not crash_recorded:
        report_required = True
        report_path = capture_crash_event(
            "previous_session_unclean",
            role=role,
            details={"previous_session_unclean": True},
            session_id=session_id,
        )
    if not report_required or report_path is not None:
        _remove_file(native_path)
        _remove_file(marker_path)


def flush_local_crash_outbox(data_root: str | os.PathLike[str] | None = None) -> dict[str, int]:
    result = {"delivered": 0, "failed": 0, "remaining": 0}
    spool = get_local_crash_spool_dir()
    cleanup_old_local_crash_reports()
    outbox = spool / "outbox"
    if not outbox.is_dir():
        return result
    try:
        incoming = ensure_shared_crash_directories(data_root)["incoming"]
    except Exception:
        result["remaining"] = len(list(outbox.glob("*.json")))
        result["failed"] = result["remaining"]
        return result

    for source in sorted(outbox.glob("*.json")):
        try:
            payload = json.loads(source.read_bytes().decode("utf-8"))
            report_id = str(payload.get("id") or source.stem)
            payload["sent_at"] = _now_iso()
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            target = incoming / f"{report_id}.json"
            fd, tmp_name = tempfile.mkstemp(prefix=f".{report_id}.", suffix=".tmp", dir=str(incoming))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                _replace_with_retry(tmp_name, target)
            finally:
                try:
                    if os.path.exists(tmp_name):
                        os.remove(tmp_name)
                except Exception:
                    pass
            sent_target = spool / "sent" / source.name
            sent_target.parent.mkdir(parents=True, exist_ok=True)
            _replace_with_retry(source, sent_target)
            result["delivered"] += 1
            try:
                _atomic_write_json(sent_target, payload)
            except Exception:
                pass  # The shared copy already has the delivery timestamp.
        except Exception:
            result["failed"] += 1
    result["remaining"] = len(list(outbox.glob("*.json")))
    return result


def validate_crash_payload(payload: Any) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "payload is not an object"
    if payload.get("schema_version") != SCHEMA_VERSION:
        return False, "unsupported schema_version"
    if str(payload.get("event_type") or "") not in EVENT_TYPES:
        return False, "unsupported event_type"
    if not str(payload.get("id") or ""):
        return False, "missing id"
    if not str(payload.get("fingerprint") or ""):
        return False, "missing fingerprint"
    if not str(payload.get("occurred_at") or ""):
        return False, "missing occurred_at"
    if not isinstance(payload.get("frames"), list) or not isinstance(payload.get("details"), dict):
        return False, "invalid frames or details"
    return True, "ok"
