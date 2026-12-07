from typing import Any, Callable, List, Optional, Tuple
from datetime import datetime, timedelta
from ..data.dto.remcard_dto import FluidDTO, PatientStatus
from ..data.dao.fluids_dao import FluidsDAO
from .concurrency import DataConflictError, DATA_CONFLICT_MESSAGE, assert_new_row_expected, assert_revision_matches
from .vital_service import VitalService
from .card_entry_undo import preview_card_entry_undo, undo_card_entry
from rem_card.services.write_dispatch import enqueue_service_write


BALANCE_OUTPUT_FIELDS = {"urine", "drain_output", "ng_output", "stool", "other_output"}
BALANCE_OUTCOME_GRACE = timedelta(hours=1)
_PATIENT_STATUS_VALUES = frozenset(status.value for status in PatientStatus)


class FluidService:
    def __init__(self, fluids_dao: FluidsDAO, vital_service: VitalService, data_service=None):
        self.fluids_dao = fluids_dao
        self.vital_service = vital_service
        self.data_service = data_service

    def get_fluids(self, admission_id: int, date: datetime) -> List[FluidDTO]:
        start, end = self.get_balance_bounds(admission_id, date)
        return self.get_fluids_in_bounds(admission_id, start, end)

    def get_fluids_in_bounds(self, admission_id: int, start: datetime, end: datetime) -> List[FluidDTO]:
        return self.fluids_dao.get_fluids(admission_id, start, end)

    def prepare_clinical_conflict_refresh(self, _admission_id=None) -> None:
        prefer_fresh = getattr(self.fluids_dao.db, "prefer_fresh_clinical_reads", None)
        if callable(prefer_fresh):
            prefer_fresh()

    def get_transfusion_diuresis_values(self, admission_id: int, started_at, finished_at) -> dict[str, str]:
        started = self._coerce_datetime(started_at) or datetime.now().replace(second=0, microsecond=0)
        finished = self._coerce_datetime(finished_at) or started
        now = datetime.now()
        values = {
            "before": self.fluids_dao.get_latest_urine_before(int(admission_id), started),
            "hour1": self.fluids_dao.get_transfusion_followup_urine(
                int(admission_id),
                finished + timedelta(hours=1),
                now,
                before_window_minutes=10,
            ),
            "hour2": self.fluids_dao.get_transfusion_followup_urine(
                int(admission_id),
                finished + timedelta(hours=2),
                now,
                before_window_minutes=10,
            ),
        }
        return {slot: self._format_transfusion_diuresis(value) for slot, value in values.items()}

    def enqueue_write(
        self,
        description: str,
        operation: Callable[[], Any],
        on_success: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ):
        enqueue_service_write(self.data_service, description, operation, on_success, on_error)

    def get_balance_bounds(self, admission_id: int, date: datetime) -> Tuple[datetime, datetime]:
        """
        Границы именно для баланса жидкости.

        В UI для баланса уже используется правило "исход + 1 час": после
        перевода/смерти можно закрыть ближайший час выведения. Обычные
        effective_bounds режут данные ровно по времени исхода, из-за чего
        запись 16:00 исчезала при исходе в 15:40.
        """
        shift_start, shift_end = self.vital_service.shift_service.get_day_period(date)
        patient = self.vital_service.patient_dao.get_patient_by_id(admission_id)
        status_event = None
        status_service = getattr(self.vital_service, "status_service", None)
        if status_service:
            try:
                status_event = status_service.get_current_status(admission_id)
            except Exception:
                status_event = None
        return self.get_balance_bounds_for_state(
            admission_id,
            date,
            patient=patient,
            current_status=status_event,
            shift_bounds=(shift_start, shift_end),
        )

    def get_balance_bounds_for_state(
        self,
        admission_id: int,
        date: datetime,
        *,
        patient=None,
        current_status=None,
        shift_bounds: Optional[Tuple[datetime, datetime]] = None,
    ) -> Tuple[datetime, datetime]:
        """
        Та же формула границ баланса, но с уже загруженными patient/status.

        Full snapshot строит vitals и balance вместе; повторное чтение patient/status
        на сетевой БД заметно дороже самой арифметики границ.
        """
        if shift_bounds is None:
            shift_bounds = self.vital_service.shift_service.get_day_period(date)
        terminal_dt = getattr(patient, "transfer_datetime", None)
        if current_status:
            status_value = getattr(current_status, "status", None)
            terminal_dt = (
                current_status.start_time if getattr(status_value, "is_outcome", lambda: False)() else None
            )
        return self._balance_bounds(shift_bounds, getattr(patient, "admission_datetime", None), terminal_dt)

    @staticmethod
    def _balance_bounds(shift_bounds, admission_dt, terminal_dt):
        shift_start, shift_end = shift_bounds
        start = max(shift_start, admission_dt) if admission_dt else shift_start
        end = min(shift_end, terminal_dt + BALANCE_OUTCOME_GRACE) if terminal_dt else shift_end
        return start, end

    def add_fluid(self, dto: FluidDTO, shift_date: Optional[datetime] = None):
        is_ok, msg = self.vital_service.validate_timestamp(dto.admission_id, dto.timestamp, shift_date)
        if not is_ok:
            raise ValueError(msg)
        with self.fluids_dao.db.remcard_transaction():
            self.fluids_dao.add_fluid(dto)

    def upsert_hourly_output(
        self,
        admission_id: int,
        shift_date: datetime,
        hour: int,
        row_key: str,
        value: float,
        is_sum: bool = False,
        expected_revision: Optional[int] = None,
        allow_patient_period: bool = False,
        quick_input_time: Optional[datetime] = None,
        *, expected_fluid_id: int | None = None,
    ):
        """
        Сохраняет выведение по конкретному часу и показателю.
        Возвращает dict с metadata для undo.
        """
        if row_key not in BALANCE_OUTPUT_FIELDS:
            raise ValueError(f"Unsupported fluid output field: {row_key}")

        shift_service = self.vital_service.shift_service
        target_dt = shift_service.resolve_datetime(f"{hour:02d}:00", shift_date)
        shift_bounds = None if allow_patient_period else shift_service.get_day_period(shift_date)
        hour_key = target_dt.strftime("%Y-%m-%d %H")
        value = float(value)

        with self.fluids_dao.db.remcard_transaction() as cursor:
            # Check the admission, current status and cell together after BEGIN.
            cursor.execute(
                f"""
                SELECT a.admission_datetime, COALESCE(a.transfer_datetime, a.death_datetime) AS outcome_datetime,
                       e.status, e.start_time, f.id, f.{row_key} AS current_value,
                       COALESCE(f.revision, 0) AS revision
                FROM admissions a
                LEFT JOIN patient_status_events e ON e.id = (
                    SELECT id FROM patient_status_events
                    WHERE admission_id = a.id AND end_time IS NULL
                    ORDER BY id LIMIT 1
                )
                LEFT JOIN fluids f ON f.id = (
                    SELECT id FROM fluids
                    WHERE admission_id = a.id AND STRFTIME('%Y-%m-%d %H', datetime) = ?
                    ORDER BY DATETIME(datetime), id LIMIT 1
                )
                WHERE a.id = ?
                """,
                (hour_key, admission_id),
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError("Пациент не найден")
            admission_dt = self._coerce_datetime(row["admission_datetime"])
            # Preserve the exact admission timestamp for the first chart hour.
            if admission_dt and target_dt.date() == admission_dt.date() and target_dt.hour == admission_dt.hour:
                target_dt = admission_dt
            outcome_dt = self._coerce_datetime(row["outcome_datetime"])
            status = row["status"]
            if quick_input_time is not None and status in (PatientStatus.TRANSFERRED.value, PatientStatus.DEAD.value):
                actual_outcome = self._coerce_datetime(row["start_time"])
                if actual_outcome and quick_input_time > actual_outcome + timedelta(hours=1):
                    raise ValueError("Ввод выведенного позже часа после исхода невозможен.")
            if allow_patient_period:
                self._validate_patient_period(target_dt, admission_dt, outcome_dt)
            else:
                if status in (PatientStatus.TRANSFERRED.value, PatientStatus.DEAD.value):
                    outcome_dt = self._coerce_datetime(row["start_time"])
                elif status in _PATIENT_STATUS_VALUES:
                    outcome_dt = None
                start_dt, end_dt = self._balance_bounds(shift_bounds, admission_dt, outcome_dt)
                if not start_dt <= target_dt < end_dt:
                    raise ValueError(
                        "Время вне допустимого периода баланса "
                        f"({start_dt.strftime('%d.%m %H:%M')} - {end_dt.strftime('%d.%m %H:%M')})"
                    )
            if row["id"] is not None:
                if expected_fluid_id is not None and int(row["id"]) != expected_fluid_id:
                    raise DataConflictError(DATA_CONFLICT_MESSAGE)
                old_revision = int(row["revision"] or 0)
                assert_revision_matches(old_revision, expected_revision)
                old_value = float(row["current_value"] or 0.0)
                new_value = old_value + value if is_sum else value
                cursor.execute(
                    f"""
                    UPDATE fluids
                    SET {row_key} = ?,
                        last_modified_by = ?,
                        revision = COALESCE(revision, 0) + 1,
                        updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                    WHERE id = ?
                    """,
                    (new_value, "balance", row["id"]),
                )
                if cursor.rowcount != 1:
                    raise DataConflictError(DATA_CONFLICT_MESSAGE)
                return {
                    "action": "update",
                    "fluid_id": row["id"],
                    "old_value": old_value,
                    "new_value": new_value,
                    "old_revision": old_revision,
                    "new_revision": old_revision + 1,
                }

            if expected_fluid_id is not None:
                raise DataConflictError(DATA_CONFLICT_MESSAGE)
            assert_new_row_expected(expected_revision)
            dto = FluidDTO(
                id=None,
                admission_id=admission_id,
                timestamp=target_dt,
                last_modified_by="balance",
            )
            setattr(dto, row_key, value)
            new_id = self.fluids_dao.add_fluid(dto)
            return {
                "action": "add",
                "fluid_id": new_id,
                "old_value": 0.0,
                "new_value": value,
                "old_revision": None,
                "new_revision": 0,
            }

    def preview_hourly_output_undo(self, admission_id):
        return preview_card_entry_undo(self.fluids_dao.db, admission_id, "fluids")

    def undo_latest_hourly_output(self, admission_id, token):
        db = self.fluids_dao.db
        return undo_card_entry(db, admission_id, "fluids", token, db._runtime_role)

    def undo_hourly_output(self, action):
        kind, fluid_id, *values = action
        if kind == "add":
            revision = values[0] if values else None
            self.delete_fluid_by_id(fluid_id, expected_revision=revision)
            return {"action": kind, "fluid_id": fluid_id}
        if kind == "update":
            row_key, old_value, *revisions = values
            revision = revisions[0] if revisions else None
            next_revision = self.restore_hourly_output(fluid_id, row_key, old_value, expected_revision=revision)
            return {"action": kind, "fluid_id": fluid_id, "row_key": row_key, "old_value": old_value,
                    "revision": next_revision}
        raise ValueError(f"Unknown balance undo action: {kind}")

    def restore_hourly_output(
        self,
        fluid_id: int,
        row_key: str,
        old_value: float,
        expected_revision: Optional[int] = None,
    ):
        if row_key not in BALANCE_OUTPUT_FIELDS:
            raise ValueError(f"Unsupported fluid output field: {row_key}")
        with self.fluids_dao.db.remcard_transaction() as cursor:
            cursor.execute("SELECT COALESCE(revision, 0) AS revision FROM fluids WHERE id = ?", (fluid_id,))
            row = cursor.fetchone()
            if not row:
                raise DataConflictError(DATA_CONFLICT_MESSAGE)
            old_revision = int(row["revision"] or 0)
            assert_revision_matches(old_revision, expected_revision)
            cursor.execute(
                f"""
                UPDATE fluids
                SET {row_key} = ?,
                    last_modified_by = ?,
                    revision = COALESCE(revision, 0) + 1,
                    updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                WHERE id = ?
                """,
                (float(old_value), "balance_undo", fluid_id),
            )
            if cursor.rowcount != 1:
                raise DataConflictError(DATA_CONFLICT_MESSAGE)
            return old_revision + 1

    def delete_fluid_by_id(self, fluid_id: int, expected_revision: Optional[int] = None):
        with self.fluids_dao.db.remcard_transaction():
            self.fluids_dao.delete_fluid(fluid_id, expected_revision=expected_revision)

    def get_fluid_row_by_id(self, fluid_id: int):
        return self.fluids_dao.db.fetch_one_remcard("SELECT * FROM fluids WHERE id = ?", (fluid_id,))

    @staticmethod
    def _validate_patient_period(target_dt: datetime, admission_dt, terminal_dt):
        if admission_dt and target_dt < admission_dt:
            raise ValueError(
                "Время меньше времени поступления "
                f"({admission_dt.strftime('%d.%m.%Y %H:%M')})"
            )

        if terminal_dt and target_dt > terminal_dt:
            raise ValueError(
                "Время больше времени исхода "
                f"({terminal_dt.strftime('%d.%m.%Y %H:%M')})"
            )

    @staticmethod
    def _coerce_datetime(value) -> Optional[datetime]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value).strip().replace(" ", "T"))
        except ValueError:
            return None

    @staticmethod
    def _format_transfusion_diuresis(value) -> str:
        if value is None:
            return ""
        amount = float(value)
        if amount <= 0:
            return ""
        amount_text = f"{int(amount)}" if amount.is_integer() else f"{amount:g}"
        return f"{amount_text} мл, желтая"
