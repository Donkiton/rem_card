from rem_card.ui.styles.theme_runtime import set_widget_style
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QTableView,
    QHeaderView, QAbstractItemView, QFrame, QSizePolicy, QLabel
)
from PySide6.QtCore import Qt, QTimer, Signal
from datetime import datetime, timedelta
from copy import copy
import os
import time
from ...shared.orders_model import OrdersModel
from ...shared.orders_delegate import OrdersDelegate
from ...shared.async_call import AsyncCallThread
from rem_card.app.logger import logger
from ...styles.theme import (BG_MAIN, BG_CARD, BG_ALT_ROW, TEXT_PRIMARY,
                            BORDER_COLOR, BG_LIGHT, STYLE_ORDERS_VERTICAL_SCROLLBAR)
from PySide6.QtGui import QColor
from ...shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.clinical_write_dialog import refresh_clinical_write_context, show_clinical_write_failure
from rem_card.app.local_metrics import record_metric
from rem_card.services.read_coordinator import OrdersRefreshCancelled
from rem_card.app.clinical_timing import mark_requested, requested
from rem_card.services.clinical_write import clinical_write
from rem_card.services.shift_service import ShiftService
from rem_card.services.orders_sync_observability import record_orders_sync_event
from rem_card.ui.shared.orders_display_diagnostics import finish_orders_display, observe_visible_orders_snapshot
from rem_card.ui.shared.orders_snapshot_recovery import orders_snapshot_recovery
from rem_card.services.order_domain_service import (
    NURSE_MARK_EXECUTED, NURSE_MARK_NOT_EXECUTED
)

ORDERS_FORCED_RELOAD_COOLDOWN_MS = max(
    250,
    int(os.getenv("REMCARD_ORDERS_FORCED_RELOAD_COOLDOWN_MS", "1500")),
)

class NurseOrdersDelegate(OrdersDelegate):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.highlighted_row = None
        self.highlight_color = QColor(100, 180, 255, 60) # Полупрозрачный голубой цвет

    def paint(self, painter, option, index):
        # Сначала рисуем оригинальное содержимое
        super().paint(painter, option, index)
        
        # Затем, если строка выделена, накладываем полупрозрачный фон (быстрая проверка по row)
        if self.highlighted_row is not None and index.row() == self.highlighted_row:
            painter.save()
            painter.fillRect(option.rect, self.highlight_color)
            painter.restore()

