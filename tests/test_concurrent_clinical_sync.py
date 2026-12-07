from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rem_card.app.local_replica_sync import LocalReplicaSync
from rem_card.app.local_replica_worker import database_write_lock_path
from rem_card.app.sqlite_shared import SQLiteWriteController, configure_connection
from rem_card.app.unified_db_schema import ensure_unified_schema
from rem_card.data.dao.orders_dao import OrdersDAO
from rem_card.data.dto.remcard_dto import OrderDTO
from rem_card.services.order_domain_service import OrderDomainService
from rem_card.services.order_service import OrderService
from rem_card.data.dao.fluids_dao import FluidsDAO
from rem_card.data.dao.patient_dao import PatientDAO
from rem_card.data.dao.vitals_dao import VitalsDAO
from rem_card.data.dto.remcard_dto import VitalDTO
from rem_card.services.card_entry_undo import UndoSelectionChanged, preview_card_entry_undo, undo_card_entry
from rem_card.services.diet_service import OralIntakeService
from rem_card.data.dao.diet_dao import OralIntakeDAO
from rem_card.services.fluid_service import FluidService
from rem_card.services.vital_service import VitalService


SHIFT = datetime(2026, 10, 20, 8, 0)


class ClinicalConnection:
    """Small DatabaseManager-compatible facade backed by one real connection."""

    def __init__(self, path: Path, *, before_commit=None):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        configure_connection(self.conn, profile="network")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self._before_commit = before_commit
        lock_path = Path(database_write_lock_path(str(self.path)))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.controller = SQLiteWriteController(
            str(self.path), str(lock_path), f"clinical-test:{id(self)}", retry_delay_ms=10
        )

    @contextmanager
    def remcard_transaction(self, *, source="clinical-test", **_kwargs):
        with self.controller.transaction(self.conn, source=source) as cursor:
            yield cursor
            if self._before_commit is not None:
                self._before_commit()

    def fetch_one_remcard(self, query, params=(), **_kwargs):
        return self.conn.execute(query, params).fetchone()

    def fetch_all_remcard(self, query, params=(), **_kwargs):
        return self.conn.execute(query, params).fetchall()

    def execute_remcard(self, query, params=(), **_kwargs):
        return self.conn.execute(query, params)

    def run_write_operation(self, operation, *, source="test", **_kwargs):
        with self.remcard_transaction(source=source) as cursor:
            return operation(cursor)

    def run_read_operation(self, operation, *, source):
        with closing(self.conn.cursor()) as cursor:
            return operation(cursor)

    def close(self):
        self.conn.close()


def _domain(database: ClinicalConnection) -> OrderDomainService:
    service = OrderDomainService(database)
    service._legacy_statuses_sanitized = True
    return service


