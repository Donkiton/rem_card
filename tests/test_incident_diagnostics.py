from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from collections import Counter, deque
from contextlib import closing
from types import SimpleNamespace

import pytest

from rem_card.app import db_wait_diagnostics as waits, incident_diagnostics as incidents
from rem_card.app import local_metrics, runtime_log_storage, write_operation_diagnostics as writes
from rem_card.app.clinical_timing import ClinicalTiming
from rem_card.app.runtime_log_reader import metric_files, open_log
from rem_card.app.ui_hang_watchdog import UIHeartbeatWatchdog


@pytest.fixture
def logs(tmp_path, monkeypatch):
    local_metrics.shutdown_metrics()
    monkeypatch.setenv("REMCARD_LOCAL_LOGS_DIR", str(tmp_path))
    monkeypatch.setenv("REMCARD_LOCAL_METRICS_SYNC", "1")
    monkeypatch.setenv("REMCARD_LOCAL_METRICS_ENABLED", "1")
    monkeypatch.setenv("REMCARD_LOG_STORAGE_ENABLED", "1")
    monkeypatch.setattr(local_metrics, "get_writable_runtime_logs_dir", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_log_storage, "_request_cleanup", lambda *_: None)
    monkeypatch.setattr(incidents, "_HISTORY", deque(maxlen=192))
    monkeypatch.setattr(incidents, "_COUNTS", Counter())
    monkeypatch.setattr(incidents, "_LAST_FINAL", None)
    monkeypatch.setattr(incidents, "_DAY", "")
    monkeypatch.setattr(incidents, "_PREVIOUS", deque(maxlen=2))
    monkeypatch.setattr(local_metrics, "_METRICS_QUEUE", queue.Queue(maxsize=1))

    def read():
        result = []
        for path in metric_files(tmp_path):
            with open_log(path) as stream:
                result.extend(json.loads(line) for line in stream)
        return result

    yield read
    local_metrics.shutdown_metrics()


def test_scheduled_backup_deferrals_are_not_errors_but_failures_are_preserved(logs):
    for reason in ("startup_grace", "maintenance_cooldown", "write_queue_not_idle",
                   "foreground_activity:orders", "shared_backoff", "clinical_writer_waiting"):
        local_metrics.record_metric("daily_central_backup_result", 1, status="deferred", reason=reason)
    local_metrics.record_metric("daily_backup_diagnostic", 1, event="worker_failure",
                                failure_stage="copy", failure_error_class="DailyBackupDeferred")
    assert incidents._COUNTS["errors"] == 0
    local_metrics.record_metric("daily_backup_diagnostic", 1, event="worker_failure",
                                failure_stage="copy", failure_error_class="DailyBackupCopyBudgetExceeded")
    local_metrics.record_metric("daily_backup_diagnostic", 1, event="worker_failure",
                                failure_stage="copy", failure_error_class="DailyBackupDeferred",
                                cleanup_error_class="OSError")
    local_metrics.record_metric("daily_central_backup_result", 1, status="deferred",
                                reason="startup_grace", failure_stage="prune")
    local_metrics.record_metric("daily_central_backup_result", 1, status="deferred",
                                reason="worker_cleanup_pending", attempt_status="failure")
    local_metrics.record_metric("daily_central_backup_result", 1, status="deferred",
                                reason="startup_grace", error_class="OSError")
    local_metrics.record_metric("daily_central_backup_result", 1, status="failure", reason="worker_timeout")
    assert incidents._COUNTS["errors"] == 6
    assert any(r.get("reason") == "startup_grace" and not r.get("error_class") for r in logs())


def test_overflow_rotation_and_critical_fallback_are_readable(logs, monkeypatch):
    monkeypatch.setenv("REMCARD_LOCAL_METRICS_SYNC", "0")
    monkeypatch.setenv("REMCARD_LOG_MAX_FILE_BYTES", "400")
    monkeypatch.setattr(local_metrics, "_ensure_worker_started", lambda: local_metrics._METRICS_QUEUE)
    assert local_metrics.record_metric("routine", 1)
    for i in range(4):
        assert local_metrics.record_metric("session_release_failed", 1, release_step="unlock", winerror=59, index=i)
    local_metrics.flush_metrics()
    rows = logs()
    alerts = [r for r in rows if r["metric"] == "session_release_failed"]
    assert sorted(r["index"] for r in alerts) == list(range(4))
    assert len({r["incident"]["incident_id"] for r in alerts}) == 4
    health = next(r for r in rows if r["metric"] == "diagnostic_health")
    assert health["counters"]["queue_overflow"] == 4
    assert health["counters"]["errors"] == 4


def test_history_is_time_and_size_bounded_and_excludes_patient_values(logs):
    incidents._HISTORY.append((time.perf_counter()-31, "expired", "ok", 1))
    for _ in range(50):
        local_metrics.record_metric("accepted_write_outcome", 1, result="pending", description="private_value")
    local_metrics.record_metric("network_path_ms", 502, step="guard_stat")
    report = logs()[-1]["incident"]
    assert len(report["recent"]) == 32 and report["recent_truncated"]
    assert "private_value" not in repr(report) and "expired" not in repr(report)
    assert report["slow"] and report["app_version"] and report["diagnostic_schema"] == 3


