from datetime import datetime, timedelta
from collections import OrderedDict
import time
from PySide6.QtWidgets import QWidget
from PySide6.QtCore import Qt, QTimer, Signal
from shiboken6 import isValid
from .nurse_order_card import NurseOrderCard
from .order_mark_state import OrderMarkState
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.clinical_write_dialog import refresh_clinical_write_context, show_clinical_write_failure
from rem_card.app.logger import logger
from rem_card.app.clinical_timing import requested
from rem_card.services.clinical_write import clinical_write
from rem_card.services.order_domain_service import NURSE_MARK_EXECUTED
from rem_card.services import persistent_snapshot_cache
from rem_card.ui.shared.async_call import AsyncCallThread

PENDING_MARK_TTL_SEC = 8.0
SECTOR_1A_BEFORE_MIN = 60
SECTOR_1A_AFTER_MIN = 180
TIME_TIMER_MAX_MS = 60 * 60 * 1000
CURRENT_ORDERS_CACHE_LIMIT = 10
CURRENT_ORDERS_CACHE_FORMAT_VERSION = 2
CURRENT_ORDERS_REFRESH_ENTITIES = {
    "orders",
    "administrations",
    "lab_orders",
    "admissions",
    "patient_status_events",
}

class CurrentNurseOrdersWidget(QWidget):
    """Менеджер назначений в 1а. Сектор 5 теперь принадлежит питанию."""
    localBalanceChanged = Signal()
    balanceRefreshRequested = Signal()

    def __init__(self, service, sector_1a, sector_5, parent=None):
        # This is a non-visual controller for Sector1a. Give it the same Qt
        # lifetime so its timer cannot outlive the layout and card children.
        super().__init__(parent or sector_1a)
        self.hide()
        self.service = service 
        self.sector_1a = sector_1a
        self.sector_5 = sector_5
        self.admission_id = None
        self.shift_date = None
        
        self.cards_1a = {}
        self._card_signatures_1a = {}
        self._last_render_signature_1a = None
        self._last_lock_warning_ts = 0.0
        self._mark_state = OrderMarkState(PENDING_MARK_TTL_SEC)
        self._pending_marks = self._mark_state.pending
        self._pending_mark_timer = QTimer(self)
        self._pending_mark_timer.setSingleShot(True)
        self._pending_mark_timer.timeout.connect(self._on_pending_mark_timeout)
        self._all_data = []
        self._snapshot_cache = OrderedDict()
        self._is_shutting_down = False
        self._refresh_worker = None
        self._refresh_request = None
        self._refresh_generation = 0
        self._persistent_cache_allowed = True
        
        self._time_timer = QTimer(self)
        self._time_timer.setSingleShot(True)
        self._time_timer.timeout.connect(self._render_from_cache)
        if self.sector_1a is not None:
            self.sector_1a.destroyed.connect(self._on_sector_destroyed)
        self._clear_sector_5()

    def set_context(self, admission_id, shift_date):
        if self._is_shutting_down:
            return
        # Если пациент сменился, очищаем кэш виджетов
        if self._cache_key_for(self.admission_id, self.shift_date) != self._cache_key_for(admission_id, shift_date):
            self._refresh_generation += 1
            self._clear_all_cards()
            self._clear_pending_marks()
            self._all_data = []

        self.admission_id = admission_id
        self.shift_date = shift_date
        cached_applied = self._apply_cached_snapshot_if_available()
        if cached_applied and self._is_cached_snapshot_current():
            return
        self.refresh_data()

    def _cache_key(self):
        return self._cache_key_for(self.admission_id, self.shift_date)

    def set_service(self, service):
        if service is self.service:
            return
        self.service = service
        # One manager can temporarily switch from the primary facade to an
        # archive-readonly facade.  Their admission ids and shift dates can be
        # identical, while the snapshot contents belong to different DBs.
        self._persistent_cache_allowed = False
        self._refresh_generation += 1
        self._refresh_request = None
        self._snapshot_cache.clear()
        self._clear_pending_marks()
        self._all_data = []
        self._clear_all_cards()

    @classmethod
    def _cache_key_for(cls, admission_id, shift_date):
        if not admission_id or not shift_date:
            return None
        shift_date = cls._normalize_shift_date(shift_date)
        return (
            int(admission_id),
            shift_date.isoformat(timespec="seconds"),
        )

    @staticmethod
    def _normalize_shift_date(value: datetime) -> datetime:
        normalized = value.replace(microsecond=0)
        shift_start = normalized.replace(hour=8, minute=0, second=0, microsecond=0)
        if normalized.hour < 8:
            shift_start -= timedelta(days=1)
        return shift_start

    def _observed_change_id(self) -> int | None:
        getter = getattr(self.service, "get_observed_change_state", None)
        if not callable(getter):
            data_service = getattr(self.service, "data_service", None)
            getter = getattr(data_service, "get_observed_change_state", None)
        if not callable(getter):
            return None
        try:
            state = getter() or {}
            if not state:
                return None
            return int(state.get("change_id") or 0)
        except Exception:
            return None

    def _apply_cached_snapshot_if_available(self) -> bool:
        key = self._cache_key()
        if key is None:
            return False
        snapshot = self._snapshot_cache.get(key)
        if snapshot is None and getattr(self, "_persistent_cache_allowed", True):
            snapshot = persistent_snapshot_cache.load_snapshot("current_orders", key)
            if snapshot is None:
                return False
            self._snapshot_cache[key] = snapshot
        if snapshot is None:
            return False
        if not self._is_cache_snapshot_compatible(snapshot):
            self._snapshot_cache.pop(key, None)
            persistent_snapshot_cache.delete_snapshot("current_orders", key)
            return False
        self._snapshot_cache.move_to_end(key)
        self._all_data = self._mark_state.reconcile(snapshot.get("data") or [])
        self._schedule_pending_mark_timeout()
        self._render_from_cache()
        return True

    @staticmethod
    def _is_cache_snapshot_compatible(snapshot) -> bool:
        if not isinstance(snapshot, dict):
            return False
        try:
            version = int(snapshot.get("cache_format_version") or 0)
        except (TypeError, ValueError):
            return False
        return version == CURRENT_ORDERS_CACHE_FORMAT_VERSION

    def _is_cached_snapshot_current(self) -> bool:
        key = self._cache_key()
        if key is None:
            return False
        snapshot = self._snapshot_cache.get(key)
        if snapshot is None:
            return False
        # The monitor-owned cursor is an in-memory value.  Falling back to
        # get_latest_change_id here would turn a cache check on the Qt thread
        # into a network read.
        observed_change_id = self._observed_change_id()
        if observed_change_id is None:
            return False
        try:
            return observed_change_id <= int(snapshot.get("version") or 0)
        except Exception as exc:
            logger.warning("CurrentNurseOrdersWidget cache version check failed: %s", exc)
            return False

    def _store_snapshot_cache(self, data_list, *, version: int | None = None):
        key = self._cache_key()
        if key is None:
            return
        self._snapshot_cache[key] = {
            "cache_format_version": CURRENT_ORDERS_CACHE_FORMAT_VERSION,
            "version": (
                int(self._observed_change_id() or 0)
                if version is None
                else max(0, int(version))
            ),
            "data": [dict(item) for item in (data_list or [])],
        }
        if getattr(self, "_persistent_cache_allowed", True):
            persistent_snapshot_cache.schedule_store_snapshot(
                "current_orders",
                key,
                dict(self._snapshot_cache[key]),
                expires_at=persistent_snapshot_cache.expiry_from_cache_key(key, shift_key_index=1),
            )
        self._snapshot_cache.move_to_end(key)
        while len(self._snapshot_cache) > CURRENT_ORDERS_CACHE_LIMIT:
            self._snapshot_cache.popitem(last=False)

    def _clear_all_cards(self):
        if hasattr(self, "_time_timer"):
            self._time_timer.stop()
        cards = list(self.cards_1a.values())
        # First detach the Python cache from the Qt objects. A deferred timer or
        # a nested layout event must never find a card that is already queued
        # for deletion.
        self.cards_1a.clear()
        self._card_signatures_1a.clear()
        self._last_render_signature_1a = None
        for card in cards:
            if isValid(card):
                card.setParent(None)
                card.deleteLater()
        self._clear_sector_5()

    def _on_sector_destroyed(self, *_args):
        # Sector1a owns the card widgets. Its child layout and labels are
        # destroyed by Qt, while this non-visual manager can still be referenced
        # by queued callbacks. Drop every Qt reference before such callbacks run.
        self._is_shutting_down = True
        self._time_timer.stop()
        self.cards_1a.clear()
        self._card_signatures_1a.clear()
        self._last_render_signature_1a = None
        self._clear_pending_marks()
        self._all_data = []
        self._cancel_refresh_worker()
        self.sector_1a = None
        self.sector_5 = None

    def shutdown(self):
        if self._is_shutting_down:
            return
        self._is_shutting_down = True
        self._time_timer.stop()
        self._cancel_refresh_worker()
        self._clear_all_cards()
        self._clear_pending_marks()
        self._all_data = []
        self.sector_1a = None
        self.sector_5 = None

    def _clear_sector_5(self):
        return

    @staticmethod
    def _is_lab_order_card_id(item_id) -> bool:
        try:
            return int(item_id) < 0
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _lab_order_id_from_card_id(item_id) -> int:
        return abs(int(item_id))

    def refresh_data(self, *, force: bool = False):
        if self._is_shutting_down or not self.admission_id or not self.shift_date:
            return

        if not force and self._apply_cached_snapshot_if_available() and self._is_cached_snapshot_current():
            return
            
        self._refresh_generation += 1
        self._refresh_request = {
            "generation": self._refresh_generation,
            "service": self.service,
            "admission_id": int(self.admission_id),
            "shift_date": self._normalize_shift_date(self.shift_date),
        }
        self._start_refresh_worker_if_needed()

    @staticmethod
    def _load_refresh_request(request: dict) -> dict:
        service = request["service"]
        admission_id = int(request["admission_id"])
        shift_date = request["shift_date"]
        try:
            snapshot_builder = getattr(service, "build_current_nurse_orders_snapshot", None)
            if callable(snapshot_builder):
                snapshot = snapshot_builder(admission_id, shift_date)
                all_data = list((snapshot or {}).get("data") or [])
                snapshot_version = int((snapshot or {}).get("change_id") or 0)
            else:
                all_data = list(service.get_nurse_orders_data(admission_id, shift_date) or [])
                snapshot_version = CurrentNurseOrdersWidget._read_change_id(
                    service,
                    admission_id,
                )
            return {
                "request": request,
                "data": all_data,
                "version": snapshot_version,
                "error": None,
            }
        except Exception as exc:
            return {
                "request": request,
                "data": [],
                "version": 0,
                "error": exc,
            }

    @staticmethod
    def _read_change_id(service, admission_id: int) -> int:
        getter = getattr(service, "get_observed_change_state", None)
        if not callable(getter):
            getter = getattr(getattr(service, "data_service", None), "get_observed_change_state", None)
        if callable(getter):
            try:
                state = getter() or {}
                if state:
                    return int(state.get("change_id") or 0)
            except Exception:
                pass
        getter = getattr(service, "get_latest_change_id", None)
        if not callable(getter):
            return 0
        try:
            return int(getter(admission_id=admission_id, include_global=False) or 0)
        except TypeError:
            return int(getter(admission_id=admission_id) or 0)

    def _start_refresh_worker_if_needed(self):
        if self._is_shutting_down or self._refresh_worker is not None:
            return
        request = self._refresh_request
        self._refresh_request = None
        if request is None:
            return
        worker = AsyncCallThread(self._load_refresh_request, request, parent=self)
        self._refresh_worker = worker
        worker.succeeded.connect(self._on_refresh_result, Qt.QueuedConnection)
        worker.finished.connect(self._on_refresh_finished, Qt.QueuedConnection)
        try:
            worker.start()
        except Exception:
            self._refresh_worker = None
            raise

    def _refresh_request_is_current(self, request: dict) -> bool:
        if self._is_shutting_down or request.get("service") is not self.service:
            return False
        if int(request.get("generation") or 0) != self._refresh_generation:
            return False
        if not self.admission_id or int(request.get("admission_id") or 0) != int(self.admission_id):
            return False
        return self._cache_key_for(request.get("admission_id"), request.get("shift_date")) == self._cache_key()

    def _on_refresh_result(self, result: dict):
        request = (result or {}).get("request") or {}
        if not self._refresh_request_is_current(request):
            return
        exc = result.get("error")
        if exc is not None:
            if self._is_retryable_lock_error(exc):
                self._log_lock_warning_throttled(exc)
            else:
                logger.error(
                    "CurrentNurseOrdersWidget refresh failed: %s",
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
            return
        all_data = self._mark_state.reconcile(result.get("data") or [])
        self._store_snapshot_cache(all_data, version=int(result.get("version") or 0))
        self._all_data = all_data
        self._schedule_pending_mark_timeout()
        self._render_from_cache()

    def _on_refresh_finished(self):
        self._refresh_worker = None
        if not self._is_shutting_down:
            self._start_refresh_worker_if_needed()

    def _cancel_refresh_worker(self):
        self._refresh_generation += 1
        self._refresh_request = None
        worker = self._refresh_worker
        self._refresh_worker = None
        if worker is not None:
            try:
                worker.requestInterruption()
            except RuntimeError:
                pass

    def handle_data_changes(self, payload: dict):
        if self._is_shutting_down or not self.admission_id:
            return

        changed_entities = {
            str(entity)
            for entity in (payload.get("changed_entities") or [])
            if entity is not None
        }
        changes = payload.get("changes") or []
        if not changed_entities:
            changed_entities = {
                str(change.get("entity_name") or "")
                for change in changes
                if change.get("entity_name")
            }

        if not payload.get("forced") and not changed_entities.intersection(CURRENT_ORDERS_REFRESH_ENTITIES):
            return

        for change in changes:
            entity_name = str(change.get("entity_name") or "")
            if entity_name and entity_name not in CURRENT_ORDERS_REFRESH_ENTITIES:
                continue
            admission_id = change.get("admission_id")
            if admission_id is None or int(admission_id) == int(self.admission_id):
                self.refresh_data(force=True)
                return

        if payload.get("forced") or not changes:
            self.refresh_data(force=True)

    def _render_from_cache(self):
        if self._is_shutting_down or self.sector_1a is None or not isValid(self.sector_1a):
            return
        if self._drop_invalid_cached_cards():
            self._last_render_signature_1a = None
        now = datetime.now()
        list_1a_data = [
            item
            for item in self._apply_pending_marks(self._all_data)
            if self._is_visible_in_sector_1a(item, now)
        ]
        list_1a_data.sort(key=self._sort_key_1a)

        render_signature = self._visible_render_signature(list_1a_data)
        if render_signature == self._last_render_signature_1a:
            self._refresh_visible_card_signals(render_signature[0])
            self._schedule_next_time_boundary(now)
            return

        self._last_render_signature_1a = render_signature
        changed = self._sync_sector_widgets(self.sector_1a, self.cards_1a, list_1a_data)
        self._clear_sector_5()
        self._schedule_next_time_boundary(now)
        
        if changed and self.sector_1a:
            self.sector_1a.update()
            if hasattr(self.sector_1a, 'scroll_area'):
                self.sector_1a.scroll_area.viewport().update()

    def _sync_sector_widgets(self, sector, cache, data_list):
        """Синхронизирует виджеты в лейауте с данными без мерцания."""
        if sector is None or not isValid(sector):
            return False
        ensure_ui = getattr(sector, "_ensure_ui", None)
        if callable(ensure_ui):
            ensure_ui()
        changed = False
        new_ids = {item['id'] for item in data_list}
        
        # 1. Удаляем виджеты, которых больше нет в данных
        for admin_id in list(cache.keys()):
            if admin_id not in new_ids:
                card = cache.pop(admin_id)
                self._card_signatures_1a.pop(admin_id, None)
                card.setParent(None)
                card.deleteLater()
                changed = True

        # 2. Обновляем или создаем виджеты
        layout = sector.content_layout
        
        for i, item in enumerate(data_list):
            admin_id = item['id']
            card_signature = self._card_data_signature(item)
            if admin_id in cache:
                # Обновляем данные существующего виджета
                card = cache[admin_id]
                if self._card_signatures_1a.get(admin_id) != card_signature:
                    card.update_data(item)
                    self._card_signatures_1a[admin_id] = card_signature
                    changed = True
            else:
                # Создаем новый виджет
                card = NurseOrderCard(item, sector.cards_container)
                card.statusChanged.connect(self.handle_status_change)
                cache[admin_id] = card
                self._card_signatures_1a[admin_id] = card_signature
                changed = True
            
            # 3. Переупорядочиваем в лейауте перед Stretch сектора 1а.
            current_idx = layout.indexOf(card)
            if current_idx != i:
                layout.insertWidget(i, card)
                card.raise_() # Принудительно на передний план
                changed = True
        return changed

    def _drop_invalid_cached_cards(self):
        dropped = False
        for admin_id, card in list(self.cards_1a.items()):
            if isValid(card):
                continue
            self.cards_1a.pop(admin_id, None)
            self._card_signatures_1a.pop(admin_id, None)
            dropped = True
        return dropped

    def _visible_render_signature(self, data_list):
        return (
            tuple(int(item["id"]) for item in data_list if item.get("id") is not None),
            tuple(self._card_data_signature(item) for item in data_list),
        )

    def _refresh_visible_card_signals(self, visible_ids):
        for admin_id in visible_ids or ():
            card = self.cards_1a.get(int(admin_id))
            if card is not None and isValid(card) and hasattr(card, "refresh_time_state"):
                card.refresh_time_state()

    @staticmethod
    def _stable_signature_value(value):
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)

    @classmethod
    def _card_data_signature(cls, item):
        volatile_keys = {"signal_state"}
        return tuple(
            (str(key), cls._stable_signature_value(value))
            for key, value in sorted(dict(item or {}).items())
            if key not in volatile_keys
        )

    def _sort_key_1a(self, item):
        planned_dt = datetime.fromisoformat(item['planned_time'])
        return (
            planned_dt.isoformat(),
            item.get('priority', 999),
            item.get('latin', '').lower()
        )

    def _is_visible_in_sector_1a(self, item, now: datetime) -> bool:
        if item.get('comment'):
            return False
        try:
            planned_dt = datetime.fromisoformat(item['planned_time'])
        except Exception:
            return False
        return (
            planned_dt - timedelta(minutes=SECTOR_1A_BEFORE_MIN)
            <= now
            < planned_dt + timedelta(minutes=SECTOR_1A_AFTER_MIN)
        )

    def _schedule_next_time_boundary(self, now: datetime | None = None):
        self._time_timer.stop()
        if self._is_shutting_down or not self._all_data:
            return

        now = now or datetime.now()
        next_boundary = None
        for item in self._apply_pending_marks(self._all_data):
            if item.get('comment'):
                continue
            try:
                planned_dt = datetime.fromisoformat(item['planned_time'])
            except Exception:
                continue
            for boundary in (
                planned_dt - timedelta(minutes=SECTOR_1A_BEFORE_MIN),
                planned_dt,
                planned_dt + timedelta(minutes=60),
                planned_dt + timedelta(minutes=SECTOR_1A_AFTER_MIN),
            ):
                if boundary > now and (next_boundary is None or boundary < next_boundary):
                    next_boundary = boundary

        if next_boundary is None:
            return

        delay_ms = max(1, int((next_boundary - now).total_seconds() * 1000) + 25)
        self._time_timer.start(min(delay_ms, TIME_TIMER_MAX_MS))

    @staticmethod
    def _is_retryable_lock_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return (
            "could not acquire sequential write lock" in msg
            or "database is locked" in msg
            or "database table is locked" in msg
            or "database schema is locked" in msg
        )

    def _log_lock_warning_throttled(self, exc: Exception):
        now = time.monotonic()
        if (now - self._last_lock_warning_ts) < 15.0:
            return
        self._last_lock_warning_ts = now
        logger.warning("CurrentNurseOrdersWidget refresh skipped due to DB lock: %s", exc)

    def _set_pending_mark(self, admin_id: int, mark: str):
        row = next((item for item in self._all_data if item.get("id") == admin_id), None)
        self._mark_state.begin(admin_id, mark, row)
        self._schedule_pending_mark_timeout()

    def _get_pending_mark(self, admin_id: int):
        return self._mark_state.get(admin_id)

    def _apply_pending_marks(self, data_list):
        return self._mark_state.overlay(data_list)

    def _clear_pending_marks(self):
        self._pending_mark_timer.stop()
        self._mark_state.clear()

    def _schedule_pending_mark_timeout(self):
        self._pending_mark_timer.stop()
        delay = self._mark_state.next_expiry_ms()
        if delay is not None:
            self._pending_mark_timer.start(delay)

    def _on_pending_mark_timeout(self):
        if self._is_shutting_down:
            return
        self._render_from_cache()
        self._schedule_pending_mark_timeout()
        self.refresh_data(force=True)

    def _on_mark_write_success(self, admin_id: int, _result=None, *, pending_mark=None):
        if self._is_shutting_down or (
            pending_mark is not None and self._pending_marks.get(int(admin_id)) is not pending_mark
        ):
            return
        self._mark_state.confirm(admin_id)
        self._all_data = self._mark_state.reconcile(self._all_data)
        self._render_from_cache()
        self._schedule_pending_mark_timeout()
        self.refresh_data(force=True)
        self.localBalanceChanged.emit()
        self.balanceRefreshRequested.emit()

    def _on_mark_write_error(self, admin_id: int, exc: Exception, *, pending_mark=None, operation=None, retry=None,
                             origin=None):
        if self._is_shutting_down:
            return
        current = pending_mark is None or self._pending_marks.get(int(admin_id)) is pending_mark
        service, admission_id = origin or (self.service, self.admission_id)
        if current:
            self._pending_marks.pop(int(admin_id), None)
            self._render_from_cache()
            self._schedule_pending_mark_timeout()
            self.localBalanceChanged.emit()

        def refresh_visible():
            if current:
                self.refresh_data(force=True)
                self.balanceRefreshRequested.emit()

        parent = self if current else self.window()

        def fallback(error):
            refresh_visible()
            CustomMessageBox.warning(parent, "Предупреждение", f"{message} {error}")

        message = ("Не удалось сохранить отметку." if current else
                   f"Не удалось сохранить отметку в карте №{admission_id}.")
        show_clinical_write_failure(
            parent, exc, message=message,
            refresh=lambda: refresh_clinical_write_context(service, refresh_visible, admission_id),
            retry=retry if current else getattr(exc, "retry_clinical_write", None),
            discard=getattr(operation, "discard", None), fallback=fallback,
        )

    def _enqueue_write(self, description: str, operation, *, on_success=None, on_error=None):
        if not hasattr(self.service, "enqueue_write"):
            try:
                result = operation()
            except Exception as exc:
                if on_error:
                    on_error(exc)
                else:
                    CustomMessageBox.warning(self, "Предупреждение", f"Ошибка сохранения: {exc}")
                return
            if on_success:
                on_success(result)
            else:
                self.refresh_data()
            return

        self.service.enqueue_write(
            description=description,
            operation=operation,
            on_success=on_success or (lambda _=None: self.refresh_data()),
            on_error=on_error or (lambda exc: CustomMessageBox.warning(self, "Предупреждение", f"Ошибка сохранения: {exc}")),
        )

    def handle_status_change(self, admin_id, mark):
        mark_started = time.perf_counter()
        if getattr(self, "_is_shutting_down", False):
            return
        row = next((item for item in self._all_data if int(item.get("id") or 0) == int(admin_id)), None)
        if row is None or self._get_pending_mark(admin_id):
            return
        service = self.service
        origin = (service, row.get("admission_id") or getattr(self, "admission_id", None))
        context = self._cache_key()
        version = int(row.get("expected_revision", row.get("version", 0)) or 0)
        if self._is_lab_order_card_id(admin_id):
            if mark != NURSE_MARK_EXECUTED:
                return
            lab_order_id = self._lab_order_id_from_card_id(admin_id)
            operation = clinical_write(
                service, "mark_lab_order_completed", lab_order_id,
                expected_revision=version, completed_at=datetime.now().replace(microsecond=0),
            )
            description = f"lab_order_complete_panel:{lab_order_id}"
        else:
            operation = clinical_write(service, "set_nurse_order_mark", admin_id, mark, expected_version=version, marked_at=datetime.now())
            description = f"nurse_order_panel_mark:{admin_id}"

        requested(operation, mark_started)

        def submit():
            if self._is_shutting_down or service is not self.service or context != self._cache_key():
                return
            self._set_pending_mark(admin_id, mark)
            pending_mark = self._pending_marks.get(int(admin_id))
            if pending_mark is not None:
                # Retry still sends the version captured by the original click.
                pending_mark["base_version"] = version
            self._render_from_cache()
            self.localBalanceChanged.emit()
            self._enqueue_write(
                description, operation,
                on_success=lambda result=None: self._on_mark_write_success(admin_id, result, pending_mark=pending_mark),
                on_error=lambda exc: self._on_mark_write_error(
                    admin_id, exc, pending_mark=pending_mark, operation=operation, retry=submit, origin=origin,
                ),
            )

        submit()
