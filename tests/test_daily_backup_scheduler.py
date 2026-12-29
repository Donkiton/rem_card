from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import shutil
import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from rem_card.app import daily_backup_scheduler as daily
from rem_card.app.sqlite_shared import FileWriteLock, db_writer_busy, validate_sqlite_file
from rem_card.data.dao import db_manager as dbm


def _make_database(path: Path, value: str = "saved") -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (value TEXT NOT NULL)")
        connection.execute("INSERT INTO records VALUES (?)", (value,))


def _config(tmp_path: Path, *, backup_date: str, job_token: str | None = None) -> dict:
    return {
        "database_path": str(tmp_path / "medical.db"),
        "backup_dir": str(tmp_path / "backups" / "valid"),
        "health_dir": str(tmp_path / "backup_health"),
        "invalid_dir": str(tmp_path / "backup_health" / "invalid"),
        "database_lock_path": str(tmp_path / "db.lock"),
        "backup_date": backup_date,
        "role": "doctor",
        "job_token": job_token or uuid.uuid4().hex,
        "retention_days": 35,
        "max_count": 35,
        "database_lock_wait_sec": 5.0,
    }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _CaptureConnection:
    def __init__(self) -> None:
        self.value = None

    def send(self, value) -> None:
        self.value = value

    def close(self) -> None:
        pass


def test_real_sqlite_backup_is_valid_and_can_be_restored(tmp_path: Path) -> None:
    source = tmp_path / "medical.db"
    _make_database(source, "clinical row")

    result = daily._perform_daily_backup(_config(tmp_path, backup_date="2026-10-17"))

    assert result["status"] == "success" and result["reason"] == "created"
    backup = Path(result["backup_path"])
    assert validate_sqlite_file(str(backup)) == (True, "ok")
    restored = tmp_path / "restored.db"
    shutil.copy2(backup, restored)
    assert validate_sqlite_file(str(restored)) == (True, "ok")
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT value FROM records").fetchall() == [("clinical row",)]


def test_database_lock_is_released_before_validation_hash_and_pruning(tmp_path: Path, monkeypatch) -> None:
    from rem_card.app import sqlite_shared

    _make_database(tmp_path / "medical.db")
    db_lock = tmp_path / "db.lock"
    config = _config(tmp_path, backup_date="2026-10-17")
    snapshot_lease = Path(daily._daily_paths(config)["snapshot_lease"])
    original_validate = sqlite_shared.validate_sqlite_file
    original_sha = daily._sha256
    original_copy = daily._bounded_sqlite_copy

    def checked_copy(*args, **kwargs):
        assert snapshot_lease.exists(), "rotation reader lease must cover the live SQLite read"
        return original_copy(*args, **kwargs)

    def checked_validate(path: str, **kwargs):
        assert db_lock.is_file() and not db_writer_busy(str(db_lock)), "central DB lock leaked into backup validation"
        assert not snapshot_lease.exists(), "rotation reader lease leaked into local validation"
        return original_validate(path, **kwargs)

    def checked_sha(path: str, **kwargs):
        assert db_lock.is_file() and not db_writer_busy(str(db_lock)), "central DB lock leaked into backup hashing"
        return original_sha(path, **kwargs)

    monkeypatch.setattr(daily, "_bounded_sqlite_copy", checked_copy)
    monkeypatch.setattr(sqlite_shared, "validate_sqlite_file", checked_validate)
    monkeypatch.setattr(daily, "_sha256", checked_sha)
    result = daily._perform_daily_backup(config)
    assert result["status"] == "success"


def test_local_snapshot_and_network_publication_use_separate_staging_paths(
    tmp_path: Path, monkeypatch
) -> None:
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-10-17")
    config["local_staging_dir"] = str(tmp_path / "local-worker-staging")
    observed: dict[str, Path] = {}
    original_copy = daily._bounded_sqlite_copy
    original_upload = daily._upload_local_staging

    def capture_copy(copy_config, staging_path, **kwargs):
        observed["local"] = Path(staging_path)
        return original_copy(copy_config, staging_path, **kwargs)

    def capture_upload(local_path, publication_path, **kwargs):
        observed["upload_source"] = Path(local_path)
        observed["publication"] = Path(publication_path)
        return original_upload(local_path, publication_path, **kwargs)

    monkeypatch.setattr(daily, "_bounded_sqlite_copy", capture_copy)
    monkeypatch.setattr(daily, "_upload_local_staging", capture_upload)

    result = daily._perform_daily_backup(config)

    assert result["status"] == "success"
    assert observed["local"].parent == Path(config["local_staging_dir"])
    assert observed["upload_source"] == observed["local"]
    assert observed["publication"].parent == Path(config["backup_dir"])
    assert observed["local"].parent != observed["publication"].parent
    assert not observed["local"].exists()
    assert not observed["publication"].exists()


def test_progress_distinguishes_read_copy_upload_and_verify_without_record_data(tmp_path: Path) -> None:
    _make_database(tmp_path / "medical.db", "sensitive row is never telemetry")
    progress: list[dict] = []
    config = _config(tmp_path, backup_date="2026-10-17")

    result = daily._perform_daily_backup(
        config,
        progress_callback=progress.append,
    )

    assert result["status"] == "success"
    started = [item["stage"] for item in progress if item["state"] == "started"]
    assert started == ["read_wait", "copy", "verify_local", "upload", "verify_upload", "publish",
                       "done_marker", "worker_finalize"]
    cleanup = daily._perform_daily_backup(dict(config, prune_only=True), progress_callback=progress.append)
    assert cleanup["reason"] == "pruned"
    assert [item["state"] for item in progress if item["stage"] == "prune"] == ["started", "completed"]
    assert all(event["attempt_id"] == config["job_token"] for event in progress)
    assert all("sensitive row" not in repr(item) for item in progress)
    copied = [item for item in progress if item["stage"] == "copy" and item["state"] == "progress"][-1]
    assert copied["pages_remaining"] == 0 and copied["pages_per_sec"] > 0
    assert copied["copy_max_gap_ms"] >= 0 and copied["copy_interval_pages_per_sec"] > 0
    finished = {item["stage"]: item for item in progress if item["state"] == "completed"}
    assert finished["upload"]["upload_bytes_per_sec"] > 0 and finished["upload"]["flush_ms"] >= 0
    assert finished["upload"]["fsync_ms"] >= 0 and finished["verify_upload"]["upload_hash_ms"] >= 0
    assert finished["verify_local"]["verify_ms"] >= 0 and finished["verify_local"]["hash_ms"] >= 0
    assert all("path" not in key for item in progress for key in item)


