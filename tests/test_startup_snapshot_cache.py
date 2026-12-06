"""Focused safety tests for persistent startup snapshot reuse."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from rem_card.app import startup_snapshot as snapshots
from rem_card.app import startup_snapshot_cache as cache
from rem_card.app.role_admission import ADMISSION_TTL_SEC


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    from rem_card.app import runtime_paths

    monkeypatch.setattr(runtime_paths, "get_local_cache_dir", lambda: str(tmp_path / "cache"))
    secret = b"synthetic user-bound protector"

    def seal(value: bytes) -> bytes:
        return hmac.new(secret, value, hashlib.sha256).digest() + value

    def unseal(value: bytes) -> bytes | None:
        if len(value) < 32:
            return None
        signature, plain = value[:32], value[32:]
        return plain if hmac.compare_digest(signature, hmac.new(secret, plain, hashlib.sha256).digest()) else None

    monkeypatch.setattr(cache, "_seal", seal)
    monkeypatch.setattr(cache, "_unseal", unseal)
    yield
    for path in list(snapshots._owned_workspaces):
        snapshots.discard({"workspace": path})


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "central" / "archiv" / "rao_journal.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE example(id INTEGER PRIMARY KEY, value TEXT);
            INSERT INTO example VALUES (1, 'sample');
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES ('db_cycle_started_at', 'cycle-a');
            INSERT INTO meta VALUES ('unified_schema_fastpath_rev', 'revision-a');
            CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY);
            INSERT INTO schema_migrations VALUES (26);
            CREATE TABLE change_log(
                id INTEGER PRIMARY KEY,
                entity_name TEXT NOT NULL,
                entity_id INTEGER,
                admission_id INTEGER,
                action TEXT NOT NULL,
                changed_at TEXT,
                changed_by TEXT,
                version INTEGER
            );
        """)
    return path


def checked(source) -> dict:
    workspace = snapshots.create_workspace()
    ok, result, corrupt = snapshots.check_snapshot(str(source), workspace)
    assert ok, result
    assert not corrupt
    return json.loads(result)


def test_next_startup_reuses_persisted_validated_master(source):
    first = checked(source)
    snapshots.discard(first["snapshot"])

    second = checked(source)

    assert first["sync_mode"] == "full"
    assert second["sync_mode"] == "cache"
    assert second["full_checked_at_epoch"] == first["full_checked_at_epoch"]
    assert first["snapshot"]["source_stamp"]
    assert second["snapshot"]["source_stamp"] == first["snapshot"]["source_stamp"]
    with closing(sqlite3.connect(second["snapshot"]["path"])) as conn:
        assert conn.execute("SELECT value FROM example").fetchone() == ("sample",)


def test_writer_busy_uses_original_admission_without_publishing_a_replica(source, monkeypatch):
    from rem_card.app import startup_db_guard as guard
    from rem_card.app.sqlite_shared import FileWriteLock

    first = checked(source)
    lock = FileWriteLock(str(source.with_name("db.lock")))
    assert lock.acquire("synthetic-nurse", "nurse_order_mark")
    monkeypatch.setattr(guard, "_check_quick_direct", lambda *a, **k: pytest.fail("live check"))
    try:
        # A normal committed clinical change can leave the cached reader
        # behind but still permits reusing the original health admission.
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("UPDATE example SET value='changed' WHERE id=1")
        result = checked(source)
    finally:
        assert lock.release()
    assert result["sync_mode"] == "cache_admission"
    assert result["admission"] == first["admission"]
    assert result["full_checked_at_epoch"] == first["full_checked_at_epoch"]
    assert result["snapshot"] is None


