from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


PROJECT_DIR = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = PROJECT_DIR.parent
if str(PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_PARENT))

from rem_card.app.network_maintenance import (  # noqa: E402
    NETWORK_MAINTENANCE_LOCK_FILE,
    find_active_network_sessions,
)
from rem_card.app import network_log_scheduler as scheduler  # noqa: E402


class NetworkMaintenanceTest(unittest.TestCase):
    @staticmethod
    def _write_lock(directory: str, name: str, payload: dict) -> str:
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return path

    def test_fresh_mtime_is_used_as_role_lock_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_lock(
                tmp,
                "doctor.lock",
                {
                    "timestamp": time.time() - 3600,
                    "role": "doctor",
                    "pid": 111,
                    "host": "remote-pc",
                },
            )
            os.utime(path, None)

            active = find_active_network_sessions(tmp, stale_sec=75)

            self.assertEqual([item.role for item in active], ["doctor"])

    def test_current_process_stale_and_maintenance_locks_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_lock(
                tmp,
                "nurse.lock",
                {
                    "timestamp": time.time(),
                    "role": "nurse",
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                },
            )
            stale_path = self._write_lock(
                tmp,
                "doctor.lock",
                {
                    "timestamp": time.time() - 3600,
                    "role": "doctor",
                    "pid": 222,
                    "host": "remote-pc",
                },
            )
            old = time.time() - 3600
            os.utime(stale_path, (old, old))
            self._write_lock(
                tmp,
                NETWORK_MAINTENANCE_LOCK_FILE,
                {"timestamp": time.time(), "pid": 333, "host": "remote-pc"},
            )

            self.assertEqual(find_active_network_sessions(tmp, stale_sec=75), [])


class NetworkLogSchedulerTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 31, 23, 59, 45)
        fake_time = patch.object(scheduler, "datetime")
        fake_time.start().now.side_effect = lambda: self.now
        self.addCleanup(fake_time.stop)
        service = patch("rem_card.services.storage_maintenance.StorageMaintenanceService")
        self.service = service.start()
        self.addCleanup(service.stop)
        self.context = SimpleNamespace(mode="network", baza_dir="synthetic-root")
        self.midnight = datetime(2027, 1, 1, 0, 0, 15)

    def test_calendar_boundary_one_worker_and_nonblocking_cancellation(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def held_pass(*, now, cancelled):
            calls.append((now, cancelled, threading.current_thread().daemon))
            started.set()
            release.wait(3)

        self.service.return_value.run_daily.side_effect = held_pass
        schedule = scheduler.NetworkLogScheduler("doctor", self.context)
        self.now = self.midnight
        try:
            schedule.on_access(True)
            self.assertTrue(started.wait(1))
            self.service.assert_called_once_with("synthetic-root")
            self.assertEqual(calls[0][0], self.midnight)
            self.assertTrue(calls[0][2])
            self.assertFalse(calls[0][1]())
            schedule.on_access(True)
            schedule.on_access(False)
            self.assertTrue(calls[0][1]())
            self.assertTrue(schedule._worker.is_alive())
        finally:
            release.set()
            if schedule._worker is not None:
                schedule._worker.join(1)
        schedule.on_access(True)
        self.service.return_value.run_daily.assert_called_once()

    def test_no_catch_up_after_sleep_closed_role_or_late_entry(self):
        for wake in [datetime(2027, 1, 1, 0, 1), datetime(2027, 1, 1, 8), datetime(2027, 1, 2)]:
            self.now = datetime(2026, 12, 31, 23, 59, 59)
            schedule = scheduler.NetworkLogScheduler("doctor", self.context)
            self.now = wake
            schedule.on_access(True)
            self.assertIsNone(schedule._worker)
        self.now = self.midnight
        schedule = scheduler.NetworkLogScheduler("doctor", self.context)
        schedule.on_access(True)
        self.assertIsNone(schedule._worker)
        self.now = datetime(2027, 1, 1, 23, 59, 59)
        schedule.on_access(True)
        schedule.stop()
        self.now = datetime(2027, 1, 2)
        schedule.on_access(True)
        self.assertIsNone(schedule._worker)
        self.service.assert_not_called()

    def test_only_active_network_doctor_with_access(self):
        schedules = [
            scheduler.NetworkLogScheduler(role, self.context)
            for role in ("nurse", "operblock_planned", "operblock_emergency", "settings")
        ] + [
            scheduler.NetworkLogScheduler("doctor", SimpleNamespace(mode=mode, baza_dir="root"))
            for mode in ("emergency", "snapshot", "opblock_offline")
        ] + [scheduler.NetworkLogScheduler("doctor", None)]
        unavailable = scheduler.NetworkLogScheduler("doctor", self.context)
        self.now = self.midnight
        unavailable.on_access(False)
        for schedule in [*schedules, unavailable]:
            schedule.on_access(True)
            self.assertIsNone(schedule._worker)
        self.service.assert_not_called()

    def test_worker_checks_clock_and_stop_again_before_network_access(self):
        day = self.midnight.date()
        stop = threading.Event()
        self.now = datetime(2027, 1, 1, 0, 1)
        scheduler._run("root", day, stop)
        self.now = self.midnight
        stop.set()
        scheduler._run("root", day, stop)
        self.service.assert_not_called()


if __name__ == "__main__":
    unittest.main()