def test_worker_failure_preserves_verify_phase_before_finalization(tmp_path: Path, monkeypatch) -> None:
    from rem_card.app import sqlite_shared

    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-10-28")
    config["emit_progress"] = True
    messages: list[dict] = []
    diagnostics: list[dict] = []

    class Connection(_CaptureConnection):
        def send(self, message):
            messages.append(message)

    def failed_validation(*_args, **_kwargs):
        raise OSError("validation unavailable")

    monkeypatch.setattr(sqlite_shared, "validate_sqlite_file", failed_validation)
    monkeypatch.setattr(daily, "record_metric", lambda _name, _value, **fields: diagnostics.append(fields))
    daily._daily_backup_worker(config, Connection())
    result = messages[-1]
    assert (result["status"], result["reason"], result["error_class"]) == ("failure", "worker_exception", "OSError")
    assert result["failure_stage"] == "verify_local" and result["failure_stage_state"] == "started"
    assert result["failure_error_class"] == "OSError"
    assert result["failure_copy_pages_remaining"] == 0 and result["failure_copy_pages_total"] > 0
    assert result["failure_stage_wait_ms"] >= 0 and result["failure_reported_elapsed_ms"] is None
    finalize = [message for message in messages if message.get("stage") == "worker_finalize"]
    assert [message["state"] for message in finalize] == ["started", "completed"]
    assert all(message["failure_stage"] == "verify_local" for message in finalize)
    outcome = next(item for item in diagnostics if item.get("event") == "worker_outcome")
    assert outcome["failure_stage"] == "verify_local" and outcome["error_class"] == "OSError"
    assert Path(config["database_lock_path"]).is_file() and not db_writer_busy(config["database_lock_path"])
    assert not Path(daily._daily_paths(config)["reservation"]).exists()


