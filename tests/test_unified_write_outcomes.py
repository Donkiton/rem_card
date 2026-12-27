from __future__ import annotations

import threading
import time
import sqlite3
import unittest
import pytest
from contextlib import nullcontext
from datetime import datetime
from types import MethodType, SimpleNamespace
from unittest.mock import patch

from rem_card.app.network_write_worker import NetworkWriteWorkerTimeout
from rem_card.app.sqlite_shared import LocalWriteQueue, QueuedWriteDeadlineExceeded
from rem_card.services.data_service import DataService
from rem_card.services.patient_service import PatientService
from rem_card.services.patient_status_service import PatientStatusService
from rem_card.data.dao.patient_status_dao import InitialStatusOutcome


class _Signal:
    def __init__(self, *, dispatch_callbacks: bool = False):
        self.values = []
        self.dispatch_callbacks = dispatch_callbacks

    def emit(self, *values):
        self.values.append(values)
        if self.dispatch_callbacks and values and callable(values[0]):
            values[0](*values[1:])


class _Database:
    @staticmethod
    def run_write_operation(operation, *, source: str):
        return operation(SimpleNamespace(source=source))


_BOUND_METHODS = (
    "set_runtime_session",
    "_ensure_write_registry",
    "_begin_write_submission",
    "_finish_write_submission",
    "_register_accepted_write",
    "_record_write_outcome_metric",
    "_set_write_outcome",
    "write_outcomes",
    "unsettled_writes",
    "has_unsettled_writes",
    "_wait_for_write_submissions",
    "_emergency_write_submission_scope",
    "block_new_writes_for_runtime_outage",
    "quiesce_runtime_outage_background_work",
    "is_network_outage_detected",
    "enqueue_write",
    "run_write",
    "set_shutting_down",
    "shutdown",
)


def _service_harness() -> SimpleNamespace:
    service = SimpleNamespace(
        db=_Database(),
        _queue=LocalWriteQueue(),
        _monitor=None,
        _monitor_enabled=False,
        _shutting_down=False,
        _network_outage_detected=False,
        _runtime_role="doctor",
        _runtime_session_id="session-doctor-7",
        _emergency_pause_lock=threading.RLock(),
        _emergency_pause_state=None,
        _emergency_write_submissions=0,
        _unknown_active_write=False,
        _unconfirmed_write_count=0,
        _direct_central_failure_unsubscribe=None,
        write_failed=_Signal(),
        write_finished=_Signal(),
        _success_callback_requested=_Signal(dispatch_callbacks=True),
        _error_callback_requested=_Signal(dispatch_callbacks=True),
    )
    for name in _BOUND_METHODS:
        setattr(service, name, MethodType(getattr(DataService, name), service))
    service._terminal_write_state = DataService._terminal_write_state
    service._uses_direct_central_runtime = lambda: False
    service._reject_write_if_emergency_paused = lambda _description: False
    service._reject_write_if_outage = MethodType(DataService._reject_write_if_outage, service)
    service._record_operblock_write_intent = lambda _description: None
    service._opblock_interactive_write_metadata = (
        lambda _description, metadata=None: dict(metadata or {})
    )
    service._write_metadata_context = lambda _metadata: nullcontext()
    service._mark_operblock_write_remote_committed = lambda *_args, **_kwargs: True
    service._mark_operblock_write_outcome = lambda *_args, **_kwargs: None
    service._handle_database_access_failure = lambda *_args, **_kwargs: "unknown"
    service._mirror_operblock_write_after_commit = lambda *_args, **_kwargs: None
    service.request_immediate_refresh = lambda **_kwargs: None
    service._stop_emergency_schedulers = lambda *, timeout=5.0: True
    service.set_runtime_session("session-doctor-7", "doctor")
    return service


