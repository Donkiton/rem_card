import json
from contextlib import nullcontext
from enum import Enum
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta
from ..dto.remcard_dto import PatientStatus, PatientStatusEventDTO
from rem_card.app.db_availability import DatabaseUnavailableError
from rem_card.app.logger import logger
from rem_card.app.sqlite_shared import SQLiteBeginBusyError, SQLiteTransactionCleanupError
from rem_card.services.clinical_write import ClinicalWriteRejected
from rem_card.services.concurrency import EXPECTED_ABSENT, DataConflictError, DATA_CONFLICT_MESSAGE, assert_revision_matches
from .ventilation_dao import VentilationDAO
from .sync_cursor import is_cursor_newer, make_sync_cursor, normalize_sync_cursor

CVC_OUTCOME_STATUS_BY_PATIENT_STATUS = {
    PatientStatus.TRANSFERRED.value: ("catheter_transferred", "transferred_with_catheter"),
    PatientStatus.DEAD.value: ("catheter_dead", "dead_with_catheter"),
}
CPR_REASON_TYPE = "cpr"
LATE_CARD_OUTCOME_WINDOW = timedelta(hours=2)
_INITIAL_STATUS_COVERAGE_SQL = """
    SELECT id FROM patient_status_events
    WHERE admission_id = ?
      AND DATETIME(start_time) <= DATETIME(?)
      AND (end_time IS NULL OR DATETIME(end_time) >= DATETIME(?))
    LIMIT 1
"""


def assert_status_event_matches(row, event_id, revision):
    if event_id is not None:
        actual_id = EXPECTED_ABSENT if row is None else int(row["id"])
        if actual_id != int(event_id):
            raise DataConflictError(DATA_CONFLICT_MESSAGE)
    if row is not None:
        assert_revision_matches(row["revision"], revision)


def assert_closed_movement_precedes(cursor, admission_id: int, starts_at: datetime):
    """Keep replayed primary movement from crossing a newer closed interval."""
    cursor.execute(
        """
        SELECT end_time
        FROM patient_status_events
        WHERE admission_id = ?
          AND status != ?
          AND COALESCE(reason_type, '') != ?
          AND DATETIME(end_time) >= DATETIME(?)
        """,
        (admission_id, PatientStatus.CPR.value, CPR_REASON_TYPE, starts_at.isoformat()),
    )
    for row in cursor.fetchall():
        # SQLite's DATETIME is a prefilter at second precision.
        if datetime.fromisoformat(row["end_time"]) > starts_at:
            raise DataConflictError(DATA_CONFLICT_MESSAGE)


class InitialStatusOutcome(str, Enum):
    """Явный результат идемпотентного создания начального статуса."""

    CREATED = "created"
    BRIDGED = "bridged"
    REPAIRED = "repaired"
    ALREADY_COVERED = "already_covered"
    SKIPPED_OUTSIDE_SHIFT = "skipped_outside_shift"
    NO_CHANGE = "no_change"

    @property
    def changed(self) -> bool:
        return self in (self.CREATED, self.BRIDGED, self.REPAIRED)