def test_clinical_writer_can_commit_while_completed_snapshot_is_uploaded(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "medical.db"
    _make_database(source, "before")
    upload_started = threading.Event()
    allow_upload = threading.Event()
    original_upload = daily._upload_local_staging

    def paused_upload(local_path, publication_path, **kwargs):
        upload_started.set()
        assert allow_upload.wait(5.0)
        return original_upload(local_path, publication_path, **kwargs)

    monkeypatch.setattr(daily, "_upload_local_staging", paused_upload)
    result_holder: dict[str, dict] = {}
    backup_thread = threading.Thread(
        target=lambda: result_holder.setdefault(
            "result", daily._perform_daily_backup(_config(tmp_path, backup_date="2026-10-17"))
        )
    )
    backup_thread.start()
    assert upload_started.wait(5.0)

    writer_lock = FileWriteLock(str(tmp_path / "db.lock"))
    assert writer_lock.acquire("clinical", "clinical_write")
    try:
        with sqlite3.connect(source) as connection:
            connection.execute("INSERT INTO records VALUES ('during upload')")
    finally:
        writer_lock.release()
        allow_upload.set()
    backup_thread.join(timeout=10.0)

    assert not backup_thread.is_alive()
    assert result_holder["result"]["status"] == "success"
    with sqlite3.connect(result_holder["result"]["backup_path"]) as connection:
        assert connection.execute("SELECT value FROM records").fetchall() == [("before",)]
    with sqlite3.connect(source) as connection:
        assert connection.execute("SELECT value FROM records").fetchall() == [
            ("before",),
            ("during upload",),
        ]


def test_copy_budget_yields_shared_locks_and_defers_without_publishing(tmp_path: Path) -> None:
    source = tmp_path / "medical.db"
    _make_database(source)
    config = _config(tmp_path, backup_date="2026-10-23")
    config.update(copy_budget_sec=0.25, emit_progress=True)
    paths = daily._daily_paths(config)

    class SlowCopy(_CaptureConnection):
        def send(self, message):
            if message.get("stage") == "copy" and message.get("state") == "started":
                time.sleep(0.3)
            super().send(message)

    capture = SlowCopy()
    daily._daily_backup_worker(config, capture)

    assert capture.value["status"] == "deferred" and capture.value["reason"] == "copy_budget_exhausted"
    assert capture.value["failure_stage"] == "copy"
    assert capture.value["failure_copy_pages_total"] > 0
    assert capture.value["failure_copy_pages_remaining"] is not None
    assert capture.value["failure_copy_pages_per_sec"] >= 0
    assert capture.value["failure_stage_state"] == "budget_exhausted"
    assert not Path(paths["done"]).exists()
    assert not Path(paths["backup"]).exists()
    assert Path(config["database_lock_path"]).is_file() and not db_writer_busy(config["database_lock_path"])
    assert not Path(paths["snapshot_lease"]).exists()
    assert not Path(paths["reservation"]).exists()
    assert not Path(paths["staging"]).exists()
    # The other workstation cannot bypass the shared delay.
    peer = dict(config, role="nurse", job_token=uuid.uuid4().hex)
    assert daily._perform_daily_backup(peer)["reason"] == "shared_backoff"
    daily._atomic_json(paths["schedule"], {"retry_at": time.time() - 1, "attempt": 1})
    assert daily._perform_daily_backup(peer)["status"] == "success"


def test_unrelated_timeout_keeps_failure_classification(tmp_path: Path, monkeypatch) -> None:
    _make_database(tmp_path / "medical.db")

    def unrelated_timeout(*_args, **_kwargs):
        raise TimeoutError("daily SQLite copy exceeded its copy budget")

    monkeypatch.setattr(daily, "_upload_local_staging", unrelated_timeout)
    capture = _CaptureConnection()
    daily._daily_backup_worker(_config(tmp_path, backup_date="2026-10-23"), capture)

    assert capture.value["status"] == "failure"
    assert capture.value["error_class"] == "TimeoutError"
    assert (tmp_path / "db.lock").is_file() and not db_writer_busy(str(tmp_path / "db.lock"))


def test_publication_failure_keeps_last_good_backup_and_cleans_owned_staging(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "medical.db"
    _make_database(source, "last good")
    previous = daily._perform_daily_backup(_config(tmp_path, backup_date="2026-10-16"))
    previous_path = Path(previous["backup_path"])
    previous_sha = _sha(previous_path)
    config = _config(tmp_path, backup_date="2026-10-17")
    config["local_staging_dir"] = str(tmp_path / "local-worker-staging")
    paths = daily._daily_paths(config)
    real_replace = os.replace

    def fail_publication(source_path, destination_path):
        if Path(source_path) == Path(paths["publication_staging"]) and Path(destination_path) == Path(paths["backup"]):
            raise OSError("simulated network loss during publication")
        return real_replace(source_path, destination_path)

    monkeypatch.setattr(daily.os, "replace", fail_publication)
    capture = _CaptureConnection()
    daily._daily_backup_worker(config, capture)

    assert capture.value["status"] == "failure"
    assert previous_path.exists() and _sha(previous_path) == previous_sha
    assert validate_sqlite_file(str(previous_path)) == (True, "ok")
    assert not Path(paths["backup"]).exists()
    assert not Path(paths["local_staging"]).exists()
    assert not Path(paths["publication_staging"]).exists()


def test_live_database_writer_defers_backup_without_deleting_its_lock(tmp_path: Path) -> None:
    _make_database(tmp_path / "medical.db")
    path = str(tmp_path / "db.lock")
    writer = FileWriteLock(path)
    assert writer.acquire("clinical", "clinical_write")
    token = Path(path).read_bytes()
    config = _config(tmp_path, backup_date="2026-10-17")
    config["database_lock_wait_sec"] = 0.1
    capture = _CaptureConnection()
    try:
        daily._daily_backup_worker(config, capture)
        assert capture.value["status"] == "deferred" and capture.value["reason"] == "central_database_lock_busy"
        assert capture.value["failure_stage"] == "read_wait"
        assert Path(path).read_bytes() == token
    finally:
        writer.release()


def test_two_spawned_clients_reserve_once_and_deduplicate_by_validated_metadata(tmp_path: Path) -> None:
    _make_database(tmp_path / "medical.db")
    context = multiprocessing.get_context("spawn")
    processes = []
    receivers = []
    for _index in range(2):
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(
            target=daily._daily_backup_worker,
            args=(_config(tmp_path, backup_date="2026-10-17"), sending),
        )
        process.start()
        sending.close()
        processes.append(process)
        receivers.append(receiving)

    results = []
    for process, receiving in zip(processes, receivers):
        assert receiving.poll(15.0)
        results.append(receiving.recv())
        receiving.close()
        process.join(timeout=5.0)
        assert process.exitcode == 0
        process.close()

    final = daily._perform_daily_backup(_config(tmp_path, backup_date="2026-10-17"))
    assert final["status"] == "success" and final["reason"] == "already_done"
    assert any(item["status"] == "success" for item in results)
    backups = list((tmp_path / "backups" / "valid").glob("daily_*.db"))
    assert len(backups) == 1
    valid, reason, metadata = daily._validated_daily_backup(
        str(backups[0]), backup_date="2026-10-17", source_path=str(tmp_path / "medical.db")
    )
    assert valid, reason
    assert metadata["backup_kind"] == daily.DAILY_BACKUP_KIND


@pytest.mark.parametrize("reason", ["write_queue_not_idle", "foreground_activity:patient_card"])
def test_busy_foreground_or_writer_defers_without_starting_worker(tmp_path: Path, monkeypatch, reason: str) -> None:
    _make_database(tmp_path / "medical.db")
    scheduler = daily.DailyBackupScheduler(
        database_path=str(tmp_path / "medical.db"),
        backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"),
        invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"),
        role="doctor",
        idle_probe=lambda: (False, reason),
        target_hour=0,
        startup_delay_sec=0.01,
        deferred_retry_sec=5.0,
    )
    worker = pytest.fail
    monkeypatch.setattr(scheduler, "_run_worker", lambda _date: worker("worker must not start while busy"))
    monkeypatch.setattr(daily, "record_metric", lambda *args, **kwargs: None)
    assert scheduler.start()
    deadline = time.time() + 2.0
    while scheduler.get_probe().get("status") != "deferred" and time.time() < deadline:
        time.sleep(0.01)
    probe = scheduler.get_probe()
    assert probe["status"] == "deferred" and probe["reason"] == reason
    assert scheduler.stop()


def test_corrupt_source_failure_keeps_last_healthy_backup(tmp_path: Path) -> None:
    source = tmp_path / "medical.db"
    _make_database(source)
    previous = daily._perform_daily_backup(_config(tmp_path, backup_date="2026-10-16"))
    previous_path = Path(previous["backup_path"])
    previous_sha = _sha(previous_path)
    source.write_bytes(b"not a sqlite database")

    capture = _CaptureConnection()
    daily._daily_backup_worker(_config(tmp_path, backup_date="2026-10-17"), capture)

    assert capture.value["status"] == "failure"
    assert previous_path.exists() and _sha(previous_path) == previous_sha
    assert validate_sqlite_file(str(previous_path)) == (True, "ok")


def test_same_size_corrupt_daily_copy_is_not_deduplicated_and_can_be_repaired(tmp_path: Path, monkeypatch) -> None:
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-10-17")
    original = daily._perform_daily_backup(config)
    backup = Path(original["backup_path"])
    raw = bytearray(backup.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    backup.write_bytes(raw)
    assert backup.stat().st_size == int(json.loads(Path(f"{backup}.meta.json").read_text(encoding="utf-8"))["size_bytes"])

    original_copy = daily._bounded_sqlite_copy
    monkeypatch.setattr(daily, "_bounded_sqlite_copy", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("copy failed")))
    capture = _CaptureConnection()
    daily._daily_backup_worker(_config(tmp_path, backup_date="2026-10-17"), capture)
    assert capture.value["status"] == "failure", "same-size SHA corruption must not report already_done"

    monkeypatch.setattr(daily, "_bounded_sqlite_copy", original_copy)
    assert daily._perform_daily_backup(config)["reason"] == "shared_backoff"
    daily._atomic_json(daily._daily_paths(config)["schedule"], {"retry_at": time.time() - 1, "attempt": 1})
    repaired = daily._perform_daily_backup(_config(tmp_path, backup_date="2026-10-17"))
    assert repaired["status"] == "success" and repaired["reason"] == "created"
    assert validate_sqlite_file(str(backup)) == (True, "ok")


def test_hard_timeout_terminates_blocked_worker_and_cleans_only_its_reservation(tmp_path: Path) -> None:
    _make_database(tmp_path / "medical.db")
    gate = FileWriteLock(str(tmp_path / "db.lock"), logger=daily.logger)
    assert gate.acquire("test-owner", "test_busy_writer")
    scheduler = daily.DailyBackupScheduler(
        database_path=str(tmp_path / "medical.db"),
        backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"),
        invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"),
        role="doctor",
        worker_timeout_sec=0.35,
    )
    try:
        result = scheduler._run_worker("2026-10-17")
    finally:
        gate.release()

    assert result["status"] == "failure" and result["reason"] == "worker_timeout"
    assert result["stage"] == "read_wait"
    assert not list((tmp_path / "health").glob("daily_central_backup_*.lock"))
    assert scheduler.get_probe()["worker_alive"] is False


def test_stop_cancels_blocked_worker_without_closing_caller_database(tmp_path: Path) -> None:
    source = tmp_path / "medical.db"
    _make_database(source)
    caller_connection = sqlite3.connect(source)
    gate = FileWriteLock(str(tmp_path / "db.lock"), logger=daily.logger)
    assert gate.acquire("test-owner", "test_busy_writer")
    scheduler = daily.DailyBackupScheduler(
        database_path=str(source),
        backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"),
        invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"),
        role="nurse",
        target_hour=0,
        startup_delay_sec=0.01,
        worker_timeout_sec=10.0,
    )
    try:
        assert scheduler.start()
        deadline = time.time() + 5.0
        while not scheduler.get_probe().get("worker_alive") and time.time() < deadline:
            time.sleep(0.02)
        assert scheduler.get_probe()["worker_alive"]
        assert scheduler.stop(timeout_sec=1.0)
        assert caller_connection.execute("SELECT value FROM records").fetchone() == ("saved",)
    finally:
        gate.release()
        caller_connection.close()
    assert not list((tmp_path / "health").glob("daily_central_backup_*.lock"))


def test_dead_worker_cleanup_preserves_foreign_or_replacement_owner(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=time.sleep, args=(0.01,))
    process.start()
    dead_pid = int(process.pid)
    process.join(timeout=5.0)
    assert process.exitcode == 0
    process.close()

    lock_path = tmp_path / "reservation.lock"
    base = {
        "timestamp": time.time(),
        "pid": dead_pid,
        "host": socket.gethostname(),
        "user_id": "daily-backup-job:replacement",
        "source": daily.DAILY_BACKUP_SOURCE,
        "thread_id": 1,
        "lock_token": uuid.uuid4().hex,
    }
    lock_path.write_text(json.dumps(base), encoding="utf-8")
    assert not daily.cleanup_confirmed_dead_worker_reservation(
        str(lock_path), worker_pid=dead_pid, job_token="original"
    )
    assert lock_path.exists()

    foreign = {**base, "host": "another-workstation", "user_id": "daily-backup-job:replacement"}
    lock_path.write_text(json.dumps(foreign), encoding="utf-8")
    assert not daily.cleanup_confirmed_dead_worker_reservation(
        str(lock_path), worker_pid=dead_pid, job_token="replacement"
    )
    assert lock_path.exists()

    lock_path.write_text(json.dumps(base), encoding="utf-8")
    assert daily.cleanup_confirmed_dead_worker_reservation(
        str(lock_path), worker_pid=dead_pid, job_token="replacement"
    )
    assert not lock_path.exists()

    lock_path = tmp_path / "db.lock"
    database_lock = {**base, "source": daily.DAILY_DATABASE_LOCK_SOURCE}
    lock_path.write_text(json.dumps(database_lock), encoding="utf-8")
    assert not daily.cleanup_confirmed_dead_worker_reservation(
        str(lock_path),
        worker_pid=dead_pid,
        job_token="replacement",
        owner_source=daily.DAILY_DATABASE_LOCK_SOURCE,
    )
    assert json.loads(lock_path.read_bytes()) == database_lock


def test_cleanup_refuses_to_remove_staging_while_worker_is_alive(tmp_path: Path) -> None:
    staging = tmp_path / ".daily.staging"
    publication = tmp_path / ".daily.publishing"
    staging.write_bytes(b"in progress")
    publication.write_bytes(b"upload in progress")
    result = daily._cleanup_dead_worker_artifacts(
        reservation_path=str(tmp_path / "reservation.lock"),
        database_lock_path=str(tmp_path / "db.lock"),
        staging_path=str(staging),
        publication_staging_path=str(publication),
        worker_pid=os.getpid(),
        job_token="current",
    )
    assert result == {"reservation": False, "database_lock": False, "staging": False}
    assert staging.exists()
    assert publication.exists()

    context = multiprocessing.get_context("spawn")
    worker = context.Process(target=time.sleep, args=(0.01,))
    worker.start()
    dead_pid = int(worker.pid)
    worker.join(timeout=5.0)
    assert worker.exitcode == 0
    worker.close()
    result = daily._cleanup_dead_worker_artifacts(
        reservation_path=str(tmp_path / "reservation.lock"),
        database_lock_path=str(tmp_path / "db.lock"),
        staging_path=str(staging),
        publication_staging_path=str(publication),
        worker_pid=dead_pid,
        job_token="current",
    )
    assert result["staging"] is True
    assert not staging.exists()
    assert not publication.exists()


def test_termination_failure_retains_worker_and_refuses_cleanup(tmp_path: Path, monkeypatch) -> None:
    class UnstoppableProcess:
        pid = 424242

        def is_alive(self):
            return True

        def terminate(self):
            pass

        def kill(self):
            pass

        def join(self, timeout=None):
            pass

        def close(self):
            pytest.fail("living worker must not be closed")

    scheduler = daily.DailyBackupScheduler(
        database_path=str(tmp_path / "medical.db"),
        backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"),
        invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"),
        role="doctor",
    )
    process = UnstoppableProcess()
    scheduler._process = process
    scheduler._process_job = {
        "reservation_path": str(tmp_path / "reservation.lock"),
        "database_lock_path": str(tmp_path / "db.lock"),
        "staging_path": str(tmp_path / ".staging"),
        "worker_pid": process.pid,
        "job_token": "job",
    }
    monkeypatch.setattr(
        scheduler,
        "_bounded_dead_worker_cleanup",
        lambda *_args, **_kwargs: pytest.fail("living worker must not be cleaned"),
    )

    assert not scheduler._terminate_current_process()
    assert scheduler._process is process and scheduler._process_job is not None


def _hold_daily_copy_lock(config, sender):
    """A real child dies without finally, like an interrupted network copy."""
    paths = daily._daily_paths(config)
    owner = f"daily-backup-job:{config['job_token']}"
    held = []
    for path, source in (
        (paths["reservation"], daily.DAILY_BACKUP_SOURCE),
        (config["database_lock_path"], daily.DAILY_DATABASE_LOCK_SOURCE),
        (paths["snapshot_lease"], daily.DAILY_SNAPSHOT_LEASE_SOURCE),
    ):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        lock = FileWriteLock(path)
        assert lock.acquire(owner, source)
        held.append(lock)
    # A deliberately unstoppable worker must outlive a parent that timed out
    # before spawn/import completed. Losing progress transport is not the
    # controlled child exit used by these ownership/cleanup scenarios.
    try:
        sender.send({"message_type": "progress", "stage": "copy", "state": "started"})
    except (EOFError, OSError):
        pass
    Path(config["database_path"] + ".progress-attempted").touch()
    while not Path(config["database_path"] + ".exit-child").exists():
        time.sleep(0.01)
    os._exit(0)


class _FailingStopProcess:
    def __init__(self, process, *, kill_really: bool):
        self.process = process
        self.kill_really = kill_really

    def __getattr__(self, name):
        return getattr(self.process, name)

    def terminate(self):
        raise PermissionError("simulated TerminateProcess exit race")

    def kill(self):
        if self.kill_really:
            self.process.kill()
        raise PermissionError("simulated TerminateProcess exit race")


def test_unstoppable_copy_fixture_keeps_locks_after_progress_pipe_is_closed(tmp_path):
    source = tmp_path / "medical.db"
    _make_database(source)
    scheduler = daily.DailyBackupScheduler(
        database_path=str(source), backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"), invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"), role="nurse",
    )
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    receiver.close()  # Deterministic late-progress failure, without a sleep race.
    process = context.Process(target=_hold_daily_copy_lock,
                              args=(scheduler._worker_config("2026-10-23", uuid.uuid4().hex), sender))
    process.start()
    sender.close()
    try:
        attempted = Path(str(source) + ".progress-attempted")
        deadline = time.monotonic() + 8
        while not attempted.exists() and process.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert attempted.exists() and process.is_alive()
        assert db_writer_busy(str(tmp_path / "db.lock"))
    finally:
        Path(str(source) + ".exit-child").touch()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join(5)
        assert process.exitcode == 0
        process.close()


def _install_copy_stop_failure(monkeypatch, *, kill_really):
    context = multiprocessing.get_context("spawn")
    workers = []

    class Context:
        Pipe = staticmethod(context.Pipe)

        @staticmethod
        def Process(**kwargs):
            if kwargs.get("name") == "RemCardDailyBackupWorker" and not workers:
                kwargs["target"] = _hold_daily_copy_lock
                worker = _FailingStopProcess(context.Process(**kwargs), kill_really=kill_really)
                workers.append(worker)
                return worker
            return context.Process(**kwargs)

    monkeypatch.setattr(daily.multiprocessing, "get_context", lambda *_args: Context())
    return workers


def test_permission_error_after_killing_copy_reaps_real_owned_database_lock(tmp_path, monkeypatch):
    source = tmp_path / "medical.db"
    _make_database(source)
    workers = _install_copy_stop_failure(monkeypatch, kill_really=True)
    scheduler = daily.DailyBackupScheduler(
        database_path=str(source), backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"), invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"), role="doctor", worker_timeout_sec=0.5,
    )
    try:
        result = scheduler._run_worker("2026-10-23")
        assert result["reason"] == "worker_timeout"
        assert not db_writer_busy(str(tmp_path / "db.lock"))
        assert not list((tmp_path / "health").glob("*.lock"))
        assert not scheduler._has_owned_resources()
        # Cleanup must restore another workstation's ability to write, without
        # restarting the owning application.
        writer = FileWriteLock(str(tmp_path / "db.lock"))
        assert writer.acquire("second-client", "clinical_write")
        writer.release()
    finally:
        Path(str(source) + ".exit-child").touch()
        assert scheduler.stop()
        assert workers