def test_ui_watchdog_takes_one_live_sample_per_pause(logs):
    watcher = UIHeartbeatWatchdog(threshold_sec=5, cooldown_sec=10, sample_after_sec=.5,
                                 dump_callback=lambda *_: pytest.fail("unexpected dump"))
    watcher._last_poll = watcher._last_heartbeat = 1.0
    with waits.observe("clinical_write:private_value", stage="commit"):
        watcher._poll_once(1.6)
        watcher._poll_once(1.7)
    sample, = [r for r in logs() if r["metric"] == "ui_pause_sample"]
    assert str(threading.get_ident()) in sample["stacks"]
    assert any(op["stage"] == "commit" for op in sample["incident"]["active_db"])
    assert "private_value" not in repr(sample)


def test_timeline_records_local_queue_commit_and_ui_as_offsets(logs):
    action = SimpleNamespace(method="commit_local_order_draft", kwargs={"orders": ["private_value"]},
                             diagnostic_requested_at=time.perf_counter() - .7)
    fifo = SimpleNamespace(pending_count=lambda: 2, active_count=lambda: 1)
    trace = ClinicalTiming(action, {"operation_id": "a"*32, "accepted_write_id": "b"*32}, time.perf_counter(), fifo)
    trace.stamp("queued_ms")
    assert trace.prepare(lambda *_: 42, action, "private_value") == 42
    trace.stamp("dequeued_ms")
    trace.stamp("execution_start_ms")
    trace.finish("committed")
    assert trace.callback(lambda n: n + 1, "committed")(4) == 5
    settled, ui = [r for r in logs() if r["metric"] == "clinical_write_timeline"]
    assert settled["phase"] == "settled" and ui["phase"] == "ui"
    assert ui["operation_id"] == settled["operation_id"] == "a"*32
    assert ui["journal_end_ms"] >= ui["journal_start_ms"] >= ui["submit_ms"] >= 500
    assert ui["ui_end_ms"] >= ui["ui_start_ms"] >= ui["settled_ms"] >= ui["execution_start_ms"]
    assert ui["orders_count"] == 1 and ui["queue_depth"] == 2 and "private_value" not in repr(ui)
    retry = ClinicalTiming(action, {}, time.perf_counter(), fifo)
    assert retry.fields["submit_ms"] == 0


def test_sql_measures_without_statement_arguments_or_diagnostic_side_effects(logs, monkeypatch):
    monkeypatch.setattr(writes, "SLOW_WRITE_MS", 0)
    with closing(sqlite3.connect(":memory:")) as conn, writes.write_diagnostic_scope({"accepted_write_id": "1"*32}):
        cursor = writes.transaction_cursor(conn)
        trace = writes.WriteOperationDiagnostics("orders_finalize")
        with trace.summary("sqlite_write_transaction_diagnostic"), waits.observe("orders_finalize") as op:
            with trace.body(op), writes.transaction_body_step("draft_projection"):
                for _ in range(2):
                    assert cursor.execute("SELECT ? AS private_column", ("private_value",)).fetchone()[0] == "private_value"
    result = next(r for r in logs() if r["metric"] == "sqlite_write_transaction_diagnostic")
    timings = result["sql_steps"]["draft_projection.SELECT"]
    assert timings["count"] == 2 and timings["max_ms"] <= timings["total_ms"]
    assert "private" not in repr(result)


def test_consecutive_stalls_have_distinct_snapshots_and_final_table_stats(monkeypatch):
    reports = []
    monkeypatch.setattr(waits, "_emit", lambda name, row: reports.append((name, row)))
    monkeypatch.setattr(waits, "THRESHOLD_SEC", 0)
    for _ in range(2):
        with waits.observe("replica_snapshot") as op:
            with waits.replica_read_step("orders", "central", "fetch", rows=128, size=8192):
                waits._snapshot()
            waits.replica_counts("orders", central_rows=132, upserts=3, deletes=1)
    snapshots = [r for k, r in reports if k == "DB_WAIT_SNAPSHOT"]
    assert len(snapshots) == 2
    assert snapshots[0]["operations"][-1]["replica_tables"]["orders"]["central_rows"] == 128
    assert op.payload["replica_tables"]["orders"]["central_rows"] == 132
    assert op.payload["replica_last_completed"]["step"] == "fetch"


def test_failed_metric_writer_preserves_original_evidence(logs, monkeypatch, caplog):
    monkeypatch.setattr(local_metrics, "_write_payloads", lambda batch: False)
    assert not local_metrics.record_metric("clinical_receipt_probe", 3, result="absent", operation_id="a"*32,
                                           description="private_value", admission_id=123)
    assert any("METRIC_WRITE_FAILED" in r.message and "clinical_receipt_probe" in r.message for r in caplog.records)
    assert "private_value" not in caplog.text and "admission_id" not in caplog.text
    assert "a"*32 in caplog.text
    assert incidents._COUNTS["write_failed"] == 1


