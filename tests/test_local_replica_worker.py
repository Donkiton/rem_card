from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from rem_card.app import local_replica_worker as worker


@pytest.fixture
def source_db(tmp_path: Path) -> Path:
    path = tmp_path / "central.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE source_rows(value TEXT)")
        conn.execute("INSERT INTO source_rows VALUES ('synthetic')")
    return path


def _message(source_db: Path, tmp_path: Path) -> dict:
    return {
        "central_db_path": str(source_db),
        "temp_db_path": str(tmp_path / "destination.sync_tmp.db"),
        "local_state": {},
        "writer_lock_path": str(tmp_path / "writer.lock"),
    }


class _BackupSource:
    def __init__(self, connection: sqlite3.Connection, error: Exception):
        self._connection = connection
        self._error = error

    def execute(self, *args, **kwargs):
        return self._connection.execute(*args, **kwargs)

    def close(self) -> None:
        self._connection.close()

    def backup(self, _destination, **_kwargs) -> None:
        raise self._error


def _backup_raises(source_db, tmp_path, monkeypatch, error):
    original_open = worker._open_central_readonly

    def open_failing_backup(path: str):
        return _BackupSource(original_open(path), error)

    monkeypatch.setattr(worker, "_open_central_readonly", open_failing_backup)
    return worker._sync_snapshot(_message(source_db, tmp_path))


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            sqlite3.OperationalError("database or disk is full"),
            id="canonical-full-message",
        ),
        pytest.param(
            sqlite3.OperationalError("synthetic SQLITE_FULL"),
            id="sqlite-full-code",
        ),
    ],
)
def test_backup_full_destination_is_typed(source_db, tmp_path, monkeypatch, error):
    if "SQLITE_FULL" in str(error):
        error.sqlite_errorcode = getattr(sqlite3, "SQLITE_FULL", 13)

    with pytest.raises(worker.LocalReplicaDestinationError) as raised:
        _backup_raises(source_db, tmp_path, monkeypatch, error)

    assert raised.value.__cause__ is error


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(sqlite3.OperationalError("disk I/O error"), id="sqlite-ioerr"),
        pytest.param(OSError("network path unavailable"), id="network-oserror"),
        pytest.param(sqlite3.OperationalError("database is locked"), id="sqlite-busy"),
    ],
)
def test_backup_source_or_busy_failure_remains_original(
    source_db, tmp_path, monkeypatch, error
):
    with pytest.raises(type(error)) as raised:
        _backup_raises(source_db, tmp_path, monkeypatch, error)

    assert raised.value is error


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(worker.LocalReplicaWriterBusy(), id="writer"),
        pytest.param(worker.LocalReplicaRotationBusy(), id="rotation"),
        pytest.param(worker.LocalReplicaSnapshotBusy(), id="snapshot-gate"),
    ],
)
def test_backup_control_failures_remain_original(
    source_db, tmp_path, monkeypatch, error
):
    with pytest.raises(type(error)) as raised:
        _backup_raises(source_db, tmp_path, monkeypatch, error)

    assert raised.value is error


class _CheckpointRow:
    def fetchone(self):
        return (1, 0, 0)


class _BadCheckpointDestination:
    def execute(self, statement: str, *_args, **_kwargs):
        assert statement == "PRAGMA wal_checkpoint(TRUNCATE)"
        return _CheckpointRow()

    def close(self) -> None:
        pass


class _CompletedBackupSource:
    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection

    def execute(self, *args, **kwargs):
        return self._connection.execute(*args, **kwargs)

    def close(self) -> None:
        self._connection.close()

    def backup(self, _destination, *, progress, **_kwargs) -> None:
        progress(getattr(sqlite3, "SQLITE_DONE", 101), 0, 1)