def test_scheduler_keeps_failed_stop_owner_and_reaps_after_child_later_dies(tmp_path, monkeypatch):
    source = tmp_path / "medical.db"
    _make_database(source)
    workers = _install_copy_stop_failure(monkeypatch, kill_really=False)
    scheduler = daily.DailyBackupScheduler(
        database_path=str(source), backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"), invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"), role="nurse", startup_delay_sec=0,
        worker_timeout_sec=0.5, check_interval_sec=0.05, deferred_retry_sec=0.05,
        failure_retry_sec=0.05,
    )
    try:
        assert scheduler.start()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and scheduler.get_probe().get("reason") != "worker_cleanup_pending":
            time.sleep(0.02)
        assert scheduler._thread.is_alive()
        assert scheduler._process is workers[0]
        assert db_writer_busy(str(tmp_path / "db.lock"))
        assert len(workers) == 1
        # The short timeout above forces the first child's failed stop.
        # The replacement must actually start on a loaded Windows runner.
        # Keep the original overall deadline for recovery below.
        scheduler.worker_timeout_sec = 5.0
        Path(str(source) + ".exit-child").touch()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not scheduler._completed_date:
            time.sleep(0.02)
        assert scheduler._completed_date
        assert (tmp_path / "db.lock").is_file() and not db_writer_busy(str(tmp_path / "db.lock"))
        assert scheduler._thread.is_alive()
    finally:
        Path(str(source) + ".exit-child").touch()
        assert scheduler.stop(timeout_sec=3)