@pytest.mark.parametrize("change", ["schema", "cycle", "rotation", "expiry"])
def test_writer_busy_never_admits_if_receipt_became_invalid(source, monkeypatch, change):
    from rem_card.app import local_replica_worker as worker, startup_db_guard as guard

    first = checked(source)

    def writer_became_busy(*args, **kwargs):
        with closing(sqlite3.connect(source)) as conn, conn:
            if change == "schema":
                conn.execute("CREATE TABLE replaced(value TEXT)")
            if change == "cycle":
                conn.execute("UPDATE meta SET value='cycle-b' WHERE key='db_cycle_started_at'")
        if change == "rotation":
            source.with_name("db_rotation.lock").touch()
        if change == "expiry":
            monkeypatch.setattr(snapshots, "time", SimpleNamespace(
                time=lambda: first["full_checked_at_epoch"] + ADMISSION_TTL_SEC))
        raise worker.LocalReplicaWriterBusy()

    monkeypatch.setattr(worker, "_sync_snapshot_with_network_lease", writer_became_busy)
    monkeypatch.setattr(guard, "_check_quick_direct", lambda *a, **k: pytest.fail("live check"))
    ok, result, corrupt = snapshots.check_snapshot(str(source), snapshots.create_workspace())
    assert not ok and not corrupt
    assert "database is locked" in result


def test_unchanged_warm_entry_preserves_the_authenticated_master(source):
    first = checked(source)
    db_path, manifest_path = cache.cache_paths(str(source))
    before = [(os.stat(path).st_mtime_ns, cache._digest(path))
              for path in (db_path, manifest_path)]
    snapshots.discard(first["snapshot"])

    second = checked(source)

    assert second["sync_mode"] == "cache"
    assert second["full_checked_at_epoch"] == first["full_checked_at_epoch"]
    assert [(os.stat(path).st_mtime_ns, cache._digest(path))
            for path in (db_path, manifest_path)] == before
    assert second["snapshot"]["sha256"] == snapshots._digest(second["snapshot"]["path"])


def test_changed_source_still_publishes_an_updated_authenticated_master(source):
    first = checked(source)
    snapshots.discard(first["snapshot"])
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("UPDATE example SET value='changed' WHERE id=1")

    second = checked(source)
    persisted = cache.load(str(source), ttl_sec=ADMISSION_TTL_SEC)

    assert second["sync_mode"] == "delta"
    assert second["full_checked_at_epoch"] == first["full_checked_at_epoch"]
    assert persisted["state"] == second["snapshot"]["state"]
    assert persisted["source_stamp"] == second["snapshot"]["source_stamp"]
    with closing(sqlite3.connect(persisted["path"])) as conn:
        assert conn.execute("SELECT value FROM example").fetchone() == ("changed",)


def test_original_ttl_is_not_renewed_by_cache_reuse(source, monkeypatch):
    first = checked(source)
    original = first["full_checked_at_epoch"]
    snapshots.discard(first["snapshot"])
    monkeypatch.setattr(cache.time, "time", lambda: original + ADMISSION_TTL_SEC - 1)
    second = checked(source)
    assert second["sync_mode"] == "cache"
    assert second["full_checked_at_epoch"] == original
    snapshots.discard(second["snapshot"])

    monkeypatch.setattr(cache.time, "time", lambda: original + ADMISSION_TTL_SEC)
    assert checked(source)["sync_mode"] == "full"


def test_ttl_expiring_during_changed_master_persistence_retries_full_snapshot(source, monkeypatch):
    first = checked(source)
    snapshots.discard(first["snapshot"])
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("UPDATE example SET value='changed' WHERE id=1")
    clock = [first["full_checked_at_epoch"] + ADMISSION_TTL_SEC - 1]
    monkeypatch.setattr(cache.time, "time", lambda: clock[0])
    original_store = cache.store
    calls = []

    def store_then_expire(*args, **kwargs):
        result = original_store(*args, **kwargs)
        calls.append(kwargs["full_checked_at_epoch"])
        if len(calls) == 1:
            clock[0] += 2
        return result

    monkeypatch.setattr(cache, "store", store_then_expire)
    result = checked(source)
    assert result["sync_mode"] == "full"
    assert result["full_checked_at_epoch"] == clock[0]
    assert len(calls) == 2


def test_ttl_expiring_during_final_manifest_retries_full_snapshot(source, monkeypatch):
    first = checked(source)
    snapshots.discard(first["snapshot"])
    clock = [first["full_checked_at_epoch"] + ADMISSION_TTL_SEC - 1]
    monkeypatch.setattr(cache.time, "time", lambda: clock[0])
    original_digest = snapshots._digest
    calls = []

    def digest_then_expire(path):
        result = original_digest(path)
        calls.append(path)
        if len(calls) == 1:
            clock[0] += 2
        return result

    monkeypatch.setattr(snapshots, "_digest", digest_then_expire)
    result = checked(source)
    assert result["sync_mode"] == "full"
    assert result["full_checked_at_epoch"] == clock[0]
    assert len(calls) == 2


