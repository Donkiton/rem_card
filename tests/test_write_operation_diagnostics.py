"""Write evidence is correlated, private and unable to change persistence."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from rem_card.app import sqlite_shared as shared
from rem_card.app import db_wait_diagnostics as waits
from rem_card.app import write_operation_diagnostics as diagnostics
from rem_card.app.unified_db_schema import ensure_unified_schema
from rem_card.services import data_service
from rem_card.services.order_domain_service import NURSE_MARK_EXECUTED, OrderDomainService


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "private_database_name.db"
    connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    connection.execute("CREATE TABLE marks(value TEXT)")
    controller = shared.SQLiteWriteController(str(path), str(tmp_path / "db.lock"), "test", retry_delay_ms=10)
    yield connection, controller
    connection.close()


@pytest.fixture
def events(monkeypatch):
    rows = []
    def record(name, value=None, **fields):
        rows.append({"metric": name, "value": value, **fields})
    monkeypatch.setattr(diagnostics, "record_metric", record)
    monkeypatch.setattr(data_service, "record_metric", record)
    return rows


def _transaction_event(events):
    return next(row for row in events if row["metric"] == "sqlite_write_transaction_diagnostic")


def test_successful_queue_transaction_and_accepted_outcome_are_correlated_and_private(database, events, monkeypatch):
    connection, controller = database
    monkeypatch.setattr(diagnostics, "SLOW_WRITE_MS", 0)
    service = SimpleNamespace(_runtime_role="nurse", _runtime_session_id="b" * 32)
    metadata = {"request_id": "a" * 32, "role": "nurse", "admission_id": 123456,
                "order_id": 987654, "table_code": "private_table", "operation_id": "c" * 32}
    description = "nurse_order_mark:123456:987654:Private Patient"
    accepted = data_service.DataService._register_accepted_write(service, description, metadata)
    metadata["accepted_write_id"] = accepted
    done = threading.Event()
    queue = shared.LocalWriteQueue()
    statements = []
    connection.set_trace_callback(statements.append)

    def operation():
        with controller.transaction(connection, source=description, write_options=metadata) as cursor:
            cursor.execute("INSERT INTO marks VALUES (?)", ("private_value",))

    def committed(_result):
        data_service.DataService._set_write_outcome(service, accepted, "committed")
        done.set()

    try:
        with diagnostics.write_diagnostic_scope(metadata):
            queue.submit(operation, description, on_success=committed, retryable=False)
        assert done.wait(2)
    finally:
        assert queue.shutdown(2)
    transaction = _transaction_event(events)
    outcome = next(row for row in events if row["metric"] == "accepted_write_outcome" and row["result"] == "committed")
    queued = next(row for row in events if row["metric"] == "write_queue_diagnostic")
    assert transaction["accepted_write_id"] == outcome["accepted_write_id"] == queued["accepted_write_id"] == accepted
    assert transaction["task_id"] == outcome["task_id"] == queued["task_id"]
    assert transaction["request_id"] == outcome["request_id"] == "a" * 32
    assert transaction["database_outcome"] == queued["database_outcome"] == "committed"
    assert queued["queue_outcome"] == "succeeded" and queued["accepted_outcome"] == "committed"
    assert not queued["outcome_unknown"]
    assert outcome["clinical_operation_id"] == transaction["operation_id"] == "c" * 32
    assert {"connection_guard", "file_lock", "begin", "body", "commit", "lock_release"} <= transaction["phases"].keys()
    assert all(row["total_ms"] >= 0 for row in transaction["phases"].values())
    assert connection.execute("SELECT value FROM marks").fetchall() == [("private_value",)]
    assert Path(controller.lock_path).is_file()
    assert not shared.db_writer_busy(controller.lock_path)
    encoded = json.dumps(events)
    for secret in ("123456", "987654", "Private Patient", "private_value", "private_table", controller.db_path):
        assert secret not in encoded
    assert not any(statement.startswith("SELECT") for statement in statements[:-1])


def test_real_commit_budget_exhaustion_records_confirmed_rollback_and_sqlite_code(database, events):
    writer, controller = database
    with closing(sqlite3.connect(controller.db_path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM marks").fetchall()
        with pytest.raises(shared.QueuedWriteDeadlineExceeded):
            with controller.transaction(writer, source="nurse_order_mark:private", write_options={"write_budget_ms": 100}) as cursor:
                cursor.execute("INSERT INTO marks VALUES ('unsaved')")
        reader.execute("ROLLBACK")
    row = _transaction_event(events)
    assert row["database_outcome"] == "rolled_back"
    assert row["failure_stage"] == "commit"
    assert row["sqlite_errorcode"] & 255 == sqlite3.SQLITE_BUSY
    assert row["sqlite_errorname"] == "SQLITE_BUSY"
    assert row["remaining_budget_ms"] == 0
    assert row["phases"]["rollback"]["count"] == 1
    assert not writer.in_transaction
    assert writer.execute("SELECT * FROM marks").fetchall() == []


class _AmbiguousCommit:
    def __init__(self, connection, *, rollback_fails=False):
        self.connection = connection
        self.rollback_fails = rollback_fails

    @property
    def in_transaction(self):
        return self.connection.in_transaction

    def cursor(self):
        return self.connection.cursor()

    def close(self):
        return self.connection.close()

    def execute(self, statement, *args):
        if statement == "COMMIT":
            if not self.rollback_fails:
                self.connection.execute(statement)
            exc = OSError("private patient text and path")
            exc.winerror = 64
            raise exc
        if statement == "ROLLBACK" and self.rollback_fails:
            raise sqlite3.OperationalError("private rollback failure")
        return self.connection.execute(statement, *args)


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_missing_commit_ack_or_failed_rollback_remains_unknown(database, events, rollback_fails):
    connection, controller = database
    proxy = _AmbiguousCommit(connection, rollback_fails=rollback_fails)
    with pytest.raises((OSError, sqlite3.OperationalError, shared.SQLiteTransactionCleanupError)):
        with controller.transaction(proxy, source="mark:Private Patient") as cursor:
            cursor.execute("INSERT INTO marks VALUES ('private_value')")
    row = _transaction_event(events)
    assert row["database_outcome"] == "unknown"
    assert row["failure_stage"] == "commit" and row["winerror"] == 64
    assert row["cleanup_error"] if rollback_fails else not row["cleanup_error"]
    assert "private" not in json.dumps(row)
    if rollback_fails:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        with closing(sqlite3.connect(controller.db_path)) as observer:
            assert observer.execute("SELECT COUNT(*) FROM marks").fetchone() == (0,)
    else:
        assert connection.execute("SELECT COUNT(*) FROM marks").fetchone() == (1,)


@pytest.mark.parametrize("broken_event", [
    "write_queue_wait_ms", "sqlite_write_lock_wait_started", "sqlite_write_lock_acquired",
    "sqlite_write_lock_released", "sqlite_write_transaction_diagnostic",
])
def test_broken_telemetry_cannot_skip_write_callback_or_lock_release(database, monkeypatch, broken_event):
    connection, controller = database
    done = threading.Event()
    errors = []
    queue = shared.LocalWriteQueue()
    monkeypatch.setattr(diagnostics, "SLOW_WRITE_MS", 0)

    def broken(name, *_args, **_kwargs):
        if name == broken_event:
            raise RuntimeError("telemetry sink unavailable")

    monkeypatch.setattr(shared, "record_metric", broken)
    monkeypatch.setattr(diagnostics, "record_metric", broken)
    def operation():
        with controller.transaction(connection, source="mark") as cursor:
            cursor.execute("INSERT INTO marks VALUES ('saved')")

    try:
        queue.submit(operation, "mark", on_success=lambda _: done.set(), on_error=errors.append, retryable=False)
        assert done.wait(2)
    finally:
        assert queue.shutdown(2)
    assert errors == [] and queue.is_idle()
    assert connection.execute("SELECT * FROM marks").fetchall() == [("saved",)]
    assert Path(controller.lock_path).is_file()
    assert not shared.db_writer_busy(controller.lock_path)


def test_fast_success_does_not_add_detailed_transaction_summary(database, events):
    connection, controller = database
    with controller.transaction(connection, source="mark") as cursor:
        cursor.execute("INSERT INTO marks VALUES ('saved')")
    assert not any(row["metric"] == "sqlite_write_transaction_diagnostic" for row in events)


@pytest.fixture
def nurse_mark_database(tmp_path):
    class MarkCursor(sqlite3.Cursor):
        def execute(self, statement, params=()):
            if statement.lstrip().startswith("DELETE FROM transfusions"):
                self.connection.before_transfusion_delete()
            return super().execute(statement, params)

    class MarkConnection(sqlite3.Connection):
        def cursor(self):
            return super().cursor(factory=MarkCursor)

    path = tmp_path / "synthetic_mark.db"
    with closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False, factory=MarkConnection)) as conn:
        conn.before_transfusion_delete = lambda: None
        conn.row_factory = sqlite3.Row
        ensure_unified_schema(conn)
        conn.execute("INSERT INTO patients(id, full_name) VALUES (1, 'Private patient')")
        conn.execute(
            "INSERT INTO admissions(id, patient_id, bed_number, history_number, admission_datetime)"
            " VALUES (1, 1, 1, 'test', '2026-01-02T08:00:00')"
        )
        conn.execute(
            "INSERT INTO orders(id, admission_id, datetime, text, latin, drug_key, type, status, is_committed)"
            " VALUES (1, 1, '2026-01-02T08:00:00', 'Private medication', 'synthetic', 'nacl', 'medication', 'active', 1)"
        )
        conn.execute(
            "INSERT INTO administrations(id, order_id, planned_time, cell_role, status, is_committed, version)"
            " VALUES (1, 1, '2026-01-02T08:00:00', 'single', 'planned', 1, 0)"
        )
        controller = shared.SQLiteWriteController(str(path), str(tmp_path / "db.lock"), "synthetic-nurse")

        class MarkDatabase:
            @contextmanager
            def remcard_transaction(self):
                with controller.transaction(conn, source="nurse_order_mark") as cursor:
                    yield cursor

        service = OrderDomainService(MarkDatabase())
        service._legacy_statuses_sanitized = True
        yield conn, service


def test_slow_nurse_step_is_named_before_sqlite_returns(nurse_mark_database, events, monkeypatch):
    conn, service = nurse_mark_database
    dispatched = threading.Event()
    resume = threading.Event()
    failures = []
    snapshots = []
    monkeypatch.setattr(waits, "_emit", lambda event, payload: snapshots.append((event, payload)))
    monkeypatch.setattr(waits, "THRESHOLD_SEC", 0)
    monkeypatch.setattr(waits, "_last_snapshot", float("-inf"))
    monkeypatch.setattr(diagnostics, "SLOW_WRITE_MS", 0)

    def before_delete():
        dispatched.set()
        if not resume.wait(3):
            raise TimeoutError("synthetic write release handshake")

    def mark():
        try:
            service.set_nurse_status(1, NURSE_MARK_EXECUTED, expected_version=0, return_ack=True)
        except Exception as exc:
            failures.append(exc)

    conn.before_transfusion_delete = before_delete
    writer = threading.Thread(target=mark)
    writer.start()
    try:
        assert dispatched.wait(3)
        waits._snapshot()
        snapshot = next(payload for event, payload in snapshots if event == "DB_WAIT_SNAPSHOT")
        observed = next(operation for operation in snapshot["operations"] if operation.get("source") == "nurse_order_mark")
        assert observed["write_step"] == "transfusion_delete"
        assert not any(row["metric"] == "sqlite_write_transaction_diagnostic" for row in events)
    finally:
        resume.set()
        writer.join(3)

    assert not writer.is_alive()
    assert failures == []
    transaction = _transaction_event(events)
    body = transaction["phases"]["body"]
    assert {
        "administration_select", "administration_update", "transfusion_admin_select",
        "transfusion_delete", "administration_receipt_select",
    } == set(body["steps"])
    assert 0 < body["steps"]["transfusion_delete"]["total_ms"] <= body["total_ms"]
    assert transaction["diagnostic_operation_id"] == observed["operation_id"]
    assert tuple(conn.execute("SELECT comment, version FROM administrations").fetchone()) == (NURSE_MARK_EXECUTED, 1)
    for private_value in ("Private patient", "Private medication", "DELETE FROM"):
        assert private_value not in json.dumps((events, snapshots))


def test_fast_nurse_mark_and_cancel_do_not_add_detailed_events(nurse_mark_database, events, monkeypatch):
    conn, service = nurse_mark_database
    snapshots = []
    monkeypatch.setattr(waits, "_emit", lambda event, payload: snapshots.append((event, payload)))
    monkeypatch.setattr(waits, "THRESHOLD_SEC", 60)
    monkeypatch.setattr(diagnostics, "SLOW_WRITE_MS", 10_000)
    service.set_nurse_status(1, NURSE_MARK_EXECUTED, expected_version=0)
    receipt = service.cancel_nurse_action(1, expected_version=1, return_ack=True)
    assert receipt["after"]["version"] == 2
    assert tuple(conn.execute("SELECT comment, version FROM administrations").fetchone()) == ("", 2)
    assert not any(row["metric"] == "sqlite_write_transaction_diagnostic" for row in events)
    assert snapshots == []


@pytest.fixture
def file_lock_observations(monkeypatch, events):
    elapsed = [0.0]
    monkeypatch.setattr(shared, "record_metric", lambda name, value=None, **fields:
                        events.append({"metric": name, "value": value, **fields}))
    monkeypatch.setattr(shared.time, "perf_counter", lambda: elapsed[0])

    def advance(seconds):
        elapsed[0] += seconds

    return advance, events


def test_slow_lock_publication_and_release_share_token(tmp_path, monkeypatch, file_lock_observations):
    advance, events = file_lock_observations
    lock = shared.FileWriteLock(str(tmp_path / "db.lock"))
    publish = shared._DatabaseGate.publish

    def slow_publish(gate, payload):
        advance(1.25)
        publish(gate, payload)

    monkeypatch.setattr(shared._DatabaseGate, "publish", slow_publish)
    assert lock.acquire("private owner", "save_vital:123456")
    assert lock.acquire("private owner", "save_vital:123456")
    advance(0.25)
    assert lock.release()
    assert (tmp_path / "db.lock").is_file()
    assert shared.db_writer_busy(lock.lock_path)
    assert lock.release()
    acquire, release = events
    assert acquire["metric"] == "sqlite_db_lock_slow_acquire"
    assert acquire["source"] == "save_vital"
    assert acquire["acquired"] and not acquire["existing_lock_seen"]
    assert acquire["value"] == acquire["phases_ms"]["publish"] == 1250
    assert {"check_existing", "system_lock", "publish"} <= acquire["phases_ms"].keys()
    assert release["metric"] == "sqlite_db_lock_slow_release"
    assert acquire["lock_token"] == release["lock_token"]
    assert release["held_ms"] == 250
    assert release["released"]
    assert list(tmp_path.iterdir()) == [tmp_path / "db.lock"]
    assert not shared.db_writer_busy(lock.lock_path)
    encoded = json.dumps(events)
    for private in ("private owner", "123456", str(tmp_path)):
        assert private not in encoded


def test_slow_lock_conflict_reports_existing_owner(tmp_path, monkeypatch, file_lock_observations):
    advance, events = file_lock_observations
    path = tmp_path / "db.lock"
    holder = shared.FileWriteLock(str(path))
    contender = shared.FileWriteLock(str(path))
    read_payload = contender._try_read_payload

    def slow_read():
        advance(1.5)
        return read_payload()

    monkeypatch.setattr(contender, "_try_read_payload", slow_read)
    assert holder.acquire("private owner", "status_outcome_details:123456")
    assert not contender.acquire("contender", "save_vital")
    assert holder.release()
    conflict = next(row for row in events if row["metric"] == "sqlite_db_lock_slow_acquire")
    release = next(row for row in events if row["metric"] == "sqlite_db_lock_slow_release")
    assert not conflict["acquired"] and conflict["existing_lock_seen"]
    assert conflict["lock_holder_pid"] == shared.os.getpid()
    assert conflict["lock_holder_host"] == shared.socket.gethostname()
    assert conflict["lock_holder_source"] == "status_outcome_details"
    assert conflict["lock_token"] is None
    assert conflict["lock_holder_token"] == release["lock_token"]
    assert conflict["phases_ms"]["inspect_existing"] == 1500
    assert "stage_file" not in conflict["phases_ms"]
    assert release["held_ms"] == 1500


def test_fast_file_lock_has_no_new_events(tmp_path, file_lock_observations):
    _, events = file_lock_observations
    lock = shared.FileWriteLock(str(tmp_path / "db.lock"))
    assert lock.acquire("owner", "save_vital")
    assert lock.release()
    assert events == []


def test_file_lock_telemetry_failure_does_not_change_ownership(tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(shared, "_SLOW_DB_LOCK_MS", 0)
    monkeypatch.setattr(shared, "record_metric", broken)
    path = tmp_path / "db.lock"
    lock = shared.FileWriteLock(str(path))
    assert lock.acquire("owner", "save_vital")
    assert path.is_file()
    assert lock.release()
    assert path.is_file()
    assert not shared.db_writer_busy(path)


def test_nested_success_does_not_claim_outer_transaction_committed(database, events, monkeypatch):
    connection, controller = database
    monkeypatch.setattr(diagnostics, "SLOW_WRITE_MS", 0)
    connection.execute("BEGIN")
    with controller.transaction(connection, source="mark") as cursor:
        cursor.execute("INSERT INTO marks VALUES ('nested')")
    row = _transaction_event(events)
    assert row["nested"] and row["database_outcome"] == "unknown"
    assert connection.in_transaction
    connection.rollback()
    assert connection.execute("SELECT * FROM marks").fetchall() == []


def test_broken_accepted_metric_and_logger_preserve_registry_and_real_write(database, monkeypatch):
    connection, controller = database
    service = SimpleNamespace(_runtime_role="nurse", _runtime_session_id="b" * 32)
    def broken(*_args, **_kwargs):
        raise RuntimeError("sink failed")
    monkeypatch.setattr(data_service, "record_metric", broken)
    monkeypatch.setattr(data_service.logger, "debug", broken)
    operation_id = data_service.DataService._register_accepted_write(service, "nurse_order_mark")
    with controller.transaction(connection, source="mark") as cursor:
        cursor.execute("INSERT INTO marks VALUES ('saved')")
    data_service.DataService._set_write_outcome(service, operation_id, "committed")
    assert service._write_outcome_registry[operation_id]["state"] == "committed"
    assert connection.execute("SELECT * FROM marks").fetchall() == [("saved",)]


def test_phase_or_error_observation_failure_cannot_replace_original_failure(database, monkeypatch):
    connection, controller = database
    def broken(*_args, **_kwargs):
        raise RuntimeError("diagnostic collector failed")
    monkeypatch.setattr(diagnostics.WriteOperationDiagnostics, "_record_phase", broken)
    monkeypatch.setattr(diagnostics, "write_error_fields", broken)
    original = ValueError("business failure")
    with pytest.raises(ValueError) as raised:
        with controller.transaction(connection, source="mark") as cursor:
            cursor.execute("INSERT INTO marks VALUES ('unsaved')")
            raise original
    assert raised.value is original
    assert not connection.in_transaction
    assert connection.execute("SELECT * FROM marks").fetchall() == []


@pytest.mark.parametrize("ambiguous", [False, True])
def test_queue_distinguishes_rollback_and_missing_ack(database, events, ambiguous):
    connection, controller = database
    queue = shared.LocalWriteQueue()
    service = SimpleNamespace(_runtime_role="doctor", _runtime_session_id="a" * 32)
    accepted = data_service.DataService._register_accepted_write(service, "orders_finalize")
    conn = _AmbiguousCommit(connection) if ambiguous else connection

    def execute():
        with controller.transaction(conn, source="orders_finalize") as cursor:
            cursor.execute("INSERT INTO marks VALUES ('temporary')")
            if not ambiguous:
                raise ValueError("invalid")

    def failed(exc):
        data_service.DataService._set_write_outcome(service, accepted, "unknown" if ambiguous else "failed", exc)

    try:
        with diagnostics.write_diagnostic_scope({"accepted_write_id": accepted}):
            queue.submit(execute, "orders_finalize", on_error=failed, retryable=False)
    finally:
        assert queue.shutdown(2)
    queued, = [e for e in events if e["metric"] == "write_queue_diagnostic"]
    assert queued["database_outcome"] == ("unknown" if ambiguous else "rolled_back")
    assert queued["queue_outcome"] == "failed"
    assert queued["accepted_outcome"] == ("unknown" if ambiguous else "failed")
    assert queued["outcome_unknown"] is ambiguous


def test_reverted_nurse_mark_never_emits_success(nurse_mark_database, monkeypatch):
    from rem_card.services import order_domain_service

    conn, service = nurse_mark_database
    messages = []
    monkeypatch.setattr(order_domain_service.logger, "info", lambda text, *a, **kw: messages.append(text))
    with pytest.raises(ValueError, match="outer rollback"):
        with service.db.remcard_transaction():
            service.set_nurse_status(1, NURSE_MARK_EXECUTED, expected_version=0)
            raise ValueError("outer rollback")
    assert conn.execute("SELECT version FROM administrations").fetchone()[0] == 0
    assert not any("mark set to" in line for line in messages)
    assert any("pending commit" in line for line in messages)


def test_persistent_lock_creates_directory_only_if_missing(tmp_path, monkeypatch):
    folder = tmp_path / "new"
    lock = shared.FileWriteLock(str(folder / "db.lock"))
    assert lock.acquire("test", "first")
    assert lock.release()
    monkeypatch.setattr(lock, "_ensure_directory", lambda: pytest.fail("redundant mkdir"))
    assert lock.acquire("test", "second")
    assert lock.release()


@pytest.mark.skipif(shared.os.name != "nt", reason="Windows range locks")
def test_pending_clinical_writers_yield_replica_without_claiming_commit_lock(tmp_path):
    path = str(tmp_path / "db.lock")
    lock = shared.FileWriteLock(path)
    with shared.clinical_writer_intent(path):
        with shared.clinical_writer_intent(path):
            assert not shared.db_writer_busy(path)
            assert shared.replica_writer_busy(path)
            assert lock.acquire("clinical", "write")
            assert shared.db_writer_busy(path)
            assert lock.release()
        assert shared.replica_writer_busy(path)
    assert not shared.replica_writer_busy(path)


@pytest.mark.parametrize("wait,body,expected", [(4.25, 7.78, "committed"), (12.73, 0, "not_started"),
                                              (9.5, 6, "rolled_back"), (0.1, 11.5, "rolled_back")])
def test_clinical_access_and_completion_budgets(database, file_lock_observations, monkeypatch, wait, body, expected):
    connection, controller = database
    advance, _ = file_lock_observations
    acquire = controller.lock.acquire

    def slow_acquire(*args, **kwargs):
        advance(wait)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(controller.lock, "acquire", slow_acquire)
    options = dict(clinical_transaction=True, write_budget_ms=10000,
                   clinical_body_budget_ms=11000, clinical_attempt_deadline=15.0)
    try:
        with controller.transaction(connection, write_options=options) as cursor:
            assert expected != "not_started"
            cursor.execute("INSERT INTO marks VALUES ('once')")
            advance(body)
        assert expected == "committed"
    except shared.QueuedWriteDeadlineExceeded as exc:
        assert exc.database_outcome == expected
    assert not connection.in_transaction
    assert not shared.db_writer_busy(controller.lock_path)
    assert connection.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == int(expected == "committed")


@pytest.mark.skipif(shared.os.name != "nt", reason="Windows range locks")
def test_announcement_retries_a_colliding_probe(tmp_path, monkeypatch):
    path = str(tmp_path / "db.lock")
    acquire = shared._ByteLock.acquire
    attempts = []

    def collide(lock, **kwargs):
        if lock.shared:
            attempts.append(1)
            if len(attempts) == 1:
                return False
        return acquire(lock, **kwargs)

    monkeypatch.setattr(shared._ByteLock, "acquire", collide)
    with shared.clinical_writer_intent(path):
        assert shared.clinical_writer_waiting(path)
    assert not shared.clinical_writer_waiting(path)
    assert len(attempts) == 2