def test_public_stop_deadline_preserves_a_child_that_cannot_be_stopped(tmp_path, monkeypatch):
    source = tmp_path / "medical.db"
    _make_database(source)
    workers = _install_copy_stop_failure(monkeypatch, kill_really=False)
    scheduler = daily.DailyBackupScheduler(
        database_path=str(source), backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"), invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"), role="doctor", worker_timeout_sec=0.5,
    )
    try:
        assert scheduler._run_worker("2026-10-23")["reason"] == "worker_cleanup_pending"
        started = time.monotonic()
        assert scheduler.stop(timeout_sec=0.05) is False
        assert time.monotonic() - started < 0.3
        assert scheduler._process is workers[0]
        assert db_writer_busy(str(tmp_path / "db.lock"))
    finally:
        Path(str(source) + ".exit-child").touch()
        assert scheduler.stop(timeout_sec=3)


def _blocked_cleanup_child(arguments, sender):
    while not Path(arguments["staging_path"] + ".allow-cleanup").exists():
        time.sleep(0.01)
    daily._cleanup_dead_worker_entry(arguments, sender)


def test_unstoppable_cleanup_child_is_owned_and_reused_until_it_finishes(tmp_path, monkeypatch):
    context = multiprocessing.get_context("spawn")
    dead = context.Process(target=time.sleep, args=(0,))
    dead.start()
    dead.join(5)
    assert dead.exitcode == 0
    job = {
        "reservation_path": str(tmp_path / "reservation.lock"),
        "database_lock_path": str(tmp_path / "db.lock"),
        "staging_path": str(tmp_path / "owned.staging"),
        "worker_pid": dead.pid, "job_token": uuid.uuid4().hex,
    }
    Path(job["database_lock_path"]).write_text(json.dumps({
        "host": socket.gethostname(), "pid": dead.pid, "source": daily.DAILY_DATABASE_LOCK_SOURCE,
        "user_id": f"daily-backup-job:{job['job_token']}", "lock_token": uuid.uuid4().hex,
    }), encoding="utf-8")
    Path(job["staging_path"]).write_bytes(b"partial snapshot")
    children = []

    class Context:
        Pipe = staticmethod(context.Pipe)

        @staticmethod
        def Process(**kwargs):
            kwargs["target"] = _blocked_cleanup_child
            child = _FailingStopProcess(context.Process(**kwargs), kill_really=False)
            children.append(child)
            return child

    monkeypatch.setattr(daily.multiprocessing, "get_context", lambda *_args: Context())
    scheduler = daily.DailyBackupScheduler(
        database_path=str(tmp_path / "medical.db"), backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"), invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=job["database_lock_path"], role="doctor",
    )
    scheduler._process, scheduler._process_job = dead, job
    try:
        assert not scheduler._terminate_current_process(timeout_sec=0.3)
        assert scheduler._cleanup_process is children[0]
        assert not scheduler._terminate_current_process(timeout_sec=0.05)
        assert len(children) == 1
        assert scheduler._process_job is job
        assert Path(job["database_lock_path"]).exists()
        Path(job["staging_path"] + ".allow-cleanup").touch()
        children[0].join(5)
        assert scheduler.stop(timeout_sec=3)
        assert Path(job["database_lock_path"]).is_file()
        assert not db_writer_busy(job["database_lock_path"])
        assert not Path(job["staging_path"]).exists()
        assert len(children) == 1
    finally:
        Path(job["staging_path"] + ".allow-cleanup").touch()
        assert scheduler.stop(timeout_sec=3)


