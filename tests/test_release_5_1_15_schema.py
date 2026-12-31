"""Upgrade a healthy 28 DB without rebuilding clinical storage."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from rem_card.app import client_build_profile, schema_migration_guard, startup_db_guard
from rem_card.app import unified_db_schema as schema


@pytest.fixture
def database_28(tmp_path, monkeypatch):
    monkeypatch.setattr(client_build_profile, "NO_DATABASE_UPGRADES", False)
    monkeypatch.setattr(schema_migration_guard, "APP_VERSION", "5.1.15")
    monkeypatch.setattr(startup_db_guard, "APP_VERSION", "5.1.15")
    monkeypatch.setattr(startup_db_guard, "REQUIRED_CLIENT_POLICY_VERSION", "5.1.15")
    path = tmp_path / "medical.db"
    connection = sqlite3.connect(path)
    schema.ensure_unified_schema(connection)
    for name in (*schema.AUDIT_HISTORY_TRIGGERS, *schema.receipt_history.TRIGGERS):
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute("DELETE FROM meta WHERE key IN ('audit_history_generation','audit_history_max_id')")
    connection.execute("DELETE FROM meta WHERE key GLOB 'receipt_history_*'")
    connection.execute("DELETE FROM schema_migrations WHERE version > 28")
    connection.execute("UPDATE meta SET value=28 WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,))
    connection.execute("INSERT INTO patients(full_name) VALUES ('synthetic release migration')")
    connection.execute(
        "INSERT INTO admissions(patient_id,bed_number,history_number,admission_datetime) "
        "VALUES(1,1,'synthetic','2026-10-30 08:00:00')"
    )
    connection.commit()
    policy = tmp_path / "config" / "client_policy.json"
    policy.parent.mkdir()
    policy.write_text(json.dumps({"min_client_version": "5.1.11", "custom": True}), encoding="utf-8")
    kwargs = dict(db_path=str(path), backup_dir=str(tmp_path / "backups"),
                  policy_path=str(policy), lock_path=str(tmp_path / "db.lock"))
    try:
        yield connection, policy, kwargs
    finally:
        connection.close()


def _clinical_content(connection):
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('meta','schema_migrations') "
        "ORDER BY name"
    )]
    return {table: connection.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall() for table in tables}


def test_schema_28_upgrade_adds_only_history_tracking_and_metadata_after_verified_backup(database_28):
    connection, policy, kwargs = database_28
    before = _clinical_content(connection)
    objects = connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    statements = []
    connection.set_trace_callback(statements.append)
    result = schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    connection.set_trace_callback(None)
    assert result.migrated and result.policy_updated
    assert schema.is_unified_schema_ready(connection)
    assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (32,)
    assert connection.execute("SELECT value FROM meta WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,)).fetchone() == (32,)
    assert _clinical_content(connection) == before
    upgraded = connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    assert [row for row in upgraded if row[1] not in (*schema.AUDIT_HISTORY_TRIGGERS, *schema.receipt_history.TRIGGERS)] == objects
    assert len(upgraded) == len(objects) + 3 + len(schema.receipt_history.TRIGGERS)
    assert not any(sql.lstrip().upper().startswith(("CREATE TABLE", "ALTER ", "DROP ", "VACUUM")) for sql in statements)
    persisted_policy = json.loads(policy.read_text(encoding="utf-8"))
    assert persisted_policy["min_client_version"] == "5.1.15"
    assert persisted_policy["custom"] is True
    with sqlite3.connect(result.backup_path) as backup:
        assert backup.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert backup.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (28,)
        assert _clinical_content(backup) == before
    assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    after = list(connection.iterdump())
    backups = list(Path(kwargs["backup_dir"]).glob("*.db"))
    again = schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    assert not again.migrated and not again.policy_updated
    assert list(connection.iterdump()) == after
    assert list(Path(kwargs["backup_dir"]).glob("*.db")) == backups


def test_failed_metadata_upgrade_rolls_back_and_preserves_old_backup(database_28, monkeypatch):
    connection, policy, kwargs = database_28
    before = list(connection.iterdump())
    original = schema._set_meta_int_value

    def fail_after_marker(conn, key, value):
        original(conn, key, value)
        if key == schema.SCHEMA_FASTPATH_META_KEY and value == 32:
            raise sqlite3.OperationalError("synthetic metadata failure")

    monkeypatch.setattr(schema, "_set_meta_int_value", fail_after_marker)
    with pytest.raises(sqlite3.OperationalError, match="metadata failure"):
        schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    assert not connection.in_transaction
    assert list(connection.iterdump()) == before
    # A failed migration deliberately keeps the raised access floor: an older
    # client must not race an incomplete upgrade. A corrected new client retries.
    assert json.loads(policy.read_text(encoding="utf-8"))["min_client_version"] == "5.1.15"
    backups = list(Path(kwargs["backup_dir"]).glob("*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (28,)


def test_no_upgrade_build_rejects_schema_28_without_any_changes(database_28, monkeypatch):
    connection, policy, kwargs = database_28
    before, policy_before = list(connection.iterdump()), policy.read_bytes()
    monkeypatch.setattr(client_build_profile, "NO_DATABASE_UPGRADES", True)
    with pytest.raises(RuntimeError, match="schema incompatible"):
        schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    assert list(connection.iterdump()) == before
    assert policy.read_bytes() == policy_before
    assert not Path(kwargs["backup_dir"]).exists()


def test_upgrade_31_preserves_existing_receipts_and_no_upgrade_profile(database_28, monkeypatch):
    connection, policy, kwargs = database_28
    schema.ensure_unified_schema(connection)
    for name in schema.receipt_history.TRIGGERS:
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute("DELETE FROM meta WHERE key GLOB 'receipt_history_*'")
    connection.execute("DELETE FROM schema_migrations WHERE version=32")
    connection.execute("UPDATE meta SET value=31 WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,))
    connection.execute("INSERT INTO runtime_write_receipts(operation_id,source,node_id) VALUES('old','qa','qa')")
    connection.commit()
    policy.write_text(json.dumps({"min_client_version": "5.1.15"}), encoding="utf-8")
    before = list(connection.iterdump())
    with monkeypatch.context() as disabled:
        disabled.setattr(client_build_profile, "NO_DATABASE_UPGRADES", True)
        assert not schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs).migrated
        assert list(connection.iterdump()) == before
    result = schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    assert result.migrated and schema.is_unified_schema_ready(connection)
    with sqlite3.connect(result.backup_path) as backup:
        assert list(backup.iterdump()) == before
        assert _clinical_content(backup) == _clinical_content(connection)
    assert connection.execute("SELECT value FROM meta WHERE key='receipt_history_seq'").fetchone() == (0,)


@pytest.mark.parametrize("client", ["5.1.11", "5.1.12", "5.1.13", "5.1.14"])
def test_previous_clients_are_blocked_by_mandatory_515_policy(database_28, monkeypatch, client):
    connection, policy, kwargs = database_28
    schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    before = list(connection.iterdump())
    monkeypatch.setattr(startup_db_guard, "APP_VERSION", client)
    with pytest.raises(startup_db_guard.StartupPolicyError, match="устарела"):
        startup_db_guard._load_or_create_client_policy(str(policy.parent.parent), None)
    assert list(connection.iterdump()) == before


def test_operblock_cannot_mask_missing_medical_migration(database_28):
    connection, _, kwargs = database_28
    schema.ensure_unified_schema(connection)
    connection.execute("DELETE FROM schema_migrations WHERE version=32")
    connection.execute("INSERT INTO schema_migrations(version,note) VALUES(1012,'operblock')")
    connection.execute("UPDATE meta SET value=32 WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,))
    connection.commit()
    assert not schema.is_unified_schema_ready(connection)
    before = _clinical_content(connection)
    meta = connection.execute("SELECT * FROM meta ORDER BY key").fetchall()
    result = schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    assert result.migrated and Path(result.backup_path).exists()
    assert connection.execute("SELECT version FROM schema_migrations WHERE version>=30 ORDER BY version").fetchall() == [
        (30,), (31,), (32,), (1012,)]
    assert connection.execute("SELECT * FROM meta ORDER BY key").fetchall() == meta
    assert _clinical_content(connection) == before
    assert not schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs).migrated


@pytest.mark.parametrize("future_marker", [True, False])
def test_future_medical_schema_is_never_downgraded(database_28, future_marker):
    connection, policy, kwargs = database_28
    schema.ensure_unified_schema(connection)
    if future_marker:
        connection.execute("UPDATE meta SET value=33 WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,))
    else:
        connection.execute("INSERT INTO schema_migrations(version,note) VALUES(33,'future')")
    connection.commit()
    before = list(connection.iterdump()), policy.read_bytes()
    with pytest.raises(RuntimeError, match="schema incompatible"):
        schema_migration_guard.ensure_unified_schema_with_migration_backup(connection, **kwargs)
    assert (list(connection.iterdump()), policy.read_bytes()) == before
