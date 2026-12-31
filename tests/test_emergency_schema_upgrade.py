from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from rem_card.app import unified_db_schema as schema
from rem_card.app.emergency_merge_mode_a import EmergencyModeAMergeService
from rem_card.app.emergency_pending_merge import run_pending_emergency_merge
from rem_card.app.emergency_restore_probe import EmergencyRestoreProbe
from rem_card.app.emergency_row_level_merge import build_row_merge_plan, has_merge_receipt, plan_digest
from rem_card.app.emergency_startup import start_or_resume_emergency_session
from rem_card.app.emergency_validation import compute_file_hash, get_db_schema_version
from rem_card.app.emergency_workflow import authorize_patient_merge
from rem_card.app.unified_preflight import _prepare_local_only_emergency_decision
from rem_card.data.dao.db_manager import DatabaseManager
from scripts.regression_checks.emergency_merge import _write_restore_probe_client_policy
from scripts.regression_checks.emergency_standby import _prepare_emergency_standby_manager_fixture


def _legacy_standby(tmp_path, operblock, *, version=30):
    manager, medical, settings = _prepare_emergency_standby_manager_fixture(str(tmp_path))
    network = Path(medical).parent
    for folder in ("backup_health", "session_locks", "locks"):
        (network / folder).mkdir()
    _write_restore_probe_client_policy(str(network / "config" / "client_policy.json"))
    with closing(sqlite3.connect(medical)) as conn, conn:
        if version < 32:
            for name in schema.receipt_history.TRIGGERS:
                conn.execute(f'DROP TRIGGER "{name}"')
            conn.execute("DELETE FROM meta WHERE key GLOB 'receipt_history_*'")
            conn.execute("DELETE FROM schema_migrations WHERE version > ? AND version < 1000", (version,))
            conn.execute("UPDATE meta SET value=? WHERE key=?", (version, schema.SCHEMA_FASTPATH_META_KEY))
        if operblock:
            conn.execute("INSERT INTO schema_migrations(version,note) VALUES(?,'operblock')", (operblock,))
        legacy = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    result = manager.create_or_refresh_standby(forced=True)
    assert result.ok, result.reason
    manager.store.write_standby_metadata(replace(result.metadata, schema_version=legacy))
    return manager.store, dict(source_medical_db_path=medical, source_settings_db_path=settings,
                               network_baza_dir=str(network))