@pytest.mark.parametrize("section", ["vitals", "fluids"])
def test_shared_card_undo_revalidates_the_confirmed_entry(section, tmp_path):
    path = tmp_path / "remcard.db"
    _seed_database(path, order_count=0)

    def service(db, role):
        db._runtime_role = role
        vital = VitalService(VitalsDAO(db), PatientDAO(db))
        return vital if section == "vitals" else FluidService(FluidsDAO(db), vital)

    def save(client, admission_id, hour, value, role):
        if section == "vitals":
            client.add_vital_from_card(VitalDTO(None, admission_id, SHIFT.replace(hour=hour),
                                                pulse=value, last_modified_by=role),
                                       SHIFT, force=False, allow_inactive=False)
        else:
            client.upsert_hourly_output(admission_id, SHIFT, hour, "urine", value)

    def preview(client, admission_id=1):
        lookup = client.preview_vital_undo if section == "vitals" else client.preview_hourly_output_undo
        return lookup(admission_id)

    def undo(client, token):
        action = client.undo_latest_vital if section == "vitals" else client.undo_latest_hourly_output
        action(1, token)

    value_column = "pulse" if section == "vitals" else "urine"
    with closing(ClinicalConnection(path)) as doctor, closing(ClinicalConnection(path)) as nurse:
        doctor_service, nurse_service = service(doctor, "doctor"), service(nurse, "nurse")
        doctor.conn.execute("INSERT INTO patients(id, full_name) VALUES(2, 'Другой пациент')")
        doctor.conn.execute(
            """INSERT INTO admissions(id, patient_id, bed_number, history_number, admission_datetime)
               VALUES(2, 2, 2, 'SYNTHETIC-2', ?)""", (SHIFT.isoformat(),)
        )
        save(doctor_service, 1, 11, 80, "doctor")
        first = preview(doctor_service)
        # A backdated save still wins. Another admission's later save does not.
        save(nurse_service, 1, 10, 90, "nurse")
        added = preview(doctor_service)
        save(nurse_service, 2, 10, 100, "nurse")
        assert preview(doctor_service)["token"] == added["token"]
        with pytest.raises(UndoSelectionChanged):
            undo(doctor_service, first["token"])
        assert "10:00" in added["description"] and "90" in added["description"]
        save(nurse_service, 1, 10, 91, "nurse")
        edited = preview(doctor_service)
        assert "91 → 90" in edited["description"]

    barrier = threading.Barrier(2)

    def confirm(role):
        with closing(ClinicalConnection(path)) as db:
            reopened = service(db, role)
            assert preview(reopened)["token"] == edited["token"]
            barrier.wait(timeout=5)
            try:
                undo(reopened, edited["token"])
            except UndoSelectionChanged:
                return "stale"
            return "applied"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, ("doctor", "nurse"))) == ["applied", "stale"]

    with closing(ClinicalConnection(path)) as db:
        reopened = service(db, "doctor")
        assert [row[0] for row in db.conn.execute(
            f"SELECT {value_column} FROM {section} WHERE admission_id = 1 ORDER BY id"
        )] == [80, 90]
        fresh = preview(reopened)
        assert fresh["token"][0] == added["token"][0] and fresh["token"] != added["token"]
        undo(reopened, fresh["token"])
        assert [tuple(row) for row in db.conn.execute(
            f"SELECT admission_id, {value_column} FROM {section} ORDER BY id"
        )] == [(1, 80), (2, 100)]
        assert db.conn.execute(
            "SELECT COUNT(*) FROM medical_audit_log WHERE action_type = 'undo' AND table_name = ?",
            (section,),
        ).fetchone()[0] == 2


def test_shared_oral_undo_restores_manual_delete_before_earlier_edit(tmp_path):
    path = tmp_path / "remcard.db"
    _seed_database(path, order_count=0)
    with closing(ClinicalConnection(path)) as db:
        db._runtime_role = "doctor"
        vitals = VitalService(VitalsDAO(db), PatientDAO(db))
        nutrition = OralIntakeService(OralIntakeDAO(db), vitals)
        prior = nutrition.create_fact(1, SHIFT, 100, actor="nurse")
        latest = nutrition.update_fact(prior.id, SHIFT, 120, actor="doctor", expected_version=prior.version)
        nutrition.delete_fact(latest.id, expected_version=latest.version)
        table = "oral_intake_events"
        removed = preview_card_entry_undo(db, 1, table)
        assert removed["current"] is None
        undo_card_entry(db, 1, table, removed["token"], "nurse")
        edited = preview_card_entry_undo(db, 1, table)
        assert "120 → 100" in edited["description"]
        undo_card_entry(db, 1, table, edited["token"], "nurse")
        assert db.conn.execute("SELECT id, amount_ml FROM oral_intake_events").fetchone()[:] == (prior.id, 100)