class NurseOrdersWidget(QWidget):
    """Лист назначений для медсестры."""
    draftStatusChanged = Signal(bool)
    administrationStatusChanged = Signal(bool)
    ordersPresenceChanged = Signal(bool)
    orderMarked = Signal()
    localBalanceChanged = Signal()
    balanceSnapshotRequired = Signal()
    _LOCAL_SILENT_FORCE_PREFIXES = ("nurse_order_mark:",)
    _ORDERS_CHANGE_ENTITIES = {"orders", "administrations"}

    def __init__(self, service=None, admission_id=None, shift_date=None, parent=None, defer_ui=False):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.service = service
        self.admission_id = admission_id
        self.shift_date = shift_date
        self._defer_ui = defer_ui
        
        self.main_layout = None
        self.model = None
        self._orders_load_state = "idle"
        self.highlighted_order_id = None
        self._last_polled_change_id = 0
        self._last_polled_context_key = None
        self._last_poll_monotonic = 0.0
        self._min_poll_interval_sec = max(0.1, float(os.getenv("REMCARD_ORDERS_POLL_MIN_INTERVAL_SEC", "0.8")))
        self._silent_sync_delay_ms = max(250, int(os.getenv("REMCARD_ORDERS_SILENT_SYNC_DELAY_MS", "500")))
        self._is_closing = False
        self._admin_only_snapshot_window_sec = max(
            3.0,
            float(os.getenv("REMCARD_ORDERS_ADMIN_ONLY_WINDOW_SEC", "15")),
        )
        self._snapshot_worker = None
        self._snapshot_pending = False
        self._snapshot_force_pending = False
        self._snapshot_pending_source = "refresh"
        self._snapshot_pending_priority = "MEDIUM"
        self._snapshot_pending_reason = None
        self._active_request_context_key = None
        self._active_request_force = False
        self._active_request_priority = "MEDIUM"
        self._active_request_seq = 0
        self._active_request_id = ""
        self._active_request_generation = 0
        self._active_request_source = "refresh"
        self._active_request_started_monotonic = 0.0
        self._forced_reload_cooldown_ms = ORDERS_FORCED_RELOAD_COOLDOWN_MS
        self._forced_reload_recent = {}
        self._forced_reload_active_key = None
        self._forced_reload_pending_key = None
        self._forced_reload_after_guard_key = None
        self._forced_reload_after_guard_reason = None
        self._local_cell_draft_guard = False
        self._active_snapshot_worker_state = {}
        self._retired_snapshot_worker_states = {}
        self._snapshot_stale = False
        self._snapshot_seq = 0
        self._last_applied_snapshot_signature = None
        self._cached_has_administrations = False
        self._cached_has_orders = False
        self._admin_only_snapshot_until = 0.0
        self._orders_click_seq = 0
        self._pending_admin_write_count = 0
        self._pending_admin_ids: set[int] = set()
        self._confirmed_nurse_admins = {}
        self._mark_context_epoch = 0
        self._balance_mark_overrides = {}
        self._balance_mark_override_seq = 0
        self._deferred_change_reload = False
        self._legacy_direct_snapshot_warned = False
        self._change_debounce_ms = max(100, int(os.getenv("REMCARD_ORDERS_CHANGE_DEBOUNCE_MS", "120")))
        self._pending_change_context_key = None
        self._pending_change_reload = False
        self._pending_change_invalidated = False
        self._pending_change_count = 0
        self._soft_update_delay_ms = max(100, int(os.getenv("REMCARD_ORDERS_SOFT_UPDATE_DELAY_MS", "150")))
        self._soft_update_message = ""
        self._change_batch_timer = QTimer(self)
        self._change_batch_timer.setSingleShot(True)
        self._change_batch_timer.timeout.connect(self._flush_change_batch)
        self._soft_update_timer = QTimer(self)
        self._soft_update_timer.setSingleShot(True)
        self._soft_update_timer.timeout.connect(self._show_soft_update_if_needed)
        self._silent_sync_timer = QTimer(self)
        self._silent_sync_timer.setSingleShot(True)
        self._silent_sync_timer.timeout.connect(self._run_silent_sync)
        if not self._defer_ui:
            self.setup_ui()
        
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_now_marker)
        self.timer.start(60000)

    def _is_read_only(self) -> bool:
        # Для медсестры сейчас всё Read-Only
        return True

    def _reset_change_cursor(self):
        self._last_poll_monotonic = 0.0
        self._last_polled_change_id = 0
        self._last_polled_context_key = None

    def _reset_cached_state(self):
        self._cached_has_administrations = False
        self._cached_has_orders = False
        self._last_applied_snapshot_signature = None
        self._discard_deferred_forced_reload_after_guard(discard_reason="context_reset")

    def _reset_pending_snapshot_request(self):
        self._snapshot_pending = False
        self._snapshot_force_pending = False
        self._snapshot_pending_source = "refresh"
        self._snapshot_pending_priority = "MEDIUM"
        self._snapshot_pending_reason = None
        self._forced_reload_pending_key = None

    def _disconnect_snapshot_worker(self, worker):
        if worker is None:
            return
        for signal, slot in (
            (worker.succeeded, self._apply_snapshot),
            (worker.failed, self._on_snapshot_failed),
            (worker.finished, self._on_snapshot_finished),
        ):
            try:
                signal.disconnect(slot)
            except Exception:
                pass

    def _retire_snapshot_worker_state(
        self,
        *,
        state: str,
        reason: str,
        replacement_request_id: str | None = None,
    ):
        active = dict(getattr(self, "_active_snapshot_worker_state", {}) or {})
        if not active and self._active_request_id:
            active = {
                "request_id": self._active_request_id,
                "generation": self._active_request_generation,
                "source": self._active_request_source,
                "priority": self._active_request_priority,
                "admission_id": self.admission_id,
                "started_monotonic": self._active_request_started_monotonic,
                "context_key": self._active_request_context_key,
                "seq": self._active_request_seq,
                "force": self._active_request_force,
            }
        if not active:
            return {}
        active["state"] = state
        active["retired_reason"] = reason
        active["retired_at"] = datetime.now().isoformat(timespec="milliseconds")
        active["replacement_request_id"] = replacement_request_id
        request_id = str(active.get("request_id") or "")
        if request_id:
            self._retired_snapshot_worker_states[request_id] = active
            while len(self._retired_snapshot_worker_states) > 50:
                oldest_key = next(iter(self._retired_snapshot_worker_states))
                self._retired_snapshot_worker_states.pop(oldest_key, None)
        self._active_snapshot_worker_state = {}
        return active

    def _reset_active_snapshot_request(self):
        self._active_request_context_key = None
        self._active_request_force = False
        self._active_request_priority = "MEDIUM"
        self._active_request_seq = 0
        self._active_request_id = ""
        self._active_request_generation = 0
        self._active_request_source = "refresh"
        self._active_request_started_monotonic = 0.0
        self._forced_reload_active_key = None
        self._active_snapshot_worker_state = {}

    def _detach_snapshot_worker(
        self,
        worker,
        *,
        state: str,
        reason: str,
        replacement_request_id: str | None = None,
    ):
        retired = self._retire_snapshot_worker_state(
            state=state,
            reason=reason,
            replacement_request_id=replacement_request_id,
        )
        self._disconnect_snapshot_worker(worker)
        try:
            worker.quit()
        except Exception:
            pass
        if self._snapshot_worker is worker:
            self._snapshot_worker = None
        self._reset_active_snapshot_request()
        logger.warning(
            "[NurseOrdersWidget] snapshot_worker_detached admission_id=%s request_id=%s source=%s priority=%s state=%s reason=%s replacement_request_id=%s",
            self.admission_id,
            retired.get("request_id"),
            retired.get("source"),
            retired.get("priority"),
            state,
            reason,
            replacement_request_id,
        )
        record_metric(
            "orders_snapshot_worker_detached",
            1,
            admission_id=self.admission_id,
            role="nurse",
            source=str(retired.get("source") or "refresh"),
            priority=str(retired.get("priority") or "MEDIUM"),
            request_id=retired.get("request_id"),
            generation=retired.get("generation"),
            state=state,
            reason=reason,
            replacement_request_id=replacement_request_id,
        )
        return retired

    def _active_snapshot_context_key(self):
        state = getattr(self, "_active_snapshot_worker_state", {}) or {}
        return state.get("context_key") or self._active_request_context_key

    def _record_snapshot_worker_superseded_context_switch(
        self,
        *,
        retired: dict,
        new_context_key,
        new_context_hash: str | None,
        replacement_request_id: str | None,
    ) -> None:
        logger.warning(
            "[NurseOrdersWidget] orders_snapshot_worker_superseded_context_switch old_admission_id=%s new_admission_id=%s request_id=%s replacement_request_id=%s old_context=%s new_context=%s",
            retired.get("admission_id"),
            self.admission_id,
            retired.get("request_id"),
            replacement_request_id,
            retired.get("context_key"),
            new_context_key,
        )
        record_metric(
            "orders_snapshot_worker_superseded_context_switch",
            1,
            role="nurse",
            admission_id=int(self.admission_id or 0),
            old_admission_id=retired.get("admission_id"),
            request_id=retired.get("request_id"),
            generation=retired.get("generation"),
            replacement_request_id=replacement_request_id,
            old_context_key=str(retired.get("context_key") or ""),
            new_context_key=str(new_context_key or ""),
            context_hash=str(new_context_hash or ""),
            source=str(retired.get("source") or "refresh"),
            priority=str(retired.get("priority") or "MEDIUM"),
        )

    def _detach_active_snapshot_for_context_switch(
        self,
        *,
        new_context_key,
        new_context_hash: str | None = None,
        replacement_request_id: str | None = None,
        force_detach: bool = False,
    ) -> bool:
        worker = self._snapshot_worker
        if worker is None:
            return False
        try:
            worker_running = bool(worker.isRunning())
        except Exception:
            worker_running = False
        if not worker_running and not force_detach:
            return False
        old_context_key = self._active_snapshot_context_key()
        if old_context_key == new_context_key and not force_detach:
            return False
        retired = self._detach_snapshot_worker(
            worker,
            state="superseded",
            reason="context_switch",
            replacement_request_id=replacement_request_id,
        )
        self._record_snapshot_worker_superseded_context_switch(
            retired=retired,
            new_context_key=new_context_key,
            new_context_hash=new_context_hash,
            replacement_request_id=replacement_request_id,
        )
        return True

    def shutdown(self, timeout_ms: int = 1200):
        self._is_closing = True
        recovery = getattr(self, "_orders_snapshot_recovery", None)
        if recovery is not None:
            recovery.invalidate_pending()
        self._reset_pending_snapshot_request()
        for timer_name in (
            "_silent_sync_timer",
            "_change_batch_timer",
            "_soft_update_timer",
            "timer",
        ):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                timer.stop()

        worker = self._snapshot_worker
        self._snapshot_worker = None
        self._reset_active_snapshot_request()
        self._disconnect_snapshot_worker(worker)
        if worker is not None and worker.isRunning():
            worker.quit()
            worker.wait(timeout_ms)

    def has_drafts(self) -> bool:
        return False

    def has_administrations(self) -> bool:
        if self.model is None:
            return False
        return bool(self._cached_has_administrations)

    def _model_has_administrations(self) -> bool:
        if self.model is None:
            return False
        return any(
            admin is not None and str(getattr(admin, "status", "") or "") not in ("deleted", "cancelled")
            for admin in getattr(self.model, "admin_map", {}).values()
        )

    def has_orders(self) -> bool:
        if self.model is not None:
            return bool(self._cached_has_orders)
        return False

    def check_drafts(self):
        self.draftStatusChanged.emit(self.has_drafts())
        self.administrationStatusChanged.emit(self.has_administrations())
        self.ordersPresenceChanged.emit(self.has_orders())

    def request_refresh(self, *, force: bool = False):
        logger.info(
            "[OrdersClick] request_refresh role=nurse admission_id=%s force=%s",
            self.admission_id,
            int(bool(force)),
        )
        self._request_snapshot(
            force=force,
            source="refresh",
            priority="HIGH",
            invalidate_reason="widget_refresh_force" if force else "widget_refresh",
        )

    def set_context(self, *, service=None, admission_id=None, shift_date=None):
        previous_context_key = self._current_context_key()
        previous_service = self.service
        if service is not None:
            self.service = service
        self.admission_id = admission_id
        self.shift_date = shift_date
        current_context_key = self._current_context_key()
        if previous_context_key != current_context_key or previous_service is not self.service:
            self._mark_context_epoch += 1
            orders_snapshot_recovery(self, role="nurse").context_changed()
            self._snapshot_seq += 1
            finish_orders_display(self, "cancelled")
            self._balance_mark_overrides.clear()
            self._detach_active_snapshot_for_context_switch(
                new_context_key=current_context_key,
                new_context_hash=None,
                replacement_request_id=None,
                force_detach=previous_service is not self.service,
            )
            if self.model is not None:
                self.model.clear_for_context(self.admission_id, self.shift_date)
            self._reset_cached_state()
            self._reset_change_cursor()
            self.highlighted_order_id = None
            self._snapshot_stale = False
            self._deferred_change_reload = False
            self._pending_admin_write_count = 0
            self._pending_admin_ids.clear()
            self._confirmed_nurse_admins.clear()
            self._reset_change_batch(stop_timer=True)
            self._clear_soft_update_state()
            self._set_orders_load_state("idle")

    def _get_read_coordinator(self):
        return getattr(self.service, "read_coordinator", None)

    def _resolve_read_mode(self) -> str:
        explicit_mode = str(getattr(self.service, "read_mode", "") or "").strip().lower()
        if explicit_mode in {"live", "archive"}:
            return explicit_mode
        return "live"

    def _resolve_source_db(self) -> str:
        if self._resolve_read_mode() == "archive":
            path = str(getattr(self.service, "source_db_path", "") or "").strip()
            return path or "archive"
        return "live"

    def _build_orders_context(self):
        coordinator = self._get_read_coordinator()
        if coordinator is None:
            raise RuntimeError("ReadCoordinator unavailable for NurseOrdersWidget")
        if not self.admission_id or not self.shift_date:
            raise RuntimeError("NurseOrdersWidget context is incomplete")
        return coordinator.make_orders_context(
            source_db=self._resolve_source_db(),
            admission_id=int(self.admission_id),
            shift_date=self.shift_date,
            role="nurse",
            mode=self._resolve_read_mode(),
            variant="committed",
        )

    def _current_context_key(self):
        try:
            return self._build_orders_context().cache_key()
        except Exception:
            return None

    def _ensure_model_initialized(self):
        if self.model is None:
            self.model = OrdersModel(self.service, self.admission_id, self.shift_date, only_committed=True)
            if hasattr(self, "table_view"):
                self.table_view.setModel(self.model)

    def _warn_legacy_direct_snapshot_path(self):
        if self._legacy_direct_snapshot_warned:
            return
        coordinator = getattr(self.service, "read_coordinator", None)
        if coordinator is None:
            return
        self._legacy_direct_snapshot_warned = True
        try:
            context = coordinator.make_orders_context(
                source_db="live",
                admission_id=int(self.admission_id or 0),
                shift_date=self.shift_date,
                role="nurse",
                mode="live",
                variant="committed",
            )
            context_hash = context.hash()
        except Exception:
            context_hash = "unknown"
        logger.warning(
            "[NurseOrdersWidget] legacy_direct_orders_snapshot_path admission_id=%s shift_date=%s context_hash=%s",
            self.admission_id,
            self.shift_date.isoformat() if self.shift_date else None,
            context_hash,
        )

    def handle_data_changes(self, payload: dict, *, tab_active: bool = True):
        if self._is_closing or not self.service or not self.admission_id:
            return
        has_scoped_change, scoped_change_id = self._extract_scoped_orders_change_id(payload)
        changed_entities = {
            str(entity)
            for entity in (payload.get("changed_entities") or [])
            if entity is not None
        }
        if not changed_entities:
            changed_entities = {
                str(change.get("entity_name") or "")
                for change in (payload.get("changes") or [])
                if change.get("entity_name")
            }
        if self._is_local_silent_force_payload(payload, changed_entities):
            logger.info(
                "[NurseOrdersWidget] skip local forced orders refresh admission_id=%s sources=%s entities=%s",
                self.admission_id,
                self._payload_force_sources(payload),
                sorted(changed_entities),
            )
            return
        if not payload.get("forced") and not changed_entities.intersection({"orders", "administrations"}):
            return
        if not payload.get("forced") and payload.get("changes") and not has_scoped_change:
            return
        coordinator = self._get_read_coordinator()
        if coordinator is None:
            logger.warning("[NurseOrdersWidget] ReadCoordinator unavailable during handle_data_changes")
            return
        try:
            context = self._build_orders_context()
        except Exception:
            logger.exception("[NurseOrdersWidget] Failed to build context for handle_data_changes")
            return
        context_key = context.cache_key()
        self._snapshot_stale = True
        if scoped_change_id > 0:
            self._last_polled_change_id = max(int(self._last_polled_change_id or 0), scoped_change_id)
            self._last_polled_context_key = context_key
        if self._pending_change_context_key not in (None, context_key):
            self._reset_change_batch(stop_timer=True)
        self._pending_change_context_key = context_key
        self._pending_change_reload = self._pending_change_reload or bool(tab_active)
        if not tab_active:
            self._deferred_change_reload = True
        self._pending_change_count += 1
        if not self._pending_change_invalidated:
            coordinator.invalidate_tab(context, reason="change_log_orders")
            self._pending_change_invalidated = True
        self._change_batch_timer.start(self._change_debounce_ms)

    @staticmethod
    def _payload_force_sources(payload: dict) -> list[str]:
        sources: list[str] = []
        raw_many = payload.get("force_sources") or []
        if isinstance(raw_many, (list, tuple, set)):
            sources.extend(str(item) for item in raw_many if item)
        raw_one = payload.get("force_source")
        if raw_one:
            sources.append(str(raw_one))
        return list(dict.fromkeys(sources))

    def _is_local_silent_force_payload(self, payload: dict, changed_entities: set[str]) -> bool:
        if not payload.get("forced"):
            return False
        sources = self._payload_force_sources(payload)
        if not sources:
            return False
        if changed_entities and not set(changed_entities).issubset(self._ORDERS_CHANGE_ENTITIES):
            return False
        return any(
            source.startswith(prefix)
            for source in sources
            for prefix in self._LOCAL_SILENT_FORCE_PREFIXES
        )

    def _extract_scoped_orders_change_id(self, payload: dict) -> tuple[bool, int]:
        try:
            current_admission_id = int(self.admission_id or 0)
        except Exception:
            current_admission_id = 0
        if current_admission_id <= 0:
            return False, 0

        has_relevant_change = False
        max_scoped_change_id = 0
        for change in payload.get("changes") or []:
            entity_name = str(change.get("entity_name") or "")
            if entity_name not in {"orders", "administrations"}:
                continue

            admission_id = change.get("admission_id")
            if admission_id is None:
                # Unscoped order changes are relevant enough to reload, but not enough
                # to advance the admission-scoped stale-snapshot guard.
                has_relevant_change = True
                logger.warning(
                    "[OrdersSync] orders_change_without_admission_id role=nurse current_admission_id=%s "
                    "change_id=%s entity=%s action=%s payload_last_change_id=%s",
                    current_admission_id,
                    change.get("id"),
                    entity_name,
                    change.get("action"),
                    payload.get("last_change_id"),
                )
                continue
            try:
                if int(admission_id) != current_admission_id:
                    continue
            except Exception:
                continue

            has_relevant_change = True
            try:
                max_scoped_change_id = max(max_scoped_change_id, int(change.get("id") or 0))
            except Exception:
                pass
        return has_relevant_change, max_scoped_change_id

    def _forced_reload_key(self, *, context_hash=None, reason: str):
        return (
            int(self.admission_id or 0),
            str(context_hash or "unknown"),
            str(reason or "unknown"),
        )

    def _record_forced_reload_metric(self, name: str, value=1, *, key=None, reason: str = "", **fields):
        admission_id, context_hash, key_reason = key or self._forced_reload_key(
            context_hash=fields.get("context_hash"),
            reason=reason,
        )
        record_metric(
            name,
            value,
            role="nurse",
            admission_id=admission_id,
            context_hash=context_hash,
            reason=reason or key_reason,
            **fields,
        )

    def _is_forced_reload_coalesced(self, *, key, now_ms: float, reason: str, guard_active: bool = False) -> bool:
        active_same = self._forced_reload_active_key == key
        pending_same = self._forced_reload_pending_key == key
        guard_deferred_same = self._forced_reload_after_guard_key == key
        last_ms = float((self._forced_reload_recent or {}).get(key) or 0.0)
        elapsed_ms = max(0.0, now_ms - last_ms) if last_ms > 0 else None
        cooldown_ms = float(self._forced_reload_cooldown_ms or 0)
        in_cooldown = elapsed_ms is not None and cooldown_ms > 0 and elapsed_ms < cooldown_ms

        suppress_reason = ""
        if active_same:
            suppress_reason = "active"
        elif pending_same:
            suppress_reason = "pending"
        elif guard_deferred_same:
            suppress_reason = "guard_deferred"
        elif in_cooldown:
            suppress_reason = "cooldown"
        if not suppress_reason:
            return False

        if in_cooldown:
            remaining_ms = max(0.0, cooldown_ms - float(elapsed_ms or 0.0))
            self._record_forced_reload_metric(
                "orders_forced_reload_cooldown_ms",
                round(remaining_ms, 3),
                key=key,
                reason=reason,
                suppress_reason=suppress_reason,
                guard_active=int(bool(guard_active)),
            )
        self._record_forced_reload_metric(
            "orders_forced_reload_coalesced",
            1,
            key=key,
            reason=reason,
            suppress_reason=suppress_reason,
            guard_active=int(bool(guard_active)),
        )
        self._record_forced_reload_metric(
            "orders_forced_reload_suppressed",
            1,
            key=key,
            reason=reason,
            suppress_reason=suppress_reason,
            guard_active=int(bool(guard_active)),
        )
        logger.debug(
            "[OrdersSync] forced_reload_after_stale_block_suppressed role=nurse admission_id=%s reason=%s suppress_reason=%s context_hash=%s",
            key[0],
            reason,
            suppress_reason,
            key[1],
        )
        return True

    def _flush_deferred_forced_reload_after_guard(self):
        if self._is_closing or self._local_cell_draft_guard:
            return
        key = self._forced_reload_after_guard_key
        reason = self._forced_reload_after_guard_reason
        if key is None:
            return
        self._forced_reload_after_guard_key = None
        self._forced_reload_after_guard_reason = None
        if self._forced_reload_active_key == key or self._forced_reload_pending_key == key:
            self._record_forced_reload_metric(
                "orders_forced_reload_coalesced",
                1,
                key=key,
                reason=str(reason or key[2]),
                suppress_reason="guard_release_already_scheduled",
                guard_active=0,
            )
            return
        self._enqueue_forced_reload(key=key, reason=str(reason or key[2]), log_warning=False)

    def _clear_local_cell_draft_guard(self):
        self._local_cell_draft_guard = False
        self._flush_deferred_forced_reload_after_guard()

    def _discard_deferred_forced_reload_after_guard(self, *, discard_reason: str):
        key = self._forced_reload_after_guard_key
        reason = self._forced_reload_after_guard_reason
        if key is None:
            return
        self._forced_reload_after_guard_key = None
        self._forced_reload_after_guard_reason = None
        reload_reason = str(reason or key[2])
        logger.info(
            "[OrdersSync] orders_deferred_reload_discarded_context_reset role=nurse old_admission_id=%s current_admission_id=%s reason=%s context_hash=%s discard_reason=%s",
            key[0],
            self.admission_id,
            reload_reason,
            key[1],
            discard_reason,
        )
        record_metric(
            "orders_deferred_reload_discarded_context_reset",
            1,
            role="nurse",
            admission_id=key[0],
            current_admission_id=int(self.admission_id or 0),
            context_hash=key[1],
            reason=reload_reason,
            discard_reason=discard_reason,
        )

    def _enqueue_forced_reload(self, *, key, reason: str, log_warning: bool):
        self._forced_reload_pending_key = key
        pending_inflight = bool(self._snapshot_worker is not None)
        log = logger.warning if log_warning else logger.info
        log(
            "[OrdersSync] forced_reload_after_stale_block role=nurse admission_id=%s reason=%s pending_inflight=%s context_hash=%s",
            self.admission_id,
            reason,
            int(pending_inflight),
            key[1],
        )
        record_orders_sync_event(
            "forced_reload",
            role="nurse",
            admission_id=int(self.admission_id or 0),
            context_hash=key[1],
            reason=reason,
            immediate=bool(log_warning),
        )
        if self._snapshot_worker is not None:
            self._snapshot_pending = True
            self._snapshot_force_pending = True
            self._snapshot_pending_priority = self._merge_priority(self._snapshot_pending_priority, "HIGH")
            self._snapshot_pending_source = "stale_snapshot"
            self._snapshot_pending_reason = reason
            return

        self._defer_snapshot_request(
            force=True,
            source="stale_snapshot",
            priority="HIGH",
            invalidate_reason=reason,
        )

    def _queue_forced_reload_after_stale_snapshot(self, *, reason: str):
        if self._is_closing:
            return
        pending_inflight = bool(self._snapshot_worker is not None)
        try:
            context_hash = self._build_orders_context().hash()
        except Exception:
            context_hash = None
        key = self._forced_reload_key(context_hash=context_hash, reason=reason)
        now_ms = time.monotonic() * 1000.0
        guard_active = bool(self._local_cell_draft_guard)
        self._record_forced_reload_metric(
            "orders_forced_reload_requested",
            1,
            key=key,
            reason=reason,
            pending_inflight=int(pending_inflight),
            guard_active=int(guard_active),
        )
        if self._is_forced_reload_coalesced(key=key, now_ms=now_ms, reason=reason, guard_active=guard_active):
            return

        self._forced_reload_recent[key] = now_ms
        while len(self._forced_reload_recent) > 32:
            oldest_key = next(iter(self._forced_reload_recent))
            self._forced_reload_recent.pop(oldest_key, None)
        if guard_active:
            self._forced_reload_after_guard_key = key
            self._forced_reload_after_guard_reason = reason
            self._record_forced_reload_metric(
                "orders_stale_block_guard_active",
                1,
                key=key,
                reason=reason,
                pending_inflight=int(pending_inflight),
            )
            logger.warning(
                "[OrdersSync] forced_reload_after_stale_block role=nurse admission_id=%s reason=%s pending_inflight=%s context_hash=%s deferred=local_cell_draft_guard",
                self.admission_id,
                reason,
                int(pending_inflight),
                context_hash,
            )
            return
        self._enqueue_forced_reload(key=key, reason=reason, log_warning=True)

    def _defer_snapshot_request(
        self,
        *,
        force: bool,
        source: str,
        priority: str,
        invalidate_reason: str | None = None,
    ):
        if self._is_closing:
            return
        QTimer.singleShot(
            0,
            lambda: self._request_snapshot(
                force=force,
                source=source,
                priority=priority,
                invalidate_reason=invalidate_reason,
            ),
        )

    def _request_snapshot(
        self,
        *,
        force: bool = False,
        source: str = "refresh",
        priority: str = "MEDIUM",
        invalidate_reason: str | None = None,
    ):
        if self._is_closing or not self.service or not self.admission_id:
            return

        coordinator = self._get_read_coordinator()
        if coordinator is None:
            self._set_orders_load_state("error")
            logger.error(
                "[NurseOrdersWidget] ReadCoordinator unavailable admission_id=%s shift_date=%s",
                self.admission_id,
                self.shift_date.isoformat() if self.shift_date else None,
            )
            return

        try:
            context = self._build_orders_context()
        except Exception as exc:
            logger.error("[NurseOrdersWidget] Failed to build orders context: %s", exc, exc_info=True)
            self._set_orders_load_state("error")
            return

        priority_name = self._normalize_priority(priority)
        context_key = context.cache_key()
        if orders_snapshot_recovery(self, role="nurse").before_request(context_key, {
            "force": force, "source": source, "priority": priority, "invalidate_reason": invalidate_reason,
        }):
            return
        forced_reload_key = None
        if bool(force) and str(source or "").strip().lower() == "stale_snapshot":
            forced_reload_key = self._forced_reload_pending_key or self._forced_reload_key(
                context_hash=context.hash(),
                reason=str(invalidate_reason or "stale_snapshot"),
            )

        if self._snapshot_worker is not None:
            worker_running = self._snapshot_worker.isRunning()
            request_id_preview = f"orders-ui-nurse-{self._snapshot_seq + 1}-{context.hash()[:6]}"
            if not worker_running:
                self._snapshot_worker = None
                self._retire_snapshot_worker_state(state="finished", reason="worker_not_running")
            elif self._detach_active_snapshot_for_context_switch(
                new_context_key=context_key,
                new_context_hash=context.hash(),
                replacement_request_id=request_id_preview,
            ):
                pass
            elif self._should_supersede_active_snapshot_worker(
                context_key=context_key,
                source=source,
                priority=priority_name,
            ):
                self._detach_snapshot_worker(
                    self._snapshot_worker,
                    state="superseded",
                    reason="higher_priority_request",
                    replacement_request_id=request_id_preview,
                )
            else:
                if (
                    worker_running
                    and self._is_request_covered_by_active(
                        context_key=context_key,
                        source=source,
                        force=force,
                        priority=priority_name,
                    )
                ):
                    if hasattr(coordinator, "record_orders_ui_event"):
                        coordinator.record_orders_ui_event(
                            "duplicate_load_prevented",
                            role="nurse",
                            context_hash=context.hash(),
                        )
                    logger.info(
                        "[NurseOrdersWidget] skipped duplicate in-flight request admission_id=%s priority=%s force=%s context_hash=%s",
                        context.admission_id,
                        priority_name,
                        int(bool(force)),
                        context.hash(),
                    )
                    return
                self._snapshot_pending = True
                self._snapshot_force_pending = self._snapshot_force_pending or force
                self._snapshot_pending_priority = self._merge_priority(self._snapshot_pending_priority, priority)
                self._snapshot_pending_source = self._merge_source(
                    self._snapshot_pending_source,
                    source,
                    self._snapshot_pending_priority,
                    priority,
                )
                self._snapshot_pending_reason = invalidate_reason or self._snapshot_pending_reason
                return

        if self._snapshot_worker is not None:
            return

        self._snapshot_seq += 1
        seq = self._snapshot_seq
        request_id = f"orders-ui-nurse-{seq}-{context.hash()[:6]}"
        request_generation = seq
        admission_id = context.admission_id
        shift_date = context.shift_date
        context_hash = context.hash()
        self._active_request_context_key = context_key
        self._active_request_force = bool(force)
        self._active_request_priority = priority_name
        self._active_request_seq = seq
        self._active_request_id = request_id
        self._active_request_generation = request_generation
        self._active_request_source = str(source or "refresh").strip().lower() or "refresh"
        self._active_request_started_monotonic = time.monotonic()
        self._forced_reload_active_key = forced_reload_key
        if forced_reload_key is not None and self._forced_reload_pending_key == forced_reload_key:
            self._forced_reload_pending_key = None
        self._active_snapshot_worker_state = {
            "request_id": request_id,
            "generation": request_generation,
            "source": self._active_request_source,
            "priority": priority_name,
            "admission_id": admission_id,
            "started_at": datetime.now().isoformat(timespec="milliseconds"),
            "started_monotonic": self._active_request_started_monotonic,
            "state": "active",
            "context_key": context_key,
            "seq": seq,
            "force": bool(force),
        }
        self._schedule_soft_update_state(source=source)
        if self._orders_load_state in {"idle", "loading", "error"}:
            self._set_orders_load_state("loading")

        def cancel_check():
            return (
                self._is_closing
                or str(self._active_request_id or "") != request_id
                or int(self._active_request_generation or 0) != request_generation
                or self._active_request_context_key != context_key
            )

        def job():
            if force:
                coordinator.invalidate_tab(
                    context,
                    reason=str(invalidate_reason or f"nurse_orders_{source}"),
                )
            snapshot = coordinator.load_orders_tab(
                context,
                source=source,
                priority=priority_name,
                force_refresh=force,
                cancel_check=cancel_check,
            )
            return {
                "seq": seq,
                "admission_id": admission_id,
                "shift_date": shift_date,
                "context_key": context_key,
                "context_hash": context_hash,
                "priority": priority_name,
                "source": source,
                "request_id": request_id,
                "generation": request_generation,
                "snapshot": snapshot,
            }

        self._snapshot_worker = AsyncCallThread(job)
        self._snapshot_worker.succeeded.connect(self._apply_snapshot)
        self._snapshot_worker.failed.connect(self._on_snapshot_failed)
        self._snapshot_worker.finished.connect(self._on_snapshot_finished)
        self._snapshot_worker.start()

    def _apply_snapshot(self, payload):
        if self._is_closing:
            return
        try:
            if not isinstance(payload, dict):
                return
            payload_request_id = str(payload.get("request_id") or "")
            retired_state = self._retired_snapshot_worker_states.get(payload_request_id)
            if retired_state and str(retired_state.get("state") or "") in {"stalled", "superseded", "detached"}:
                self._record_late_result_ignored(payload, reason=f"retired_{retired_state.get('state')}")
                return
            if payload.get("seq") != self._snapshot_seq:
                self._record_late_result_ignored(payload, reason="seq_mismatch")
                logger.info(
                    "[NurseOrdersWidget] discard stale snapshot seq request_seq=%s current_seq=%s context_hash=%s trace_id=%s",
                    payload.get("seq"),
                    self._snapshot_seq,
                    payload.get("context_hash"),
                    (payload.get("snapshot") or {}).get("load_trace_id"),
                )
                return
            expected_request_id = str(self._active_request_id or "")
            if expected_request_id and str(payload.get("request_id") or "") != expected_request_id:
                logger.info(
                    "[NurseOrdersWidget] discard stale snapshot request_id request_id=%s current_request_id=%s context_hash=%s trace_id=%s",
                    payload.get("request_id"),
                    expected_request_id,
                    payload.get("context_hash"),
                    (payload.get("snapshot") or {}).get("load_trace_id"),
                )
                self._record_late_result_ignored(payload, reason="request_id_mismatch")
                return
            expected_generation = int(self._active_request_generation or 0)
            if expected_generation and int(payload.get("generation") or 0) != expected_generation:
                self._record_late_result_ignored(payload, reason="generation_mismatch")
                return
            if payload.get("admission_id") != self.admission_id:
                self._record_late_result_ignored(payload, reason="admission_mismatch")
                logger.info(
                    "[NurseOrdersWidget] discard stale snapshot admission request_admission_id=%s current_admission_id=%s context_hash=%s trace_id=%s",
                    payload.get("admission_id"),
                    self.admission_id,
                    payload.get("context_hash"),
                    (payload.get("snapshot") or {}).get("load_trace_id"),
                )
                return
            applied = self._apply_snapshot_data(
                snapshot=payload.get("snapshot") or {},
                admission_id=payload.get("admission_id"),
                shift_date=payload.get("shift_date"),
                context_key=payload.get("context_key"),
            )
            if applied:
                orders_snapshot_recovery(self, role="nurse").applied()
        except Exception:
            logger.exception("[NurseOrdersWidget] Failed to apply orders snapshot")
            self._set_orders_load_state("error")
            finish_orders_display(self, "error")

    def _record_late_result_ignored(self, payload, *, reason: str):
        snapshot = (payload or {}).get("snapshot") or {}
        logger.info(
            "[NurseOrdersWidget] orders_refresh_late_result_ignored reason=%s admission_id=%s request_id=%s generation=%s current_request_id=%s current_generation=%s context_hash=%s trace_id=%s",
            reason,
            (payload or {}).get("admission_id"),
            (payload or {}).get("request_id"),
            (payload or {}).get("generation"),
            self._active_request_id,
            self._active_request_generation,
            (payload or {}).get("context_hash"),
            snapshot.get("load_trace_id"),
        )
        record_metric(
            "orders_refresh_late_result_ignored",
            1,
            admission_id=(payload or {}).get("admission_id"),
            role="nurse",
            source=str((payload or {}).get("source") or "refresh"),
            reason=reason,
            request_id=(payload or {}).get("request_id"),
            generation=(payload or {}).get("generation"),
            current_request_id=self._active_request_id,
            current_generation=self._active_request_generation,
            context_hash=(payload or {}).get("context_hash"),
            trace_id=snapshot.get("load_trace_id"),
        )

    def _capture_table_scroll(self):
        if not hasattr(self, "table_view"):
            return None
        try:
            return int(self.table_view.verticalScrollBar().value())
        except Exception:
            return None

    def _restore_table_scroll(self, value):
        if value is None or not hasattr(self, "table_view"):
            return

        def restore():
            try:
                bar = self.table_view.verticalScrollBar()
                bar.setValue(max(0, min(int(value), bar.maximum())))
            except Exception:
                pass

        restore()
        QTimer.singleShot(0, restore)

    def _apply_snapshot_data(self, *, snapshot, admission_id, shift_date, context_key=None) -> bool:
        if self._is_closing:
            return False
        if admission_id != self.admission_id:
            return False
        current_context_key = self._current_context_key()
        if context_key is not None and current_context_key is not None and context_key != current_context_key:
            coordinator = self._get_read_coordinator()
            if coordinator is not None and hasattr(coordinator, "record_orders_ui_event"):
                coordinator.record_orders_ui_event(
                    "race_reject",
                    role="nurse",
                    context_hash=snapshot.get("context_hash"),
                )
            logger.info(
                "[NurseOrdersWidget] discard stale snapshot admission_id=%s request_context=%s current_context=%s context_hash=%s trace_id=%s",
                admission_id,
                context_key,
                current_context_key,
                snapshot.get("context_hash"),
                snapshot.get("load_trace_id"),
            )
            return False
        if context_key is None and shift_date != self.shift_date:
            logger.info(
                "[NurseOrdersWidget] discard stale snapshot shift request_shift_date=%s current_shift_date=%s context_hash=%s trace_id=%s",
                shift_date.isoformat() if hasattr(shift_date, "isoformat") else shift_date,
                self.shift_date.isoformat() if hasattr(self.shift_date, "isoformat") else self.shift_date,
                snapshot.get("context_hash"),
                snapshot.get("load_trace_id"),
            )
            return False
        snapshot_change_id = int(snapshot.get("change_id") or 0)
        known_change_id = int(self._last_polled_change_id or 0)
        if known_change_id > 0 and self._last_polled_context_key not in (None, current_context_key):
            logger.info(
                "[NurseOrdersWidget] reset stale cursor after context drift previous_context=%s current_context=%s known_change_id=%s",
                self._last_polled_context_key,
                current_context_key,
                known_change_id,
            )
            self._reset_change_cursor()
            known_change_id = 0
        self._snapshot_stale = snapshot_change_id < known_change_id
        if self._snapshot_stale:
            coordinator = self._get_read_coordinator()
            if coordinator is not None and hasattr(coordinator, "record_orders_ui_event"):
                coordinator.record_orders_ui_event(
                    "stale_apply_blocked",
                    role="nurse",
                    context_hash=snapshot.get("context_hash"),
                )
            record_orders_sync_event(
                "stale_blocked",
                role="nurse",
                admission_id=int(admission_id or 0),
                context_hash=snapshot.get("context_hash"),
                reason="snapshot_change_id_lt_known",
                immediate=True,
            )
            logger.warning(
                "[OrdersSync] stale_apply_blocked role=nurse admission_id=%s snapshot_change_id=%s known_change_id=%s context_hash=%s trace_id=%s",
                admission_id,
                snapshot_change_id,
                known_change_id,
                snapshot.get("context_hash"),
                snapshot.get("load_trace_id"),
            )
            self._queue_forced_reload_after_stale_snapshot(
                reason="stale_apply_blocked",
            )
            return False

        snapshot_signature = self._snapshot_apply_signature(snapshot, context_key)
        if snapshot_signature is not None and snapshot_signature == self._last_applied_snapshot_signature:
            logger.info(
                "[NurseOrdersWidget] skip duplicate applied snapshot admission_id=%s context_hash=%s trace_id=%s version=%s",
                admission_id,
                snapshot.get("context_hash"),
                snapshot.get("load_trace_id"),
                snapshot.get("version"),
            )
            self._clear_soft_update_state()
            self._deferred_change_reload = False
            self._set_orders_load_state("ready" if self.model.orders else "empty")
            observe_visible_orders_snapshot(self, snapshot, role="nurse", change_cursor=snapshot_change_id, applied=False)
            return True

        self._ensure_model_initialized()
        scroll_value = self._capture_table_scroll()
        if self._try_apply_admin_only_snapshot(
            snapshot=snapshot,
            admission_id=admission_id,
            known_change_id=known_change_id,
            snapshot_change_id=snapshot_change_id,
            current_context_key=current_context_key,
            snapshot_signature=snapshot_signature,
        ):
            self._set_orders_load_state("ready" if self.model.orders else "empty")
            observe_visible_orders_snapshot(self, snapshot, role="nurse", change_cursor=snapshot_change_id)
            return True

        logger.info(
            "[OrdersClick] snapshot_apply_reset role=nurse admission_id=%s source=%s trace_id=%s rows_before=%s orders=%s admin_rows=%s scroll=%s",
            admission_id,
            snapshot.get("source"),
            snapshot.get("load_trace_id"),
            self.model.rowCount() if self.model is not None else None,
            len(snapshot.get("orders") or []),
            len(snapshot.get("admin_rows") or []),
            scroll_value,
        )
        self._apply_full_snapshot_with_mark_guards(snapshot)
        self._restore_table_scroll(scroll_value)
        self._cached_has_administrations = bool(snapshot.get("has_any_administrations", False))
        self._cached_has_orders = bool(snapshot.get("has_any_orders", False))
        self._last_polled_change_id = max(known_change_id, snapshot_change_id)
        if self._last_polled_change_id > 0:
            self._last_polled_context_key = current_context_key
        self._apply_table_header_layout()
        self._restore_highlight()
        self.check_drafts()
        if hasattr(self, "table_view"):
            self.table_view.viewport().update()
        self._clear_soft_update_state()
        record_orders_sync_event(
            "applied",
            role="nurse",
            admission_id=int(admission_id or 0),
            context_hash=snapshot.get("context_hash"),
            reason=str(snapshot.get("source") or ""),
        )
        logger.info(
            "[NurseOrdersWidget] applied snapshot admission_id=%s source=%s context_hash=%s trace_id=%s version=%s",
            admission_id,
            snapshot.get("source"),
            snapshot.get("context_hash"),
            snapshot.get("load_trace_id"),
            snapshot.get("version"),
        )
        self._last_applied_snapshot_signature = snapshot_signature
        self._deferred_change_reload = False
        self._set_orders_load_state("ready" if self.model.orders else "empty")
        observe_visible_orders_snapshot(self, snapshot, role="nurse", change_cursor=snapshot_change_id)
        return True

    def _try_apply_admin_only_snapshot(
        self,
        *,
        snapshot,
        admission_id,
        known_change_id,
        snapshot_change_id,
        current_context_key,
        snapshot_signature,
    ) -> bool:
        if self._pending_admin_write_count > 0:
            logger.info(
                "[OrdersClick] snapshot_merge_pending_local_write role=nurse admission_id=%s pending=%s source=%s trace_id=%s change_id=%s",
                admission_id,
                self._pending_admin_write_count,
                snapshot.get("source"),
                snapshot.get("load_trace_id"),
                snapshot.get("change_id"),
            )
            return False
        if (
            self.model is None
            or time.monotonic() >= self._admin_only_snapshot_until
            or not hasattr(self.model, "apply_admin_rows_snapshot")
        ):
            return False

        if self._confirmed_nurse_admins:
            versions = {admin.id: int(admin.version or 0) for admin in self._confirmed_nurse_admins.values()}
            if any(
                row["id"] in versions and int(row.get("version") or 0) < versions[row["id"]]
                for row in snapshot.get("admin_rows") or ()
            ):
                return False
        if not self.model.apply_admin_rows_snapshot(snapshot):
            return False
        self._confirmed_nurse_admins.clear()

        self._cached_has_administrations = bool(snapshot.get("has_any_administrations", False))
        self._cached_has_orders = bool(snapshot.get("has_any_orders", False))
        self._last_polled_change_id = max(known_change_id, snapshot_change_id)
        if self._last_polled_change_id > 0:
            self._last_polled_context_key = current_context_key
        self._restore_highlight()
        self.check_drafts()
        self._clear_soft_update_state()
        record_orders_sync_event(
            "applied",
            role="nurse",
            admission_id=int(admission_id or 0),
            context_hash=snapshot.get("context_hash"),
            reason=str(snapshot.get("source") or ""),
        )
        logger.info(
            "[OrdersClick] snapshot_apply_admin_only role=nurse admission_id=%s source=%s trace_id=%s rows=%s admin_rows=%s",
            admission_id,
            snapshot.get("source"),
            snapshot.get("load_trace_id"),
            self.model.rowCount(),
            len(snapshot.get("admin_rows") or []),
        )
        self._last_applied_snapshot_signature = snapshot_signature
        self._deferred_change_reload = False
        return True

    def _snapshot_apply_signature(self, snapshot, context_key):
        try:
            return (
                context_key or snapshot.get("cache_key"),
                int(snapshot.get("version") or snapshot.get("change_id") or 0),
                str(snapshot.get("content_hash") or ""),
                str(snapshot.get("dedup_signature") or ""),
            )
        except Exception:
            return None

    def _apply_full_snapshot_with_mark_guards(self, snapshot):
        pending_admins = {
            key: copy(admin)
            for key, admin in getattr(self.model, "admin_map", {}).items()
            if admin is not None and int(getattr(admin, "id", 0) or 0) in self._pending_admin_ids
        }
        self._apply_full_snapshot_to_model(snapshot)
        for key, confirmed in list(self._confirmed_nurse_admins.items()):
            observed = self.model.admin_map.get(key)
            if self._same_admin_not_newer(observed, confirmed) and observed.version != confirmed.version:
                self.model.admin_map[key] = confirmed
            else:
                self._confirmed_nurse_admins.pop(key)
        active_orders = {order.id for order in self.model.orders} if pending_admins else set()
        for key, pending_admin in pending_admins.items():
            observed = self.model.admin_map.get(key)
            if key[0] in active_orders and (
                observed is None or self._same_admin_not_newer(observed, pending_admin)
            ):
                self.model.admin_map[key] = pending_admin
            else:
                self._discard_balance_mark_override(pending_admin.id)

    def _apply_full_snapshot_to_model(self, snapshot):
        table = getattr(self, "table_view", None)
        previous_signals = None
        sorting_enabled = False
        if table is not None:
            try:
                previous_signals = table.blockSignals(True)
            except Exception:
                previous_signals = None
            try:
                sorting_enabled = bool(table.isSortingEnabled())
                if sorting_enabled:
                    table.setSortingEnabled(False)
            except Exception:
                sorting_enabled = False
        try:
            self.model.apply_snapshot(snapshot)
        finally:
            if table is not None:
                try:
                    if sorting_enabled:
                        table.setSortingEnabled(True)
                except Exception:
                    pass
                try:
                    if previous_signals is not None:
                        table.blockSignals(previous_signals)
                except Exception:
                    pass

    def _on_snapshot_failed(self, exc):
        if self._is_closing:
            return
        worker = self.sender()
        if worker is not None and worker is not self._snapshot_worker:
            return
        self._clear_soft_update_state()
        if isinstance(exc, OrdersRefreshCancelled):
            orders_snapshot_recovery(self, role="nurse").recover(
                dict(self._active_snapshot_worker_state or {}), self._snapshot_worker,
            )
            logger.info("[NurseOrdersWidget] Orders snapshot load cancelled: %s", exc)
            return
        finish_orders_display(self, "error")
        self._set_orders_load_state("error")
        logger.warning("[NurseOrdersWidget] Orders snapshot load failed: %s", exc, exc_info=True)

    def _on_orders_display_timeout(self):
        worker = self._snapshot_worker
        if self._is_closing or worker is None or not worker.isRunning():
            return
        retired = self._detach_snapshot_worker(worker, state="detached", reason="display_timeout")
        self._snapshot_seq += 1
        self._snapshot_stale = True
        orders_snapshot_recovery(self, role="nurse").recover(retired, worker)

    def _on_snapshot_finished(self):
        worker = self.sender()
        if worker is not None and self._snapshot_worker is not worker:
            return
        self._snapshot_worker = None
        self._retire_snapshot_worker_state(state="finished", reason="worker_finished")
        self._reset_active_snapshot_request()
        self._clear_soft_update_state()
        if self._is_closing:
            self._reset_pending_snapshot_request()
            return
        if self._snapshot_pending:
            force = self._snapshot_force_pending
            source = self._snapshot_pending_source
            priority = self._snapshot_pending_priority
            invalidate_reason = self._snapshot_pending_reason
            self._reset_pending_snapshot_request()
            self._defer_snapshot_request(
                force=force,
                source=source,
                priority=priority,
                invalidate_reason=invalidate_reason,
            )
        else:
            self._flush_deferred_forced_reload_after_guard()

    @staticmethod
    def _normalize_priority(value: str) -> str:
        name = str(value or "MEDIUM").strip().upper()
        if name not in {"HIGH", "MEDIUM", "LOW"}:
            return "MEDIUM"
        return name

    @classmethod
    def _merge_priority(cls, current: str, incoming: str) -> str:
        weights = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        current_name = cls._normalize_priority(current)
        incoming_name = cls._normalize_priority(incoming)
        if weights[incoming_name] > weights[current_name]:
            return incoming_name
        return current_name

    @classmethod
    def _merge_source(cls, current: str, incoming: str, current_priority: str, incoming_priority: str) -> str:
        if cls._merge_priority(current_priority, incoming_priority) == cls._normalize_priority(incoming_priority):
            return str(incoming or current or "refresh")
        return str(current or incoming or "refresh")

    @staticmethod
    def _normalize_snapshot_source(value: str) -> str:
        source = str(value or "refresh").strip().lower() or "refresh"
        if source in {"user", "click", "user_click"}:
            return "click"
        if source in {"post_finalize", "cache", "monitor", "background", "visible_tab", "refresh"}:
            return source
        if source in {"local_silent_sync", "stale_snapshot", "poll_external_updates"}:
            return "monitor"
        return "refresh"

    @classmethod
    def _snapshot_request_rank(cls, source: str, priority: str) -> int:
        priority_rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}.get(cls._normalize_priority(priority), 1)
        source_rank = {
            "cache": 0,
            "monitor": 0,
            "background": 0,
            "refresh": 1,
            "visible_tab": 2,
            "click": 2,
            "post_finalize": 3,
        }.get(cls._normalize_snapshot_source(source), 1)
        return source_rank * 10 + priority_rank

    def _should_supersede_active_snapshot_worker(self, *, context_key, source: str, priority: str) -> bool:
        state = getattr(self, "_active_snapshot_worker_state", {}) or {}
        if not state or state.get("context_key") != context_key:
            return False
        active_state = str(state.get("state") or "active")
        if active_state not in {"active", "stalled"}:
            return False
        incoming_rank = self._snapshot_request_rank(source, priority)
        active_rank = self._snapshot_request_rank(
            str(state.get("source") or self._active_request_source),
            str(state.get("priority") or self._active_request_priority),
        )
        return incoming_rank > active_rank

    def _is_request_covered_by_active(self, *, context_key, source: str, force: bool, priority: str) -> bool:
        if self._active_request_context_key != context_key:
            return False
        state = getattr(self, "_active_snapshot_worker_state", {}) or {}
        active_rank = self._snapshot_request_rank(
            str(state.get("source") or self._active_request_source),
            str(state.get("priority") or self._active_request_priority),
        )
        incoming_rank = self._snapshot_request_rank(source, priority)
        if self._active_request_force and not force:
            return True
        if self._active_request_force == bool(force) and active_rank >= incoming_rank:
            return True
        return False

    def _apply_table_header_layout(self):
        if not hasattr(self, "table_view"):
            return
        header = self.table_view.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.resizeSection(0, 350)

    def _reset_change_batch(self, *, stop_timer: bool):
        if stop_timer and self._change_batch_timer.isActive():
            self._change_batch_timer.stop()
        self._pending_change_context_key = None
        self._pending_change_reload = False
        self._pending_change_invalidated = False
        self._pending_change_count = 0

    def _flush_change_batch(self):
        if self._is_closing:
            self._reset_change_batch(stop_timer=False)
            return
        pending_context_key = self._pending_change_context_key
        should_reload = bool(self._pending_change_reload)
        batch_count = int(self._pending_change_count or 0)
        self._reset_change_batch(stop_timer=False)
        current_context_key = self._current_context_key()
        if pending_context_key is None or current_context_key is None or pending_context_key != current_context_key:
            logger.info(
                "[NurseOrdersWidget] discard debounced change batch pending_context=%s current_context=%s",
                pending_context_key,
                current_context_key,
            )
            return
        logger.info(
            "[NurseOrdersWidget] flush debounced change batch count=%s reload=%s context_key=%s",
            batch_count,
            int(should_reload),
            pending_context_key,
        )
        if should_reload:
            self._request_snapshot(
                force=False,
                source="refresh",
                priority="MEDIUM",
                invalidate_reason=None,
            )
        else:
            self._deferred_change_reload = True

    def _should_show_soft_update(self, source: str) -> bool:
        return False

    def _schedule_soft_update_state(self, *, source: str):
        self._soft_update_timer.stop()
        self._clear_soft_update_state()

    def _show_soft_update_if_needed(self):
        return

    def _clear_soft_update_state(self):
        self._soft_update_timer.stop()
        self._soft_update_message = ""

    def _enqueue_write(self, description: str, operation, on_success=None, on_error=None, *, block_ui: bool = True):
        if self._is_closing or not self.service:
            return

        queued_at = time.perf_counter()
        logger.info(
            "[OrdersClick] write_enqueue role=nurse admission_id=%s description=%s block_ui=%s",
            self.admission_id,
            description,
            int(bool(block_ui)),
        )
        if block_ui and hasattr(self, "frame_container"):
            self.frame_container.setEnabled(False)

        def _on_success(_):
            if block_ui and hasattr(self, "frame_container"):
                self.frame_container.setEnabled(True)
            logger.info(
                "[OrdersClick] write_success role=nurse admission_id=%s description=%s elapsed_ms=%s",
                self.admission_id,
                description,
                round((time.perf_counter() - queued_at) * 1000.0, 1),
            )
            if on_success:
                on_success()

        def _on_error(exc):
            if block_ui and hasattr(self, "frame_container"):
                self.frame_container.setEnabled(True)
            logger.info(
                "[OrdersClick] write_error role=nurse admission_id=%s description=%s elapsed_ms=%s error=%s",
                self.admission_id,
                description,
                round((time.perf_counter() - queued_at) * 1000.0, 1),
                exc,
            )
            handled = False
            try:
                handled = bool(on_error and on_error(exc))
            finally:
                if not handled:
                    self._show_warning(f"Ошибка сохранения: {exc}")

        self.service.enqueue_write(
            description=description,
            operation=operation,
            on_success=_on_success,
            on_error=_on_error,
            write_metadata={
                "interactive": True,
                "role": "nurse",
                "timeout_ms": 5000,
                "admission_id": self.admission_id,
                "queue_retryable": False,
            },
        )

    def setup_data(self):
        if self.main_layout is None:
            self.setup_ui()

        if self.service and self.admission_id:
            self._ensure_model_initialized()
            if self.model is not None:
                self.model.clear_for_context(self.admission_id, self.shift_date)
            self._reset_change_cursor()
            self._reset_cached_state()
            self._set_orders_load_state("idle")
            self._restore_highlight()
            self._apply_table_header_layout()
            self._request_snapshot(
                force=False,
                source="user",
                priority="HIGH",
                invalidate_reason=None,
            )
        else:
            self._reset_change_cursor()
            self._reset_cached_state()
            if self.model is not None:
                self.model.clear_for_context(self.admission_id, self.shift_date)
        
        self.check_drafts()
        self.update_now_marker()

    def setup_ui(self):
        if self.main_layout:
            self.setup_data()
            return

        self.main_layout = QVBoxLayout(self)
        layout = self.main_layout
        layout.setContentsMargins(0, 3, 0, 5)
        layout.setSpacing(0)
        
        self.frame_container = QFrame()
        self.frame_container.setObjectName("orders_frame_container")
        set_widget_style(self.frame_container, f"""
            QFrame#orders_frame_container {{ 
                border: 1.5px solid {BORDER_COLOR}; 
                border-radius: 5px; 
                background-color: {BG_CARD}; 
            }}
        """)
        self.frame_layout = QVBoxLayout(self.frame_container)
        self.frame_layout.setContentsMargins(2, 2, 2, 2)
        self.frame_layout.setSpacing(5) 
        layout.addWidget(self.frame_container, 1)

        self.table_clip_widget = QWidget()
        self.table_clip_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.table_clip_layout = QVBoxLayout(self.table_clip_widget)
        self.table_clip_layout.setContentsMargins(0, 0, 0, 0)
        self.frame_layout.addWidget(self.table_clip_widget, 1)

        self.orders_status_label = QLabel()
        self.orders_status_label.setObjectName("nurse_orders_load_status")
        self.orders_status_label.setAlignment(Qt.AlignCenter)
        self.orders_status_label.setWordWrap(True)
        self.orders_status_label.setMinimumHeight(60)
        self.table_clip_layout.addWidget(self.orders_status_label)

        self.table_view = QTableView()
        self.table_view.setMinimumHeight(120)
        self.table_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.delegate = NurseOrdersDelegate()
        self.table_view.setItemDelegate(self.delegate)
        self.table_view.pressed.connect(self._on_table_clicked)
        self.table_view.viewport().installEventFilter(self)
        
        self.table_view.verticalHeader().setDefaultSectionSize(45)
        self.table_view.verticalHeader().setVisible(False)
        self.table_view.setSelectionMode(QAbstractItemView.NoSelection)
        self.table_view.setFocusPolicy(Qt.NoFocus)
        self.table_view.setShowGrid(False)
        
        set_widget_style(self.table_view, f"QTableView {{ border: none; background-color: {BG_CARD}; alternate-background-color: {BG_ALT_ROW}; font-size: 9pt; }} "
            f"QHeaderView::section {{ background-color: {BG_LIGHT}; padding: 4px; border: 1 solid {BORDER_COLOR}; font-weight: bold; color: {TEXT_PRIMARY}; font-size: 9pt; }}"
            + STYLE_ORDERS_VERTICAL_SCROLLBAR)
        self.table_clip_layout.addWidget(self.table_view)
        self._set_orders_load_state(self._orders_load_state)


        set_widget_style(self, f"NurseOrdersWidget {{ background-color: {BG_MAIN}; }} QWidget#table_clip {{ background-color: {BG_CARD}; border-top-left-radius: 5px; border-top-right-radius: 5px; }} QWidget#orders_footer_frame {{ background-color: {BG_MAIN}; border-top: 1px solid {BORDER_COLOR}; border-bottom-left-radius: 5px; border-bottom-right-radius: 5px; }} QTableView {{ border: none; background-color: {BG_CARD}; alternate-background-color: {BG_ALT_ROW}; font-size: 9pt; border-top-left-radius: 5px; border-top-right-radius: 5px; }} QHeaderView::section {{ background-color: {BG_LIGHT}; padding: 6px; border: none; border-bottom: 0.5px solid {BORDER_COLOR}; font-weight: bold; color: {TEXT_PRIMARY}; font-size: 10pt; }} QHeaderView {{ background-color: {BG_LIGHT}; border-top-left-radius: 5px; border-top-right-radius: 5px; }}")

    def _set_orders_load_state(self, state):
        self._orders_load_state = state
        label = getattr(self, "orders_status_label", None)
        table = getattr(self, "table_view", None)
        if label is None or table is None:
            return
        messages = {
            "idle": "Откройте карту пациента, чтобы увидеть назначения.",
            "loading": "Загрузка назначений…",
            "error": "Не удалось загрузить назначения. Откройте вкладку повторно.",
            "empty": "На выбранные сутки назначений нет.",
        }
        label.setText(messages.get(state, ""))
        label.setVisible(state != "ready")
        has_current_rows = (
            self.model is not None
            and self.model.admission_id == self.admission_id
            and self.model.shift_date is not None and self.shift_date is not None
            and ShiftService.get_day_period(self.model.shift_date)[0] == ShiftService.get_day_period(self.shift_date)[0]
            and bool(self.model.orders)
        )
        table.setVisible(state == "ready" or has_current_rows)

    def update_now_marker(self):
        if hasattr(self, 'table_view'): self.table_view.viewport().update()

    def ensure_ready_for_show(self):
        """
        Подготавливает таблицу к показу без ожидания следующего тика таймера.
        Вызывается при открытии вкладки "Назначения".
        """
        if not self.admission_id or not self.service:
            return

        if self.model is None:
            self.setup_data()
            return

        context_changed = (
            self.model.admission_id != self.admission_id
            or self.model.shift_date != self.shift_date
        )
        if context_changed:
            self.setup_data()
            return

        if self._snapshot_stale or self._deferred_change_reload or self._orders_load_state == "error":
            self._request_snapshot(
                force=bool(self._deferred_change_reload),
                source="user",
                priority="HIGH",
                invalidate_reason=(
                    "deferred_hidden_tab_change"
                    if self._deferred_change_reload
                    else None
                ),
            )
            return

        if not self.model.orders:
            self._request_snapshot(
                force=False,
                source="user",
                priority="HIGH",
                invalidate_reason=None,
            )

    def poll_external_updates(self, force: bool = False):
        self._request_snapshot(
            force=force,
            source="refresh",
            priority="MEDIUM",
            invalidate_reason="poll_external_updates" if force else None,
        )

    def stop_timer(self):
        if hasattr(self, 'timer') and self.timer.isActive():
            self.timer.stop()

    def start_timer(self):
        if hasattr(self, 'timer') and not self.timer.isActive():
            self.timer.start(60000)

    def _refresh_model(self):
        self.request_refresh(force=True)

    def _emit_row_visual_changed(self, row: int):
        if self.model is None:
            return
        if row is None or row < 0 or row >= self.model.rowCount():
            return
        left = self.model.index(row, 0)
        right = self.model.index(row, max(0, self.model.columnCount() - 1))
        self.model.dataChanged.emit(left, right, [Qt.UserRole])

    def _restore_highlight(self):
        if not hasattr(self, 'delegate') or not self.model:
            return
            
        if self.highlighted_order_id is None:
            self.delegate.highlighted_row = None
            return
            
        # Ищем строку по ID назначения
        orders = getattr(self.model, 'orders', [])
        for i, order in enumerate(orders):
            if order.id == self.highlighted_order_id:
                self.delegate.highlighted_row = i
                return
                
        # Если не нашли (назначение удалено)
        self.highlighted_order_id = None
        self.delegate.highlighted_row = None

    def _next_orders_click_seq(self) -> int:
        self._orders_click_seq += 1
        return self._orders_click_seq

    def _begin_admin_write(self, admin_id: int):
        self._pending_admin_write_count += 1
        self._pending_admin_ids.add(int(admin_id))

    def _finish_admin_write(self, admin_id: int):
        self._pending_admin_ids.discard(int(admin_id))
        self._pending_admin_write_count = len(self._pending_admin_ids)

    def _schedule_silent_sync(self):
        self._silent_sync_timer.start(self._silent_sync_delay_ms)

    def _run_silent_sync(self):
        logger.info(
            "[OrdersClick] silent_sync_start role=nurse admission_id=%s pending=%s",
            self.admission_id,
            self._pending_admin_write_count,
        )
        if self._pending_admin_write_count > 0:
            self._schedule_silent_sync()
            return
        self._request_snapshot(
            force=False,
            source="local_silent_sync",
            priority="LOW",
            invalidate_reason=None,
        )

    @staticmethod
    def _admin_key_from_admin(admin):
        if admin is None:
            return None
        planned_time = getattr(admin, "planned_time", None)
        if isinstance(planned_time, str):
            try:
                planned_time = datetime.fromisoformat(planned_time)
            except Exception:
                return None
        if planned_time is None:
            return None
        order_id = getattr(admin, "order_id", None)
        if order_id is None:
            return None
        return (order_id, planned_time.isoformat())

    @staticmethod
    def _same_admin_not_newer(observed, original):
        return (
            observed is not None
            and observed.id == original.id
            and int(observed.version or 0) <= int(original.version or 0)
        )

    def _emit_mark_cell_changed(self, key):
        row = next((i for i, order in enumerate(self.model.orders) if order.id == key[0]), None)
        col = next((i for i, dt in enumerate(self.model.time_slots, 1) if dt.isoformat() == key[1]), None)
        if row is not None and col is not None:
            index = self.model.index(row, col)
            self.model.dataChanged.emit(index, index, [Qt.UserRole])

    def _restore_admin_cell(self, key, previous_admin):
        if self.model is None or key is None or not self._same_admin_not_newer(
            self.model.admin_map.get(key), previous_admin,
        ):
            return
        self.model.admin_map[key] = copy(previous_admin)
        self._cached_has_administrations = self._model_has_administrations()
        self._emit_mark_cell_changed(key)
        self.check_drafts()
        self.localBalanceChanged.emit()

    def _apply_optimistic_nurse_mark(self, index, admin, mark: str):
        if not self.model or not index.isValid() or admin is None:
            return
        planned_time = getattr(admin, "planned_time", None)
        if isinstance(planned_time, str):
            try:
                planned_time = datetime.fromisoformat(planned_time)
            except Exception:
                planned_time = None
        if planned_time is None:
            return
        key = (getattr(admin, "order_id", None), planned_time.isoformat())
        if key[0] is None:
            return
        optimistic_admin = copy(admin)
        optimistic_admin.comment = mark or ""
        optimistic_admin.actual_time = datetime.now() if mark else None
        self.model.admin_map[key] = optimistic_admin
        self.model.dataChanged.emit(index, index, [Qt.UserRole])

    def _apply_pending_nurse_mark(self, index, admin, mark: str, *, marked_at=None):
        if not self.model or not index.isValid() or admin is None:
            return
        key = self._admin_key_from_admin(admin)
        if key is None or not self._same_admin_not_newer(self.model.admin_map.get(key), admin):
            return
        pending_admin = copy(admin)
        actual_time = (marked_at or datetime.now()) if mark else None
        setattr(pending_admin, "_pending_mark", mark or "")
        self.model.admin_map[key] = pending_admin
        self._balance_mark_override_seq += 1
        self._balance_mark_overrides[int(getattr(admin, "id", 0) or 0)] = {
            "mark": mark or "",
            "actual_time": actual_time,
            "base_version": int(getattr(admin, "version", 0) or 0),
            "sequence": self._balance_mark_override_seq,
            "pending": True,
        }
        self._emit_mark_cell_changed(key)
        self.localBalanceChanged.emit()

    def balance_mark_overrides(self) -> dict:
        return {
            int(admin_id): dict(value)
            for admin_id, value in self._balance_mark_overrides.items()
        }

    def balance_mark_override_sequence(self) -> int:
        pending = [int(value["sequence"]) for value in self._balance_mark_overrides.values() if value.get("pending")]
        return min(pending) - 1 if pending else int(self._balance_mark_override_seq or 0)

    def acknowledge_balance_mark_overrides(self, through_sequence: int) -> None:
        try:
            limit = int(through_sequence or 0)
        except (TypeError, ValueError):
            return
        for admin_id, value in list(self._balance_mark_overrides.items()):
            if int(value.get("sequence") or 0) <= limit:
                self._balance_mark_overrides.pop(admin_id, None)

    def _discard_balance_mark_override(self, admin_id) -> None:
        try:
            self._balance_mark_overrides.pop(int(admin_id), None)
        except (TypeError, ValueError):
            pass

    def _apply_committed_nurse_mark(self, admin, mark: str, *, marked_at=None):
        key = self._admin_key_from_admin(admin)
        observed = self.model.admin_map.get(key) if self.model is not None and key is not None else None
        if not self._same_admin_not_newer(observed, admin):
            self._discard_balance_mark_override(admin.id)
            self.balanceSnapshotRequired.emit()
            return
        override = self._balance_mark_overrides.get(int(admin.id)) if admin is not None else None
        if override is not None:
            override["pending"] = False
        self.balanceSnapshotRequired.emit()
        committed_admin = copy(observed)
        committed_admin.version = int(getattr(admin, "version", 0) or 0) + 1
        committed_admin.comment = mark or ""
        committed_admin.actual_time = (marked_at or datetime.now()) if mark else None
        if hasattr(committed_admin, "_pending_mark"):
            delattr(committed_admin, "_pending_mark")
        self.model.admin_map[key] = committed_admin
        self._confirmed_nurse_admins[key] = committed_admin
        self._emit_mark_cell_changed(key)
        self.localBalanceChanged.emit()

    def _submit_table_mark(self, index, admin, mark, operation, click_seq):
        context_epoch = self._mark_context_epoch
        admission_id = self.admission_id
        service = self.service
        admin_id = int(admin.id)
        key = self._admin_key_from_admin(admin)
        marked_at = operation.kwargs.get("marked_at")
        previous_admin = copy(admin)

        def is_current():
            return context_epoch == self._mark_context_epoch

        def refresh():
            if is_current():
                self.request_refresh(force=True)

        def on_success():
            if self._is_closing or not is_current():
                return
            self._finish_admin_write(admin_id)
            self._apply_committed_nurse_mark(admin, mark, marked_at=marked_at)
            self._on_mark_updated()

        def on_error(exc):
            if self._is_closing:
                return True
            current = is_current()
            if current:
                self._finish_admin_write(admin_id)
                self._discard_balance_mark_override(admin_id)
                self.balanceSnapshotRequired.emit()
                self._restore_admin_cell(key, previous_admin)
            show_clinical_write_failure(
                self if current else self.window(), exc,
                message=("Не удалось сохранить отметку назначения." if current else
                         f"Не удалось сохранить отметку назначения в карте №{admission_id}."),
                refresh=lambda: refresh_clinical_write_context(service, refresh, admission_id),
                retry=submit if current else getattr(exc, "retry_clinical_write", None),
                discard=operation.discard,
            )
            return True

        def submit():
            if self._is_closing or not is_current() or admin_id in self._pending_admin_ids:
                return
            self._apply_pending_nurse_mark(index, admin, mark, marked_at=marked_at)
            self._begin_admin_write(admin_id)
            self._enqueue_write(
                f"nurse_order_mark:{admin_id}:seq={click_seq}", operation=operation,
                on_success=on_success, on_error=on_error, block_ui=False,
            )

        submit()

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent
        if obj is self.table_view.viewport() and event.type() == QEvent.MouseButtonPress:
            mark_started = time.perf_counter()
            index = self.table_view.indexAt(event.pos())
            if index.isValid():
                # Клик по ячейкам с назначениями (не первая колонка)
                if index.column() > 0:
                    admin = self.model.data(index, Qt.UserRole)
                    if admin and admin.status == "planned" and admin.cell_role in ("start", "single", "body", "end"):
                        mark = getattr(admin, "comment", "") or ""
                        service = self.service
                        expected_version = int(getattr(admin, "version", 0) or 0)

                        # Проверка на раннюю отметку (> 1 часа в будущем)
                        planned_time_str = getattr(admin, "planned_time", None)
                        if planned_time_str:
                            if isinstance(planned_time_str, str):
                                planned_dt = datetime.fromisoformat(planned_time_str)
                            else:
                                planned_dt = planned_time_str

                            if datetime.now() < planned_dt - timedelta(minutes=60):
                                CustomMessageBox.custom_icon_message(
                                    self,
                                    "Предупреждение",
                                    "Но-но-но. Рановато. Не раньше чем за 1 час.",
                                    "rano.png"
                                )
                                return True

                        role = getattr(admin, "cell_role", "")
                        operation = None
                        next_mark = ""
                        admin_id = admin.id
                        click_seq = self._next_orders_click_seq()
                        if event.button() == Qt.LeftButton:
                            if role == "end":
                                logger.info(
                                    "[OrdersClick] click_ignore role=nurse seq=%s reason=end_cell admission_id=%s row=%s col=%s admin_id=%s",
                                    click_seq,
                                    self.admission_id,
                                    index.row(),
                                    index.column(),
                                    admin_id,
                                )
                                return True
                            if mark in (NURSE_MARK_EXECUTED, NURSE_MARK_NOT_EXECUTED):
                                operation = clinical_write(service, "cancel_nurse_order_mark", admin_id, expected_version=expected_version)
                            else:
                                next_mark = NURSE_MARK_EXECUTED
                                operation = clinical_write(service, "set_nurse_order_mark", admin_id, next_mark, expected_version=expected_version, marked_at=datetime.now())
                        elif event.button() == Qt.RightButton:
                            if mark in (NURSE_MARK_EXECUTED, NURSE_MARK_NOT_EXECUTED):
                                operation = clinical_write(service, "cancel_nurse_order_mark", admin_id, expected_version=expected_version)
                            else:
                                next_mark = NURSE_MARK_NOT_EXECUTED
                                operation = clinical_write(service, "set_nurse_order_mark", admin_id, next_mark, expected_version=expected_version, marked_at=datetime.now())

                        if operation:
                            if int(admin_id) in self._pending_admin_ids:
                                logger.info(
                                    "[OrdersClick] click_ignore role=nurse seq=%s reason=write_pending admission_id=%s admin_id=%s",
                                    click_seq,
                                    self.admission_id,
                                    admin_id,
                                )
                                return True
                            logger.info(
                                "[OrdersClick] click_accept role=nurse seq=%s admission_id=%s row=%s col=%s admin_id=%s old_mark=%s next_mark=%s button=%s",
                                click_seq,
                                self.admission_id,
                                index.row(),
                                index.column(),
                                admin_id,
                                mark,
                                next_mark,
                                str(event.button()),
                            )
                            self._admin_only_snapshot_until = time.monotonic() + self._admin_only_snapshot_window_sec
                            mark_requested(operation, self, "nurse_table", expected_version)
                            requested(operation, mark_started)
                            self._submit_table_mark(index, admin, next_mark, operation, click_seq)
                            return True
        return super().eventFilter(obj, event)

    def _on_table_clicked(self, index):
        if not index.isValid():
            return
            
        # Реагируем только на клик по первой колонке (препарат)
        if index.column() == 0:
            order = self.model.data(index, Qt.UserRole)
            if order:
                row = index.row()
                previous_row = self.delegate.highlighted_row
                # Переключаем подсветку
                if self.highlighted_order_id == order.id:
                    self.highlighted_order_id = None
                    self.delegate.highlighted_row = None
                else:
                    self.highlighted_order_id = order.id
                    self.delegate.highlighted_row = row

                self._emit_row_visual_changed(previous_row)
                self._emit_row_visual_changed(self.delegate.highlighted_row)

    def _on_mark_updated(self):
        logger.info(
            "[OrdersClick] mark_updated_local role=nurse admission_id=%s",
            self.admission_id,
        )
        if self.model is not None:
            self._cached_has_administrations = self._model_has_administrations()
            self.check_drafts()
        else:
            self.check_drafts()
        self.orderMarked.emit()
        self._schedule_silent_sync()

    def _show_warning(self, text: str):
        CustomMessageBox.warning(self, "Предупреждение", text)
