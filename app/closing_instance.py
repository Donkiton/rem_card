"""Published shutdown state and an observer for the previous Windows instance."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import logging
import os
from pathlib import Path
import time
import uuid

from rem_card.app.unified_access import _ByteLock, try_exclusive_file_lock


MANUAL_CLOSE_DELAY_SEC = 120.0
_LOG = logging.getLogger(__name__)
_WAIT_TIMEOUT = 258
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x100000
_JOB_OBJECT_QUERY = 4
_JOB_OBJECT_TERMINATE = 8
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0800
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", ctypes.c_longlong),
        ("total_kernel_time", ctypes.c_longlong),
        ("period_user_time", ctypes.c_longlong),
        ("period_kernel_time", ctypes.c_longlong),
        ("page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time_limit", ctypes.c_longlong),
        ("job_time_limit", ctypes.c_longlong),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io_counters", ctypes.c_ulonglong * 6),
        ("process_memory_limit", ctypes.c_size_t),
        ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory_used", ctypes.c_size_t),
        ("peak_job_memory_used", ctypes.c_size_t),
    ]


def _process_api():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, boolean = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    filetime = ctypes.POINTER(wintypes.FILETIME)
    signatures = {
        "CreateJobObjectW": (handle, [ctypes.c_void_p, wintypes.LPCWSTR]),
        "OpenJobObjectW": (handle, [dword, boolean, wintypes.LPCWSTR]),
        "GetCurrentProcess": (handle, []),
        "OpenProcess": (handle, [dword, boolean, dword]),
        "GetProcessTimes": (boolean, [handle, filetime, filetime, filetime, filetime]),
        "CreateEventW": (handle, [ctypes.c_void_p, boolean, boolean, wintypes.LPCWSTR]),
        "OpenEventW": (handle, [dword, boolean, wintypes.LPCWSTR]),
        "SetEvent": (boolean, [handle]),
        "ResetEvent": (boolean, [handle]),
        "AssignProcessToJobObject": (boolean, [handle, handle]),
        "IsProcessInJob": (boolean, [handle, handle, ctypes.POINTER(boolean)]),
        "SetInformationJobObject": (boolean, [handle, ctypes.c_int, ctypes.c_void_p, dword]),
        "QueryInformationJobObject": (
            boolean, [handle, ctypes.c_int, ctypes.c_void_p, dword, ctypes.POINTER(dword)],
        ),
        "TerminateJobObject": (boolean, [handle, wintypes.UINT]),
        "WaitForSingleObject": (dword, [handle, dword]),
        "CloseHandle": (boolean, [handle]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(api, name)
        function.restype = result
        function.argtypes = arguments
    return api


def _creation_time(api, process):
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not api.GetProcessTimes(process, ctypes.byref(created), ctypes.byref(exited),
                               ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def _marker_path(directory, namespace):
    name = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:24]
    return Path(directory) / f"closing-instance-{name}.json"


def _read_marker(path, *, require_readable=False):
    try:
        with path.open("rb") as handle:
            content = handle.read(1025)
        if len(content) > 1024:
            return None
        state = json.loads(content)
        if not isinstance(state, dict):
            return None
        pid, created, started, instance, attempt = (
            state.get(key) for key in ("pid", "created", "started", "instance", "attempt")
        )
        if (type(pid) is not int or not 0 < pid < 2**32 or type(created) is not int or created <= 0
                or type(started) not in (int, float)
                or not 0 <= started <= time.monotonic()
                or not isinstance(instance, str) or uuid.UUID(instance).hex != instance
                or not isinstance(attempt, str) or uuid.UUID(attempt).hex != attempt):
            return None
        return state
    except (FileNotFoundError, ValueError):
        return None
    except OSError:
        if require_readable:
            raise
        return None


def _marker_slots(path):
    return path, path.with_suffix(".pending.json")


def _latest_marker(path, *, require_readable=False):
    states = [_read_marker(slot, require_readable=require_readable) for slot in _marker_slots(path)]
    return max((state for state in states if state is not None),
               key=lambda state: state["started"], default=None)


def _job_name(state):
    return f"Local\\RemCard-Process-{state['pid']}-{state['created']}-{state['instance']}"


def _cancel_event_name(state):
    return f"{_job_name(state)}-CancelShutdown"


def _in_job(api, process, job):
    member = wintypes.BOOL()
    if not api.IsProcessInJob(process, job, ctypes.byref(member)):
        return None
    return bool(member.value)


class ClosingInstance:
    """Keep the instance's Windows job independent of Qt and other RemCard sessions."""

    def __init__(self, directory, namespace):
        self.path = _marker_path(directory, namespace)
        self.api = _process_api() if os.name == "nt" else None
        self.job = None
        self.cancel_event = None
        self.state = None
        self.published = None
        if self.api is None:
            return
        instance = uuid.uuid4().hex
        process = self.api.GetCurrentProcess()
        created = _creation_time(self.api, process)
        if created is None:
            _LOG.warning("Could not capture local RemCard process identity")
            return
        self.state = {"pid": os.getpid(), "created": created, "instance": instance}
        # A manual-reset event can invalidate a stale marker even if another
        # program denies write and delete access to both file slots.
        self.cancel_event = self.api.CreateEventW(None, True, True, _cancel_event_name(self.state))
        job = self.api.CreateJobObjectW(None, _job_name(self.state))
        limits = _ExtendedLimits()
        # Only the deliberate restart/updater handoff requests breakaway;
        # SQLite helpers and all other ordinary children stay in this job.
        limits.basic.flags = _JOB_OBJECT_LIMIT_BREAKAWAY_OK | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (job and self.api.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                    ctypes.byref(limits), ctypes.sizeof(limits))
                and self.api.AssignProcessToJobObject(job, process)):
            # Retain this non-inheritable handle for the process lifetime.
            # Windows closes it on exit and reaps any unobserved orphan workers.
            self.job = job
        else:
            if job:
                self.api.CloseHandle(job)
            _LOG.warning("Could not assign local RemCard process to its shutdown job")

    def publish(self, started):
        if self.state is None:
            return True
        state = {**self.state, "started": started, "attempt": uuid.uuid4().hex}
        temporary = self.path.with_name(f"{self.path.name}.{self.state['instance']}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with try_exclusive_file_lock(self.path.with_suffix(".lock")) as acquired:
                if not acquired:
                    return False
                temporary.write_text(json.dumps(state), encoding="utf-8")
                # Another reader can hold a slot without FILE_SHARE_DELETE.
                # Keep the older slot readable until the new one is published.
                for slot in _marker_slots(self.path):
                    try:
                        os.replace(temporary, slot)
                    except PermissionError:
                        continue
                    self.published = state
                    return not self.cancel_event or bool(self.api.ResetEvent(self.cancel_event))
        except OSError:
            _LOG.debug("Could not publish RemCard shutdown state", exc_info=True)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        return False

    def cancel(self):
        if self.published is None:
            return
        lock = _ByteLock(self.path.with_suffix(".lock"), shared=False)
        try:
            if lock.acquire(blocking=True):
                if self.cancel_event:
                    self.api.SetEvent(self.cancel_event)
                for slot in _marker_slots(self.path):
                    state = _read_marker(slot)
                    if state and state["instance"] == self.published["instance"]:
                        # Windows can refuse unlinking a file while a polling
                        # observer reads it. Clearing it also invalidates it.
                        try:
                            slot.write_bytes(b"")
                        except OSError:
                            _LOG.exception("Could not clear RemCard shutdown state")
        except OSError:
            if self.cancel_event:
                self.api.SetEvent(self.cancel_event)
            _LOG.exception("Could not clear RemCard shutdown state")
        finally:
            lock.release()
            self.published = None


class ClosingObservation:
    def __init__(self, api, path, state, process, job, cancel_event):
        self.api = api
        self.path = path
        self.state = state
        self.process = process
        self.job = job
        self.cancel_event = cancel_event

    @classmethod
    def open(cls, directory, namespace):
        if os.name != "nt":
            return None
        path = _marker_path(directory, namespace)
        state = _latest_marker(path)
        if state is None or state["pid"] == os.getpid():
            return None
        api = _process_api()
        process = api.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, state["pid"])
        if process and _creation_time(api, process) != state["created"]:
            api.CloseHandle(process)
            process = None
        # A named job remains available when the root has exited but its workers
        # are alive. The name binds the published root identity and instance.
        job = api.OpenJobObjectW(_JOB_OBJECT_QUERY | _JOB_OBJECT_TERMINATE, False, _job_name(state))
        if job and _in_job(api, api.GetCurrentProcess(), job) is not False:
            api.CloseHandle(job)
            if process:
                api.CloseHandle(process)
            return None
        if (job and process and _in_job(api, process, job) is not True
                and api.WaitForSingleObject(process, 0) == _WAIT_TIMEOUT):
            api.CloseHandle(job)
            job = None
        cancel_event = api.OpenEventW(_SYNCHRONIZE, False, _cancel_event_name(state))
        target = cls(api, path, state, process, job, cancel_event)
        if target.active:
            return target
        target.close()
        return None

    @property
    def active(self):
        if self.cancel_event and self.api.WaitForSingleObject(self.cancel_event, 0) == 0:
            return False
        try:
            if _latest_marker(self.path, require_readable=True) != self.state:
                return False
        except OSError:
            # A scanner may deny access temporarily. Retain the verified
            # handles and keep waiting, but do not allow force in this state.
            pass
        return self._processes_active()

    def _processes_active(self):
        if self.process and self.api.WaitForSingleObject(self.process, 0) == _WAIT_TIMEOUT:
            return True
        if not self.job:
            return False
        accounting = _Accounting()
        queried = self.api.QueryInformationJobObject(
            self.job, _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION, ctypes.byref(accounting),
            ctypes.sizeof(accounting), None,
        )
        return bool(queried and accounting.active_processes)

    @property
    def force_available(self):
        if (not self.job or not self.cancel_event
                or self.api.WaitForSingleObject(self.cancel_event, 0) != _WAIT_TIMEOUT
                or time.monotonic() - self.state["started"] < MANUAL_CLOSE_DELAY_SEC):
            return False
        try:
            still_current = _latest_marker(self.path, require_readable=True) == self.state
        except OSError:
            return False
        return still_current and self._processes_active()

    def force(self):
        # A cancelled updater handoff can make the old window usable again.
        # Its cancellation and our last identity check must be serialized.
        try:
            with try_exclusive_file_lock(self.path.with_suffix(".lock")) as acquired:
                return acquired and self.force_available and bool(self.api.TerminateJobObject(self.job, 2))
        except OSError:
            _LOG.exception("Could not acquire the RemCard shutdown state")
            return False

    def close(self):
        if self.cancel_event:
            self.api.CloseHandle(self.cancel_event)
            self.cancel_event = None
        if self.job:
            self.api.CloseHandle(self.job)
            self.job = None
        if self.process:
            self.api.CloseHandle(self.process)
            self.process = None