def _seed_database(path: Path, *, order_count: int = 4) -> list[tuple[int, int]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        ensure_unified_schema(conn, allow_local_schema_upgrades=True)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('db_cycle_started_at', 'synthetic-concurrent')"
        )
        conn.execute("INSERT INTO patients(id, full_name) VALUES(1, 'Синтетический пациент')")
        conn.execute(
            """
            INSERT INTO admissions(
                id, patient_id, bed_number, history_number, admission_datetime
            ) VALUES(1, 1, 1, 'SYNTHETIC-1', ?)
            """,
            (SHIFT.isoformat(),),
        )
        result = []
        for index in range(order_count):
            order_id = int(
                conn.execute(
                    """
                    INSERT INTO orders(
                        admission_id, datetime, text, latin, drug_key, type,
                        status, is_committed, dose_value, dose_unit, frequency,
                        specific_times, revision, comment, last_modified_by
                    ) VALUES(1, ?, ?, ?, ?, 'medication', 'active', 1, ?, 'mg', 1, '[]', 0, '', 'doctor')
                    """,
                    (
                        SHIFT.isoformat(),
                        f"Synthetic order {index}",
                        f"Drug {index}",
                        f"drug-{index}",
                        float(index + 1),
                    ),
                ).lastrowid
            )
            admin_id = int(
                conn.execute(
                    """
                    INSERT INTO administrations(
                        order_id, planned_time, cell_role, status, is_committed,
                        version, volume_ml, comment, last_modified_by
                    ) VALUES(?, ?, 'single', 'planned', 1, 0, 0, '', 'doctor')
                    """,
                    (order_id, (SHIFT + timedelta(hours=index + 1)).isoformat()),
                ).lastrowid
            )
            result.append((order_id, admin_id))
        conn.commit()
    return result


def _parallel_status_write(path: Path, barrier: threading.Barrier, *, role: str, admin_id: int, mark: str):
    database = ClinicalConnection(path)
    try:
        service = _domain(database)
        barrier.wait(timeout=10)
        try:
            if role == "doctor":
                service.set_doctor_status(admin_id, mark, expected_version=0)
            else:
                service.set_nurse_status(admin_id, mark, expected_version=0)
            return "committed", None
        except RuntimeError as exc:
            return "conflict", str(exc)
    finally:
        database.close()


def test_same_administration_same_expected_version_has_one_winner(tmp_path):
    path = tmp_path / "central" / "archiv" / "rao_journal.db"
    _, admin_id = _seed_database(path, order_count=1)[0]
    barrier = threading.Barrier(2)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _parallel_status_write,
                path,
                barrier,
                role="doctor",
                admin_id=admin_id,
                mark="nurse_not_executed",
            ),
            pool.submit(
                _parallel_status_write,
                path,
                barrier,
                role="nurse",
                admin_id=admin_id,
                mark="nurse_executed",
            ),
        ]
        results = [future.result(timeout=20) for future in futures]

    assert sorted(result[0] for result in results) == ["committed", "conflict"]
    conflict = next(result[1] for result in results if result[0] == "conflict")
    assert "изменено" in conflict.lower()
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute(
            "SELECT comment, version, actual_time FROM administrations WHERE id=?",
            (admin_id,),
        ).fetchone()
        assert row[0] in {"nurse_executed", "nurse_not_executed"}
        assert row[1] == 1
        assert row[2]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_distinct_administrations_survive_simultaneous_role_writes(tmp_path):
    path = tmp_path / "central" / "archiv" / "rao_journal.db"
    seeded = _seed_database(path, order_count=2)
    first_admin, second_admin = seeded[0][1], seeded[1][1]
    barrier = threading.Barrier(2)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _parallel_status_write,
                path,
                barrier,
                role="doctor",
                admin_id=first_admin,
                mark="nurse_not_executed",
            ),
            pool.submit(
                _parallel_status_write,
                path,
                barrier,
                role="nurse",
                admin_id=second_admin,
                mark="nurse_executed",
            ),
        ]
        assert [future.result(timeout=20)[0] for future in futures] == ["committed", "committed"]

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT id, comment, version FROM administrations ORDER BY id"
        ).fetchall()
        assert rows == [
            (first_admin, "nurse_not_executed", 1),
            (second_admin, "nurse_executed", 1),
        ]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("doctor_action", ["edit_finalize", "delete_finalize"])