def test_bad_checkpoint_row_is_typed_local_destination_failure(
    source_db, tmp_path, monkeypatch
):
    original_open = worker._open_central_readonly
    monkeypatch.setattr(
        worker,
        "_open_central_readonly",
        lambda path: _CompletedBackupSource(original_open(path)),
    )
    monkeypatch.setattr(
        worker,
        "_open_temp_replica",
        lambda _path: _BadCheckpointDestination(),
    )

    with pytest.raises(worker.LocalReplicaDestinationError) as raised:
        worker._sync_snapshot(_message(source_db, tmp_path))

    assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
    assert "WAL checkpoint failed" in str(raised.value)


@pytest.mark.parametrize("code", [5, 6, 261, None])
def test_remote_sqlite_busy_is_expected_contention_not_replica_failure(code):
    error = worker._worker_response_error({
        "error_class": "OperationalError", "error": "database is locked",
        "sqlite_errorcode": code, "sqlite_errorname": "SQLITE_BUSY",
        "failure_stage": "delta_collect",
    }, "lease_release")
    assert isinstance(error, worker.LocalReplicaSourceBusy)
    assert error.stage == "delta_collect"


@pytest.mark.parametrize("code", [5, 6, 261, None])
def test_local_destination_busy_remains_replica_failure_over_ipc(code):
    messages = []

    class Pipe:
        send = staticmethod(messages.append)

    busy = sqlite3.OperationalError("database is locked")
    if code is not None:
        busy.sqlite_errorcode = code
    busy.sqlite_errorname = "SQLITE_BUSY"
    try:
        raise busy
    except sqlite3.OperationalError as cause:
        error = worker.LocalReplicaDestinationError(str(cause))
        error.__cause__ = cause
    worker._send_error(Pipe(), error, stage="delta_local_clone")
    received = worker._worker_response_error(messages[0], "lease_release")
    assert not isinstance(received, worker.LocalReplicaSourceBusy)
    assert received.remote_error_class == "LocalReplicaDestinationError"
    assert received.sqlite_errorcode == code
    assert received.stage == "delta_local_clone"


@pytest.mark.parametrize("stage", ["delta_local_clone", "delta_apply", "checkpoint", "quick_check", "fsync", "unknown"])
def test_busy_outside_known_source_read_stage_is_not_expected_source_contention(stage):
    error = worker._worker_response_error({
        "error_class": "OperationalError", "error": "database is locked",
        "sqlite_errorcode": 5, "failure_stage": stage,
    }, "lease_release")
    assert not isinstance(error, worker.LocalReplicaSourceBusy)
    assert error.stage == stage


def test_readonly_error_preserves_sqlite_code_and_original_stage_over_ipc():
    messages = []

    class Pipe:
        send = staticmethod(messages.append)

    error = sqlite3.OperationalError("attempt to write a readonly database")
    error.sqlite_errorcode = 776
    error.sqlite_errorname = "SQLITE_READONLY_ROLLBACK"
    error.stage = "central_open"
    os_error = OSError(13, "private system error")
    os_error.winerror = 32
    error.__cause__ = os_error
    worker._send_error(Pipe(), error, stage="lease_release")
    received = worker._worker_response_error(messages[0], "lease_release")
    assert not isinstance(received, worker.LocalReplicaSourceBusy)
    assert received.sqlite_errorcode == 776
    assert received.sqlite_errorname == "SQLITE_READONLY_ROLLBACK"
    assert received.stage == "central_open"
    assert received.winerror == 32 and received.errno == 13


def test_worker_pipe_failure_keeps_observed_exit_code_and_stage(tmp_path, monkeypatch):
    from types import SimpleNamespace

    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    process = SimpleNamespace(pid=42, exitcode=3221225477)

    class BrokenPipe:
        def send(self, _payload):
            raise EOFError("worker stopped")

    def start():
        client._process = process
        client._pipe = BrokenPipe()

    def terminate():
        # A code observed only after forced cleanup would be misleading.
        process.exitcode = 1
        return True

    monkeypatch.setattr(client, "_ensure_started", start)
    monkeypatch.setattr(client, "_terminate", terminate)
    with pytest.raises(worker.LocalReplicaWorkerError) as caught:
        client.sync(local_state=None, temp_db_path=str(tmp_path / "snapshot.db"))

    assert caught.value.worker_exitcode == 3221225477
    assert caught.value.stage == "worker_start"
    assert isinstance(caught.value.__cause__, EOFError)


