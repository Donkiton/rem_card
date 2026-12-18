import getpass
import json
import os
import queue
import socket
import threading
import time
from datetime import date, datetime
from typing import Any, Optional

from rem_card.app.runtime_paths import get_writable_runtime_logs_dir
from rem_card.app.runtime_log_storage import LogSegmentWriter, append_log_lines, storage_enabled
from rem_card.app.runtime_log_retention import request_log_cleanup
from rem_card.app.version import APP_VERSION


_MIRROR_BATCH_LIMIT = 128
_MIRROR_BATCH_SECONDS = 0.025
_AUDIT_MIRROR_QUEUE: queue.Queue[tuple[str, date, str] | threading.Event] = queue.Queue(maxsize=1000)
_AUDIT_MIRROR_THREAD: threading.Thread | None = None
_AUDIT_MIRROR_LOCK = threading.Lock()


def _append_jsonl(directory: str, lines: list[str], *, local: bool = False, mirror_date: date | None = None) -> bool:
    try:
        if mirror_date is not None and storage_enabled():
            # One immutable publication per burst, independent of UI shutdown.
            # No cached writer, PID-based cleanup or local retention on SMB.
            month = os.path.join(directory, "audit", mirror_date.strftime("%Y"), mirror_date.strftime("%m"))
            writer = LogSegmentWriter(month, "audit", "jsonl", managed=False)
            try:
                writer.write(lines, event_day=mirror_date)
            finally:
                writer.close()
        else:
            append_log_lines(directory, "audit", lines, extension="jsonl", managed=local)
        return True
    except Exception:
        return False


def _audit_mirror_worker() -> None:
    while True:
        item = _AUDIT_MIRROR_QUEUE.get()
        deadline = time.monotonic() + _MIRROR_BATCH_SECONDS
        batches: dict[tuple[str, date], list[str]] = {}
        count = 0
        barrier = None
        try:
            while True:
                count += 1
                if isinstance(item, threading.Event):
                    barrier = item
                    break
                directory, day, line = item
                batches.setdefault((directory, day), []).append(line)
                remaining = deadline - time.monotonic()
                if count >= _MIRROR_BATCH_LIMIT or remaining <= 0:
                    break
                try:
                    item = _AUDIT_MIRROR_QUEUE.get(timeout=remaining)
                except queue.Empty:
                    break
            for (directory, day), lines in batches.items():
                _append_jsonl(directory, lines, mirror_date=day)
        finally:
            for _ in range(count):
                _AUDIT_MIRROR_QUEUE.task_done()
            if barrier is not None:
                barrier.set()


def _ensure_audit_mirror_worker() -> None:
    global _AUDIT_MIRROR_THREAD
    with _AUDIT_MIRROR_LOCK:
        if _AUDIT_MIRROR_THREAD is not None and _AUDIT_MIRROR_THREAD.is_alive():
            return
        _AUDIT_MIRROR_THREAD = threading.Thread(
            target=_audit_mirror_worker,
            name="RemCardAuditMirror",
            daemon=True,
        )
        _AUDIT_MIRROR_THREAD.start()


def _enqueue_audit_mirror(directory: str, day: date, line: str) -> bool:
    _ensure_audit_mirror_worker()
    try:
        _AUDIT_MIRROR_QUEUE.put_nowait((directory, day, line))
        return True
    except queue.Full:
        return False


def flush_audit_mirror(timeout_sec: float = 1.0) -> bool:
    """Wait only for preceding attempts in tests, never on the normal exit path."""
    if not _AUDIT_MIRROR_QUEUE.unfinished_tasks:
        return True
    barrier = threading.Event()
    try:
        _AUDIT_MIRROR_QUEUE.put_nowait(barrier)
    except queue.Full:
        return False
    return barrier.wait(max(0.0, float(timeout_sec)))


def write_audit_event(
    event: str,
    *,
    baza_dir: Optional[str] = None,
    role: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
):
    now = datetime.now().astimezone()
    payload: dict[str, Any] = {
        "ts": now.isoformat(timespec="milliseconds"),
        "event": str(event),
        "host": socket.gethostname(),
        "windows_user": getpass.getuser(),
        "pid": os.getpid(),
        "role": role,
        "app_version": APP_VERSION,
    }
    if details:
        payload.update(details)

    try:
        line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
    except Exception:
        return
    try:
        local_dir = get_writable_runtime_logs_dir()
        if not _append_jsonl(local_dir, [line], local=True):
            _append_jsonl(local_dir, [line])
        request_log_cleanup(local_dir)
    except Exception:
        pass
    if baza_dir:
        _enqueue_audit_mirror(os.path.join(baza_dir, "logs"), now.date(), line)