def show_closing_dialog(target):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QPushButton
    from rem_card.ui.shared.emergency_dialogs import NonClosableEmergencyDialog

    dialog = NonClosableEmergencyDialog(
        "RemCard ещё закрывается",
        "Это окно закроется после завершения предыдущего экземпляра. "
        "Принудительное закрытие доступно через две минуты после начала выхода.",
    )
    minimize = QPushButton("Свернуть", dialog)
    minimize.setObjectName("DialogOkBtn")
    minimize.clicked.connect(dialog.showMinimized)
    force = QPushButton("Принудительно закрыть", dialog)
    force.setObjectName("DialogOkBtn")
    force.setAutoDefault(False)
    force.setEnabled(False)
    dialog.button_layout.addWidget(minimize)
    dialog.button_layout.addWidget(force)
    dialog.content_layout.addLayout(dialog.button_layout)
    requested = False

    def refresh():
        if not target.active:
            dialog.finish_with_code(0)
            return
        force.setEnabled(not requested and target.force_available)

    def request_force():
        nonlocal requested
        requested = target.force()
        if requested:
            dialog.message_label.setText("Завершаем предыдущий экземпляр RemCard…")
        elif target.active:
            dialog.message_label.setText("Принудительное закрытие не выполнено. Можно повторить попытку.")
        refresh()

    force.clicked.connect(request_force)
    timer = QTimer(dialog)
    timer.timeout.connect(refresh)
    try:
        if target.active:
            force.setEnabled(target.force_available)
            timer.start(200)
            dialog.exec()
    finally:
        timer.stop()
        target.close()
