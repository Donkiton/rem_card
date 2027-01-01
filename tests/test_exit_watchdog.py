from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

from rem_card.app.exit_watchdog import ExitWatchdog


def test_arm_is_idempotent_and_repeated_arm_does_not_extend_deadline():
    published = []
    instance = SimpleNamespace(publish=published.append, cancel=lambda: None)
    watchdog = ExitWatchdog(timeout_sec=30, instance=instance)
    watchdog.arm("first")
    first_session = watchdog._session
    assert first_session is not None
    first_deadline = first_session.deadline_monotonic

    watchdog.arm("second")

    assert watchdog._session is first_session
    assert watchdog._session.deadline_monotonic == first_deadline
    assert watchdog._session.stage == "first"
    assert published == [first_session.started_monotonic]
    watchdog.disarm()


def test_disarm_clears_the_marker_and_rearm_ignores_stale_timer(monkeypatch):
    cancelled, reports = [], []
    instance = SimpleNamespace(publish=lambda _: None, cancel=lambda: cancelled.append(True))
    watchdog = ExitWatchdog(timeout_sec=30, instance=instance)
    monkeypatch.setattr(watchdog, "_save_diagnostic_bounded", reports.append)
    watchdog.arm()
    stale_session = watchdog._session
    watchdog.disarm()
    assert not watchdog.armed
    assert cancelled == [True]

    watchdog.arm("rearmed")
    watchdog._record_delay(stale_session)
    assert reports == []
    assert watchdog.armed
    watchdog.disarm()


def test_slow_shutdown_writes_diagnostic_and_does_not_end_the_session(tmp_path, monkeypatch):
    written = threading.Event()
    watchdog = ExitWatchdog(timeout_sec=0.05, diagnostic_dir=tmp_path)
    original = watchdog._write_diagnostic

    def write(payload):
        original(payload)
        written.set()

    monkeypatch.setattr(watchdog, "_write_diagnostic", write)
    watchdog.arm("shutdown")
    watchdog.set_stage("closing-workers")

    assert written.wait(1.0)
    reports = list(tmp_path.glob("exit_watchdog_*.json"))
    assert len(reports) == 1
    payload = json.loads(reports[0].read_text(encoding="utf-8"))
    assert payload["reason"] == "slow_shutdown"
    assert payload["pid"] == os.getpid()
    assert payload["stage"] == "closing-workers"
    assert payload["timing"]["elapsed_sec"] >= 0.05
    assert watchdog.armed
    watchdog.disarm()


def test_watchdog_retries_publication_with_the_original_start_time(monkeypatch):
    from rem_card.app import exit_watchdog

    monkeypatch.setattr(exit_watchdog, "_PUBLISH_RETRY_SEC", 0.01)
    published = threading.Event()
    starts = []

    def publish(start):
        starts.append(start)
        if len(starts) < 3:
            return False
        published.set()
        return True

    instance = SimpleNamespace(publish=publish, cancel=lambda: None)
    watchdog = ExitWatchdog(instance=instance)
    watchdog.arm()
    try:
        assert published.wait(1)
        assert starts == [watchdog._session.started_monotonic] * 3
    finally:
        watchdog.disarm()


def test_session_end_notification_is_observation_only(monkeypatch):
    from rem_card.app import exit_watchdog

    stages = []
    monkeypatch.setattr(exit_watchdog, "record_exit_stage", stages.append)
    exit_watchdog.record_session_end_request(object())
    exit_watchdog.record_quit_signal()
    assert stages == ["windows_session_end_requested", "about_to_quit"]