def test_unknown_worker_liveness_never_cleans_or_replaces_owner(tmp_path, monkeypatch):
    class UnknownProcess:
        pid = 424242

        def is_alive(self):
            raise OSError("liveness unavailable")

        def terminate(self):
            raise PermissionError("cannot terminate")

        kill = terminate

        def join(self, timeout=None):
            pass

    scheduler = daily.DailyBackupScheduler(
        database_path=str(tmp_path / "medical.db"), backup_dir=str(tmp_path / "backups"),
        health_dir=str(tmp_path / "health"), invalid_dir=str(tmp_path / "invalid"),
        database_lock_path=str(tmp_path / "db.lock"), role="doctor",
    )
    owner = UnknownProcess()
    scheduler._process = owner
    scheduler._process_job = {"worker_pid": owner.pid, "job_token": "unknown-owner"}
    monkeypatch.setattr(scheduler, "_bounded_dead_worker_cleanup", lambda *_a, **_k: pytest.fail("unknown owner cleaned"))
    result = scheduler._run_worker("2026-10-23")
    assert result["reason"] == "worker_cleanup_pending"
    assert scheduler._process is owner
    assert scheduler.get_probe()["worker_state"] == "unknown"


def test_rotation_deletes_only_bounded_metadata_valid_daily_files(tmp_path: Path) -> None:
    source = tmp_path / "medical.db"
    _make_database(source)
    paths = []
    for index, backup_date in enumerate(("2026-10-14", "2026-10-15", "2026-10-16", "2026-10-17")):
        result = daily._perform_daily_backup(_config(tmp_path, backup_date=backup_date))
        path = Path(result["backup_path"])
        stamp = time.time() - (4 - index) * 60
        os.utime(path, (stamp, stamp))
        paths.append(path)

    # Invalid metadata excludes this file from automated deletion.
    Path(f"{paths[0]}.meta.json").write_text("{}", encoding="utf-8")
    config = _config(tmp_path, backup_date="2026-10-17")
    config.update(retention_days=999, max_count=2)
    result = daily._prune_validated_daily_backups(config, str(paths[-1]))

    assert result["deleted"] == 1
    assert paths[0].exists(), "unknown/unvalidated archive must be preserved"
    assert paths[-1].exists(), "newest fully validated archive must be preserved"


def test_environment_disable_is_explicit_and_default_is_enabled(monkeypatch) -> None:
    monkeypatch.delenv(daily.DAILY_BACKUP_ENV, raising=False)
    assert daily.daily_backup_enabled_from_environment()
    monkeypatch.setenv(daily.DAILY_BACKUP_ENV, "0")
    assert not daily.daily_backup_enabled_from_environment()


def test_database_manager_starts_default_scheduler_only_for_network_clinical_role(monkeypatch, tmp_path: Path) -> None:
    created = []

    class FakeScheduler:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def start(self):
            return True

        def get_probe(self):
            return {"enabled": True, "running": True, "status": "scheduled"}

    monkeypatch.delenv(daily.DAILY_BACKUP_ENV, raising=False)
    monkeypatch.setattr(dbm, "DailyBackupScheduler", FakeScheduler)
    manager = dbm.DatabaseManager.__new__(dbm.DatabaseManager)
    manager._runtime_role = "doctor"
    manager.runtime_context = SimpleNamespace(is_network=True, mode="network")
    manager.db_path = str(tmp_path / "medical.db")
    manager.medical_backups_valid_dir = str(tmp_path / "backups")
    manager.medical_backup_health_dir = str(tmp_path / "health")
    manager.medical_invalid_backups_dir = str(tmp_path / "invalid")
    manager.medical_db_lock_path = str(tmp_path / "db.lock")
    manager._daily_backup_scheduler = None

    assert manager._start_daily_backup_scheduler()
    assert created and created[0]["database_path"] == manager.db_path
    assert manager.get_daily_backup_probe()["status"] == "scheduled"

    created.clear()
    manager._runtime_role = "admin"
    manager._daily_backup_scheduler = None
    assert not manager._start_daily_backup_scheduler()
    assert not created
    assert manager.get_daily_backup_probe()["status"] == "disabled_runtime_scope"


def _hold_clinical_intent(path, ready, release):
    from rem_card.app.sqlite_shared import clinical_writer_intent

    with clinical_writer_intent(path):
        ready.set()
        release.wait(10)