def _wait_until(predicate, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("outcome", list(InitialStatusOutcome))
def test_initial_status_noop_settles_without_change_signal_or_forced_refresh(queued, outcome):
    data = _service_harness()
    refreshed, successes = [], []
    data.request_immediate_refresh = lambda **fields: refreshed.append(fields)
    description = "ensure_initial_patient_status:7"
    try:
        if queued:
            assert data.enqueue_write(
                description=description, operation=lambda: outcome, on_success=successes.append,
            )
            assert _wait_until(lambda: successes == [outcome])
        else:
            assert data.run_write(description, lambda _cursor: outcome) == outcome

        assert len(data.write_outcomes()) == 1
        assert data.write_outcomes()[0]["state"] == "committed"
        assert data.unsettled_writes() == []
        changed = outcome in {InitialStatusOutcome.CREATED, InitialStatusOutcome.BRIDGED, InitialStatusOutcome.REPAIRED}
        assert data.write_finished.values == ([(description,)] if changed else [])
        assert refreshed == ([{"force_emit": True, "source": description}] if changed else [])
    finally:
        data.shutdown(timeout=1, application_exit=True)


def test_unrelated_operation_result_does_not_suppress_its_change_signal():
    data = _service_harness()
    try:
        result = data.run_write("other_write", lambda _cursor: InitialStatusOutcome.NO_CHANGE)
        assert result == InitialStatusOutcome.NO_CHANGE
        assert data.write_finished.values == [("other_write",)]
    finally:
        data.shutdown(timeout=1, application_exit=True)


@pytest.mark.parametrize("failure_kind", ["raw_busy", "precommit_busy", "commit_busy", "unknown", "permanent"])
def test_initial_status_has_one_retry_owner_through_real_data_service_queue(failure_kind):
    data = _service_harness()
    attempts, successes, errors, settled = [], [], [], []
    done = threading.Event()

    def ensure(*_args):
        attempts.append(1)
        if len(attempts) > 1:
            return InitialStatusOutcome.CREATED
        if failure_kind == "raw_busy":
            raise sqlite3.OperationalError("database is locked")
        if failure_kind in {"precommit_busy", "commit_busy"}:
            try:
                raise sqlite3.OperationalError("database is locked")
            except sqlite3.OperationalError as cause:
                message = ("Write budget exhausted at commit" if failure_kind == "commit_busy"
                           else "Write budget exhausted before commit (status, begin_immediate_timeout)")
                raise QueuedWriteDeadlineExceeded(message) from cause
        if failure_kind == "unknown":
            raise NetworkWriteWorkerTimeout(
                operation_id="test-unknown", source="initial_status", timeout_sec=3,
                phase="commit", outcome_unknown=True,
            )
        raise RuntimeError("permanent failure")

    service = PatientStatusService(
        SimpleNamespace(ensure_initial_status=ensure, db=SimpleNamespace()), data_service=data,
    )

    def terminal(state, payload):
        settled.append((state, payload))

    def success(result):
        successes.append(result)
        done.set()

    def error(exc):
        errors.append(exc)
        done.set()

    shift = datetime(2026, 10, 20, 8)
    try:
        assert service.enqueue_initial_status(7, shift, shift, on_success=success, on_error=error, on_settled=terminal)
        assert done.wait(3.0)
        assert len(settled) == 1
        if failure_kind == "commit_busy":
            assert attempts == [1, 1]
            assert successes == [InitialStatusOutcome.CREATED] and errors == []
            assert settled[0][0] == "committed"
        else:
            assert attempts == [1]
            assert successes == [] and len(errors) == 1
            assert settled[0][0] == ("unknown" if failure_kind == "unknown" else "failed")
    finally:
        assert data._queue.shutdown(timeout=3.0)


def test_outcome_release_single_flight_survives_retry_backoff():
    data = _service_harness()
    attempted = threading.Event()
    release = threading.Event()
    calls = []
    patients = PatientService(SimpleNamespace(), data_service=data)

    def operation():
        calls.append(1)
        if len(calls) == 1:
            attempted.set()
            raise sqlite3.OperationalError("database is locked")
        release.wait(1)
        return 0

    patients._release_due_outcome_beds_operation = operation
    try:
        assert patients.maybe_release_due_outcome_beds_async(force=True)
        assert attempted.wait(1)
        for _ in range(20):
            assert not patients.maybe_release_due_outcome_beds_async(force=True)
        assert len(data.write_outcomes()) == 1
        release.set()
        assert _wait_until(lambda: not patients._outcome_release_worker_active)
        assert data.write_outcomes()[0]["state"] == "committed"
        assert len(calls) == 2
    finally:
        release.set()
        data.shutdown(timeout=1, application_exit=True)


def test_internal_settled_callback_runs_once_after_shutdown_without_ui_callback():
    data = _service_harness()
    entered, release = threading.Event(), threading.Event()
    settled, ui = [], []

    def operation():
        entered.set()
        release.wait(1)
        return 42

    try:
        assert data.enqueue_write("pending", operation, on_success=ui.append,
                                  on_settled=lambda *args: settled.append(args))
        assert entered.wait(1)
        data.set_shutting_down()
        release.set()
        assert _wait_until(lambda: bool(settled))
        assert settled == [("committed", 42)]
        assert ui == []
        rejected = []
        assert not data.enqueue_write("rejected", lambda: None, on_settled=lambda *args: rejected.append(args))
        assert len(rejected) == 1 and rejected[0][0] == "failed"
    finally:
        release.set()
        data.shutdown(timeout=1, application_exit=True)


def test_expired_queued_write_is_failed_without_executing_mutation():
    data = _service_harness()
    entered, release = threading.Event(), threading.Event()
    mutation = []

    def blocker():
        entered.set()
        release.wait(1)

    try:
        assert data.enqueue_write("blocker", blocker)
        assert entered.wait(1)
        assert data.enqueue_write("expired", lambda: mutation.append(1), write_metadata={"queue_deadline_sec": 0.02})
        time.sleep(0.03)
        release.set()
        assert _wait_until(lambda: all(item["state"] != "pending" for item in data.write_outcomes()))
        assert mutation == []
        assert data.write_outcomes()[1]["state"] == "failed"
    finally:
        release.set()
        data.shutdown(timeout=1, application_exit=True)


def test_terminal_deadline_exception_is_not_retryable_even_with_a_busy_message():
    assert not LocalWriteQueue._is_retryable_operational_error(QueuedWriteDeadlineExceeded("database is locked"))


class UnifiedWriteOutcomeTest(unittest.TestCase):
    def setUp(self):
        for attr, target in (
            ("data_metric", "rem_card.services.data_service.record_metric"),
            ("queue_metric", "rem_card.app.sqlite_shared.record_metric"),
            ("flush_metrics", "rem_card.app.local_metrics.flush_metrics"),
        ):
            patcher = patch(target)
            setattr(self, attr, patcher.start())
            self.addCleanup(patcher.stop)

    def test_repeated_shutdown_waits_for_worker_after_first_timeout(self):
        queue = LocalWriteQueue()
        started = threading.Event()
        release = threading.Event()
        join = queue._thread.join

        def operation():
            started.set()
            release.wait(5.0)

        def finish_during_join(timeout):
            release.set()
            join(timeout)

        try:
            queue.submit(operation, "pending")
            self.assertTrue(started.wait(1.0))
            self.assertFalse(queue.shutdown(timeout=0))
            self.assertFalse(queue.is_accepting())
            # Keep the worker active until the second call actually waits.
            with patch.object(queue._thread, "join", side_effect=finish_during_join):
                self.assertTrue(queue.shutdown(timeout=1.0))
            self.assertEqual(queue.pending_count(), 0)
        finally:
            release.set()
            join(1.0)

    def test_late_queued_success_resolves_pending_after_shutdown_timeout(self):
        service = _service_harness()
        started = threading.Event()
        release = threading.Event()

        def operation():
            started.set()
            release.wait(1.0)
            return "saved"

        self.assertTrue(service.enqueue_write("save_card", operation))
        self.assertTrue(started.wait(1.0))
        self.assertFalse(service.shutdown(timeout=0.01))
        self.assertEqual([item["state"] for item in service.unsettled_writes()], ["pending"])
        self.assertFalse(service._unknown_active_write)

        release.set()
        self.assertTrue(
            _wait_until(lambda: service.write_outcomes()[0]["state"] == "committed")
        )
        self.assertEqual(service.unsettled_writes(), [])
        self.assertTrue(service.shutdown(timeout=1.0))

    def test_late_queued_failure_is_terminal_before_error_callback(self):
        service = _service_harness()
        started = threading.Event()
        release = threading.Event()
        callback_state = []
        callback_called = threading.Event()

        def operation():
            started.set()
            release.wait(1.0)
            raise ValueError("invalid form")

        def on_error(_exc):
            callback_state.append(service.write_outcomes()[0]["state"])
            callback_called.set()

        self.assertTrue(service.enqueue_write("save_invalid", operation, on_error=on_error))
        self.assertTrue(started.wait(1.0))
        self.assertFalse(service.shutdown(timeout=0.01))
        release.set()
        self.assertTrue(callback_called.wait(1.0))
        self.assertEqual(callback_state, ["failed"])
        self.assertEqual(service.unsettled_writes(), [])
        self.assertTrue(service.shutdown(timeout=1.0))

    def test_synchronous_inflight_write_blocks_shutdown_and_new_admission(self):
        service = _service_harness()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        result = []

        def operation(_cursor):
            started.set()
            release.wait(1.0)
            return "committed"

        def writer():
            try:
                result.append(service.run_write("sync_save", operation))
            finally:
                finished.set()

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        self.assertTrue(started.wait(1.0))
        self.assertFalse(service.shutdown(timeout=0.01))
        self.assertEqual(service.unsettled_writes()[0]["state"], "pending")
        with self.assertRaisesRegex(RuntimeError, "shutting down"):
            service.run_write("late_sync_save", lambda _cursor: None)

        release.set()
        self.assertTrue(finished.wait(1.0))
        thread.join(timeout=1.0)
        self.assertEqual(result, ["committed"])
        self.assertEqual(service.write_outcomes()[0]["state"], "committed")
        self.assertTrue(service.shutdown(timeout=1.0))

    def test_success_state_and_session_identity_exist_before_callback(self):
        service = _service_harness()
        callback_snapshot = []
        callback_called = threading.Event()

        def on_success(_result):
            callback_snapshot.extend(service.write_outcomes())
            callback_called.set()

        self.assertTrue(
            service.enqueue_write("save_identity", lambda: 19, on_success=on_success)
        )
        self.assertTrue(callback_called.wait(1.0))
        self.assertTrue(service.shutdown(timeout=1.0))

        self.assertEqual(callback_snapshot[0]["state"], "committed")
        self.assertEqual(callback_snapshot[0]["session_id"], "session-doctor-7")
        self.assertEqual(callback_snapshot[0]["role"], "doctor")
        self.assertEqual(len(callback_snapshot[0]["operation_id"]), 32)
        terminal_metric = [
            call.kwargs
            for call in self.data_metric.call_args_list
            if call.kwargs.get("result") == "committed"
        ][0]
        from rem_card.app.write_operation_diagnostics import write_diagnostic_fields
        self.assertEqual(terminal_metric["session_id"], write_diagnostic_fields({"session_id": "session-doctor-7"})["session_id"])
        self.assertEqual(terminal_metric["role"], "doctor")

    def test_unknown_receipt_is_sticky_and_blocks_shutdown(self):
        service = _service_harness()
        operation_id = service._register_accepted_write("network_save")
        timeout = NetworkWriteWorkerTimeout(
            operation_id=operation_id,
            source="network_save",
            timeout_sec=0.1,
            phase="confirm",
            outcome_unknown=True,
        )

        service._set_write_outcome(operation_id, "unknown", timeout)
        service._set_write_outcome(operation_id, "committed")
        self.assertEqual(service.write_outcomes()[0]["state"], "unknown")
        self.assertTrue(service._unknown_active_write)
        self.assertFalse(service.shutdown(timeout=1.0))

        confirmed_rollback = NetworkWriteWorkerTimeout(
            operation_id="confirmed-rollback",
            source="network_save",
            timeout_sec=0.1,
            phase="execute",
            outcome_unknown=False,
        )
        self.assertEqual(DataService._terminal_write_state(confirmed_rollback), "failed")
        self.assertEqual(
            DataService._terminal_write_state(OSError("network path is unavailable")),
            "unknown",
        )

    def test_patient_auto_release_network_failure_is_registered_unknown(self):
        service = _service_harness()
        refreshes = []
        service.request_immediate_refresh = lambda **kwargs: refreshes.append(kwargs)

        class _PatientDao:
            @staticmethod
            def release_due_outcome_beds(*, delay_minutes):
                raise OSError("network path is unavailable")

        patient_service = PatientService(_PatientDao(), data_service=service)
        self.assertEqual(patient_service.maybe_release_due_outcome_beds(force=True), 0)
        # The queue publishes the outcome before the background check exits its finally block.
        self.assertTrue(
            _wait_until(
                lambda: bool(service.write_outcomes())
                and service.write_outcomes()[0]["state"] == "unknown"
                and not patient_service._outcome_release_worker_active
            )
        )
        self.assertEqual(
            service.write_outcomes()[0]["description"],
            "auto_release_outcome_beds",
        )
        self.assertTrue(service._unknown_active_write)
        self.assertEqual(refreshes, [])
        self.assertFalse(service.shutdown(timeout=1.0))

    def test_application_exit_preserves_unknown_but_releases_stopped_service(self):
        service = _service_harness()
        operation_id = service._register_accepted_write("network_save")
        service._set_write_outcome(operation_id, "unknown", OSError("network path is unavailable"))
        before = service.write_outcomes()

        self.assertFalse(service.shutdown(timeout=1.0))
        self.assertTrue(service.shutdown(timeout=1.0, application_exit=True))
        self.assertEqual(service.write_outcomes(), before)
        self.assertTrue(service._unknown_active_write)
        self.assertFalse(service.shutdown(timeout=1.0))

    def test_application_exit_still_waits_for_active_write(self):
        service = _service_harness()
        unknown_id = service._register_accepted_write("earlier_network_save")
        service._set_write_outcome(unknown_id, "unknown")
        started, release = threading.Event(), threading.Event()

        def operation():
            started.set()
            release.wait(5.0)
            return "saved"

        try:
            self.assertTrue(service.enqueue_write("active_save", operation))
            self.assertTrue(started.wait(1.0))
            self.assertFalse(service.shutdown(timeout=0.01, application_exit=True))
            self.assertEqual([item["state"] for item in service.write_outcomes()], ["unknown", "pending"])
        finally:
            release.set()
            service._queue._thread.join(timeout=2.0)
        self.assertTrue(service.shutdown(timeout=1.0, application_exit=True))
        self.assertEqual([item["state"] for item in service.write_outcomes()], ["unknown", "committed"])

    def test_patient_auto_release_zero_skips_refresh_but_positive_keeps_it(self):
        for released, expected_refreshes in ((0, []), (2, [{"force_emit": True, "source": "auto_release_outcome_beds"}])):
            service = _service_harness()
            refreshes = []
            service.request_immediate_refresh = lambda **kwargs: refreshes.append(kwargs)

            class _PatientDao:
                @staticmethod
                def release_due_outcome_beds(*, delay_minutes):
                    return released

            patient_service = PatientService(_PatientDao(), data_service=service)
            self.assertTrue(patient_service.maybe_release_due_outcome_beds_async(force=True))
            self.assertTrue(
                _wait_until(
                    lambda: bool(service.write_outcomes())
                    and service.write_outcomes()[0]["state"] == "committed"
                )
            )
            self.assertEqual(refreshes, expected_refreshes)
            self.assertTrue(service.shutdown(timeout=1.0))

    def test_zero_result_of_other_write_still_refreshes(self):
        service = _service_harness()
        refreshes = []
        service.request_immediate_refresh = lambda **kwargs: refreshes.append(kwargs)

        self.assertTrue(service.enqueue_write("ordinary_write", lambda: 0))
        self.assertTrue(
            _wait_until(
                lambda: bool(service.write_outcomes())
                and service.write_outcomes()[0]["state"] == "committed"
            )
        )
        self.assertEqual(refreshes, [{"force_emit": True, "source": "ordinary_write"}])
        self.assertTrue(service.shutdown(timeout=1.0))

    def test_patient_auto_release_pending_write_blocks_shutdown_and_keeps_debounce(self):
        service = _service_harness()
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        class _PatientDao:
            @staticmethod
            def release_due_outcome_beds(*, delay_minutes):
                started.set()
                release.wait(1.0)
                return 1

        patient_service = PatientService(_PatientDao(), data_service=service)
        self.assertTrue(patient_service.maybe_release_due_outcome_beds_async(force=True))
        self.assertTrue(started.wait(1.0))
        self.assertFalse(patient_service.maybe_release_due_outcome_beds_async())
        self.assertFalse(service.shutdown(timeout=0.01))
        self.assertEqual(service.unsettled_writes()[0]["state"], "pending")

        release.set()
        self.assertTrue(
            _wait_until(
                lambda: service.write_outcomes()[0]["state"] == "committed"
            )
        )
        self.assertFalse(patient_service._outcome_release_worker_active)
        self.assertFalse(patient_service.maybe_release_due_outcome_beds_async())
        self.assertTrue(service.shutdown(timeout=1.0))

    def test_runtime_outage_keeps_accepted_auto_release_settling_and_rejects_new_checks(self):
        service = _service_harness()
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        class _Monitor:
            enabled = True

            def set_enabled(self, enabled):
                self.enabled = bool(enabled)

            @staticmethod
            def isRunning():
                return False

        class _PatientDao:
            calls = 0

            @classmethod
            def release_due_outcome_beds(cls, *, delay_minutes):
                _ = delay_minutes
                cls.calls += 1
                started.set()
                release.wait(1.0)
                return 1

        service._monitor = _Monitor()
        patient_service = PatientService(_PatientDao(), data_service=service)
        self.assertTrue(patient_service.maybe_release_due_outcome_beds_async(force=True))
        self.assertTrue(started.wait(1.0))

        service.block_new_writes_for_runtime_outage({"category": "network_unavailable"})
        self.assertFalse(service._monitor.enabled)
        self.assertFalse(patient_service.maybe_release_due_outcome_beds_async(force=True))
        self.assertEqual(_PatientDao.calls, 1)

        release.set()
        self.assertTrue(_wait_until(lambda: service.write_outcomes()[0]["state"] == "committed"))
        self.assertEqual(service.unsettled_writes(), [])
        self.assertFalse(patient_service.maybe_release_due_outcome_beds_async(force=True))
        self.assertEqual(_PatientDao.calls, 1)
        self.assertTrue(service.shutdown(timeout=1.0))


if __name__ == "__main__":
    unittest.main()


def test_direct_read_failure_does_not_make_confirmed_concurrent_write_unknown():
    service = _service_harness()
    service.network_outage_detected = _Signal()
    service._outage_signal_emitted = False
    service.block_new_writes_for_runtime_outage = lambda _info: None
    started, resume = threading.Event(), threading.Event()

    def operation():
        started.set()
        assert resume.wait(3)

    try:
        assert service.enqueue_write("ensure_initial_patient_status", operation)
        assert started.wait(2)
        DataService._handle_database_access_failure(
            service, OSError("network path is unavailable"), source="direct_central:remcard_read_all",
        )
        assert service.network_outage_detected.values
        assert service.unsettled_writes()[0]["state"] == "pending"
    finally:
        resume.set()
        assert service.shutdown(timeout=3, application_exit=True)
    assert service.write_outcomes()[0]["state"] == "committed"
    assert not service._unknown_active_write