def test_blocked_replica_read_is_interrupted_after_local_write_grace(tmp_path, monkeypatch):
    from types import SimpleNamespace
    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    stopped = []
    clock = [1.0]

    class BlockedPipe:
        def send(self, payload):
            self.started = False

        def poll(self, timeout):
            clock[0] += timeout
            return not self.started

        def recv(self):
            self.started = True
            return {"progress": "delta_collect"}

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_terminate", lambda: stopped.append(clock[0]) or True)
    client._pipe = BlockedPipe()
    client._process = SimpleNamespace(pid=42)
    client.local_writer_pending = lambda: True
    with pytest.raises(worker.LocalReplicaWriterBusy):
        client.sync(local_state=None, temp_db_path=str(tmp_path / "snapshot.db"))
    assert len(stopped) == 1 and 1.5 <= stopped[0] < 2.0


@pytest.mark.parametrize("stopped", [False, True])
def test_replica_timeout_pairs_wait_and_cleanup_without_paths(tmp_path, monkeypatch, stopped):
    from types import SimpleNamespace
    from rem_card.app import local_metrics

    events = []
    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    clock = [1.0]

    def poll(timeout):
        clock[0] += timeout
        return clock[0] < 1.25

    def stop():
        clock[0] += 0.125
        client._fenced = not stopped
        return stopped

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_terminate", stop)
    monkeypatch.setattr(local_metrics, "record_metric", lambda name, value, **kw: events.append((name, value, kw)))
    client._pipe = SimpleNamespace(send=lambda _: None, poll=poll,
                                   recv=lambda: {"progress": "delta_collect"})
    client._process = SimpleNamespace(pid=42)
    with pytest.raises(worker.LocalReplicaWorkerTimeout):
        client.sync(local_state=None, temp_db_path=str(tmp_path / "snapshot.db"), timeout_sec=1)
    wait, cleanup = [row for row in events if row[0].startswith("replica_worker_")]
    assert wait[2]["sync_id"] == cleanup[2]["sync_id"]
    assert wait[2]["stage"] == "delta_collect"
    assert wait[2]["stage_wait_ms"] == pytest.approx((1 - worker.WORKER_POLL_SLICE_SEC) * 1000)
    assert cleanup[1] == 125 and cleanup[2]["completed"] is stopped and cleanup[2]["fenced"] is not stopped
    assert str(tmp_path) not in repr(events)


@pytest.mark.parametrize("stage", ["worker_stop", "lock_cleanup", "temp_cleanup"])
def test_blocked_worker_restart_reports_outstanding_cleanup(tmp_path, monkeypatch, stage):
    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    client._fenced = stage == "worker_stop"
    client._cleanup_required_pid = 42 if stage == "lock_cleanup" else None
    client._active_temp_path = str(tmp_path / "private.db") if stage == "temp_cleanup" else ""
    monkeypatch.setattr(client, "_terminate_locked", lambda: False)
    with pytest.raises(worker.LocalReplicaWorkerError) as caught:
        client._ensure_started()
    assert caught.value.stage == stage