@pytest.mark.parametrize("operblock,resume", [(0, False), (1012, False), (1013, True), (1012, True)])
@pytest.mark.parametrize("remote_version", [30, 31, 32])
def test_legacy_emergency_to_reviewed_merge(tmp_path, operblock, resume, remote_version):
    store, paths = _legacy_standby(tmp_path, operblock)
    remote = paths["source_medical_db_path"]
    if resume:
        old = store.create_active_session_from_standby(store.read_standby_metadata())
        store.write_active_session(replace(old, schema_version=operblock))
    decision = _prepare_local_only_emergency_decision("nurse", store.resolve_root())
    assert decision.allowed, decision.technical_reason
    session = start_or_resume_emergency_session(decision)
    assert session.resumed is resume
    meta = session.metadata
    ctx = session.runtime_context
    assert ctx.mode == "emergency" and Path(ctx.medical_db_path).is_relative_to(tmp_path)
    db = DatabaseManager(ctx.medical_db_path, ctx.medical_db_path, runtime_context=ctx, role="nurse")
    assert db.close(timeout_sec=5)
    assert get_db_schema_version(meta.local_db_path) == 32
    assert get_db_schema_version(meta.base_snapshot_path) == 30
    if remote_version == 31:
        with closing(sqlite3.connect(remote)) as conn, conn:
            conn.execute("INSERT INTO schema_migrations(version,note) VALUES(31,'previous')")
            conn.execute("UPDATE meta SET value=31 WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,))
    if remote_version < 32:
        legacy = EmergencyModeAMergeService(role="nurse", runtime_context=ctx, store=store, **paths)
        check = legacy._validate_remote_unchanged(meta, legacy._network_context(), whole_file=True)
        assert check["code"] == "schema_incompatible"
    with closing(sqlite3.connect(meta.local_db_path)) as conn, conn:
        conn.execute("INSERT INTO vitals(admission_id, datetime, pulse) VALUES(1,'2026-06-01T08:10:00',76)")
    if remote_version == 32:
        with closing(sqlite3.connect(remote)) as conn, conn:
            schema.ensure_unified_schema(conn)
    probe = EmergencyRestoreProbe(role="nurse", runtime_context=ctx, store=store, session_metadata=meta,
                                  success_rounds_required=1, **paths)
    try:
        status = probe.run_probe_once()
        assert status["merge_ready"], status
        probe.mark_merge_ready()
    finally:
        probe.release_network_emergency_role_marker()
    plan = build_row_merge_plan(base_db_path=meta.base_snapshot_path, local_db_path=meta.local_db_path,
                                remote_db_path=remote, selected_admission_ids=[1], authoritative=True)
    assert plan.ok, plan.blockers
    digest = plan_digest(plan)
    authorize_patient_merge(store, meta.emergency_session_id, {"selected_admission_ids": [1], "plan_digest": digest})
    assert compute_file_hash(meta.base_snapshot_path) == meta.base_snapshot_hash
    result = run_pending_emergency_merge(root=store.resolve_root(), **paths)
    assert result.ok and result.attempted, (result.error, result.details.get("blockers"))
    assert has_merge_receipt(remote, meta.emergency_session_id, digest)
    assert not run_pending_emergency_merge(root=store.resolve_root(), **paths).attempted
    assert get_db_schema_version(remote) == remote_version
    with closing(sqlite3.connect(remote)) as conn:
        assert conn.execute("SELECT admission_id,pulse FROM vitals").fetchall() == [(1, 76)]
        assert conn.execute("SELECT count(*) FROM emergency_merge_receipts").fetchone() == (1,)


def test_mismatched_legacy_version_is_not_trusted(tmp_path):
    store, _ = _legacy_standby(tmp_path, 1012)
    metadata = store.read_standby_metadata()
    store.write_standby_metadata(replace(metadata, schema_version=1013))
    assert not _prepare_local_only_emergency_decision("nurse", store.resolve_root()).allowed
    store.write_standby_metadata(replace(metadata, medical_db_hash="invalid"))
    assert not _prepare_local_only_emergency_decision("nurse", store.resolve_root()).allowed
    store.write_standby_metadata(replace(metadata, medical_db_hash=""))
    assert not _prepare_local_only_emergency_decision("nurse", store.resolve_root()).allowed
    store.write_standby_metadata(metadata)
    with closing(sqlite3.connect(metadata.medical_db_path)) as conn, conn:
        conn.execute("UPDATE patients SET first_name='Changed'")
    assert not _prepare_local_only_emergency_decision("nurse", store.resolve_root()).allowed


def test_invalid_active_schema_metadata_blocks_resume(tmp_path):
    store, _ = _legacy_standby(tmp_path, 1013)
    meta = store.create_active_session_from_standby(store.read_standby_metadata())
    for version in (None, "bad", 1012, 31):
        store.write_active_session(replace(meta, schema_version=version))
        decision = _prepare_local_only_emergency_decision("nurse", store.resolve_root())
        assert not decision.allowed and decision.status == "active_session_invalid"


@pytest.mark.parametrize("base_version", [30, 31, 32])
def test_incompatible_remote_blocks_merge_at_final_recheck(tmp_path, base_version):
    store, paths = _legacy_standby(tmp_path, 1012, version=base_version)
    meta = store.create_active_session_from_standby(store.read_standby_metadata())
    service = EmergencyModeAMergeService(role="nurse", store=store, **paths,
                                         runtime_context=store.build_active_runtime_context(meta.emergency_session_id))
    context = service._network_context()
    with closing(sqlite3.connect(paths["source_medical_db_path"])) as conn:
        schema.ensure_unified_schema(conn)
        conn.commit()
        assert service._validate_remote_unchanged(meta, context)["ok"]
        if base_version == 32:
            conn.execute("INSERT INTO schema_migrations(version,note) VALUES(1013,'operblock')")
            conn.commit()
            assert service._validate_remote_unchanged(meta, context)["ok"]
            assert service._validate_remote_unchanged(meta, context, whole_file=True)["code"] == "schema_incompatible"
        for sql in ("INSERT INTO schema_migrations(version,note) VALUES(33,'future')",
                    "UPDATE meta SET value=33 WHERE key='unified_schema_fastpath_rev'",
                    f'DROP TRIGGER "{schema._AUDIT_CHANGE_TRIGGERS[0]}"'):
            conn.execute("BEGIN")
            conn.execute(sql)
            conn.commit()
            check = service._validate_remote_unchanged(meta, context)
            assert check["code"] == "schema_incompatible"
            conn.execute("DELETE FROM schema_migrations WHERE version=33")
            conn.execute("UPDATE meta SET value=32 WHERE key=?", (schema.SCHEMA_FASTPATH_META_KEY,))
            conn.commit()