@pytest.mark.skipif(os.name != "nt", reason="Windows advisory writer byte")
@pytest.mark.parametrize("during", [False, True])
def test_daily_snapshot_yields_to_another_process(tmp_path, monkeypatch, during):
    config = _config(tmp_path, backup_date="2026-12-20")
    _make_database(tmp_path / "medical.db")
    with sqlite3.connect(config["database_path"]) as db:
        db.execute("INSERT INTO records VALUES (zeroblob(524288))")
    config["copy_pages"] = 16
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    writer = ctx.Process(target=_hold_clinical_intent, args=(config["database_lock_path"], ready, release))
    connect = sqlite3.connect
    steps = []

    class Source(sqlite3.Connection):
        def backup(self, *args, progress, **kwargs):
            def step(status, remaining, total):
                steps.append(remaining)
                if len(steps) == 1:
                    writer.start()
                    assert ready.wait(5)
                progress(status, remaining, total)

            super().backup(*args, progress=step, **kwargs)

    def open_db(*args, **kwargs):
        if kwargs.get("uri"):
            kwargs["factory"] = Source
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", open_db)
    try:
        if not during:
            writer.start()
            assert ready.wait(5)
        with pytest.raises(daily.DailyBackupDeferred, match="clinical_writer_waiting"):
            daily._perform_daily_backup(config)
        assert len(steps) == int(during)
        assert not db_writer_busy(config["database_lock_path"])
        paths = daily._daily_paths(config)
        assert not any(Path(paths[key]).exists() for key in ("done", "staging", "backup", "snapshot_lease"))
    finally:
        release.set()
        if writer.pid:
            writer.join(5)
            assert writer.exitcode == 0


def _exit_at_copy(config):
    def interrupted(event):
        if event["stage"] == "copy":
            os._exit(7)

    daily._perform_daily_backup(config, progress_callback=interrupted)


def test_peer_waits_after_worker_death_then_restores_same_date(tmp_path):
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-12-20")
    worker = multiprocessing.get_context("spawn").Process(target=_exit_at_copy, args=(config,))
    worker.start()
    worker.join(10)
    assert worker.exitcode == 7
    peer = dict(config, role="nurse", job_token=uuid.uuid4().hex)
    assert daily._perform_daily_backup(peer)["reason"] == "shared_backoff"
    schedule = daily._daily_paths(config)["schedule"]
    daily._atomic_json(schedule, {"retry_at": time.time() - 1, "attempt": 1})
    result = daily._perform_daily_backup(peer)
    assert result["reason"] == "created"
    shutil.copyfile(result["backup_path"], tmp_path / "restore.db")
    with sqlite3.connect(tmp_path / "restore.db") as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT value FROM records").fetchone() == ("saved",)


def test_failed_maintenance_retries_without_copy(tmp_path, monkeypatch):
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-12-20")
    assert daily._perform_daily_backup(config)["reason"] == "created"
    config.update(prune_only=True)
    prune = daily._prune_validated_daily_backups
    monkeypatch.setattr(daily, "_bounded_sqlite_copy", lambda *a, **k: pytest.fail("unexpected copy"))

    def fail(*args):
        raise OSError("simulated cleanup failure")

    monkeypatch.setattr(daily, "_prune_validated_daily_backups", fail)
    with pytest.raises(OSError, match="cleanup failure"):
        daily._perform_daily_backup(config)
    assert Path(daily._daily_paths(config)["done"]).exists()
    monkeypatch.setattr(daily, "_prune_validated_daily_backups", prune)
    assert daily._perform_daily_backup(config)["reason"] == "pruned"
    monkeypatch.setattr(daily, "_prune_validated_daily_backups", fail)
    peer = dict(config, role="nurse", prune_only=False)
    assert daily._perform_daily_backup(peer)["prune_status"] == "completed"
    assert daily._perform_daily_backup(config)["pruned"] == 0


@pytest.mark.parametrize("failure", ["disconnect", "digest"])
def test_incomplete_upload_keeps_previous_restore_point(tmp_path, monkeypatch, failure):
    _make_database(tmp_path / "medical.db")
    previous = daily._perform_daily_backup(_config(tmp_path, backup_date="2026-12-19"))
    config = _config(tmp_path, backup_date="2026-12-20")

    def upload(_source, target, **kwargs):
        Path(target).write_bytes(b"partial")
        if failure == "disconnect":
            raise OSError("network interrupted")

    monkeypatch.setattr(daily, "_upload_local_staging", upload)
    with pytest.raises(OSError):
        daily._perform_daily_backup(config)
    paths = daily._daily_paths(config)
    assert not any(Path(paths[key]).exists() for key in ("done", "backup", "publication_staging"))
    assert daily._validated_daily_backup(previous["backup_path"], backup_date="2026-12-19",
                                         source_path=config["database_path"])[0]


def test_peer_repairs_missing_marker_without_new_copy(tmp_path, monkeypatch):
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-12-20")
    paths = daily._daily_paths(config)
    atomic = daily._atomic_json

    def fail_marker(path, payload):
        if path == paths["done"]:
            raise OSError("marker failed")
        atomic(path, payload)

    monkeypatch.setattr(daily, "_atomic_json", fail_marker)
    with pytest.raises(OSError, match="marker failed"):
        daily._perform_daily_backup(config)
    monkeypatch.setattr(daily, "_atomic_json", atomic)
    monkeypatch.setattr(daily, "_bounded_sqlite_copy", lambda *a, **k: pytest.fail("unexpected copy"))
    assert daily._perform_daily_backup(dict(config, role="nurse"))["reason"] == "already_done"
    assert json.loads(Path(paths["done"]).read_text())["sha256"] == _sha(Path(paths["backup"]))


def test_prune_access_failure_is_retryable(tmp_path, monkeypatch):
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-12-20")
    assert daily._perform_daily_backup(config)["reason"] == "created"

    def inaccessible(path):
        raise PermissionError("delayed metadata")

    monkeypatch.setattr(daily.os.path, "getmtime", inaccessible)
    with pytest.raises(PermissionError):
        daily._perform_daily_backup(dict(config, prune_only=True))