def test_close_reaps_previous_cleanup_within_remaining_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    # First close exhausted its budget after receiving the cleanup reply.
    # Windows still exposes the exiting child as alive until the next wait.
    from rem_card.app import local_metrics
    waits = []
    pending = []
    monkeypatch.setattr(local_metrics, "record_metric", lambda name, value, **kw: pending.append((name, kw)))

    def join(timeout):
        waits.append(timeout)

    client._cleanup_process = SimpleNamespace(is_alive=lambda: not waits, join=join, close=lambda: None)
    client._cleanup_required_pid = client._cleanup_completed_pid = 42
    monkeypatch.setattr(worker.multiprocessing, "get_context", lambda *_: pytest.fail("overlapping cleanup"))
    assert not client.close(timeout_sec=0)
    assert waits == []
    assert pending == [("replica_worker_close_pending_ms", {"stage": "lock_cleanup"})]
    assert client.close(timeout_sec=0.1)
    assert len(waits) == 1 and 0 < waits[0] <= 0.1
    assert client._cleanup_process is client._cleanup_required_pid is None


@pytest.mark.parametrize("reply, confirmed", [
    ({"local_replica_snapshot_gate": True, "local_replica_snapshot": True}, True),
    ({"local_replica_snapshot_gate": False, "local_replica_snapshot": True}, False),
    ({"local_replica_snapshot_gate": True, "local_replica_snapshot": False}, False),
    ({"local_replica_snapshot_gate": True}, False),
    (None, False),
])
def test_cleanup_requires_both_locks_confirmed(tmp_path, reply, confirmed):
    from types import SimpleNamespace

    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    client._cleanup_required_pid = 42
    client._cleanup_process = SimpleNamespace(is_alive=lambda: False, close=lambda: None)
    client._cleanup_pipe = SimpleNamespace(poll=lambda _: True, recv=lambda: reply, close=lambda: None)
    client.settle_pending_cleanup()
    assert (client._cleanup_required_pid is None) is confirmed
    assert client._cleanup_process is client._cleanup_pipe is None


def test_cleanup_worker_preserves_replaced_missing_and_invalid_locks(tmp_path, monkeypatch):
    import json
    import socket
    from types import SimpleNamespace

    source = "local_replica_snapshot_gate"
    gate = tmp_path / "gate.lock"
    lease = tmp_path / "lease.lock"
    paths = ((str(gate), source), (str(lease), "local_replica_snapshot"))
    results = []
    pipe = SimpleNamespace(send=results.append, close=lambda: None)
    monkeypatch.setattr("rem_card.app.sqlite_shared.is_local_pid_alive", lambda _: True)
    for pid, ok in [(99, True), (42, False), (None, False)]:
        contents = json.dumps(dict(pid=pid, host=socket.gethostname(), source=source))
        gate.write_text(contents, encoding="utf-8")
        worker._cleanup_stopped_worker_entry(pipe, paths, 42)
        assert results.pop() == {source: ok, "local_replica_snapshot": True}
        assert gate.read_text(encoding="utf-8") == contents
        assert not lease.exists()
    gate.write_bytes(b"{")
    worker._cleanup_stopped_worker_entry(pipe, paths, 42)
    assert results.pop()[source] is False
    assert gate.read_bytes() == b"{"


def test_pending_cleanup_only_terminated_after_its_own_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace

    client = worker.LocalReplicaWorkerClient(central_db_path=str(tmp_path / "central.db"))
    client._cleanup_required_pid = 42
    client._cleanup_started_at = worker.time.monotonic()
    stops = []
    client._cleanup_process = SimpleNamespace(
        is_alive=lambda: not stops, terminate=lambda: stops.append("stop"),
        join=lambda timeout: None, close=lambda: None,
    )
    monkeypatch.setattr(worker.multiprocessing, "get_context", lambda *_: pytest.fail("overlapping cleanup"))
    with pytest.raises(worker.LocalReplicaCleanupPending):
        client._ensure_started()
    assert not stops
    assert client._process is None
    client._cleanup_started_at -= worker.STOPPED_WORKER_CLEANUP_TIMEOUT_SEC + 1
    client.settle_pending_cleanup()
    assert stops == ["stop"]
    assert client._cleanup_required_pid == 42
    assert client._cleanup_process is None