class PatientStatusDAO:
    def __init__(self, db_manager):
        self.db = db_manager

    def _propagate_clinical_failure(self) -> bool:
        metadata = getattr(self.db, "_current_thread_write_metadata", None)
        return callable(metadata) and bool(metadata().get("clinical_transaction"))

    def get_event_by_id(self, event_id: int) -> Optional[PatientStatusEventDTO]:
        row = self.db.fetch_one_remcard(
            "SELECT * FROM patient_status_events WHERE id = ?",
            (event_id,),
        )
        return self._map_row(row) if row else None

    def get_events(self, admission_id: int) -> List[PatientStatusEventDTO]:
        """Возвращает все события статуса для госпитализации, отсортированные по времени."""
        query = "SELECT * FROM patient_status_events WHERE admission_id = ? ORDER BY DATETIME(start_time) ASC, id ASC"
        rows = self.db.fetch_all_remcard(query, (admission_id,))
        return [self._map_row(r) for r in rows]

    def get_active_event(self, admission_id: int) -> Optional[PatientStatusEventDTO]:
        """Возвращает текущее активное событие (end_time IS NULL)."""
        query = "SELECT * FROM patient_status_events WHERE admission_id = ? AND end_time IS NULL"
        row = self.db.fetch_one_remcard(query, (admission_id,))
        return self._map_row(row) if row else None

    def get_admission_outcome_context(self, admission_id: int) -> Dict[str, Any]:
        """Возвращает поля госпитализации, нужные для диалогов исхода."""
        read_scope = getattr(self.db, "central_read_scope", None)
        if callable(read_scope):
            with read_scope("admission_outcome_context"):
                return self._build_admission_outcome_context(admission_id)
        return self._build_admission_outcome_context(admission_id)

    def get_late_outcome_card_state(
        self,
        admission_id: int,
        shift_start: datetime,
        *,
        reference_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Проверяет, является ли завершённая карта последней и доступна ли для исхода."""
        read_scope = getattr(self.db, "central_read_scope", None)
        if callable(read_scope):
            with read_scope("late_outcome_card_state"):
                return self._build_late_outcome_card_state(
                    None,
                    admission_id,
                    shift_start,
                    reference_dt=reference_dt,
                )
        return self._build_late_outcome_card_state(
            None,
            admission_id,
            shift_start,
            reference_dt=reference_dt,
        )

    def _build_late_outcome_card_state(
        self,
        cursor,
        admission_id: int,
        shift_start: datetime,
        *,
        reference_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        source_start = shift_start.replace(second=0, microsecond=0)
        source_end = source_start + timedelta(days=1)
        reference = (reference_dt or datetime.now()).replace(second=0, microsecond=0)
        query = """
            WITH card_records(dt) AS (
                SELECT datetime FROM vitals WHERE admission_id = ?
                UNION ALL
                SELECT datetime FROM fluids WHERE admission_id = ?
                UNION ALL
                SELECT datetime FROM orders WHERE admission_id = ?
                UNION ALL
                SELECT shift_start FROM diet_plan WHERE admission_id = ?
                UNION ALL
                SELECT event_time FROM oral_intake_events WHERE admission_id = ?
                UNION ALL
                SELECT COALESCE(card_day_id, scheduled_at, created_at, completed_at)
                FROM lab_orders
                WHERE admission_id = ?
            )
            SELECT
                MAX(
                    CASE
                        WHEN DATETIME(dt) >= DATETIME(?) AND DATETIME(dt) < DATETIME(?)
                        THEN 1 ELSE 0
                    END
                ) AS source_card_exists,
                MAX(
                    CASE WHEN DATETIME(dt) >= DATETIME(?) THEN 1 ELSE 0 END
                ) AS later_card_exists
            FROM card_records
            WHERE dt IS NOT NULL
        """
        params = (
            int(admission_id),
            int(admission_id),
            int(admission_id),
            int(admission_id),
            int(admission_id),
            int(admission_id),
            source_start.isoformat(),
            source_end.isoformat(),
            source_end.isoformat(),
        )
        if cursor is not None:
            row = cursor.execute(query, params).fetchone()
        else:
            row = self.db.fetch_one_remcard(query, params)

        source_card_exists = bool(row and row["source_card_exists"])
        later_card_exists = bool(row and row["later_card_exists"])
        eligible = bool(
            source_card_exists
            and not later_card_exists
            and source_end <= reference
        )
        return {
            "eligible": eligible,
            "source_card_exists": source_card_exists,
            "later_card_exists": later_card_exists,
            "shift_start": source_start,
            "shift_end": source_end,
            "reference_datetime": reference,
            "deadline": reference + LATE_CARD_OUTCOME_WINDOW,
        }

    def _validate_late_card_outcome(
        self,
        cursor,
        admission_id: int,
        event_dt: datetime,
        shift_start: datetime,
        reference_dt: datetime,
    ) -> bool:
        now = datetime.now().replace(second=0, microsecond=0)
        reference = reference_dt.replace(second=0, microsecond=0)
        if reference > now + timedelta(minutes=1):
            logger.warning(
                "[StatusDAO] Late outcome rejected: reference %s is ahead of server time %s",
                reference,
                now,
            )
            return False

        state = self._build_late_outcome_card_state(
            cursor,
            admission_id,
            shift_start,
            reference_dt=reference,
        )
        event = event_dt.replace(second=0, microsecond=0)
        if not state["eligible"]:
            logger.warning(
                "[StatusDAO] Late outcome rejected for admission %s: source_exists=%s later_exists=%s",
                admission_id,
                state["source_card_exists"],
                state["later_card_exists"],
            )
            return False
        if event < state["shift_start"] or event > state["deadline"]:
            logger.warning(
                "[StatusDAO] Late outcome %s is outside allowed range %s - %s for admission %s",
                event,
                state["shift_start"],
                state["deadline"],
                admission_id,
            )
            return False
        return True

    def _build_admission_outcome_context(self, admission_id: int) -> Dict[str, Any]:
        row = self.db.fetch_one_remcard(
            """
            SELECT
                a.id,
                a.admission_datetime,
                a.department_profile,
                a.source_department,
                a.history_number,
                a.patient_age,
                a.patient_months,
                a.patient_age_unit,
                a.patient_gender,
                p.birth_date,
                p.last_name,
                p.first_name,
                p.middle_name,
                p.full_name,
                TRIM(
                    COALESCE(p.last_name, '') || ' ' ||
                    COALESCE(p.first_name, '') || ' ' ||
                    COALESCE(p.middle_name, '')
                ) AS patient_name,
                a.transfer_datetime,
                a.transfer_department,
                a.transfer_lpu,
                a.transfer_lpu_other,
                a.death_datetime,
                a.clinical_death_datetime,
                a.cardiac_arrest_cause,
                a.cardiac_arrest_measures_json,
                a.outcome,
                COALESCE(a.revision, 0) AS revision
            FROM admissions a
            JOIN patients p ON a.patient_id = p.id
            WHERE a.id = ?
            """,
            (admission_id,),
        )
        if not row:
            return {}

        context = dict(row)
        active = self._fetch_one_optional(
            """
            SELECT id, status, start_time, COALESCE(revision, 0) AS revision
            FROM patient_status_events
            WHERE admission_id = ?
              AND end_time IS NULL
            LIMIT 1
            """,
            (admission_id,),
            "active status for outcome context",
        )
        if active:
            context["current_status_id"] = active["id"]
            context["current_status"] = active["status"]
            context["current_status_start_time"] = active["start_time"]
            context["current_status_revision"] = active["revision"]

        latest_activity = self.get_latest_patient_activity_datetime(admission_id)
        context["latest_activity_datetime"] = latest_activity.isoformat() if latest_activity else None
        context["active_ventilation"] = self._get_active_ventilation_context(admission_id)
        return context

    def get_latest_patient_activity_datetime(self, admission_id: int, cursor=None) -> Optional[datetime]:
        """Возвращает последнюю фактическую запись пациента, которая не должна быть позже исхода."""
        query = """
            SELECT MAX(latest_dt) AS latest_dt
            FROM (
                SELECT MAX(DATETIME(datetime)) AS latest_dt
                FROM vitals
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(DATETIME(datetime))
                FROM fluids
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(DATETIME(event_time))
                FROM oral_intake_events
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(DATETIME(a.actual_time))
                FROM administrations a
                JOIN orders o ON o.id = a.order_id
                WHERE o.admission_id = ?
                  AND a.actual_time IS NOT NULL
                  AND COALESCE(a.is_committed, 0) = 1
                  AND COALESCE(a.status, '') != 'deleted'

                UNION ALL
                SELECT MAX(DATETIME(datetime))
                FROM transfusions
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(DATETIME(timestamp))
                FROM clinical_events
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(DATETIME(datetime))
                FROM respiratory_support
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(DATETIME(datetime))
                FROM lab_data
                WHERE admission_id = ?

                UNION ALL
                SELECT MAX(dt)
                FROM (
                    SELECT DATETIME(start_time) AS dt
                    FROM ivl_episodes
                    WHERE admission_id = ? AND start_time IS NOT NULL
                    UNION ALL
                    SELECT DATETIME(end_time)
                    FROM ivl_episodes
                    WHERE admission_id = ? AND end_time IS NOT NULL
                ) AS ivl_activity

                UNION ALL
                SELECT MAX(dt)
                FROM (
                    SELECT DATETIME(insertion_date) AS dt
                    FROM devices
                    WHERE admission_id = ? AND insertion_date IS NOT NULL
                    UNION ALL
                    SELECT DATETIME(removal_date)
                    FROM devices
                    WHERE admission_id = ? AND removal_date IS NOT NULL
                ) AS device_activity
            ) AS activity
        """
        params = (int(admission_id),) * 12
        try:
            row = (
                cursor.execute(query, params).fetchone()
                if cursor is not None
                else self.db.fetch_one_remcard(query, params)
            )
        except Exception:
            logger.exception(
                "[StatusDAO] Failed to load latest patient activity for admission %s",
                admission_id,
            )
            raise

        value = row["latest_dt"] if row and row["latest_dt"] else None
        return self._parse_sqlite_dt(str(value)) if value else None

    @staticmethod
    def _active_cvc_outcome_candidate_ids(cursor, admission_id: int) -> List[int]:
        cursor.execute(
            """
            SELECT p.id
            FROM procedures p
            JOIN procedure_cvc c ON c.procedure_id = p.id
            WHERE p.admission_id = ?
              AND p.procedure_type = 'CVC'
              AND p.status = 'active'
              AND COALESCE(p.is_deleted, 0) = 0
              AND LOWER(COALESCE(NULLIF(c.catheter_status, ''), 'active')) = 'active'
              AND COALESCE(c.removed_or_replaced, '') = ''
            """,
            (admission_id,),
        )
        return [int(row["id"] if hasattr(row, "keys") else row[0]) for row in cursor.fetchall()]

    def _sync_active_cvc_for_outcome(
        self,
        cursor,
        admission_id: int,
        patient_status: PatientStatus,
        event_time_str: str,
        now_str: str,
        user_id: Optional[str],
    ) -> None:
        status_pair = CVC_OUTCOME_STATUS_BY_PATIENT_STATUS.get(patient_status.value)
        if not status_pair:
            return

        procedure_status, catheter_status = status_pair
        procedure_ids = self._active_cvc_outcome_candidate_ids(cursor, admission_id)
        self._close_outcome_catheters(
            cursor, procedure_ids, procedure_status, catheter_status, event_time_str, now_str, user_id or "SYSTEM",
        )
        if procedure_ids:
            logger.info(
                "[StatusDAO] Admission %s: auto-closed %s active CVC catheter(s) as %s",
                admission_id, len(procedure_ids), procedure_status,
            )

    @staticmethod
    def _close_outcome_catheters(cursor, procedure_ids, procedure_status, catheter_status, event_time_str, now_str, user_id):
        if not procedure_ids:
            return

        placeholders = ",".join("?" for _ in procedure_ids)
        cursor.execute(
            f"""
            UPDATE procedures
            SET status = ?,
                finished_at = ?,
                duration_minutes = CASE
                    WHEN started_at IS NULL THEN duration_minutes
                    ELSE CAST(MAX(0, ROUND((julianday(?) - julianday(started_at)) * 24.0 * 60.0)) AS INTEGER)
                END,
                updated_by = COALESCE(?, updated_by),
                updated_at = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE id IN ({placeholders})
            """,
            (procedure_status, event_time_str, event_time_str, user_id, now_str, *procedure_ids),
        )
        cursor.execute(
            f"""
            UPDATE procedure_cvc
            SET catheter_status = ?,
                removed_at = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE procedure_id IN ({placeholders})
            """,
            (catheter_status, event_time_str, *procedure_ids),
        )

    @staticmethod
    def _outcome_catheters(cursor, admission_id, status_pair):
        cursor.execute(
            """
            SELECT p.id, p.started_at, p.finished_at, c.removed_at
            FROM procedures p
            JOIN procedure_cvc c ON c.procedure_id = p.id
            WHERE p.admission_id = ?
              AND p.procedure_type = 'CVC'
              AND p.status = ?
              AND COALESCE(p.is_deleted, 0) = 0
              AND c.catheter_status = ?
              AND COALESCE(c.removed_or_replaced, '') = ''
            """,
            (admission_id, *status_pair),
        )
        return cursor.fetchall()

    def _restore_cvc_outcome_autoclose(
        self,
        cursor,
        admission_id: int,
        current_status: str,
        now_str: str,
    ) -> None:
        status_pair = CVC_OUTCOME_STATUS_BY_PATIENT_STATUS.get(str(current_status or ""))
        if not status_pair:
            return
        procedure_ids = [row[0] for row in self._outcome_catheters(cursor, admission_id, status_pair)]
        if not procedure_ids:
            return

        placeholders = ",".join("?" for _ in procedure_ids)
        cursor.execute(
            f"""
            UPDATE procedures
            SET status = 'active',
                finished_at = NULL,
                duration_minutes = NULL,
                updated_at = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE id IN ({placeholders})
            """,
            (now_str, *procedure_ids),
        )
        cursor.execute(
            f"""
            UPDATE procedure_cvc
            SET catheter_status = 'active',
                removed_at = NULL,
                revision = COALESCE(revision, 0) + 1
            WHERE procedure_id IN ({placeholders})
            """,
            tuple(procedure_ids),
        )
        logger.info(
            "[StatusDAO] Admission %s: restored %s auto-closed CVC catheter(s) after outcome rollback",
            admission_id,
            len(procedure_ids),
        )

    def _get_active_ventilation_context(self, admission_id: int) -> Optional[Dict[str, Any]]:
        """Возвращает текущий режим/параметры активного случая ИВЛ для окна исхода смерти."""
        active_case = self._fetch_one_optional(
            """
            SELECT id, episode_number, start_time
            FROM ivl_episodes
            WHERE admission_id = ?
              AND (is_active = 1 OR (is_active IS NULL AND end_time IS NULL))
            ORDER BY DATETIME(start_time) DESC, id DESC
            LIMIT 1
            """,
            (admission_id,),
            "active ventilation case with is_active",
        )
        if not active_case:
            active_case = self._fetch_one_optional(
                """
                SELECT id, episode_number, start_time
                FROM ivl_episodes
                WHERE admission_id = ?
                  AND end_time IS NULL
                ORDER BY DATETIME(start_time) DESC, id DESC
                LIMIT 1
                """,
                (admission_id,),
                "active ventilation case legacy",
            )
        if not active_case:
            return None

        case = dict(active_case)
        case_id = case.get("id")
        case_start = case.get("start_time")
        support = self._fetch_latest_respiratory_support(
            int(case_id) if case_id is not None else None,
            admission_id,
            case_start,
        )
        event = self._fetch_latest_ventilation_event(
            int(case_id) if case_id is not None else None,
            admission_id,
            case_start,
        )

        mode = (support or {}).get("mode") or (event or {}).get("mode")
        if not mode and event:
            event_data = self._safe_json_dict(event.get("data"))
            mode = event_data.get("mode") or event_data.get("ventilation_mode")

        parameters = self._extract_ventilation_parameters(support)
        event_parameters = self._extract_ventilation_parameters(event)
        for key, value in event_parameters.items():
            parameters.setdefault(key, value)

        if not mode and not parameters:
            return None

        source_time = (support or {}).get("datetime") or (event or {}).get("timestamp")
        return {
            "case_id": case_id,
            "episode_number": case.get("episode_number"),
            "start_time": case_start,
            "source_time": source_time,
            "mode": str(mode).strip() if mode is not None else "",
            "parameters": parameters,
        }

    def _fetch_latest_respiratory_support(
        self,
        case_id: Optional[int],
        admission_id: int,
        case_start: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        queries = []
        if case_id is not None:
            queries.append(
                (
                    """
                    SELECT mode, parameters_json, fio2, peep, tv, rr, datetime
                    FROM respiratory_support
                    WHERE ivl_episode_id = ?
                    ORDER BY DATETIME(datetime) DESC, id DESC
                    LIMIT 1
                    """,
                    (case_id,),
                    "latest respiratory support by case",
                )
            )
        queries.extend(
            [
                (
                    """
                    SELECT mode, parameters_json, fio2, peep, tv, rr, datetime
                    FROM respiratory_support
                    WHERE admission_id = ?
                      AND (? IS NULL OR DATETIME(datetime) >= DATETIME(?))
                    ORDER BY DATETIME(datetime) DESC, id DESC
                    LIMIT 1
                    """,
                    (admission_id, case_start, case_start),
                    "latest respiratory support by admission",
                ),
                (
                    """
                    SELECT mode, fio2, peep, tv, rr, datetime
                    FROM respiratory_support
                    WHERE admission_id = ?
                      AND (? IS NULL OR DATETIME(datetime) >= DATETIME(?))
                    ORDER BY DATETIME(datetime) DESC, id DESC
                    LIMIT 1
                    """,
                    (admission_id, case_start, case_start),
                    "latest respiratory support legacy",
                ),
            ]
        )

        for query, params, label in queries:
            row = self._fetch_one_optional(query, params, label)
            if row:
                return dict(row)
        return None

    def _fetch_latest_ventilation_event(
        self,
        case_id: Optional[int],
        admission_id: int,
        case_start: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        queries = []
        if case_id is not None:
            queries.append(
                (
                    """
                    SELECT mode, parameters_json, data, timestamp
                    FROM clinical_events
                    WHERE ivl_episode_id = ?
                      AND event_type IN ('START_VENT', 'MODE_CHANGE')
                      AND (mode IS NOT NULL OR parameters_json IS NOT NULL OR data IS NOT NULL)
                    ORDER BY DATETIME(timestamp) DESC, id DESC
                    LIMIT 1
                    """,
                    (case_id,),
                    "latest ventilation event by case",
                )
            )
        queries.extend(
            [
                (
                    """
                    SELECT mode, parameters_json, data, timestamp
                    FROM clinical_events
                    WHERE admission_id = ?
                      AND (? IS NULL OR DATETIME(timestamp) >= DATETIME(?))
                      AND event_type IN ('START_VENT', 'MODE_CHANGE')
                    ORDER BY DATETIME(timestamp) DESC, id DESC
                    LIMIT 1
                    """,
                    (admission_id, case_start, case_start),
                    "latest ventilation event by admission",
                ),
                (
                    """
                    SELECT data, timestamp, event_type
                    FROM clinical_events
                    WHERE admission_id = ?
                      AND (? IS NULL OR DATETIME(timestamp) >= DATETIME(?))
                      AND event_type IN ('START_VENT', 'MODE_CHANGE')
                    ORDER BY DATETIME(timestamp) DESC, id DESC
                    LIMIT 1
                    """,
                    (admission_id, case_start, case_start),
                    "latest ventilation event legacy",
                ),
            ]
        )

        for query, params, label in queries:
            row = self._fetch_one_optional(query, params, label)
            if row:
                return dict(row)
        return None

    def _fetch_one_optional(self, query: str, params, label: str):
        try:
            return self.db.fetch_one_remcard(query, params)
        except Exception as exc:
            logger.debug("[StatusDAO] Optional outcome context query failed (%s): %s", label, exc)
            return None

    def _extract_ventilation_parameters(self, row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not row:
            return {}

        parameters = self._safe_json_dict(row.get("parameters_json"))
        data = self._safe_json_dict(row.get("data"))
        if not parameters and isinstance(data.get("parameters"), dict):
            parameters = dict(data.get("parameters") or {})
        if not parameters and isinstance(data.get("params"), dict):
            parameters = dict(data.get("params") or {})
        if not parameters:
            known_from_data = {
                self._normalize_vent_parameter_key(key): value
                for key, value in data.items()
                if self._normalize_vent_parameter_key(key)
                in {"RR", "TV", "Pinsp", "PEEP", "FiO2", "PS", "Phigh", "Plow", "Thigh", "Tlow"}
            }
            parameters.update(known_from_data)

        standalone = {
            "FiO2": row.get("fio2"),
            "PEEP": row.get("peep"),
            "TV": row.get("tv"),
            "RR": row.get("rr"),
        }
        for key, value in standalone.items():
            if value is not None and str(value).strip() != "":
                parameters.setdefault(key, value)

        normalized: Dict[str, Any] = {}
        for key, value in parameters.items():
            if str(key).lower() == "flow":
                continue
            normalized_key = self._normalize_vent_parameter_key(str(key))
            if value is None or str(value).strip() == "":
                continue
            normalized[normalized_key] = value
        return normalized

    @staticmethod
    def _safe_json_dict(value: Any) -> Dict[str, Any]:
        if isinstance(value, dict):
            return dict(value)
        if not value:
            return {}
        try:
            decoded = json.loads(value)
        except Exception:
            return {}
        return decoded if isinstance(decoded, dict) else {}

    @staticmethod
    def _normalize_vent_parameter_key(key: str) -> str:
        lut = {
            "fio2": "FiO2",
            "peep": "PEEP",
            "rr": "RR",
            "tv": "TV",
            "pinsp": "Pinsp",
            "ps": "PS",
            "phigh": "Phigh",
            "plow": "Plow",
            "thigh": "Thigh",
            "tlow": "Tlow",
        }
        return lut.get(key.lower(), key)

    def fetch_updated_events(self, admission_id: int, last_sync_time):
        """Возвращает измененные события статуса для поллинга."""
        last_sync_ts, last_sync_id = normalize_sync_cursor(last_sync_time)
        query = """
            SELECT *
            FROM patient_status_events
            WHERE admission_id = ?
              AND (
                  COALESCE(STRFTIME('%Y-%m-%d %H:%M:%f', updated_at), '') > ?
                  OR (
                      COALESCE(STRFTIME('%Y-%m-%d %H:%M:%f', updated_at), '') = ?
                      AND id > ?
                  )
              )
            ORDER BY COALESCE(STRFTIME('%Y-%m-%d %H:%M:%f', updated_at), '') ASC, id ASC
        """
        rows = self.db.fetch_all_remcard(query, (admission_id, last_sync_ts, last_sync_ts, last_sync_id))
        
        events = []
        new_sync_cursor = make_sync_cursor(last_sync_ts, last_sync_id)
        if rows:
            for row in rows:
                rd = dict(row)
                row_updated_at = str(rd.get("updated_at") or new_sync_cursor["updated_at"])
                row_id = int(rd.get("id") or 0)
                if is_cursor_newer(row_updated_at, row_id, new_sync_cursor["updated_at"], new_sync_cursor["id"]):
                    new_sync_cursor = make_sync_cursor(row_updated_at, row_id)
                events.append(self._map_row(rd))
        if isinstance(last_sync_time, dict):
            return events, new_sync_cursor
        return events, new_sync_cursor["updated_at"]

    def change_status(self, admission_id: int, new_status: PatientStatus, 
                      reason_type: Optional[str] = None, reason_text: Optional[str] = None, 
                      user_id: Optional[str] = None,
                      expected_active_event_id: Optional[int] = None,
                      expected_active_revision: Optional[int] = None,
                      *,
                      event_time: Optional[datetime] = None) -> bool:
        """
        Атомарно меняет статус пациента: закрывает текущий и открывает новый.
        Реализует концепцию полуоткрытых интервалов [start, end).
        """
        written_at = datetime.now()
        occurred_at = event_time if event_time is not None else written_at
        occurred_text = occurred_at.isoformat()
        now_str = written_at.isoformat()
        
        try:
            with self.db.remcard_transaction() as cursor:
                # 1. Проверяем, не закрыта ли уже госпитализация (опционально, зависит от бизнес-логики)
                
                # 2. Ищем текущее активное событие
                cursor.execute(
                    """
                    SELECT id, status, start_time, COALESCE(revision, 0) AS revision
                    FROM patient_status_events
                    WHERE admission_id = ? AND end_time IS NULL
                    """,
                    (admission_id,)
                )
                current_active = cursor.fetchone()
                assert_status_event_matches(current_active, expected_active_event_id, expected_active_revision)
                if current_active and current_active["status"] == new_status.value:
                    logger.debug(f"[StatusDAO] Status for admission {admission_id} is already {new_status.value}. No change needed.")
                    return True
                if event_time is not None:
                    assert_closed_movement_precedes(cursor, admission_id, occurred_at)
                
                if current_active:
                    old_status = current_active['status']
                    active_start = self._parse_sqlite_dt(str(current_active["start_time"] or ""))
                    if active_start is not None and active_start > occurred_at:
                        raise DataConflictError(
                            "Время действия предшествует началу текущего статуса. Обновите вкладку движения."
                        )
                    
                    # Закрываем старое событие
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET end_time = ?,
                            updated_at = ?,
                            last_modified_by = ?,
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (occurred_text, now_str, user_id, current_active['id'])
                    )
                    if cursor.rowcount != 1:
                        raise DataConflictError(DATA_CONFLICT_MESSAGE)
                    logger.info(f"[StatusDAO] Admission {admission_id}: status changed {old_status} -> {new_status.value} by {user_id}")
                else:
                    logger.warning(f"[StatusDAO] Admission {admission_id} had no active status! Creating new {new_status.value}")

                # 3. Создаем новое событие
                cursor.execute("""
                    INSERT INTO patient_status_events 
                    (admission_id, status, reason_type, reason_text, start_time, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    admission_id, new_status.value, reason_type, reason_text, 
                    occurred_text, user_id, now_str, now_str
                ))
                if new_status != PatientStatus.OR:
                    handoff_table = cursor.execute(
                        """
                        SELECT 1
                        FROM sqlite_master
                        WHERE type = 'table' AND name = 'operblock_handoffs'
                        LIMIT 1
                        """
                    ).fetchone()
                    if handoff_table:
                        from rem_card.services.operblock_handoff_service import OperBlockHandoffService

                        OperBlockHandoffService.mark_cancelled_for_status_change(
                            cursor,
                            admission_id,
                            actor=user_id,
                        )
                
                # При смене статуса на DEAD/TRANSFERRED мы НЕ трогаем is_active, 
                # так как за список коек (W1) отвечает Журнал.
                return True
        except DataConflictError:
            raise
        except Exception as e:
            if self._propagate_clinical_failure():
                raise
            logger.error(f"[StatusDAO] Error changing status for admission {admission_id}: {e}", exc_info=True)
            return False

    def _prepare_final_outcome(
        self,
        new_status: PatientStatus,
        event_time: datetime,
        admission_details: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        details = dict(admission_details or {})
        event_dt = (event_time or datetime.now()).replace(second=0, microsecond=0)
        outcome = {
            "event_dt": event_dt,
            "event_time_str": event_dt.isoformat(),
            "now_str": datetime.now().replace(microsecond=0).isoformat(),
            "transfer_department": None,
            "transfer_lpu": None,
            "transfer_lpu_other": None,
            "measures_json": details.get("cardiac_arrest_measures_json"),
            "cardiac_arrest_cause": details.get("cardiac_arrest_cause"),
        }

        if new_status == PatientStatus.TRANSFERRED:
            transfer_department = str(details.get("transfer_department") or "").strip()
            transfer_lpu = str(details.get("transfer_lpu") or "").strip() or None
            transfer_lpu_other = str(details.get("transfer_lpu_other") or "").strip() or None
            if not transfer_department:
                logger.warning("[StatusDAO] Transfer outcome rejected: no transfer_department")
                return None
            if transfer_department == "Другое ЛПУ" and not transfer_lpu:
                logger.warning("[StatusDAO] Transfer outcome rejected: no transfer_lpu")
                return None
            if transfer_lpu == "Другое ЛПУ" and not transfer_lpu_other:
                logger.warning("[StatusDAO] Transfer outcome rejected: no transfer_lpu_other")
                return None
            outcome.update(
                {
                    "transfer_department": transfer_department,
                    "transfer_lpu": transfer_lpu,
                    "transfer_lpu_other": transfer_lpu_other,
                }
            )

        clinical_death = details.get("clinical_death_datetime")
        if isinstance(clinical_death, datetime):
            clinical_death = clinical_death.replace(second=0, microsecond=0).isoformat()
        elif clinical_death is not None:
            clinical_death = str(clinical_death)
        outcome["clinical_death"] = clinical_death
        outcome["clinical_death_dt"] = (
            self._parse_sqlite_dt(clinical_death) if clinical_death else None
        )
        return outcome

    @staticmethod
    def _fetch_active_outcome_status(cursor, admission_id: int):
        cursor.execute(
            """
            SELECT id, status, start_time, COALESCE(revision, 0) AS revision
            FROM patient_status_events
            WHERE admission_id = ? AND end_time IS NULL
            """,
            (admission_id,),
        )
        return cursor.fetchone()

    def _outcome_conflicts_with_cpr(
        self,
        cursor,
        admission_id: int,
        new_status: PatientStatus,
        outcome: Dict[str, Any],
    ) -> bool:
        if new_status != PatientStatus.DEAD:
            return False
        death_interval_start = outcome["clinical_death_dt"] or outcome["event_dt"]
        if not self._death_conflicts_with_cpr(cursor, admission_id, death_interval_start):
            return False
        logger.warning(
            "[StatusDAO] Death outcome interval starting %s overlaps CPR event for admission %s",
            death_interval_start,
            admission_id,
        )
        return True

    def _align_outcome_time_with_active_status(
        self,
        cursor,
        admission_id: int,
        current_active,
        outcome: Dict[str, Any],
        user_id: Optional[str],
    ) -> bool:
        current_start = self._parse_sqlite_dt(current_active["start_time"])
        if not current_start:
            return True
        current_start_exact = current_start.replace(microsecond=0)
        if outcome["event_dt"] >= current_start_exact:
            return True

        repaired_start = self._repair_future_initial_status_before_outcome(
            cursor,
            admission_id,
            current_active,
            outcome["event_dt"],
            user_id,
        )
        if repaired_start is not None:
            current_start_exact = repaired_start.replace(microsecond=0)
        event_dt = outcome["event_dt"]
        if (
            event_dt < current_start_exact
            and event_dt.replace(second=0, microsecond=0)
            == current_start_exact.replace(second=0, microsecond=0)
        ):
            outcome["event_dt"] = current_start_exact
            outcome["event_time_str"] = current_start_exact.isoformat()
            return True
        if event_dt >= current_start_exact:
            return True

        logger.warning(
            "[StatusDAO] Outcome time %s is earlier than current status start %s for admission %s",
            event_dt,
            current_start_exact,
            admission_id,
        )
        return False

    def _close_active_status_for_outcome(
        self,
        cursor,
        admission_id: int,
        new_status: PatientStatus,
        current_active,
        outcome: Dict[str, Any],
        user_id: Optional[str],
        *,
        expected_active_event_id: Optional[int],
        expected_active_revision: Optional[int],
    ) -> bool:
        assert_status_event_matches(current_active, expected_active_event_id, expected_active_revision)
        if not current_active:
            logger.warning(
                "[StatusDAO] Admission %s had no active status. Creating final %s at %s",
                admission_id,
                new_status.value,
                outcome["event_time_str"],
            )
            return True

        old_status = current_active["status"]
        if old_status == new_status.value:
            logger.debug(
                "[StatusDAO] Admission %s is already in final status %s",
                admission_id,
                old_status,
            )
            return False
        if not self._align_outcome_time_with_active_status(
            cursor,
            admission_id,
            current_active,
            outcome,
            user_id,
        ):
            return False

        latest_activity = self.get_latest_patient_activity_datetime(admission_id, cursor=cursor)
        if (
            latest_activity
            and outcome["event_dt"] < latest_activity.replace(second=0, microsecond=0)
        ):
            if self._propagate_clinical_failure():
                raise DataConflictError(DATA_CONFLICT_MESSAGE)
            logger.warning(
                "[StatusDAO] Outcome time %s is earlier than latest patient activity %s for admission %s",
                outcome["event_dt"],
                latest_activity,
                admission_id,
            )
            return False
        if self._outcome_conflicts_with_cpr(cursor, admission_id, new_status, outcome):
            return False

        cursor.execute(
            """
            UPDATE patient_status_events
            SET end_time = ?,
                updated_at = ?,
                last_modified_by = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE id = ?
            """,
            (
                outcome["event_time_str"],
                outcome["now_str"],
                user_id,
                current_active["id"],
            ),
        )
        if cursor.rowcount != 1:
            raise DataConflictError(DATA_CONFLICT_MESSAGE)
        logger.info(
            "[StatusDAO] Admission %s: status changed %s -> %s at %s by %s",
            admission_id,
            old_status,
            new_status.value,
            outcome["event_time_str"],
            user_id,
        )
        return True

    @staticmethod
    def _insert_final_status_event(
        cursor,
        admission_id: int,
        new_status: PatientStatus,
        outcome: Dict[str, Any],
        reason_type: Optional[str],
        reason_text: Optional[str],
        user_id: Optional[str],
    ) -> None:
        cursor.execute(
            """
            INSERT INTO patient_status_events
            (admission_id, status, reason_type, reason_text, start_time, created_by, created_at, updated_at, last_modified_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                admission_id,
                new_status.value,
                reason_type,
                reason_text,
                outcome["event_time_str"],
                user_id,
                outcome["now_str"],
                outcome["now_str"],
                user_id,
            ),
        )

    @staticmethod
    def _cancel_handoff_for_final_status(
        cursor,
        admission_id: int,
        user_id: Optional[str],
    ) -> None:
        handoff_table = cursor.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = 'operblock_handoffs'
            LIMIT 1
            """
        ).fetchone()
        if not handoff_table:
            return
        from rem_card.services.operblock_handoff_service import OperBlockHandoffService

        OperBlockHandoffService.mark_cancelled_for_status_change(
            cursor,
            admission_id,
            actor=user_id,
        )

    @staticmethod
    def _update_admission_final_outcome(
        cursor,
        admission_id: int,
        new_status: PatientStatus,
        outcome: Dict[str, Any],
        expected_admission_revision: Optional[int],
    ) -> None:
        if new_status == PatientStatus.TRANSFERRED:
            cursor.execute(
                """
                UPDATE admissions
                SET outcome = ?,
                    transfer_datetime = ?,
                    transfer_department = ?,
                    transfer_lpu = ?,
                    transfer_lpu_other = ?,
                    death_datetime = NULL,
                    clinical_death_datetime = NULL,
                    cardiac_arrest_cause = NULL,
                    cardiac_arrest_measures_json = NULL,
                    updated_at = ?,
                    revision = COALESCE(revision, 0) + 1
                WHERE id = ?
                  AND (? IS NULL OR COALESCE(revision, 0) = ?)
                """,
                (
                    "переведен",
                    outcome["event_time_str"],
                    outcome["transfer_department"],
                    outcome["transfer_lpu"],
                    outcome["transfer_lpu_other"],
                    outcome["now_str"],
                    admission_id,
                    expected_admission_revision,
                    expected_admission_revision,
                ),
            )
        else:
            cursor.execute(
                """
                UPDATE admissions
                SET outcome = ?,
                    transfer_datetime = NULL,
                    transfer_department = NULL,
                    transfer_lpu = NULL,
                    transfer_lpu_other = NULL,
                    death_datetime = ?,
                    clinical_death_datetime = ?,
                    cardiac_arrest_cause = ?,
                    cardiac_arrest_measures_json = ?,
                    updated_at = ?,
                    revision = COALESCE(revision, 0) + 1
                WHERE id = ?
                  AND (? IS NULL OR COALESCE(revision, 0) = ?)
                """,
                (
                    "умер",
                    outcome["event_time_str"],
                    outcome["clinical_death"],
                    outcome["cardiac_arrest_cause"],
                    outcome["measures_json"],
                    outcome["now_str"],
                    admission_id,
                    expected_admission_revision,
                    expected_admission_revision,
                ),
            )
        if expected_admission_revision is not None and cursor.rowcount != 1:
            raise DataConflictError(DATA_CONFLICT_MESSAGE)

    def change_status_with_outcome_details(
        self,
        admission_id: int,
        new_status: PatientStatus,
        event_time: datetime,
        reason_type: Optional[str] = None,
        reason_text: Optional[str] = None,
        user_id: Optional[str] = None,
        admission_details: Optional[Dict[str, Any]] = None,
        expected_active_event_id: Optional[int] = None,
        expected_active_revision: Optional[int] = None,
        expected_admission_revision: Optional[int] = None,
        late_card_shift_start: Optional[datetime] = None,
        late_outcome_reference_at: Optional[datetime] = None,
    ) -> bool:
        """
        Меняет статус на финальный исход и в той же транзакции записывает
        структурированные поля исхода в admissions.
        """
        if new_status not in (PatientStatus.TRANSFERRED, PatientStatus.DEAD):
            return self.change_status(
                admission_id,
                new_status,
                reason_type,
                reason_text,
                user_id,
                expected_active_event_id=expected_active_event_id,
                expected_active_revision=expected_active_revision,
                event_time=event_time,
            )

        outcome = self._prepare_final_outcome(new_status, event_time, admission_details)
        if outcome is None:
            return False

        try:
            with self.db.remcard_transaction(source="status_outcome_details") as cursor:
                if late_card_shift_start is not None:
                    if late_outcome_reference_at is None or not self._validate_late_card_outcome(
                        cursor,
                        admission_id,
                        outcome["event_dt"],
                        late_card_shift_start,
                        late_outcome_reference_at,
                    ):
                        return False
                current_active = self._fetch_active_outcome_status(cursor, admission_id)
                if not self._close_active_status_for_outcome(
                    cursor,
                    admission_id,
                    new_status,
                    current_active,
                    outcome,
                    user_id,
                    expected_active_event_id=expected_active_event_id,
                    expected_active_revision=expected_active_revision,
                ):
                    return False
                if self._propagate_clinical_failure():
                    assert_closed_movement_precedes(cursor, admission_id, outcome["event_dt"])
                if self._outcome_conflicts_with_cpr(
                    cursor,
                    admission_id,
                    new_status,
                    outcome,
                ):
                    return False
                self._insert_final_status_event(
                    cursor,
                    admission_id,
                    new_status,
                    outcome,
                    reason_type,
                    reason_text,
                    user_id,
                )
                self._cancel_handoff_for_final_status(cursor, admission_id, user_id)
                self._update_admission_final_outcome(
                    cursor,
                    admission_id,
                    new_status,
                    outcome,
                    expected_admission_revision,
                )
                self._sync_active_cvc_for_outcome(
                    cursor,
                    admission_id,
                    new_status,
                    outcome["event_time_str"],
                    outcome["now_str"],
                    user_id,
                )
                return True
        except DataConflictError:
            raise
        except Exception as e:
            if self._propagate_clinical_failure() or new_status == PatientStatus.TRANSFERRED and isinstance(
                e, (DatabaseUnavailableError, SQLiteBeginBusyError, SQLiteTransactionCleanupError, OSError)
            ):
                raise
            logger.error(
                "[StatusDAO] Error changing final status for admission %s: %s",
                admission_id,
                e,
                exc_info=True,
            )
            return False

    @staticmethod
    def _cpr_duration_minutes(start_dt: datetime, end_dt: datetime) -> int:
        return max(0, int((end_dt - start_dt).total_seconds() // 60))

    def _cpr_event_text(self, payload: Dict[str, Any], comment: Optional[str] = None) -> str:
        data = dict(payload or {})
        data["outcome_type"] = "cpr_recovery"
        data["comment"] = str(comment if comment is not None else data.get("comment") or "").strip()
        return json.dumps(data, ensure_ascii=False)

    def _cpr_payload_from_event_text(self, value: Any) -> Dict[str, Any]:
        payload = self._safe_json_dict(value)
        if payload:
            return payload
        text = str(value or "").strip()
        return {"outcome_type": "cpr_recovery", "comment": text} if text else {"outcome_type": "cpr_recovery"}

    @staticmethod
    def _is_cpr_event_row(row) -> bool:
        if not row:
            return False
        return str(row["status"] or "") == PatientStatus.CPR.value or str(row["reason_type"] or "") == CPR_REASON_TYPE

    @staticmethod
    def _intervals_overlap(left_start: datetime, left_end: datetime, right_start: datetime, right_end: datetime) -> bool:
        return left_start < right_end and left_end > right_start

    def _cpr_interval_conflicts(
        self,
        cursor,
        admission_id: int,
        start_dt: datetime,
        end_dt: datetime,
        *,
        exclude_event_id: Optional[int] = None,
    ) -> bool:
        params: list[Any] = [admission_id, PatientStatus.CPR.value, CPR_REASON_TYPE]
        exclude_sql = ""
        if exclude_event_id is not None:
            exclude_sql = "AND id != ?"
            params.append(int(exclude_event_id))
        cursor.execute(
            f"""
            SELECT id, start_time, end_time
            FROM patient_status_events
            WHERE admission_id = ?
              AND (status = ? OR COALESCE(reason_type, '') = ?)
              {exclude_sql}
            """,
            tuple(params),
        )
        for row in cursor.fetchall():
            other_start = self._parse_sqlite_dt(row["start_time"])
            other_end = self._parse_sqlite_dt(row["end_time"])
            if other_start and other_end and self._intervals_overlap(start_dt, end_dt, other_start, other_end):
                return True

        death_start = self._death_interval_start(cursor, admission_id, exclude_event_id=exclude_event_id)
        return bool(death_start and end_dt > death_start)

    def _death_event_start(
        self,
        cursor,
        admission_id: int,
        *,
        exclude_event_id: Optional[int] = None,
    ) -> Optional[datetime]:
        params: list[Any] = [admission_id, PatientStatus.DEAD.value]
        exclude_sql = ""
        if exclude_event_id is not None:
            exclude_sql = "AND id != ?"
            params.append(int(exclude_event_id))
        cursor.execute(
            f"""
            SELECT start_time
            FROM patient_status_events
            WHERE admission_id = ?
              AND status = ?
              {exclude_sql}
            ORDER BY datetime(start_time) ASC, id ASC
            LIMIT 1
            """,
            tuple(params),
        )
        row = cursor.fetchone()
        return self._parse_sqlite_dt(row["start_time"]) if row and row["start_time"] else None

    def _death_interval_start(
        self,
        cursor,
        admission_id: int,
        *,
        exclude_event_id: Optional[int] = None,
        fallback_dt: Optional[datetime] = None,
    ) -> Optional[datetime]:
        death_dt = fallback_dt or self._death_event_start(cursor, admission_id, exclude_event_id=exclude_event_id)
        if death_dt is None:
            return None
        cursor.execute(
            """
            SELECT clinical_death_datetime, cardiac_arrest_measures_json
            FROM admissions
            WHERE id = ?
            """,
            (admission_id,),
        )
        row = cursor.fetchone()
        clinical_dt = None
        if row:
            clinical_dt = self._parse_sqlite_dt(row["clinical_death_datetime"])
            if clinical_dt is None:
                payload = self._safe_json_dict(row["cardiac_arrest_measures_json"])
                clinical_dt = self._parse_sqlite_dt(payload.get("clinical_death_datetime"))
        if clinical_dt is not None and (death_dt is None or clinical_dt <= death_dt):
            return clinical_dt.replace(second=0, microsecond=0)
        return death_dt.replace(second=0, microsecond=0) if death_dt else None

    def _death_conflicts_with_cpr(
        self,
        cursor,
        admission_id: int,
        death_start_dt: datetime,
        *,
        exclude_event_id: Optional[int] = None,
    ) -> bool:
        params: list[Any] = [admission_id, PatientStatus.CPR.value, CPR_REASON_TYPE]
        exclude_sql = ""
        if exclude_event_id is not None:
            exclude_sql = "AND id != ?"
            params.append(int(exclude_event_id))
        cursor.execute(
            f"""
            SELECT start_time, end_time
            FROM patient_status_events
            WHERE admission_id = ?
              AND (status = ? OR COALESCE(reason_type, '') = ?)
              {exclude_sql}
            """,
            tuple(params),
        )
        for row in cursor.fetchall():
            cpr_end = self._parse_sqlite_dt(row["end_time"])
            if cpr_end and cpr_end > death_start_dt:
                return True
        return False

    def record_cpr_recovery(
        self,
        admission_id: int,
        clinical_time: datetime,
        recovery_time: datetime,
        reason_text: Optional[str] = None,
        user_id: Optional[str] = None,
        admission_details: Optional[Dict[str, Any]] = None,
        expected_active_event_id: Optional[int] = None,
        expected_active_revision: Optional[int] = None,
        expected_admission_revision: Optional[int] = None,
    ) -> bool:
        """Фиксирует успешную СЛР как отдельное закрытое событие без финального исхода."""
        details = dict(admission_details or {})
        clinical_dt = (clinical_time or datetime.now()).replace(second=0, microsecond=0)
        recovery_dt = (recovery_time or clinical_dt).replace(second=0, microsecond=0)
        if recovery_dt < clinical_dt:
            logger.warning("[StatusDAO] CPR recovery rejected: recovery time is earlier than clinical death")
            return False

        clinical_time_str = clinical_dt.isoformat()
        recovery_time_str = recovery_dt.isoformat()
        now_str = datetime.now().replace(microsecond=0).isoformat()
        payload = self._safe_json_dict(details.get("cardiac_arrest_measures_json"))
        payload.setdefault("outcome_type", "cpr_recovery")
        payload["clinical_death_datetime"] = clinical_time_str
        payload["recovery_datetime"] = recovery_time_str
        payload["comment"] = str(reason_text or payload.get("comment") or "").strip()
        payload["cpr_duration_minutes"] = self._cpr_duration_minutes(clinical_dt, recovery_dt)

        cardiac_arrest_cause = details.get("cardiac_arrest_cause") or payload.get("cardiac_arrest_cause")

        try:
            with self.db.remcard_transaction(source="status_cpr_recovery") as cursor:
                cursor.execute(
                    """
                    SELECT admission_datetime, outcome, transfer_datetime, death_datetime, COALESCE(revision, 0) AS revision
                    FROM admissions
                    WHERE id = ?
                    """,
                    (admission_id,),
                )
                admission = cursor.fetchone()
                if not admission:
                    logger.warning("[StatusDAO] CPR recovery rejected: admission %s not found", admission_id)
                    return False
                assert_revision_matches(admission["revision"], expected_admission_revision)

                outcome = str(admission["outcome"] or "").strip().lower()
                if outcome or admission["death_datetime"] or admission["transfer_datetime"]:
                    logger.warning("[StatusDAO] CPR recovery rejected: admission %s already has final outcome", admission_id)
                    return False

                admission_dt = self._parse_sqlite_dt(admission["admission_datetime"])
                if admission_dt and clinical_dt < admission_dt.replace(second=0, microsecond=0):
                    logger.warning(
                        "[StatusDAO] CPR recovery rejected: clinical time %s before admission %s",
                        clinical_dt,
                        admission_dt,
                    )
                    return False

                cursor.execute(
                    """
                    SELECT id, status, COALESCE(revision, 0) AS revision
                    FROM patient_status_events
                    WHERE admission_id = ? AND end_time IS NULL
                    LIMIT 1
                    """,
                    (admission_id,),
                )
                current_active = cursor.fetchone()
                assert_status_event_matches(current_active, expected_active_event_id, expected_active_revision)
                if current_active:
                    if str(current_active["status"] or "") in (PatientStatus.TRANSFERRED.value, PatientStatus.DEAD.value):
                        logger.warning("[StatusDAO] CPR recovery rejected: current status is final")
                        return False

                if self._cpr_interval_conflicts(cursor, admission_id, clinical_dt, recovery_dt):
                    logger.warning(
                        "[StatusDAO] CPR recovery rejected: interval %s - %s overlaps another CPR/death event",
                        clinical_dt,
                        recovery_dt,
                    )
                    return False

                cursor.execute(
                    """
                    INSERT INTO patient_status_events
                    (admission_id, status, reason_type, reason_text, start_time, end_time,
                     created_by, created_at, updated_at, last_modified_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        admission_id,
                        PatientStatus.CPR.value,
                        CPR_REASON_TYPE,
                        self._cpr_event_text(payload, reason_text),
                        clinical_time_str,
                        recovery_time_str,
                        user_id,
                        now_str,
                        now_str,
                        user_id,
                    ),
                )

                cursor.execute(
                    """
                    UPDATE admissions
                    SET death_datetime = NULL,
                        clinical_death_datetime = ?,
                        cardiac_arrest_cause = ?,
                        cardiac_arrest_measures_json = ?,
                        updated_at = ?,
                        revision = COALESCE(revision, 0) + 1
                    WHERE id = ?
                      AND (? IS NULL OR COALESCE(revision, 0) = ?)
                    """,
                    (
                        clinical_time_str,
                        cardiac_arrest_cause,
                        json.dumps(payload, ensure_ascii=False),
                        now_str,
                        admission_id,
                        expected_admission_revision,
                        expected_admission_revision,
                    ),
                )
                if expected_admission_revision is not None and cursor.rowcount != 1:
                    raise DataConflictError(DATA_CONFLICT_MESSAGE)
                return True
        except DataConflictError:
            raise
        except Exception as e:
            if self._propagate_clinical_failure():
                raise
            logger.error("[StatusDAO] Error recording CPR recovery for admission %s: %s", admission_id, e, exc_info=True)
            return False

    def _sync_cpr_recovery_admission_from_event_update(
        self,
        cursor,
        admission_id: int,
        clinical_dt: datetime,
        recovery_dt: datetime,
        comment: str,
        now_str: str,
    ) -> None:
        cursor.execute(
            "SELECT cardiac_arrest_measures_json FROM admissions WHERE id = ?",
            (admission_id,),
        )
        row = cursor.fetchone()
        if not row:
            return
        existing_payload = self._safe_json_dict(row["cardiac_arrest_measures_json"])
        existing_type = str(existing_payload.get("outcome_type") or "")
        if existing_payload and existing_type not in {"", "cpr_recovery"}:
            return
        payload = self._cpr_payload_from_event_text(comment)
        payload["outcome_type"] = "cpr_recovery"
        payload["clinical_death_datetime"] = clinical_dt.isoformat()
        payload["recovery_datetime"] = recovery_dt.isoformat()
        payload["comment"] = str(payload.get("comment") or comment or "").strip()
        payload["cpr_duration_minutes"] = self._cpr_duration_minutes(clinical_dt, recovery_dt)
        cursor.execute(
            """
            UPDATE admissions
            SET clinical_death_datetime = ?,
                cardiac_arrest_measures_json = ?,
                updated_at = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE id = ?
            """,
            (clinical_dt.isoformat(), json.dumps(payload, ensure_ascii=False), now_str, admission_id),
        )

    def _clear_cpr_recovery_admission(self, cursor, admission_id: int, now_str: str) -> None:
        cursor.execute(
            "SELECT cardiac_arrest_measures_json FROM admissions WHERE id = ?",
            (admission_id,),
        )
        row = cursor.fetchone()
        payload = self._safe_json_dict(row["cardiac_arrest_measures_json"]) if row else {}
        if str(payload.get("outcome_type") or "") != "cpr_recovery":
            return
        cursor.execute(
            """
            UPDATE admissions
            SET clinical_death_datetime = NULL,
                cardiac_arrest_cause = NULL,
                cardiac_arrest_measures_json = NULL,
                updated_at = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE id = ?
            """,
            (now_str, admission_id),
        )

    def _repair_future_initial_status_before_outcome(
        self,
        cursor,
        admission_id: int,
        current_active,
        event_dt: datetime,
        user_id: Optional[str],
    ) -> Optional[datetime]:
        if not current_active or current_active["status"] != PatientStatus.ACTIVE.value:
            return None

        cursor.execute(
            "SELECT admission_datetime FROM admissions WHERE id = ?",
            (admission_id,),
        )
        row = cursor.fetchone()
        admission_dt = self._parse_sqlite_dt(row["admission_datetime"]) if row and row["admission_datetime"] else None
        if admission_dt is None:
            return None

        admission_start = admission_dt.replace(second=0, microsecond=0)
        if admission_start > event_dt.replace(second=0, microsecond=0):
            return None

        if self._repair_future_initial_active_status(
            cursor,
            admission_id,
            admission_start,
            user_id or "SYSTEM",
        ):
            return admission_start
        return None

    def rollback_last_status(
        self,
        admission_id: int,
        expected_active_event_id: Optional[int] = None,
        expected_active_revision: Optional[int] = None,
        *,
        expected_latest_event_id: Optional[int] = None,
        expected_latest_revision: Optional[int] = None,
    ) -> bool:
        """
        Откатывает последнее изменение статуса:
        удаляет текущее активное событие и открывает предыдущее.
        """
        now_str = datetime.now().replace(microsecond=0).isoformat()
        try:
            with self.db.remcard_transaction() as cursor:
                # 1. Ищем текущее активное событие
                cursor.execute(
                    "SELECT id, status, COALESCE(revision, 0) AS revision FROM patient_status_events WHERE admission_id = ? AND end_time IS NULL",
                    (admission_id,)
                )
                current = cursor.fetchone()
                assert_status_event_matches(current, expected_active_event_id, expected_active_revision)

                cursor.execute(
                    """
                    SELECT id, status, reason_type, COALESCE(revision, 0) AS revision
                    FROM patient_status_events
                    WHERE admission_id = ?
                    ORDER BY DATETIME(start_time) DESC, id DESC
                    LIMIT 1
                    """,
                    (admission_id,),
                )
                latest = cursor.fetchone()
                assert_status_event_matches(latest, expected_latest_event_id, expected_latest_revision)
                if not current:
                    return False
                current_status = current["status"]
                if latest and self._is_cpr_event_row(latest):
                    cursor.execute("DELETE FROM patient_status_events WHERE id = ?", (latest["id"],))
                    self._clear_cpr_recovery_admission(cursor, admission_id, now_str)
                    logger.info("[StatusDAO] Admission %s: rolled back CPR recovery event %s", admission_id, latest["id"])
                    return True
                if expected_latest_event_id is not None and latest["id"] != current["id"]:
                    raise DataConflictError(DATA_CONFLICT_MESSAGE)

                # 2. Проверяем, сколько всего событий. Нельзя удалять единственное (начальное).
                cursor.execute(
                    """
                    SELECT count(*) as cnt
                    FROM patient_status_events
                    WHERE admission_id = ?
                      AND status != ?
                      AND COALESCE(reason_type, '') != ?
                    """,
                    (admission_id, PatientStatus.CPR.value, CPR_REASON_TYPE),
                )
                if cursor.fetchone()['cnt'] <= 1:
                    logger.warning(f"[StatusDAO] Cannot rollback: only one status exists for admission {admission_id}")
                    return False

                # 3. Находим предыдущее событие до удаления текущего.
                cursor.execute("""
                    SELECT id, status FROM patient_status_events 
                    WHERE admission_id = ?
                      AND id != ?
                      AND status != ?
                      AND COALESCE(reason_type, '') != ?
                    ORDER BY DATETIME(start_time) DESC, id DESC LIMIT 1
                """, (admission_id, current['id'], PatientStatus.CPR.value, CPR_REASON_TYPE))
                prev = cursor.fetchone()
                if prev:
                    current_is_outcome = current_status in (
                        PatientStatus.TRANSFERRED.value,
                        PatientStatus.DEAD.value,
                    )
                    previous_is_outcome = prev["status"] in (
                        PatientStatus.TRANSFERRED.value,
                        PatientStatus.DEAD.value,
                    )
                    should_restore_bed = current_is_outcome and not previous_is_outcome
                    bed_number = None
                    bed_row = None

                    if should_restore_bed:
                        cursor.execute(
                            "SELECT bed_number FROM admissions WHERE id = ?",
                            (admission_id,),
                        )
                        admission_row = cursor.fetchone()
                        if not admission_row:
                            logger.warning(
                                "[StatusDAO] Cannot rollback outcome: admission %s not found",
                                admission_id,
                            )
                            return False
                        bed_number = int(admission_row["bed_number"])
                        cursor.execute(
                            "SELECT bed_number, current_admission_id FROM beds WHERE bed_number = ?",
                            (bed_number,),
                        )
                        bed_row = cursor.fetchone()
                        occupied_by = int(bed_row["current_admission_id"]) if bed_row and bed_row["current_admission_id"] is not None else None
                        if occupied_by is not None and occupied_by != int(admission_id):
                            raise DataConflictError(
                                f"Койка {bed_number} уже занята другим пациентом. Откат исхода невозможен без переноса койки."
                            )

                    # 4. Удаляем текущее событие
                    cursor.execute("DELETE FROM patient_status_events WHERE id = ?", (current['id'],))

                    # 5. Открываем предыдущее событие.
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET end_time = NULL,
                            updated_at = ?,
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (now_str, prev['id'])
                    )
                    if current_status == PatientStatus.OR.value:
                        handoff_table = cursor.execute(
                            """
                            SELECT 1 FROM sqlite_master
                            WHERE type = 'table' AND name = 'operblock_handoffs'
                            LIMIT 1
                            """
                        ).fetchone()
                        if handoff_table:
                            from rem_card.services.operblock_handoff_service import OperBlockHandoffService

                            OperBlockHandoffService.mark_cancelled_for_status_change(
                                cursor,
                                admission_id,
                                actor="ROLLBACK",
                            )

                    if should_restore_bed:
                        cursor.execute(
                            """
                            UPDATE admissions
                            SET outcome = NULL,
                                is_active = 1,
                                transfer_datetime = NULL,
                                transfer_department = NULL,
                                transfer_lpu = NULL,
                                transfer_lpu_other = NULL,
                                death_datetime = NULL,
                                clinical_death_datetime = NULL,
                                cardiac_arrest_cause = NULL,
                                cardiac_arrest_measures_json = NULL,
                                updated_at = ?,
                                revision = COALESCE(revision, 0) + 1
                            WHERE id = ?
                            """,
                            (now_str, admission_id),
                        )

                        if bed_row:
                            cursor.execute(
                                """
                                UPDATE beds
                                SET current_admission_id = ?,
                                    status = 'OCCUPIED',
                                    revision = COALESCE(revision, 0) + 1
                                WHERE bed_number = ?
                                  AND (current_admission_id IS NULL OR current_admission_id = ?)
                                """,
                                (admission_id, bed_number, admission_id),
                            )
                            if cursor.rowcount != 1:
                                raise DataConflictError(DATA_CONFLICT_MESSAGE)
                        else:
                            cursor.execute(
                                """
                                INSERT INTO beds (bed_number, status, current_admission_id, revision)
                                VALUES (?, 'OCCUPIED', ?, 1)
                                """,
                                (bed_number, admission_id),
                            )

                        self._restore_cvc_outcome_autoclose(
                            cursor,
                            admission_id,
                            current_status,
                            now_str,
                        )
                    
                return True
        except DataConflictError:
            raise
        except Exception as e:
            if self._propagate_clinical_failure():
                raise
            logger.error(f"[StatusDAO] Error rolling back status for admission {admission_id}: {e}")
            return False

    def ensure_initial_status(
        self,
        admission_id: int,
        shift_start: datetime,
        admission_datetime: Optional[datetime],
        user_id: str = "SYSTEM",
    ) -> InitialStatusOutcome:
        """
        Обеспечивает наличие начального статуса для карты.
        Учитывает время поступления и преемственность с прошлыми сутками.
        """
        min_allowed = admission_datetime if admission_datetime else shift_start
        min_allowed_str = min_allowed.replace(microsecond=0).isoformat()
        shift_start_str = shift_start.replace(microsecond=0).isoformat()
        shift_end = shift_start.replace(microsecond=0) + timedelta(days=1)
        if admission_datetime and min_allowed.replace(microsecond=0) >= shift_end:
            logger.info(
                "[StatusDAO] Skip initial status for admission %s: admission time %s is outside current shift %s - %s",
                admission_id,
                min_allowed_str,
                shift_start_str,
                shift_end.isoformat(),
            )
            return InitialStatusOutcome.SKIPPED_OUTSIDE_SHIFT

        # Only the budgeted central API may bypass the writer reservation.
        # A generic read could use a stale replica or add a fresh 10 s wait.
        operation_scope = getattr(self.db, "initial_status_operation_scope", None)
        with operation_scope() if callable(operation_scope) else nullcontext(None) as central_fetch:
            # The first period of a new patient starts at admission, even
            # when the admission is several hours into the medical shift.
            coverage_start = max(shift_start_str, min_allowed_str)
            coverage_params = (admission_id, coverage_start, coverage_start)
            if callable(central_fetch) and central_fetch(_INITIAL_STATUS_COVERAGE_SQL, coverage_params):
                return InitialStatusOutcome.ALREADY_COVERED
            return self._ensure_initial_status_in_transaction(admission_id, shift_start_str, min_allowed, user_id)

    def _ensure_initial_status_in_transaction(self, admission_id, shift_start_str, min_allowed, user_id):
        # Missing/unknown coverage follows the original serialized path. The
        # scope above retains the preflight's absolute deadline for this recheck.
        min_allowed_str = min_allowed.replace(microsecond=0).isoformat()
        coverage_start = max(shift_start_str, min_allowed_str)
        coverage_params = (admission_id, coverage_start, coverage_start)
        with self.db.remcard_transaction() as cursor:
            cursor.execute(
                "SELECT count(*) as cnt FROM patient_status_events WHERE admission_id = ?",
                (admission_id,),
            )
            total_cnt = cursor.fetchone()["cnt"]

            if total_cnt == 0:
                cursor.execute(
                    """
                    INSERT INTO patient_status_events
                    (admission_id, status, start_time, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        admission_id,
                        PatientStatus.ACTIVE.value,
                        min_allowed_str,
                        user_id,
                        min_allowed_str,
                        min_allowed_str,
                    ),
                )
                logger.info("[StatusDAO] Created first status for %s at %s", admission_id, min_allowed_str)
                return InitialStatusOutcome.CREATED

            cursor.execute(
                _INITIAL_STATUS_COVERAGE_SQL,
                coverage_params,
            )
            if cursor.fetchone():
                return InitialStatusOutcome.ALREADY_COVERED

            cursor.execute(
                """
                SELECT status, end_time FROM patient_status_events
                WHERE admission_id = ? AND DATETIME(start_time) < DATETIME(?)
                ORDER BY DATETIME(start_time) DESC, id DESC LIMIT 1
                """,
                (admission_id, shift_start_str),
            )
            last_before = cursor.fetchone()
            if last_before:
                cursor.execute(
                    """
                    SELECT 1 FROM patient_status_events
                    WHERE admission_id = ? AND DATETIME(start_time) = DATETIME(?)
                    """,
                    (admission_id, shift_start_str),
                )
                if cursor.fetchone():
                    return InitialStatusOutcome.ALREADY_COVERED
                cursor.execute(
                    """
                    INSERT INTO patient_status_events
                    (admission_id, status, start_time, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        admission_id,
                        last_before["status"],
                        shift_start_str,
                        user_id,
                        shift_start_str,
                        shift_start_str,
                    ),
                )
                logger.info("[StatusDAO] Bridged status for %s at %s", admission_id, shift_start_str)
                return InitialStatusOutcome.BRIDGED

            repaired = self._repair_future_initial_active_status(
                cursor,
                admission_id,
                min_allowed.replace(second=0, microsecond=0),
                user_id,
            )
            return InitialStatusOutcome.REPAIRED if repaired else InitialStatusOutcome.NO_CHANGE

    def _repair_future_initial_active_status(
        self,
        cursor,
        admission_id: int,
        expected_start: datetime,
        user_id: str = "SYSTEM",
    ) -> bool:
        cursor.execute(
            """
            SELECT id, status, start_time, end_time, created_at
            FROM patient_status_events
            WHERE admission_id = ?
            ORDER BY datetime(start_time) ASC, id ASC
            LIMIT 1
            """,
            (admission_id,),
        )
        first = cursor.fetchone()
        if not first or first["status"] != PatientStatus.ACTIVE.value:
            return False

        current_start = self._parse_sqlite_dt(first["start_time"])
        if current_start is None:
            return False
        current_start = current_start.replace(second=0, microsecond=0)
        if current_start <= expected_start:
            return False

        current_end = self._parse_sqlite_dt(first["end_time"])
        if current_end is not None and expected_start >= current_end.replace(second=0, microsecond=0):
            return False

        expected_start_str = expected_start.isoformat()
        current_start_str = current_start.isoformat()
        now_str = datetime.now().replace(microsecond=0).isoformat()
        cursor.execute(
            """
            UPDATE patient_status_events
            SET start_time = ?,
                created_at = CASE
                    WHEN created_at IS NULL OR datetime(created_at) = datetime(?) THEN ?
                    ELSE created_at
                END,
                updated_at = ?,
                last_modified_by = ?,
                revision = COALESCE(revision, 0) + 1
            WHERE id = ?
            """,
            (
                expected_start_str,
                current_start_str,
                expected_start_str,
                now_str,
                user_id or "SYSTEM",
                int(first["id"]),
            ),
        )
        if cursor.rowcount == 1:
            logger.info(
                "[StatusDAO] Repaired future initial ACTIVE for admission %s: %s -> %s",
                admission_id,
                current_start_str,
                expected_start_str,
            )
            return True
        return False

    def _edited_death_details(self, admission, event_time, preceding_start):
        raw = admission["cardiac_arrest_measures_json"]
        details = self._safe_json_dict(raw)
        clinical = self._parse_sqlite_dt(
            admission["clinical_death_datetime"] or details.get("clinical_death_datetime")
        )
        if clinical is not None:
            if preceding_start and clinical < preceding_start.replace(second=0, microsecond=0):
                raise ClinicalWriteRejected("Начало предыдущего события позже клинической смерти.")
            if event_time.replace(second=0, microsecond=0) <= clinical:
                raise ClinicalWriteRejected("Биологическая смерть должна быть позже клинической смерти.")
        if "biological_death_datetime" in details or "death_protocol" in details:
            details["biological_death_datetime"] = event_time.isoformat()
            protocol = details.get("death_protocol")
            if isinstance(protocol, dict):
                protocol["biological_death_date"] = event_time.strftime("%d.%m.%Y")
                protocol["biological_death_time"] = event_time.strftime("%H:%M")
            raw = json.dumps(details, ensure_ascii=False)
        return clinical, raw

    def _retime_outcome_catheters(self, cursor, admission_id, status, prior, event_time, now_str):
        if prior is None:
            return
        status_pair = CVC_OUTCOME_STATUS_BY_PATIENT_STATUS[status]
        ids = []
        for row in self._outcome_catheters(cursor, admission_id, status_pair):
            if self._parse_sqlite_dt(row["finished_at"]) != prior or self._parse_sqlite_dt(row["removed_at"]) != prior:
                continue
            started = self._parse_sqlite_dt(row["started_at"])
            if started and event_time < started:
                raise ClinicalWriteRejected("Время исхода раньше установки катетера.")
            ids.append(row["id"])
        self._close_outcome_catheters(cursor, ids, *status_pair, event_time.isoformat(), now_str, None)

    def _sync_edited_outcome(self, cursor, admission_id, events, index, new_start, new_end, now_str):
        current = events[index]
        if PatientStatus(current["status"]).is_outcome():
            if new_end or current["end_time"] or index != len(events) - 1:
                raise ClinicalWriteRejected("Нельзя закрыть финальный исход как обычное перемещение.")
            event, event_time = current, new_start
            preceding_start = self._parse_sqlite_dt(events[index - 1]["start_time"]) if index else None
            previous_changed = False
        elif new_end and index + 1 < len(events) and PatientStatus(events[index + 1]["status"]).is_outcome():
            event, event_time = events[index + 1], new_end
            if event["end_time"] or index + 1 != len(events) - 1:
                raise DataConflictError(DATA_CONFLICT_MESSAGE)
            preceding_start = new_start
            previous_changed = new_start != self._parse_sqlite_dt(current["start_time"])
        else:
            return
        old_time = self._parse_sqlite_dt(event["start_time"])
        if event_time == old_time and not previous_changed:
            return
        self._apply_outcome_time(
            cursor, admission_id, event["status"], old_time, event_time, preceding_start, previous_changed, now_str,
        )

    def _apply_outcome_time(
        self, cursor, admission_id, status, old_time, event_time, preceding_start, previous_changed, now_str,
    ):
        admission = cursor.execute(
            """SELECT admission_datetime, outcome, transfer_datetime, death_datetime,
                      clinical_death_datetime, cardiac_arrest_measures_json
               FROM admissions WHERE id = ?""",
            (admission_id,),
        ).fetchone()
        death = status == PatientStatus.DEAD.value
        if not admission or admission["outcome"] != ("умер" if death else "переведен"):
            raise DataConflictError(DATA_CONFLICT_MESSAGE)
        if admission["transfer_datetime" if death else "death_datetime"]:
            raise DataConflictError(DATA_CONFLICT_MESSAGE)
        admitted = self._parse_sqlite_dt(admission["admission_datetime"])
        if admitted and (event_time < admitted or (previous_changed and preceding_start < admitted)):
            raise ClinicalWriteRejected("Время события не может быть раньше поступления.")

        clinical = None
        if death:
            clinical, details = self._edited_death_details(admission, event_time, preceding_start)
        if event_time == old_time:
            return
        if self._death_conflicts_with_cpr(cursor, admission_id, clinical or event_time):
            raise ClinicalWriteRejected("Время исхода пересекается с событием СЛР.")

        # Автоматические отметки ИВЛ входят в последнюю активность. Переносим их
        # до проверки. Любой последующий отказ должен откатить всю транзакцию.
        VentilationDAO(self.db).move_outcome_closure(cursor, admission_id, old_time, event_time)
        latest = self.get_latest_patient_activity_datetime(admission_id, cursor=cursor)
        if latest and event_time < latest.replace(second=0, microsecond=0):
            raise ClinicalWriteRejected(
                f"Время исхода раньше последней фактической записи пациента ({latest:%d.%m.%Y %H:%M})."
            )

        prior = self._parse_sqlite_dt(admission["death_datetime" if death else "transfer_datetime"])
        self._retime_outcome_catheters(cursor, admission_id, status, prior, event_time, now_str)
        if death:
            cursor.execute(
                """UPDATE admissions SET death_datetime = ?, cardiac_arrest_measures_json = ?,
                          updated_at = ?, revision = COALESCE(revision, 0) + 1 WHERE id = ?""",
                (event_time.isoformat(), details, now_str, admission_id),
            )
        else:
            cursor.execute(
                """UPDATE admissions SET transfer_datetime = ?, updated_at = ?,
                          revision = COALESCE(revision, 0) + 1 WHERE id = ?""",
                (event_time.isoformat(), now_str, admission_id),
            )
        if cursor.rowcount != 1:
            raise DataConflictError(DATA_CONFLICT_MESSAGE)

    def update_event_bounds(
        self,
        event_id: int,
        new_start: datetime,
        new_end: Optional[datetime],
        new_reason: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> bool:
        """
        Обновляет границы события (и опционально комментарий) и каскадно правит соседние.
        Реализует строгую логику линейности: обновление происходит по ИНДЕКСУ в отсортированном списке событий.
        """
        now_str = datetime.now().isoformat()
        try:
            with self.db.remcard_transaction() as cursor:
                # 1. Получаем текущее событие
                cursor.execute(
                    """
                    SELECT admission_id, status, reason_type, reason_text, COALESCE(revision, 0) AS revision
                    FROM patient_status_events
                    WHERE id = ?
                    """,
                    (event_id,),
                )
                curr_adm = cursor.fetchone()
                if not curr_adm:
                    return False
                assert_revision_matches(curr_adm["revision"], expected_revision)
                admission_id = curr_adm['admission_id']

                if self._is_cpr_event_row(curr_adm):
                    if new_end is None or new_end <= new_start:
                        logger.warning("[StatusDAO] CPR event update rejected: invalid bounds %s - %s", new_start, new_end)
                        return False
                    if self._cpr_interval_conflicts(
                        cursor,
                        admission_id,
                        new_start.replace(second=0, microsecond=0),
                        new_end.replace(second=0, microsecond=0),
                        exclude_event_id=event_id,
                    ):
                        logger.warning("[StatusDAO] CPR event update rejected: interval overlaps another CPR/death event")
                        return False
                    current_payload = self._cpr_payload_from_event_text(curr_adm["reason_text"])
                    if new_reason is not None:
                        current_payload["comment"] = str(new_reason or "").strip()
                    current_payload["clinical_death_datetime"] = new_start.replace(second=0, microsecond=0).isoformat()
                    current_payload["recovery_datetime"] = new_end.replace(second=0, microsecond=0).isoformat()
                    current_payload["cpr_duration_minutes"] = self._cpr_duration_minutes(
                        new_start.replace(second=0, microsecond=0),
                        new_end.replace(second=0, microsecond=0),
                    )
                    final_reason = self._cpr_event_text(current_payload)
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET start_time = ?,
                            end_time = ?,
                            reason_text = ?,
                            updated_at = ?,
                            last_modified_by = COALESCE(last_modified_by, created_by),
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (new_start.isoformat(), new_end.isoformat(), final_reason, now_str, event_id),
                    )
                    if cursor.rowcount != 1:
                        raise DataConflictError(DATA_CONFLICT_MESSAGE)
                    self._sync_cpr_recovery_admission_from_event_update(
                        cursor,
                        admission_id,
                        new_start.replace(second=0, microsecond=0),
                        new_end.replace(second=0, microsecond=0),
                        final_reason,
                        now_str,
                    )
                    logger.info("[StatusDAO] CPR event %s bounds updated: %s - %s", event_id, new_start, new_end)
                    return True

                # 2. Получаем ВСЕ события пациента в хронологическом порядке (с нужными полями)
                cursor.execute(
                    """
                    SELECT id, status, start_time, end_time
                    FROM patient_status_events
                    WHERE admission_id = ?
                      AND status != ?
                      AND COALESCE(reason_type, '') != ?
                    ORDER BY DATETIME(start_time) ASC, id ASC
                    """,
                    (admission_id, PatientStatus.CPR.value, CPR_REASON_TYPE),
                )
                all_events = cursor.fetchall()
                
                # Находим индекс редактируемого события
                curr_idx = -1
                for i, ev in enumerate(all_events):
                    if ev['id'] == event_id:
                        curr_idx = i
                        break
                        
                if curr_idx == -1:
                    return False
                
                # 3. ВАЛИДАЦИЯ ЛИНЕЙНОСТИ ВРЕМЕНИ НАЧАЛА
                # Начало текущего события не может "схлопнуть" предыдущее
                if curr_idx > 0:
                    prev_ev = all_events[curr_idx - 1]
                    prev_start = datetime.fromisoformat(prev_ev['start_time'].replace(' ', 'T'))
                    if new_start <= prev_start:
                        logger.warning(f"[StatusDAO] Linear validation failed: new_start {new_start} <= prev_start {prev_start}")
                        return False

                # ВАЛИДАЦИЯ ЛИНЕЙНОСТИ ВРЕМЕНИ КОНЦА (если передано из UI)
                # Конец текущего события не может "схлопнуть" следующее событие
                curr_end_raw = all_events[curr_idx]['end_time']
                effective_end = new_end or self._parse_sqlite_dt(curr_end_raw)
                if effective_end and new_start >= effective_end:
                    return False
                
                if new_end and curr_idx < len(all_events) - 1:
                    next_ev = all_events[curr_idx + 1]
                    if next_ev['end_time']:
                        next_end = datetime.fromisoformat(next_ev['end_time'].replace(' ', 'T'))
                        if new_end >= next_end:
                            logger.warning(f"[StatusDAO] Linear validation failed: new_end {new_end} >= next_end {next_end}")
                            return False

                # Начало исхода редактируется и через конец предыдущего интервала.
                self._sync_edited_outcome(cursor, admission_id, all_events, curr_idx, new_start, new_end, now_str)

                # 4. Обновляем само событие
                final_end = new_end.isoformat() if new_end else curr_end_raw
                
                if new_reason is not None:
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET start_time = ?,
                            end_time = ?,
                            reason_text = ?,
                            updated_at = ?,
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (new_start.isoformat(), final_end, new_reason, now_str, event_id)
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET start_time = ?,
                            end_time = ?,
                            updated_at = ?,
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (new_start.isoformat(), final_end, now_str, event_id)
                    )

                if cursor.rowcount != 1:
                    raise DataConflictError(DATA_CONFLICT_MESSAGE)

                # 5. КАСКАД НАЗАД
                if curr_idx > 0:
                    prev_id = all_events[curr_idx - 1]['id']
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET end_time = ?,
                            updated_at = ?,
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (new_start.isoformat(), now_str, prev_id)
                    )
                    if cursor.rowcount != 1:
                        raise DataConflictError(DATA_CONFLICT_MESSAGE)

                # 6. КАСКАД ВПЕРЕД
                if new_end and curr_idx < len(all_events) - 1:
                    next_id = all_events[curr_idx + 1]['id']
                    cursor.execute(
                        """
                        UPDATE patient_status_events
                        SET start_time = ?,
                            updated_at = ?,
                            revision = COALESCE(revision, 0) + 1
                        WHERE id = ?
                        """,
                        (new_end.isoformat(), now_str, next_id)
                    )
                    if cursor.rowcount != 1:
                        raise DataConflictError(DATA_CONFLICT_MESSAGE)
                
                logger.info(f"[StatusDAO] Event {event_id} bounds updated: {new_start} - {final_end}")
                return True
        except ClinicalWriteRejected as exc:
            if self._propagate_clinical_failure():
                raise
            logger.warning("[StatusDAO] Event %s update rejected: %s", event_id, exc)
            return False
        except DataConflictError:
            raise
        except Exception as e:
            if self._propagate_clinical_failure():
                raise
            logger.error(f"[StatusDAO] Error updating event bounds: {e}", exc_info=True)
            return False

    def _parse_sqlite_dt(self, dt_str: Optional[str]) -> Optional[datetime]:
        if not dt_str:
            return None
        try:
            raw = dt_str.replace(' ', 'T')
            if '.' in raw:
                parts = raw.split('.')
                raw = parts[0] + '.' + parts[1][:6]
            return datetime.fromisoformat(raw)
        except Exception as e:
            logger.error(f"[StatusDAO] Error parsing date '{dt_str}': {e}")
            return None

    def _map_row(self, r) -> PatientStatusEventDTO:
        return PatientStatusEventDTO(
            id=r['id'],
            admission_id=r['admission_id'],
            status=PatientStatus(r['status']),
            reason_type=r['reason_type'],
            reason_text=r['reason_text'],
            start_time=self._parse_sqlite_dt(r['start_time']),
            end_time=self._parse_sqlite_dt(r['end_time']),
            created_by=r['created_by'],
            created_at=self._parse_sqlite_dt(r['created_at']),
            updated_at=self._parse_sqlite_dt(r['updated_at']),
            revision=int(r['revision'] if 'revision' in r.keys() and r['revision'] is not None else 0)
        )