def test_same_reservation_name_does_not_freeze_retry_clock(tmp_path):
    _make_database(tmp_path / "medical.db")
    config = _config(tmp_path, backup_date="2026-12-20")
    config.update(deferred_retry_sec=0.1)
    paths = daily._daily_paths(config)
    Path(config["health_dir"]).mkdir()
    with daily._daily_reservation(paths["reservation"], "first") as (_, now):
        assert daily._claim_daily_attempt(config, paths, now) == 0
    time.sleep(0.15)
    with daily._daily_reservation(paths["reservation"], "second") as (_, now):
        assert daily._claim_daily_attempt(config, paths, now) == 0
        assert daily._claim_daily_attempt(config, paths, now) == pytest.approx(0.2, abs=0.001)


def test_slow_progress_is_not_an_overall_deadline(tmp_path, monkeypatch):
    cfg = _config(tmp_path, backup_date="2026-12-29")
    cfg.update(copy_pages=16, copy_budget_sec=0.25)
    _make_database(Path(cfg["database_path"]), "a" * 524288)
    connect = sqlite3.connect

    class Paced(sqlite3.Connection):
        def backup(self, *args, progress, **kwargs):
            def step(*values):
                time.sleep(0.06)
                progress(*values)

            super().backup(*args, progress=step, **kwargs)

    def opened(*args, **kwargs):
        if kwargs.get("uri"):
            kwargs["factory"] = Paced
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", opened)
    started = time.monotonic()
    result = daily._perform_daily_backup(cfg)
    assert time.monotonic() - started > cfg["copy_budget_sec"]
    assert result["reason"] == "created"
    with connect(result["backup_path"]) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT length(value) FROM records").fetchone() == (524288,)


@pytest.mark.parametrize("stage", ["copy", "upload", "verify_upload"])
def test_resumed_input_aborts_before_publication_then_retries(tmp_path, stage):
    cfg = _config(tmp_path, backup_date="2026-12-29")
    cfg["cancelled"] = SimpleNamespace(value=0)
    _make_database(Path(cfg["database_path"]), "a" * 524288)

    def on_progress(event):
        if event["stage"] == stage:
            cfg["cancelled"].value = 1

    with pytest.raises(daily.DailyBackupDeferred, match="foreground_activity:resumed"):
        daily._perform_daily_backup(cfg, progress_callback=on_progress)
    paths = daily._daily_paths(cfg)
    assert not db_writer_busy(cfg["database_lock_path"])
    for key in ("done", "staging", "backup", "snapshot_lease", "reservation", "publication_staging"):
        assert not Path(paths[key]).exists()
    daily._atomic_json(paths["schedule"], {"retry_at": time.time() - 1, "attempt": 1})
    retry = dict(cfg, cancelled=None, job_token=uuid.uuid4().hex)
    assert daily._perform_daily_backup(retry)["reason"] == "created"


def test_idle_gate_requires_ten_minutes_of_application_inactivity(monkeypatch):
    from rem_card.app import foreground_activity as activity

    manager = SimpleNamespace(_maintenance_defer_reason=lambda *a, **k: (None, {}))
    monkeypatch.setattr(activity, "_LAST_USER_INPUT", 0.0)
    monkeypatch.setattr(activity.time, "monotonic", lambda: 1000.0)
    probe = dbm.DatabaseManager._daily_backup_idle_probe
    activity.note_user_input(400.0)
    assert probe(manager) == (True, "idle")
    activity.note_user_input(400.01)
    assert not probe(manager)[0]
    activity.note_user_input(1000.0)
    assert not probe(manager)[0]


def test_spawned_worker_receives_resumed_input_during_gate_wait(tmp_path):
    source = tmp_path / "medical.db"
    _make_database(source)
    lock = FileWriteLock(str(tmp_path / "db.lock"), logger=daily.logger)
    assert lock.acquire("other-writer", "test_busy_writer")
    scheduler = daily.DailyBackupScheduler(
        database_path=str(source), database_lock_path=str(tmp_path / "db.lock"), role="doctor",
        backup_dir=str(tmp_path / "backups"), health_dir=str(tmp_path / "health"),
        invalid_dir=str(tmp_path / "invalid"),
        idle_probe=lambda: scheduler.get_probe().get("current_stage") != "read_wait",
    )
    try:
        result = scheduler._run_worker("2026-12-29")
        assert result["status"] == "deferred"
        assert result["reason"] == "foreground_activity:resumed"
        lock.assert_owned()
        assert not scheduler.get_probe()["worker_alive"]
    finally:
        lock.release()
        scheduler.stop()


def test_local_sqlite_validation_reports_progress_and_distinguishes_cancellation(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.db"
    _make_database(path)
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO records VALUES (?)", (("row",) for _ in range(12000)))
    signal = SimpleNamespace(value=0)
    config = {"cancelled": signal}
    messages = []
    ticks = iter(range(1000))
    monkeypatch.setattr(daily, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(daily, "record_metric", lambda *a, **k: None)
    assert daily._validate_local_snapshot(config, str(path), messages.append, {}) == (True, "ok")
    high_water = {}
    assert len(messages) > 1
    assert all(daily._advanced(m, high_water) for m in messages)
    assert not daily._advanced(messages[-1], high_water)
    assert daily._advanced({"stage": "verify_local", "hash_bytes": 1}, high_water)
    with pytest.raises(daily.DailyBackupDeferred, match="foreground_activity"):
        daily._validate_local_snapshot(config, str(path), lambda _: setattr(signal, "value", 1), {})
    assert validate_sqlite_file(str(path)) == (True, "ok")


@pytest.mark.parametrize("maintenance", [False, True])
def test_existing_backup_hash_progress_yields_without_replacing_valid_file(tmp_path, monkeypatch, maintenance):
    cfg = _config(tmp_path, backup_date="2026-12-29")
    _make_database(Path(cfg["database_path"]), "a" * 2500000)
    backup = Path(daily._perform_daily_backup(cfg)["backup_path"])
    digest = _sha(backup)
    signal = SimpleNamespace(value=0)
    cfg.update(cancelled=signal, prune_only=maintenance)
    stage = "prune" if maintenance else "verify_existing"
    observed = []

    def cancel_after_first_chunk(message):
        if message["stage"] == stage and "hash_bytes" in message:
            observed.append(message["hash_bytes"])
            signal.value = 1

    clock = iter(range(1000))
    with monkeypatch.context() as patch:
        patch.setattr(daily, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time))
        with pytest.raises(daily.DailyBackupDeferred, match="foreground_activity:resumed"):
            daily._perform_daily_backup(cfg, progress_callback=cancel_after_first_chunk)
    assert observed == [1024 * 1024]
    assert _sha(backup) == digest
    signal.value = 0
    assert daily._perform_daily_backup(cfg)["reason"] == ("pruned" if maintenance else "already_done")