def test_guard_retries_full_scan_if_cache_expires_after_child_returns(monkeypatch):
    from types import SimpleNamespace
    from rem_card.app import startup_db_guard as guard
    original = 1000.0
    clock = original + ADMISSION_TTL_SEC
    monkeypatch.setattr(cache.time, "time", lambda: clock)
    runner = SimpleNamespace(full_checked_at_epoch=original, force_full_scan=False)
    calls = []

    def full_check(path, **kwargs):
        assert runner.force_full_scan
        calls.append(path)
        runner.full_checked_at_epoch = None
        return True, "ok", False

    monkeypatch.setattr(guard, "_check_quick_with_retries", full_check)
    retry, checked_monotonic, checked_epoch = guard._startup_full_check_times(
        runner, "synthetic.db", baza_dir="synthetic", role="doctor")
    assert retry == (True, "ok", False)
    assert checked_epoch == clock and checked_monotonic <= guard.time.monotonic()
    assert calls == ["synthetic.db"] and runner.force_full_scan is False


def test_guard_never_renews_an_expired_receipt_if_runner_ignores_full_retry(monkeypatch):
    from types import SimpleNamespace
    from rem_card.app import startup_db_guard as guard
    runner = SimpleNamespace(full_checked_at_epoch=1000.0)
    monkeypatch.setattr(cache.time, "time", lambda: 1000.0 + ADMISSION_TTL_SEC)
    monkeypatch.setattr(guard, "_check_quick_with_retries", lambda *a, **k: (True, "ok", False))
    retry, _, _ = guard._startup_full_check_times(runner, "synthetic.db", baza_dir="synthetic", role="doctor")
    assert retry[0] is False


@pytest.mark.parametrize("change", ["identity", "schema", "migration", "cycle", "quarantine"])
def test_live_source_safety_change_denies_cache_reuse(source, change):
    first = checked(source)
    snapshots.discard(first["snapshot"])
    if change == "identity":
        replacement = source.with_name("replacement.db")
        replacement.write_bytes(source.read_bytes())
        os.replace(replacement, source)
    elif change == "quarantine":
        (source.parent.parent / "quarantine").mkdir()
    else:
        with closing(sqlite3.connect(source)) as conn, conn:
            if change == "schema":
                conn.execute("CREATE TABLE added(id INTEGER PRIMARY KEY)")
            elif change == "migration":
                conn.execute("INSERT INTO schema_migrations VALUES (27)")
            else:
                conn.execute("UPDATE meta SET value='cycle-b' WHERE key='db_cycle_started_at'")

    assert checked(source)["sync_mode"] == "full"


@pytest.mark.parametrize("target", ["database", "manifest"])
def test_cache_tampering_fails_closed_to_full_snapshot(source, target):
    first = checked(source)
    snapshots.discard(first["snapshot"])
    db_path, manifest_path = cache.cache_paths(str(source))
    tampered = db_path if target == "database" else manifest_path
    with open(tampered, "ab") as handle:
        handle.write(b"tampered")

    assert checked(source)["sync_mode"] == "full"


def test_unavailable_manifest_protection_disables_reuse_without_blocking_admission(source, monkeypatch):
    first = checked(source)
    snapshots.discard(first["snapshot"])
    monkeypatch.setattr(cache, "_unseal", lambda value: None)
    monkeypatch.setattr(cache, "_seal", lambda value: None)

    result = checked(source)

    assert result["sync_mode"] == "full"
    assert result["snapshot"] is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI is required")
def test_windows_dpapi_round_trip_and_tamper_rejection():
    plain = b'{"format":1,"proof":"synthetic"}'
    sealed = cache._crypt(plain, protect=True)

    assert sealed and sealed != plain
    assert cache._crypt(sealed, protect=False) == plain
    tampered = bytearray(sealed)
    tampered[len(tampered) // 2] ^= 0x01
    assert cache._crypt(bytes(tampered), protect=False) is None
