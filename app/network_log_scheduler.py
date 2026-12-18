"""Use the shell's existing access heartbeat to detect local midnight."""
from __future__ import annotations

import logging
import os
import threading
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rem_card.app.db_runtime_context import DbRuntimeContext


_LOG = logging.getLogger(__name__)


def _lower_worker_priority() -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        # THREAD_MODE_BACKGROUND_BEGIN lowers CPU and I/O scheduling priority
        # for this single-use thread only. It ends when the thread exits.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentThread.restype = wintypes.HANDLE
        kernel.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        kernel.SetThreadPriority.restype = wintypes.BOOL
        if not kernel.SetThreadPriority(kernel.GetCurrentThread(), 0x00010000):
            _LOG.warning("Не удалось понизить приоритет обслуживания журналов: %s", ctypes.get_last_error())


def _run(root: str, day: date, stop: threading.Event) -> None:
    # Keep only values and a cancellation flag, never a reference to the UI,
    # session lease, clinical services or database connections.
    try:
        from rem_card.services.storage_maintenance import StorageMaintenanceService

        now = datetime.now()
        if stop.is_set() or now.date() != day or now.hour or now.minute:
            return
        _lower_worker_priority()
        StorageMaintenanceService(root).run_daily(now=now, cancelled=stop.is_set)
    except Exception:
        _LOG.warning("Не удалось выполнить ночное обслуживание журналов", exc_info=True)


class NetworkLogScheduler:
    """One role session. No new timers, catch-up passes or exit waits."""

    def __init__(self, role: str, context: DbRuntimeContext | None):
        self._root = ""
        self._previous: datetime | None = None
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        if role == "doctor" and context is not None and context.mode == "network" and context.baza_dir:
            self._root = context.baza_dir
            self._previous = datetime.now()

    def stop(self) -> None:
        self._root = ""
        self._stop.set()

    def on_access(self, available: bool) -> None:
        if not self._root:
            return
        if not available:
            self._stop.set()
            self._previous = None
            return
        now = datetime.now()
        previous, self._previous = self._previous, now
        # A normal refresh arrives every 30 s. Ignore a missed midnight
        # (standby, loss of access, stalled network or a clock adjustment).
        if (previous is None or now.hour or now.minute
                or previous.date() >= now.date() or now - previous > timedelta(minutes=1)):
            return
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop = threading.Event()
        self._worker = threading.Thread(
            target=_run, args=(self._root, now.date(), self._stop),
            name="RemCardNetworkLogMaintenance", daemon=True,
        )
        try:
            self._worker.start()
        except RuntimeError:
            _LOG.warning("Не удалось запустить ночное обслуживание журналов", exc_info=True)