def test_midnight_preserves_the_previous_days_last_counters(logs):
    for day in ("2026-01-01", "2026-01-01", "2026-01-02"):
        incidents.enrich({"metric": "accepted_write_outcome", "ts": day + "T00:00:00+00:00",
                          "value": 1, "result": "pending"})
    stamp = "2026-01-02T00:00:00+00:00"
    yesterday = incidents.health(stamp, force=True)
    today = incidents.health(stamp, force=True)
    assert yesterday["day"] == "2026-01-01" and yesterday["counters"]["accepted_writes"] == 2
    assert today["day"] == "2026-01-02" and today["counters"]["accepted_writes"] == 1
    assert incidents.health(stamp, force=True) is None


def test_translated_access_error_preserves_native_code(logs, tmp_path):
    from rem_card.app.unified_access import MaintenanceStore

    def offline(*args, **kwargs):
        raise OSError(53, "private_value")

    store = MaintenanceStore(tmp_path)
    store.state_path = SimpleNamespace(open=offline)
    assert store._read_state_unlocked()["state"] == "unknown"
    event, = [r for r in logs() if r["metric"] == "network_path_ms"]
    assert event["errno"] == 53 and event["step"] == "state_open_read"
    assert event["incident"]["failed"] and "private_value" not in repr(event)


def test_incident_skips_busy_diagnostic_lock():
    ready, release = threading.Event(), threading.Event()

    def hold():
        with waits._lock:
            ready.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert ready.wait(1)
        evidence = incidents.context()
        assert evidence["active_db"] == [] and evidence["active_db_skipped"]
        assert thread.is_alive()
    finally:
        release.set()
        thread.join()


def test_incident_on_contended_history_still_reaches_writer(logs):
    results = []
    writer = threading.Thread(target=lambda: results.append(local_metrics.record_metric("ui_pause_sample", 750)))
    with incidents._LOCK:
        writer.start()
        writer.join(2)
        completed = not writer.is_alive()
    writer.join(2)
    assert completed and results == [True]
    event, = [r for r in logs() if r["metric"] == "ui_pause_sample"]
    assert event["history_update_skipped"] and event["incident"]["history_skipped"]


def test_runtime_counters_and_guard_phases_are_available(logs, tmp_path):
    import os
    import sys
    from rem_card.app.unified_access import MaintenanceStore

    store = MaintenanceStore(tmp_path)
    store.control_dir.mkdir(parents=True)
    store.state_guard_path.write_bytes(b"0")
    assert store.read()["state"] == "unknown"  # No state file.
    event, = [r for r in logs() if r.get("step") == "access_read"]
    for phase in ("process_guard_ms", "file_guard_acquire_ms", "file_guard_release_ms"):
        assert event[phase] >= 0
    sample = event["incident"]
    assert sample["python_version"] == sys.version.split()[0]
    assert sample["sqlite_version"] == sqlite3.sqlite_version
    assert sample["python_threads"] > 0 and sample["allocated_blocks"] > 0
    if os.name == "nt":
        assert min(sample[k] for k in ("working_set_bytes", "private_bytes", "process_handles")) > 0


def test_fast_lease_release_separates_marker_unlock_and_close(logs, tmp_path):
    from rem_card.app.unified_access import SessionLease

    lease = SessionLease(tmp_path, "doctor")
    assert lease.acquire()
    lease.release()
    lease.release()
    event, = [r for r in logs() if r["metric"] == "session_release_ms"]
    acquired, = [r for r in logs() if r["metric"] == "session_lease_acquired"]
    assert event["lease_id"] == acquired["lease_id"] == lease.session_id
    assert event["acquired_at_utc"] == acquired["acquired_at_utc"] == lease.acquired_at
    assert event["lease_age_ms"] >= 0 and event["marker_status"] == "removed"
    assert lease.lease_token not in repr((acquired, event))
    assert event["role"] == "doctor"
    assert event["outcome"] == "ok"
    for phase in ("session_marker_ms", "unlock_ms", "descriptor_close_ms"):
        assert 0 <= event[phase] <= event["value"]
    assert str(tmp_path) not in repr(event)


def test_rejected_input_is_counted_once_without_hiding_technical_errors(logs):
    for name in ("accepted_write_outcome", "write_queue_diagnostic", "sqlite_write_transaction_diagnostic"):
        local_metrics.record_metric(name, 1, result="failed", error_class="ClinicalValidationError")
    local_metrics.record_metric("clinical_write_timeline", 1, result="failed", validation_rejected=True)
    assert incidents._COUNTS["errors"] == 0
    assert incidents._COUNTS["validation_rejections"] == 1
    local_metrics.record_metric("clinical_write_timeline", 1, result="callback_failed", validation_rejected=True)
    local_metrics.record_metric("accepted_write_outcome", 1, result="unknown", error_class="ClinicalValidationError")
    local_metrics.record_metric("write_queue_diagnostic", 1, error_class="ClinicalValidationError",
                                cleanup_error={"error_class": "OSError"})
    local_metrics.record_metric("accepted_write_outcome", 1, result="failed", error_class="ValueError")
    assert incidents._COUNTS["errors"] == 4
    assert incidents._COUNTS["validation_rejections"] == 1