def test_doctor_commit_does_not_erase_concurrent_nurse_execution(tmp_path, doctor_action):
    path = tmp_path / "central" / "archiv" / "rao_journal.db"
    order_id, admin_id = _seed_database(path, order_count=1)[0]
    nurse_updated = threading.Event()
    doctor_attempting = threading.Event()

    def hold_nurse_commit_until_doctor_attempts():
        nurse_updated.set()
        assert doctor_attempting.wait(timeout=10)
        # Give the doctor connection time to enter BEGIN IMMEDIATE and wait.
        time.sleep(0.03)

    def nurse_write():
        database = ClinicalConnection(path, before_commit=hold_nurse_commit_until_doctor_attempts)
        try:
            _domain(database).set_nurse_status(
                admin_id,
                "nurse_executed",
                expected_version=0,
            )
        finally:
            database.close()

    def doctor_write():
        assert nurse_updated.wait(timeout=10)
        database = ClinicalConnection(path)
        try:
            doctor_attempting.set()
            service = OrderService(OrdersDAO(database))
            service._domain_service._legacy_statuses_sanitized = True
            if doctor_action == "edit_finalize":
                dto = OrderDTO(
                    id=order_id,
                    admission_id=1,
                    drug_key="drug-0",
                    latin="Edited drug",
                    dose_value=7,
                    dose_unit="mg",
                    frequency=1,
                    specific_times=[],
                    comment="doctor edit",
                    created_at=SHIFT,
                )
                updated = service.update_order(order_id, dto, expected_revision=0)
                expected_revision = updated.revision
            else:
                service.soft_delete_order_row(order_id, True, expected_revision=0)
                expected_revision = 1
            service.finalize_card(
                1,
                shift_date=SHIFT,
                expected_revisions={order_id: expected_revision},
            )
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        nurse_future = pool.submit(nurse_write)
        doctor_future = pool.submit(doctor_write)
        nurse_future.result(timeout=20)
        doctor_future.result(timeout=20)

    with closing(sqlite3.connect(path)) as conn:
        original = conn.execute(
            "SELECT comment, actual_time, version, is_committed FROM administrations WHERE id=?",
            (admin_id,),
        ).fetchone()
        assert original[0] == "nurse_executed"
        assert original[1]
        assert original[2:] == (1, 1)
        order = conn.execute(
            "SELECT latin, status, is_committed, revision FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()
        if doctor_action == "edit_finalize":
            assert order == ("Edited drug", "active", 1, 2)
        else:
            assert order[1:] == ("deleted", 1, 2)
            assert conn.execute(
                "SELECT COUNT(*) FROM administrations WHERE order_id=? AND status='deleted' AND is_committed=1",
                (order_id,),
            ).fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_doctor_and_nurse_replicas_catch_central_commits_read_only(tmp_path):
    path = tmp_path / "central" / "archiv" / "rao_journal.db"
    seeded = _seed_database(path, order_count=2)
    replicas = {
        role: LocalReplicaSync(
            central_db_path=str(path),
            local_db_path=str(tmp_path / "replicas" / f"{role}.db"),
        )
        for role in ("doctor", "nurse")
    }
    try:
        writer = ClinicalConnection(path)
        try:
            assert all(
                writer.controller.lock_path == replica._worker_client.writer_lock_path
                for replica in replicas.values()
            )
        finally:
            writer.close()
        for replica in replicas.values():
            assert replica.sync_once()

        barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda args: _parallel_status_write(path, barrier, **args),
                    (
                        {
                            "role": "doctor",
                            "admin_id": seeded[0][1],
                            "mark": "nurse_not_executed",
                        },
                        {
                            "role": "nurse",
                            "admin_id": seeded[1][1],
                            "mark": "nurse_executed",
                        },
                    ),
                )
            )
        assert [result[0] for result in results] == ["committed", "committed"]

        central_digest_before_sync = hashlib.sha256(path.read_bytes()).hexdigest()
        with closing(sqlite3.connect(path)) as conn:
            central_projection = conn.execute(
                "SELECT id, comment, version FROM administrations ORDER BY id"
            ).fetchall()
        for replica in replicas.values():
            assert replica.sync_once()
            assert replica.is_ready(max_stale_sec=60)
            assert replica.fetch_one("PRAGMA query_only")[0] == 1
            projection = [
                tuple(row)
                for row in replica.fetch_all(
                    "SELECT id, comment, version FROM administrations ORDER BY id"
                )
            ]
            assert projection == central_projection
        assert hashlib.sha256(path.read_bytes()).hexdigest() == central_digest_before_sync
        assert replicas["doctor"].last_state == replicas["nurse"].last_state
    finally:
        for replica in replicas.values():
            assert replica.stop()
