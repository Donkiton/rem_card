import sqlite3
import threading
import time
from collections import OrderedDict
from typing import Dict, List, Tuple, Optional, Callable, Any, Sequence
from datetime import datetime, timedelta
from ..data.dao.patient_status_dao import InitialStatusOutcome, PatientStatusDAO
from ..data.dto.remcard_dto import PatientStatus, PatientStatusEventDTO
from .ventilation_service import VentilationService
from rem_card.app.logger import logger
from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded, SQLiteBeginBusyError
from rem_card.services.clinical_write import clinical_write
from rem_card.services.operblock_handoff_service import OperBlockHandoffService
from rem_card.services.write_dispatch import enqueue_service_write, service_write_failure_state


def transfer_error_message(exc: Exception) -> str:
    if service_write_failure_state(exc) == "unknown":
        return "Результат перевода не подтверждён. Перед повтором проверьте текущий статус пациента."
    if isinstance(exc, SQLiteBeginBusyError):
        return "Перевод не начат: база данных занята. Повторите попытку."
    return str(exc)

class PatientStatusService:
    INITIAL_STATUS_QUEUE_DEADLINE_SEC = 15.0
    INITIAL_STATUS_WRITE_BUDGET_MS = 3000
    INITIAL_STATUS_RETRIES = 2
    INITIAL_STATUS_RETRY_DELAY_SEC = 0.1
    INITIAL_STATUS_COMPLETED_CACHE_SIZE = 512
    TRANSFER_BEGIN_BUSY_TIMEOUT_MS = 200

    def __init__(
        self,
        status_dao: PatientStatusDAO,
        *,
        data_service=None,
        ventilation_service: Optional[VentilationService] = None,
        ventilation_dao=None,
    ):
        self.status_dao = status_dao
        self.data_service = data_service
        self.operblock_handoff_service = OperBlockHandoffService(status_dao.db)
        if ventilation_service is not None:
            self.ventilation_service = ventilation_service
        elif ventilation_dao is not None:
            self.ventilation_service = VentilationService(ventilation_dao, data_service=data_service)
        else:
            self.ventilation_service = None
        self._initial_status_lock = threading.Lock()
        self._initial_status_pending: set[tuple[int, str, str]] = set()
        self._initial_status_completed: OrderedDict[tuple[int, str, str], None] = OrderedDict()
        self._transfer_lock = threading.Lock()
        self._pending_transfers: set[int] = set()

    def change_status(self, admission_id: int, new_status: PatientStatus, 
                      reason_type: Optional[str] = None, reason_text: Optional[str] = None, 
                      user_id: Optional[str] = None,
                      expected_active_event_id: Optional[int] = None,
                      expected_active_revision: Optional[int] = None,
                      *,
                      event_time: Optional[datetime] = None) -> bool:
        """РЎРјРµРЅР° СЃС‚Р°С‚СѓСЃР° РїР°С†РёРµРЅС‚Р°."""
        if new_status == PatientStatus.OR and self.operblock_handoff_service.is_available():
            result = self.operblock_handoff_service.dispatch_from_rao(
                admission_id,
                reason_text=str(reason_text or ""),
                user_id=user_id,
                expected_active_event_id=expected_active_event_id,
                expected_active_revision=expected_active_revision,
                event_time=event_time,
            )
            ok = bool(result)
        else:
            ok = self.status_dao.change_status(
                admission_id,
                new_status,
                reason_type,
                reason_text,
                user_id,
                expected_active_event_id=expected_active_event_id,
                expected_active_revision=expected_active_revision,
                event_time=event_time,
            )
        if ok:
            self._sync_ventilation_for_admission(admission_id)
        return ok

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
        """Смена финального статуса вместе с записью структурированных деталей исхода."""
        ok = self.status_dao.change_status_with_outcome_details(
            admission_id,
            new_status,
            event_time,
            reason_type,
            reason_text,
            user_id,
            admission_details,
            expected_active_event_id=expected_active_event_id,
            expected_active_revision=expected_active_revision,
            expected_admission_revision=expected_admission_revision,
            late_card_shift_start=late_card_shift_start,
            late_outcome_reference_at=late_outcome_reference_at,
        )
        if ok:
            self._sync_ventilation_for_admission(admission_id)
        return ok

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
        """Фиксирует успешную СЛР без перевода пациента в финальный исход."""
        return self.status_dao.record_cpr_recovery(
            admission_id,
            clinical_time,
            recovery_time,
            reason_text=reason_text,
            user_id=user_id,
            admission_details=admission_details,
            expected_active_event_id=expected_active_event_id,
            expected_active_revision=expected_active_revision,
            expected_admission_revision=expected_admission_revision,
        )

    def get_admission_outcome_context(self, admission_id: int) -> Dict[str, Any]:
        return self.status_dao.get_admission_outcome_context(admission_id)

    def load_outcome_form(self, admission_id, shift_start, reference, *, force_central=False):
        db = self.status_dao.db
        with db.snapshot_read_scope("outcome_form", force_central=force_central):
            context = self.get_admission_outcome_context(admission_id)
            current_event = self.get_current_status(admission_id)
            late_state = self.get_late_outcome_card_state(
                admission_id, shift_start, reference_dt=reference,
            ) if shift_start is not None else {}
        return context, late_state, current_event

    def get_late_outcome_card_state(
        self,
        admission_id: int,
        shift_start: datetime,
        *,
        reference_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        return self.status_dao.get_late_outcome_card_state(
            admission_id,
            shift_start,
            reference_dt=reference_dt,
        )

    def rollback_last_status(
        self,
        admission_id: int,
        expected_active_event_id: Optional[int] = None,
        expected_active_revision: Optional[int] = None,
        *,
        expected_latest_event_id: Optional[int] = None,
        expected_latest_revision: Optional[int] = None,
    ) -> bool:
        """РћС‚РєР°С‚ РїРѕСЃР»РµРґРЅРµРіРѕ РёР·РјРµРЅРµРЅРёСЏ СЃС‚Р°С‚СѓСЃР°."""
        ok = self.status_dao.rollback_last_status(
            admission_id,
            expected_active_event_id=expected_active_event_id,
            expected_active_revision=expected_active_revision,
            expected_latest_event_id=expected_latest_event_id,
            expected_latest_revision=expected_latest_revision,
        )
        if ok:
            self._sync_ventilation_for_admission(admission_id)
        return ok

    def ensure_initial_status(
        self,
        admission_id: int,
        shift_start: datetime,
        admission_datetime: Optional[datetime],
        user_id: str = "SYSTEM",
    ) -> InitialStatusOutcome:
        """РћР±РµСЃРїРµС‡РёРІР°РµС‚ РЅР°Р»РёС‡РёРµ РЅР°С‡Р°Р»СЊРЅРѕРіРѕ СЃС‚Р°С‚СѓСЃР°."""
        return self.status_dao.ensure_initial_status(admission_id, shift_start, admission_datetime, user_id)

    @staticmethod
    def _initial_status_key(
        admission_id: int,
        shift_start: datetime,
        admission_datetime: Optional[datetime],
    ) -> tuple[int, str, str]:
        normalized_shift = shift_start.replace(microsecond=0).isoformat(timespec="seconds")
        normalized_admission = (
            admission_datetime.replace(microsecond=0).isoformat(timespec="seconds")
            if admission_datetime is not None
            else ""
        )
        return int(admission_id), normalized_shift, normalized_admission

    def invalidate_initial_status_cache(self, admission_id: Optional[int] = None) -> None:
        """Сбрасывает completed-key после внешних изменений статуса или госпитализации."""
        with self._initial_status_lock:
            if admission_id is None:
                self._initial_status_completed.clear()
                return
            target = int(admission_id)
            for key in list(self._initial_status_completed):
                if key[0] == target:
                    self._initial_status_completed.pop(key, None)

    @staticmethod
    def _is_retryable_initial_status_failure(exc: Any) -> bool:
        """Return true only for a commit timeout whose SQLite busy cause is known."""
        if not isinstance(exc, QueuedWriteDeadlineExceeded):
            return False
        # This exact controller outcome is emitted after COMMIT fails and the
        # transaction has rolled back. "before commit" is a different outcome.
        if str(exc) != "Write budget exhausted at commit":
            return False

        current = exc.__cause__ or exc.__context__
        seen: set[int] = set()
        while isinstance(current, BaseException) and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, sqlite3.OperationalError):
                message = str(current).lower()
                if (
                    "database is locked" in message
                    or "database table is locked" in message
                    or ("busy" in message and "sqlite" in message)
                ):
                    return True
            current = current.__cause__ or current.__context__
        return False

    def enqueue_initial_status(
        self,
        admission_id: int,
        shift_start: datetime,
        admission_datetime: Optional[datetime],
        user_id: str = "SYSTEM",
        *,
        on_success: Optional[Callable[[InitialStatusOutcome], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        on_settled: Optional[Callable[[str, Any], None]] = None,
    ) -> bool:
        """Ставит начальный статус в bounded write queue без ожидания из read path."""
        if self.data_service is None:
            logger.info(
                "[StatusService] Initial status write skipped without DataService admission_id=%s",
                admission_id,
            )
            return False

        key = self._initial_status_key(admission_id, shift_start, admission_datetime)
        with self._initial_status_lock:
            if key in self._initial_status_pending or key in self._initial_status_completed:
                return False
            self._initial_status_pending.add(key)

        retry_deadline = time.perf_counter() + self.INITIAL_STATUS_QUEUE_DEADLINE_SEC

        def operation() -> InitialStatusOutcome:
            retries_left = self.INITIAL_STATUS_RETRIES
            while True:
                try:
                    return self.ensure_initial_status(
                        admission_id,
                        shift_start,
                        admission_datetime,
                        user_id,
                    )
                except Exception as exc:
                    remaining_sec = retry_deadline - time.perf_counter()
                    if (
                        retries_left <= 0
                        or remaining_sec <= 0
                        or not self._is_retryable_initial_status_failure(exc)
                    ):
                        raise
                    retries_left -= 1
                    logger.warning(
                        "[StatusService] Retrying initial status after confirmed busy rollback "
                        "admission_id=%s retries_left=%s",
                        admission_id,
                        retries_left,
                    )
                    time.sleep(min(self.INITIAL_STATUS_RETRY_DELAY_SEC, remaining_sec))
                    if time.perf_counter() >= retry_deadline:
                        raise

        def settled(state: str, payload: Any) -> None:
            with self._initial_status_lock:
                self._initial_status_pending.discard(key)
                if state == "committed" and isinstance(payload, InitialStatusOutcome):
                    self._initial_status_completed[key] = None
                    self._initial_status_completed.move_to_end(key)
                    while len(self._initial_status_completed) > self.INITIAL_STATUS_COMPLETED_CACHE_SIZE:
                        self._initial_status_completed.popitem(last=False)
            if on_settled:
                on_settled(state, payload)

        try:
            accepted = self.data_service.enqueue_write(
                description=f"ensure_initial_patient_status:{int(admission_id)}",
                operation=operation,
                on_success=on_success,
                on_error=on_error,
                on_settled=settled,
                write_metadata={
                    "queue_deadline_sec": max(0.001, retry_deadline - time.perf_counter()),
                    "write_budget_ms": self.INITIAL_STATUS_WRITE_BUDGET_MS,
                    # The internal loop owns the narrow, rollback-confirmed
                    # retries; the generic queue must not retry raw BUSY.
                    "queue_retryable": False,
                    "queue_retries_left": 0,
                },
            )
        except Exception:
            with self._initial_status_lock:
                self._initial_status_pending.discard(key)
            raise
        if accepted is False:
            # DataService guarantees that on_settled already ran for rejection.
            with self._initial_status_lock:
                self._initial_status_pending.discard(key)
        return bool(accepted)

    def get_current_status(self, admission_id: int) -> Optional[PatientStatusEventDTO]:
        """Р’РѕР·РІСЂР°С‰Р°РµС‚ С‚РµРєСѓС‰РёР№ Р°РєС‚РёРІРЅС‹Р№ СЃС‚Р°С‚СѓСЃ РїР°С†РёРµРЅС‚Р°."""
        return self.status_dao.get_active_event(admission_id)

    def get_current_statuses_bulk(self, admission_ids: Sequence[int]) -> Dict[int, Optional[PatientStatusEventDTO]]:
        ids = [int(adm_id) for adm_id in admission_ids if adm_id is not None]
        if not ids:
            return {}

        placeholders = ",".join("?" for _ in ids)
        query = f"""
            SELECT *
            FROM patient_status_events
            WHERE end_time IS NULL
              AND admission_id IN ({placeholders})
        """
        rows = self.status_dao.db.fetch_all_remcard(query, tuple(ids))
        result: Dict[int, Optional[PatientStatusEventDTO]] = {adm_id: None for adm_id in ids}
        for row in rows:
            mapped = self.status_dao._map_row(row)
            result[int(mapped.admission_id)] = mapped
        return result

    def is_active_at(self, admission_id: int, timestamp: datetime) -> bool:
        """
        РџСЂРѕРІРµСЂСЏРµС‚, Р±С‹Р» Р»Рё РїР°С†РёРµРЅС‚ РІ СЃС‚Р°С‚СѓСЃРµ ACTIVE РІ СѓРєР°Р·Р°РЅРЅС‹Р№ РјРѕРјРµРЅС‚ РІСЂРµРјРµРЅРё.
        """
        event = self.get_event_at(admission_id, timestamp)
        # Р›РћР“ Р”Р›РЇ РћРўР›РђР”РљР (Р±СѓРґРµС‚ РІРёРґРµРЅ РІ С‚РµСЂРјРёРЅР°Р»Рµ РїСЂРё Р·Р°РїСѓСЃРєРµ С‡РµСЂРµР· -m)
        logger.debug(f"[StatusService] Checking status at {timestamp.strftime('%H:%M:%S')}. Found event: {event.status.value if event else 'None'}")
        
        if event:
            return event.status == PatientStatus.ACTIVE
        return False

    def get_event_at(self, admission_id: int, timestamp: datetime, *, include_cpr: bool = False) -> Optional[PatientStatusEventDTO]:
        """
        Р’РѕР·РІСЂР°С‰Р°РµС‚ СЃРѕР±С‹С‚РёРµ, РєРѕС‚РѕСЂРѕРµ РїРѕРєСЂС‹РІР°РµС‚ СѓРєР°Р·Р°РЅРЅС‹Р№ РјРѕРјРµРЅС‚ РІСЂРµРјРµРЅРё.
        РћР±СЂРµР·Р°РµС‚ СЃРµРєСѓРЅРґС‹ Рё РјРёРєСЂРѕСЃРµРєСѓРЅРґС‹ РґР»СЏ СЃСЂР°РІРЅРµРЅРёСЏ РјРёРЅСѓС‚ РІ РјРёРЅСѓС‚Сѓ,
        С‡С‚РѕР±С‹ РІСЂР°С‡ РјРѕРі РІРІРѕРґРёС‚СЊ РґР°РЅРЅС‹Рµ СЂРѕРІРЅРѕ РЅР° РіСЂР°РЅРёС†Рµ СЃРѕР±С‹С‚РёР№ (РЅР°РїСЂРёРјРµСЂ, 15:04).
        """
        query = """
            SELECT * FROM patient_status_events 
            WHERE admission_id = ? 
            ORDER BY DATETIME(start_time) DESC, id DESC
        """
        rows = self.status_dao.db.fetch_all_remcard(query, (admission_id,))
        
        # РћР±СЂРµР·Р°РµРј СЃРµРєСѓРЅРґС‹ Рё РјРёРєСЂРѕСЃРµРєСѓРЅРґС‹ Сѓ РёСЃРєРѕРјРѕРіРѕ РІСЂРµРјРµРЅРё
        target_dt = timestamp.replace(second=0, microsecond=0)
        
        found_event = None
        candidates = []
        
        for r in rows:
            event = self.status_dao._map_row(r)
            if not include_cpr and event.status == PatientStatus.CPR:
                continue
            # РћР±СЂРµР·Р°РµРј СЃРµРєСѓРЅРґС‹ Рё РјРёРєСЂРѕСЃРµРєСѓРЅРґС‹ Сѓ РіСЂР°РЅРёС† СЃРѕР±С‹С‚РёСЏ
            start_dt = event.start_time.replace(second=0, microsecond=0)
            end_dt = event.end_time.replace(second=0, microsecond=0) if event.end_time else None
            
            # РЎРѕР±РёСЂР°РµРј РІСЃРµ СЃРѕР±С‹С‚РёСЏ, РєРѕС‚РѕСЂС‹Рµ РЅР°С‡Р°Р»РёСЃСЊ <= target_dt Рё Р·Р°РєРѕРЅС‡РёР»РёСЃСЊ >= target_dt
            if start_dt <= target_dt:
                if end_dt is None or end_dt >= target_dt:
                    candidates.append(event)
        
        if candidates:
            # Р•СЃР»Рё РЅР° РѕРґРЅСѓ РјРёРЅСѓС‚Сѓ (СЃС‚С‹Рє) РїСЂРµС‚РµРЅРґСѓСЋС‚ РґРІР° СЃРѕР±С‹С‚РёСЏ, РїСЂРёРѕСЂРёС‚РµС‚ РѕС‚РґР°РµС‚СЃСЏ ACTIVE,
            # С‡С‚РѕР±С‹ РІСЂР°С‡ РјРѕРі РІРЅРµСЃС‚Рё РїРѕРєР°Р·Р°С‚РµР»Рё СЂРѕРІРЅРѕ РІ РјРёРЅСѓС‚Сѓ СѓС…РѕРґР° РёР»Рё РїСЂРёР±С‹С‚РёСЏ.
            active_candidate = next((c for c in candidates if c.status == PatientStatus.ACTIVE), None)
            if active_candidate:
                found_event = active_candidate
            else:
                found_event = candidates[0] # Р‘РµСЂРµРј СЃР°РјРѕРµ СЃРІРµР¶РµРµ, РµСЃР»Рё РЅРµС‚ ACTIVE

        logger.debug(f"[StatusService] get_event_at({target_dt.strftime('%H:%M')}): Found {found_event.status.value if found_event else 'None'}")
        return found_event

    def get_next_active_event_start(self, admission_id: int, after_time: datetime) -> Optional[datetime]:
        """РќР°С…РѕРґРёС‚ РЅР°С‡Р°Р»Рѕ Р±Р»РёР¶Р°Р№С€РµРіРѕ СЃР»РµРґСѓСЋС‰РµРіРѕ СЃРѕР±С‹С‚РёСЏ ACTIVE РїРѕСЃР»Рµ СѓРєР°Р·Р°РЅРЅРѕРіРѕ РІСЂРµРјРµРЅРё."""
        query = """
            SELECT start_time FROM patient_status_events 
            WHERE admission_id = ? 
            AND status = ?
            AND DATETIME(start_time) > DATETIME(?)
            ORDER BY DATETIME(start_time) ASC, id ASC
            LIMIT 1
        """
        row = self.status_dao.db.fetch_one_remcard(
            query,
            (admission_id, PatientStatus.ACTIVE.value, after_time.isoformat()),
        )
            
        if row:
            return datetime.fromisoformat(row['start_time'].replace(' ', 'T'))
        return None

    def get_active_intervals(self, admission_id: int, start_limit: datetime, end_limit: datetime) -> List[Tuple[datetime, datetime]]:
        """
        Р’РѕР·РІСЂР°С‰Р°РµС‚ СЃРїРёСЃРѕРє РёРЅС‚РµСЂРІР°Р»РѕРІ (start, end) РґР»СЏ СЃС‚Р°С‚СѓСЃР° ACTIVE РІ Р·Р°РґР°РЅРЅРѕРј РґРёР°РїР°Р·РѕРЅРµ РІСЂРµРјРµРЅРё.
        РСЃРїРѕР»СЊР·СѓРµС‚СЃСЏ РґР»СЏ СЂР°СЃС‡С‘С‚Р° РёРЅС„СѓР·РёР№ Рё Р±Р°Р»Р°РЅСЃР°.
        """
        query = """
            SELECT *
            FROM patient_status_events
            WHERE admission_id = ?
              AND status = ?
              AND datetime(start_time) <= datetime(?)
              AND (end_time IS NULL OR datetime(end_time) >= datetime(?))
            ORDER BY DATETIME(start_time) ASC, id ASC
        """
        rows = self.status_dao.db.fetch_all_remcard(
            query,
            (
                admission_id,
                PatientStatus.ACTIVE.value,
                end_limit.isoformat(),
                start_limit.isoformat(),
            ),
        )

        active_intervals = []
        for row in rows:
            ev = self.status_dao._map_row(row)
            int_start = ev.start_time.replace(second=0, microsecond=0)
            int_end = ev.end_time.replace(second=0, microsecond=0) if ev.end_time else end_limit

            overlap_start = max(int_start, start_limit)
            overlap_end = min(int_end, end_limit)
            if overlap_start <= overlap_end:
                active_intervals.append((overlap_start, overlap_end))

        return active_intervals

    def get_events(self, admission_id: int) -> List[PatientStatusEventDTO]:
        """Р’РѕР·РІСЂР°С‰Р°РµС‚ РёСЃС‚РѕСЂРёСЋ СЃРѕР±С‹С‚РёР№."""
        return self.status_dao.get_events(admission_id)

    def get_movement_snapshot(self, admission_id: int, shift_start=None, shift_end=None) -> dict:
        """Load all movement controls from one pinned source, outside the UI thread."""
        db = self.status_dao.db
        with db.snapshot_read_scope("movement", force_central=True):
            version = db.get_latest_change_id(admission_id=admission_id, include_global=False)
            all_events = self.get_events(admission_id)
            current = next((event for event in all_events if event.end_time is None), None)
            now = datetime.now()
            is_archive = bool(shift_start and shift_end and shift_end < now)
            late_state = self.get_late_outcome_card_state(
                admission_id, shift_start, reference_dt=now,
            ) if is_archive else {}
            events = all_events
            if shift_start and shift_end:
                start = shift_start.replace(microsecond=0)
                end = shift_end.replace(microsecond=0)
                events = [event for event in all_events if (
                    event.start_time.replace(microsecond=0) < end
                    and (event.end_time is None or event.end_time.replace(microsecond=0) > start)
                ) or (
                    is_archive and late_state.get("eligible")
                    and event.status in (PatientStatus.TRANSFERRED, PatientStatus.DEAD)
                    and event.start_time >= shift_end
                    and event.created_at is not None and event.created_at >= shift_end
                    and event.start_time <= event.created_at.replace(second=0, microsecond=0) + timedelta(hours=2)
                )]
            return {
                "admission_id": admission_id,
                "version": version, "events": events, "is_archive": is_archive,
                "current_status": current, "total_events": len(all_events),
                "latest_event": all_events[-1] if all_events else None,
                "late_state": late_state,
            }

    def get_events_in_range(self, admission_id: int, start: datetime, end: datetime) -> List[PatientStatusEventDTO]:
        """Р’РѕР·РІСЂР°С‰Р°РµС‚ СЃРѕР±С‹С‚РёСЏ, РїРµСЂРµСЃРµРєР°СЋС‰РёРµСЃСЏ СЃ Р·Р°РґР°РЅРЅС‹Рј РёРЅС‚РµСЂРІР°Р»РѕРј РІСЂРµРјРµРЅРё."""
        all_events = self.get_events(admission_id)
        filtered = []
        
        # РќРѕСЂРјР°Р»РёР·СѓРµРј РіСЂР°РЅРёС†С‹ РґР»СЏ СЃСЂР°РІРЅРµРЅРёСЏ
        range_start = start.replace(microsecond=0)
        range_end = end.replace(microsecond=0)
        
        for ev in all_events:
            # РќРѕСЂРјР°Р»РёР·СѓРµРј РіСЂР°РЅРёС†С‹ СЃРѕР±С‹С‚РёСЏ
            ev_start = ev.start_time.replace(microsecond=0)
            ev_end = ev.end_time.replace(microsecond=0) if ev.end_time else None
            
            # РџРµСЂРµСЃРµС‡РµРЅРёРµ РёРЅС‚РµСЂРІР°Р»РѕРІ [ev.start, ev.end] Рё [start, end]
            # ev.start < end AND (ev.end IS NULL OR ev.end > start)
            if ev_start < range_end and (ev_end is None or ev_end > range_start):
                filtered.append(ev)
        return filtered

    def update_event_bounds(
        self,
        event_id: int,
        new_start: datetime,
        new_end: Optional[datetime],
        new_reason: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> bool:
        """РћР±РЅРѕРІР»РµРЅРёРµ РіСЂР°РЅРёС† СЃРѕР±С‹С‚РёСЏ С‡РµСЂРµР· DAO."""
        event = self.status_dao.get_event_by_id(event_id)
        ok = self.status_dao.update_event_bounds(
            event_id,
            new_start,
            new_end,
            new_reason,
            expected_revision=expected_revision,
        )
        if ok and event:
            self._sync_ventilation_for_admission(event.admission_id)
        return ok

    def _sync_ventilation_for_admission(self, admission_id: int):
        if not self.ventilation_service:
            return
        try:
            current = self.status_dao.get_active_event(admission_id)
            if not current:
                self.ventilation_service.sync_outcome_status(
                    admission_id,
                    status_value=None,
                    status_time=None,
                )
                return
            self.ventilation_service.sync_outcome_status(
                admission_id,
                status_value=current.status.value,
                status_time=current.start_time,
            )
        except Exception as exc:
            active_transaction = getattr(self.status_dao.db, "has_active_clinical_transaction", None)
            if callable(active_transaction) and active_transaction():
                raise
            logger.warning(
                "[StatusService] Failed to synchronize ventilation outcome for admission_id=%s: %s",
                admission_id,
                exc,
            )

    # --- Async Write Orchestration ---
    def enqueue_write(
        self,
        description: str,
        operation: Callable[[], Any],
        on_success: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ):
        if self.data_service:
            self.data_service.enqueue_write(
                description=description,
                operation=operation,
                on_success=on_success,
                on_error=on_error,
            )
            return

        try:
            result = operation()
            if on_success:
                on_success(result)
        except Exception as exc:
            if on_error:
                on_error(exc)
            else:
                raise

    def enqueue_change_status(
        self,
        admission_id: int,
        new_status: PatientStatus,
        reason_type: Optional[str] = None,
        reason_text: Optional[str] = None,
        user_id: Optional[str] = None,
        expected_active_event_id: Optional[int] = None,
        expected_active_revision: Optional[int] = None,
        on_success: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ):
        self.enqueue_write(
            description=f"status_change:{admission_id}:{new_status.value}",
            operation=clinical_write(
                self, "change_status",
                admission_id,
                new_status,
                reason_type,
                reason_text,
                user_id,
                expected_active_event_id=expected_active_event_id,
                expected_active_revision=expected_active_revision,
                event_time=datetime.now(),
                target="status",
            ),
            on_success=on_success,
            on_error=on_error,
        )

    def enqueue_change_status_with_outcome_details(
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
        on_success: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ):
        description = f"status_outcome:{admission_id}:{new_status.value}"
        event_time = event_time if event_time is not None else datetime.now()
        command = clinical_write(
            self, "change_status_with_outcome_details",
            admission_id,
            new_status,
            event_time,
            reason_type,
            reason_text,
            user_id,
            admission_details,
            expected_active_event_id=expected_active_event_id,
            expected_active_revision=expected_active_revision,
            expected_admission_revision=expected_admission_revision,
            late_card_shift_start=late_card_shift_start,
            late_outcome_reference_at=late_outcome_reference_at,
            target="status",
        )

        if new_status != PatientStatus.TRANSFERRED:
            self.enqueue_write(description, command, on_success=on_success, on_error=on_error)
            return

        with self._transfer_lock:
            already_pending = admission_id in self._pending_transfers
            if not already_pending:
                self._pending_transfers.add(admission_id)
        if already_pending:
            if on_error:
                on_error(RuntimeError("Перевод пациента уже сохраняется."))
            return

        def settled(_state, _payload):
            with self._transfer_lock:
                self._pending_transfers.discard(admission_id)

        def finish_transfer(result):
            if not result and on_error:
                on_error(RuntimeError("Перевод не сохранён. Проверьте время перевода и текущий статус пациента."))
            elif on_success:
                on_success(result)

        try:
            enqueue_service_write(
                self.data_service,
                description,
                command,
                on_success=finish_transfer,
                on_error=on_error,
                on_settled=settled,
                write_metadata={
                    "begin_busy_timeouts_ms": {"status_outcome_details": self.TRANSFER_BEGIN_BUSY_TIMEOUT_MS},
                    "queue_retryable": False,
                },
            )
        except Exception:
            settled(None, None)
            raise

    def is_transfer_pending(self, admission_id: int) -> bool:
        with self._transfer_lock:
            return admission_id in self._pending_transfers

    def enqueue_record_cpr_recovery(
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
        on_success: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ):
        clinical_time = clinical_time if clinical_time is not None else datetime.now()
        recovery_time = recovery_time if recovery_time is not None else clinical_time
        self.enqueue_write(
            description=f"status_cpr_recovery:{admission_id}",
            operation=clinical_write(
                self, "record_cpr_recovery",
                admission_id,
                clinical_time,
                recovery_time,
                reason_text=reason_text,
                user_id=user_id,
                admission_details=admission_details,
                expected_active_event_id=expected_active_event_id,
                expected_active_revision=expected_active_revision,
                expected_admission_revision=expected_admission_revision,
                target="status",
            ),
            on_success=on_success,
            on_error=on_error,
        )

    def enqueue_rollback_last_status(
        self,
        admission_id: int,
        expected_active_event_id: Optional[int] = None,
        expected_active_revision: Optional[int] = None,
        on_success: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        *,
        expected_latest_event_id: Optional[int] = None,
        expected_latest_revision: Optional[int] = None,
    ):
        self.enqueue_write(
            description=f"status_rollback:{admission_id}",
            operation=clinical_write(
                self, "rollback_last_status",
                admission_id,
                expected_active_event_id=expected_active_event_id,
                expected_active_revision=expected_active_revision,
                expected_latest_event_id=expected_latest_event_id,
                expected_latest_revision=expected_latest_revision,
                target="status",
            ),
            on_success=on_success,
            on_error=on_error,
        )

    def enqueue_update_event_bounds(
        self,
        event_id: int,
        new_start: datetime,
        new_end: Optional[datetime],
        new_reason: Optional[str] = None,
        expected_revision: Optional[int] = None,
        on_success: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
    ):
        self.enqueue_write(
            description=f"status_update_bounds:{event_id}",
            operation=clinical_write(
                self, "update_event_bounds",
                event_id,
                new_start,
                new_end,
                new_reason,
                expected_revision=expected_revision,
                target="status",
            ),
            on_success=on_success,
            on_error=on_error,
        )

    def get_non_active_intervals_longer_than(self, admission_id: int, start_limit: datetime, end_limit: datetime, min_minutes: int = 60) -> List[Tuple[datetime, datetime]]:
        """
        Р’РѕР·РІСЂР°С‰Р°РµС‚ РёРЅС‚РµСЂРІР°Р»С‹ РќР•-ACTIVE (OUT, OR), РґР»РёС‚РµР»СЊРЅРѕСЃС‚СЊ РєРѕС‚РѕСЂС‹С… >= min_minutes.
        РСЃРїРѕР»СЊР·СѓРµС‚СЃСЏ РґР»СЏ РѕС‚СЂРёСЃРѕРІРєРё СЂР°Р·СЂС‹РІРѕРІ РЅР° РіСЂР°С„РёРєР°С….
        """
        events = self.status_dao.get_events(admission_id)
        gaps = []
        
        for ev in events:
            if ev.status == PatientStatus.ACTIVE:
                continue
            if ev.status == PatientStatus.CPR:
                continue

            int_start = ev.start_time
            int_end = ev.end_time if ev.end_time else datetime.now()
            
            overlap_start = max(int_start, start_limit)
            overlap_end = min(int_end, end_limit)
            
            if overlap_start < overlap_end:
                duration = (overlap_end - overlap_start).total_seconds() / 60
                if duration >= min_minutes:
                    gaps.append((overlap_start, overlap_end))
                    
        return gaps


