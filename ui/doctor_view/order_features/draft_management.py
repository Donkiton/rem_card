"""DraftManagementMixin for the doctor orders widget."""

from PySide6.QtCore import QModelIndex
from PySide6.QtCore import Qt
from copy import copy
from copy import deepcopy
from datetime import datetime
from rem_card.app.local_metrics import record_metric
from rem_card.app.logger import logger
from rem_card.data.dto.remcard_dto import AdministrationDTO
from rem_card.data.dto.remcard_dto import OrderDTO
from rem_card.data.dto.remcard_dto import OrderStatus
from rem_card.data.dto.remcard_dto import OrderType
from rem_card.app.clinical_timing import requested
from rem_card.services.clinical_write import clinical_write, is_retryable_clinical_failure
from rem_card.services.order_domain_service import NURSE_MARK_EXECUTED
from rem_card.services.order_domain_service import NURSE_MARK_NOT_EXECUTED
from rem_card.services.order_service import OrderConflictError, OrderService
from rem_card.services import order_draft_followup
from rem_card.services.orders_sync_observability import record_orders_sync_event
from rem_card.services.shift_service import ShiftService
from rem_card.services.write_dispatch import service_write_failure_state
from rem_card.ui.shared.clinical_write_dialog import (
    discard_clinical_write, refresh_clinical_write_context, show_clinical_write_failure,
    show_detached_clinical_write_failure,
)
import time


class DraftManagementMixin:
    _conflict_refresh_submission = None
    _conflict_refresh_retries = 0

    def _current_model_order_ids(self):
        if not self.model:
            return []
        return [o.id for o in self.model.orders if o and o.status != OrderStatus.DELETED]

    def _reset_change_cursor(self):
        self._last_polled_change_id = 0
        self._last_polled_context_key = None
        self._last_poll_monotonic = 0.0

    def _reset_cached_state(self):
        self._cached_has_drafts = False
        self._cached_has_administrations = False
        self._cached_has_orders = False
        self._last_applied_snapshot_signature = None
        self._legacy_central_draft_detected = False
        self._post_finalize_projection_pending = False
        self._post_finalize_change_id = 0
        self._submitted_local_draft = None
        self._submitted_local_draft_operation = None
        self._queued_local_draft = None
        self._queued_local_draft_write = None
        self._pending_admin_cell_write_keys.clear()
        self._recent_admin_cell_clicks.clear()
        # Replace the maps so callbacks from a previous visit cannot release
        # or restore marks belonging to a new visit to the same card.
        self._pending_doctor_mark_writes = {}
        self._doctor_mark_required_versions = {}
        self._committed_doctor_mark_rows = {}
        self._committed_doctor_mark_change_id = 0
        self._discard_deferred_forced_reload_after_guard(discard_reason="context_reset")
        self._clear_local_cell_draft_guard()
        self._reset_local_draft_tracking(clear_baseline=True)

    def _reset_local_draft_tracking(self, *, clear_baseline: bool = False):
        self._local_draft_dirty_order_ids.clear()
        self._local_draft_dirty_admin_keys.clear()
        self._local_deleted_orders.clear()
        self._next_local_order_id = -1
        self._next_local_admin_id = -1
        if clear_baseline:
            self._conflict_refresh_submission = None
            self._draft_baseline_snapshot = None
            self._draft_baseline_admin_map = {}

    def _capture_local_draft_baseline(self, snapshot):
        if self._has_local_draft_changes() or self.model is None or self._legacy_central_draft_detected:
            return
        self._draft_baseline_snapshot = self._copy_draft_baseline(snapshot)
        self._draft_baseline_admin_map = {
            key: deepcopy(value)
            for key, value in getattr(self.model, "admin_map", {}).items()
        }
        self._reset_local_draft_tracking(clear_baseline=False)

    @staticmethod
    def _copy_draft_baseline(snapshot):
        return {
            "admission_id": snapshot.get("admission_id"),
            "shift_date": snapshot.get("shift_date"),
            "orders": deepcopy(list(snapshot.get("orders") or ())),
            "admin_rows": [dict(row) for row in snapshot.get("admin_rows") or ()],
            "has_any_orders": bool(snapshot.get("has_any_orders", snapshot.get("orders"))),
            "has_any_administrations": bool(snapshot.get("has_any_administrations", snapshot.get("admin_rows"))),
            "has_any_draft": False,
            "only_committed": True,
            "change_id": snapshot.get("change_id"),
        }

    def _has_local_draft_changes(self) -> bool:
        return bool(
            self._local_draft_dirty_order_ids
            or self._local_draft_dirty_admin_keys
            or self._pending_reorder_order_ids
        )

    def _rebase_committed_doctor_mark(self, before, after, row):
        key = self._admin_key_from_admin(after)
        baseline = self._draft_baseline_admin_map.get(key)
        if OrderService._draft_admin_token(baseline) != OrderService._draft_admin_token(before):
            return
        self._draft_baseline_admin_map[key] = deepcopy(after)
        if self._draft_baseline_snapshot is not None:
            rows = self._draft_baseline_snapshot.get("admin_rows") or []
            self._draft_baseline_snapshot["admin_rows"] = [
                dict(item) for item in rows
                if OrderService._draft_admin_key(item["order_id"], item["planned_time"]) != key
            ] + [dict(row)]

    def _snapshot_predates_committed_doctor_mark(self, snapshot) -> bool:
        if int(snapshot.get("change_id") or 0) < int(getattr(self, "_committed_doctor_mark_change_id", 0)):
            return True
        confirmed = getattr(self, "_committed_doctor_mark_rows", {})
        for row in snapshot.get("admin_rows") or []:
            key = OrderService._draft_admin_key(row["order_id"], row["planned_time"])
            after = confirmed.get(key)
            if after is None:
                continue
            observed = (int(row["id"]), int(row.get("version") or 0))
            if observed < (after.id, after.version):
                return True
        return False

    def _allocate_local_order_id(self) -> int:
        value = int(self._next_local_order_id)
        self._next_local_order_id -= 1
        return value

    def _allocate_local_admin_id(self) -> int:
        value = int(self._next_local_admin_id)
        self._next_local_admin_id -= 1
        return value

    def _mark_local_order_dirty(self, order_id):
        if order_id is None:
            return
        self._local_draft_dirty_order_ids.add(int(order_id))
        self._cached_has_drafts = True
        if self.model is not None:
            self.model._set_has_any_draft(True, emit_order_column=True)
        self._local_cell_draft_guard = True
        self.check_drafts()

    def _mark_local_admin_dirty(self, keys):
        for key in keys or ():
            if key is None:
                continue
            normalized_key = (int(key[0]), str(key[1]))
            current = self.model.admin_map.get(normalized_key) if self.model is not None else None
            baseline = self._draft_baseline_admin_map.get(normalized_key)
            submitted_admin = (self._submitted_local_draft or {}).get("admin_map", {}).get(normalized_key)

            def shape(admin):
                if admin is None:
                    return None
                status = str(getattr(admin, "status", "") or "")
                if baseline is None and (
                    status == "deleted"
                    or (status == "cancelled" and self._draft_cell_shape(submitted_admin) is None)
                ):
                    return None
                return (
                    status,
                    str(getattr(admin, "cell_role", "") or ""),
                    str(getattr(admin, "big_chain_id", "") or ""),
                    float(getattr(admin, "volume_ml", 0.0) or 0.0),
                )

            if shape(current) == shape(baseline):
                self._local_draft_dirty_admin_keys.discard(normalized_key)
                if self.model is not None:
                    if baseline is None:
                        self.model.admin_map.pop(normalized_key, None)
                    else:
                        self.model.admin_map[normalized_key] = deepcopy(baseline)
                continue
            self._local_draft_dirty_admin_keys.add(normalized_key)
        if self._local_draft_dirty_admin_keys:
            self._cached_has_drafts = True
            self._local_cell_draft_guard = True

    def _build_local_draft_payload(self):
        if self.model is None:
            return None
        deleted_orders = [
            deepcopy(entry[1])
            for entry in self._local_deleted_orders.values()
        ]
        expected_revisions = self._visible_order_revision_map()
        for deleted_order in deleted_orders:
            order_id = int(getattr(deleted_order, "id", 0) or 0)
            if order_id > 0:
                expected_revisions[order_id] = int(getattr(deleted_order, "revision", 0) or 0)
        return {
            "orders": deepcopy(list(self.model.orders)) + deleted_orders,
            "deleted_order_ids": tuple(sorted(self._local_deleted_orders)),
            "admin_map": deepcopy(dict(self.model.admin_map)),
            "dirty_admin_keys": tuple(sorted(self._local_draft_dirty_admin_keys)),
            "baseline_admin_map": deepcopy(dict(self._draft_baseline_admin_map)),
            "expected_revisions": expected_revisions,
            "expected_active_order_ids": tuple(sorted(
                int(order.id)
                for order in (self._draft_baseline_snapshot or {}).get("orders", ())
                if order is not None
                and getattr(order, "id", None) is not None
                and int(order.id) > 0
                and self._is_committed_value(getattr(order, "is_committed", 0))
                and getattr(order, "status", None) not in {OrderStatus.DELETED, OrderStatus.CANCELLED}
            )),
        }

    def _can_queue_followup_draft(self):
        if self._submitted_local_draft is None or self._queued_local_draft is not None or not self.model:
            return False
        changed_orders, changed_cells = self._draft_changes_after_submission(
            self._submitted_local_draft, self.model.orders, self.model.admin_map,
        )
        return bool(changed_orders or changed_cells)

    def has_queued_draft_save(self):
        return self._queued_local_draft is not None

    def has_unjournaled_followup(self):
        return self.has_queued_draft_save() and self._queued_local_draft_write is None

    def _queue_followup_draft(self):
        desired = self._build_local_draft_payload()
        self._queued_local_draft = desired
        self.draftSavePendingChanged.emit(True)
        data_service = getattr(self.service, "data_service", None)
        if getattr(data_service, "_clinical_writes", None) is None:
            self.check_drafts()
            return

        operation = clinical_write(
            self.service, "commit_local_order_followup", self.admission_id, self.shift_date,
            parent_operation_id=self._submitted_local_draft_operation.operation_id,
            submitted=self._submitted_local_draft, desired=desired,
        )
        operation.local_predecessor = self._submitted_local_draft_operation
        accepted = {"operation": operation}
        self._queued_local_draft_write = accepted
        save_context = self._draft_save_context()
        operation.on_journaled = lambda _: self._update_draft_intake_indicator(save_context)

        def deliver(outcome, value):
            if self._finish_detached_draft_write(save_context, operation, value if outcome == "error" else None):
                return
            if accepted.get("rejected"):
                return
            callback = accepted.get("callback")
            if callback is None:
                accepted["outcome"] = (outcome, value)
                reconcile = accepted.pop("reconcile_parent", None)
                if reconcile is not None:
                    reconcile(outcome, value)
            else:
                callback(outcome, value)

        enqueued = self._enqueue_write(
            f"orders_finalize_followup:{self.admission_id}", operation=operation,
            on_success=lambda result: deliver("success", result),
            on_error=lambda error: deliver("error", error),
            block_ui=False, show_error=False, pass_result_to_success=True,
        )
        if enqueued is False and not operation.is_journaled:
            accepted["rejected"] = True
            self._queued_local_draft_write = self._queued_local_draft = None
            self._update_draft_intake_indicator(save_context)
            self.check_drafts()
            self._show_warning(
                "Повторное сохранение не принято в локальный журнал. Изменения остались в черновике."
            )
            return
        self.check_drafts()

    _visible_draft_orders = staticmethod(order_draft_followup.visible_draft_orders)
    _draft_cell_shape = staticmethod(order_draft_followup.draft_cell_shape)
    _draft_changes_after_submission = staticmethod(order_draft_followup.draft_changes_after_submission)
    _rebase_followup_draft = staticmethod(order_draft_followup.rebase_followup_draft)

    def _apply_rebased_draft(self, projection, payload, changed_orders):
        orders = self._visible_draft_orders(payload)
        self._draft_baseline_snapshot = self._copy_draft_baseline(projection)
        self._draft_baseline_admin_map = payload["baseline_admin_map"]
        deleted = set(payload["deleted_order_ids"])
        self._local_deleted_orders = {
            order.id: (row, deepcopy(order))
            for row, order in enumerate(projection["orders"]) if order.id in deleted
        }
        self._local_draft_dirty_order_ids = {order.id for order in payload["orders"]} if changed_orders else set()
        self._local_draft_dirty_admin_keys = set(payload["dirty_admin_keys"])
        self._clear_pending_reorder()
        self._cached_has_drafts = self._has_local_draft_changes()
        self._local_cell_draft_guard = self._cached_has_drafts
        scroll = self._capture_table_scroll()
        self.model.beginResetModel()
        try:
            self.model.orders = orders
            self.model.admin_map = payload["admin_map"]
            self.model.has_any_draft = self._cached_has_drafts
        finally:
            self.model.endResetModel()
        self._cached_has_orders = bool(orders)
        self._cached_has_administrations = self._model_has_administrations()
        self._restore_table_scroll(scroll)
        self.check_drafts()
        self.localBalanceChanged.emit()

    def _refresh_after_draft_conflict(self, submitted):
        self._conflict_refresh_submission = submitted
        self._conflict_refresh_retries = 0
        self._request_snapshot(force=True, source="write_conflict", priority="HIGH", invalidate_reason="write_conflict")

    def _draft_over_conflict_snapshot(self, snapshot, submitted):
        """Retain later edits only where their original clinical input is still current."""
        current = self._build_local_draft_payload()
        visible = self._visible_draft_orders(current)
        _, later_cells = self._draft_changes_after_submission(submitted, visible, current["admin_map"])
        before = {order.id: order for order in self._visible_draft_orders(submitted)}
        after = {order.id: order for order in visible}
        later_orders = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        latest_orders = {order.id: deepcopy(order) for order in snapshot.get("orders") or ()}
        baseline = self.model._build_admin_map(snapshot.get("admin_rows") or ())
        deleted = {order_id for order_id in later_orders if order_id > 0 and order_id not in after}
        if self._later_draft_conflicts(
            submitted, before, after, later_orders, later_cells, latest_orders, baseline, deleted,
        ):
            return None

        orders = self._merge_conflict_orders(latest_orders, before, after, later_orders, deleted)
        visible_ids = {order.id for order in orders}
        admins = {key: value for key, value in baseline.items() if key[0] in visible_ids}
        dirty = set()
        for key in later_cells:
            if key[0] not in visible_ids:
                continue
            value = current["admin_map"].get(key)
            if self._draft_cell_shape(value) is None:
                admins.pop(key, None)
            else:
                admins[key] = value
            if self._draft_cell_shape(value) != self._draft_cell_shape(baseline.get(key)):
                dirty.add(key)
        structure_changed = bool(deleted) or orders != list(snapshot.get("orders") or ())
        return {
            "orders": orders + [latest_orders[order_id] for order_id in sorted(deleted)],
            "deleted_order_ids": tuple(sorted(deleted)),
            "admin_map": admins,
            "dirty_admin_keys": tuple(sorted(dirty)),
            "baseline_admin_map": baseline,
        }, structure_changed

    @staticmethod
    def _later_draft_conflicts(submitted, before, after, later_orders, later_cells, latest_orders, baseline, deleted):
        original_revisions = submitted["expected_revisions"]
        original_admins = submitted["baseline_admin_map"]
        touched_orders = later_orders | {key[0] for key in later_cells}
        for order_id in touched_orders:
            if order_id < 0:
                # Changes to an order created in the rejected save depend on that
                # creation. Leave the entire draft available for manual review.
                if order_id in before and order_id in after:
                    return True
                continue
            latest = latest_orders.get(order_id)
            if latest is None or latest.revision != original_revisions.get(order_id):
                return True
        checked_cells = later_cells | {key for key in original_admins.keys() | baseline.keys() if key[0] in deleted}
        return any(
            OrderService._draft_admin_token(original_admins.get(key)) != OrderService._draft_admin_token(baseline.get(key))
            for key in checked_cells
        )

    @staticmethod
    def _merge_conflict_orders(latest_orders, before, after, later_orders, deleted):
        orders = []
        editable_fields = (
            "drug_key", "latin", "type", "status", "dose_value", "dose_unit", "is_per_kg", "frequency",
            "specific_times", "rate_ml_h", "volume_total", "duration_min", "sort_order", "comment",
        )
        for order_id, latest in latest_orders.items():
            if order_id in deleted:
                continue
            if order_id in later_orders and order_id in before:
                for field in editable_fields:
                    value = getattr(after[order_id], field)
                    if value != getattr(before[order_id], field):
                        setattr(latest, field, deepcopy(value))
            orders.append(latest)
        orders.extend(deepcopy(order) for order in after.values() if order.id < 0 and order.id not in before)
        orders.sort(key=lambda order: order.sort_order)
        return orders

    def is_draft_save_pending(self) -> bool:
        return bool(self._local_draft_save_pending)

    def _journaled_draft_operations(self):
        submitted = self._submitted_local_draft_operation
        if submitted is None or not submitted.is_journaled:
            return ()
        if self._queued_local_draft is None:
            return (submitted,)
        followup = (self._queued_local_draft_write or {}).get("operation")
        return (submitted, followup) if followup is not None and followup.is_journaled else ()

    def can_leave_journaled_draft(self):
        if not self._journaled_draft_operations() or self.model is None:
            return False
        saved = self._queued_local_draft or self._submitted_local_draft
        return not any(self._draft_changes_after_submission(saved, self.model.orders, self.model.admin_map))

    def _update_draft_intake_indicator(self, save_context):
        if save_context == self._draft_save_context() and self._local_draft_save_pending:
            self.draftSavePendingChanged.emit(not bool(self._journaled_draft_operations()))
            self.check_drafts()

    def _detach_journaled_draft(self, previous_context):
        operations = self._journaled_draft_operations()
        if operations:
            self._detached_draft_writes[previous_context] = {
                operation.operation_id for operation in operations
            }
            self._set_local_draft_save_pending(False)

    def _finish_detached_draft_write(self, save_context, operation, error=None):
        pending = self._detached_draft_writes.get(save_context)
        if pending is None or operation.operation_id not in pending:
            return False
        pending.remove(operation.operation_id)
        if not pending:
            del self._detached_draft_writes[save_context]
            if save_context == self._draft_save_context():
                self.set_forced_read_only(self._forced_read_only)
                self.request_refresh(force=True, source="post_finalize", priority="HIGH")
        if error is not None and not self._is_closing:
            retry = getattr(error, "retry_clinical_write", None)
            if callable(retry):
                error.retry_clinical_write = lambda: self._retry_detached_draft_write(save_context, operation, retry)
            show_detached_clinical_write_failure(
                self, error, message="Не удалось сохранить лист назначений.",
                admission_id=save_context[1], discard=getattr(error, "discard_clinical_write", None),
            )
        return True

    def _retry_detached_draft_write(self, save_context, operation, retry):
        pending = self._detached_draft_writes.setdefault(save_context, set())
        pending.add(operation.operation_id)
        if save_context == self._draft_save_context():
            self.set_forced_read_only(self._forced_read_only)
        accepted = retry()
        if accepted is False:
            self._finish_detached_draft_write(save_context, operation)
        return accepted

    def _restore_local_draft_baseline(self) -> bool:
        if self.model is None or not self._draft_baseline_snapshot:
            return False
        self._conflict_refresh_submission = None
        scroll_value = self._capture_table_scroll()
        self.model.apply_snapshot(deepcopy(self._draft_baseline_snapshot))
        self._clear_pending_reorder()
        self._reset_local_draft_tracking(clear_baseline=False)
        self._cached_has_drafts = False
        self._cached_has_administrations = self._model_has_administrations()
        self._cached_has_orders = any(
            order and order.status != OrderStatus.DELETED
            for order in self.model.orders
        )
        self._clear_local_cell_draft_guard()
        self._restore_table_scroll(scroll_value)
        self.check_drafts()
        self.localBalanceChanged.emit()
        return True

    def _order_has_committed_execution(self, order_id) -> bool:
        if self.model is None or order_id is None:
            return False
        for (candidate_id, _planned), admin in self.model.admin_map.items():
            if int(candidate_id) != int(order_id) or admin is None:
                continue
            if not self._is_committed_value(getattr(admin, "is_committed", 0)):
                continue
            if str(getattr(admin, "comment", "") or "") in {
                NURSE_MARK_EXECUTED,
                NURSE_MARK_NOT_EXECUTED,
            }:
                return True
        return False

    def _clone_order_as_local_draft(self, source: OrderDTO, *, created_at: datetime | None = None) -> OrderDTO:
        order = deepcopy(source)
        order.id = self._allocate_local_order_id()
        order.admission_id = int(self.admission_id)
        order.is_committed = 0
        order.revision = 0
        order.draft_sort_order = None
        order.status = OrderStatus.ACTIVE
        order.created_at = created_at or getattr(order, "created_at", None) or datetime.now()
        order.administrations = []
        if hasattr(order, "_pending_delete"):
            delattr(order, "_pending_delete")
        return order

    def _insert_local_orders_batch(
        self,
        orders,
        *,
        replace_existing: bool = False,
        source_admin_rows=None,
        source_shift_date: datetime | None = None,
    ):
        self._ensure_model_initialized()
        if self.model is None:
            return False
        sources = list(orders or ())
        if not sources:
            return False
        if replace_existing:
            blocked = [
                order for order in self.model.orders
                if order is not None
                and int(getattr(order, "id", 0) or 0) > 0
                and self._order_has_committed_execution(order.id)
            ]
            if blocked:
                self._show_warning(
                    "Лист содержит уже выполненные назначения. Они сохранены как медицинский факт; "
                    "удалите только будущие ячейки или добавьте назначения без полной замены листа."
                )
                return False

        start, end = self.service.get_day_period(self.shift_date)
        now = datetime.now()
        created_at = now if start <= now < end else start
        source_to_local_order_id = {}
        local_orders = []
        for source in sources:
            local_order = self._clone_order_as_local_draft(source, created_at=created_at)
            source_id = getattr(source, "id", None)
            if source_id is not None:
                source_to_local_order_id[int(source_id)] = int(local_order.id)
            local_orders.append(local_order)

        local_admin_rows = []
        if source_admin_rows and source_shift_date is not None:
            source_start, _ = self.service.get_day_period(source_shift_date)
            time_diff = start - source_start
            copied_chain_ids = {}

            def row_value(row, name, default=None):
                if isinstance(row, dict):
                    return row.get(name, default)
                try:
                    return row[name]
                except Exception:
                    return getattr(row, name, default)

            for source_admin in source_admin_rows:
                source_order_id = int(row_value(source_admin, "order_id", 0) or 0)
                local_order_id = source_to_local_order_id.get(source_order_id)
                if local_order_id is None:
                    continue
                source_planned = datetime.fromisoformat(
                    str(row_value(source_admin, "planned_time")).replace(" ", "T")
                )
                local_planned = source_planned + time_diff
                if not (start <= local_planned < end):
                    continue
                source_chain_id = str(row_value(source_admin, "big_chain_id", "") or "")
                local_chain_id = None
                if source_chain_id:
                    chain_key = (source_order_id, source_chain_id)
                    local_chain_id = copied_chain_ids.setdefault(
                        chain_key,
                        f"local-copy:{local_order_id}:{len(copied_chain_ids) + 1}",
                    )
                admin = AdministrationDTO(
                    id=self._allocate_local_admin_id(),
                    order_id=local_order_id,
                    big_chain_id=local_chain_id,
                    cell_role=str(row_value(source_admin, "cell_role", "single") or "single"),
                    planned_time=local_planned,
                    status=str(row_value(source_admin, "status", "planned") or "planned"),
                    is_committed=0,
                    comment="",
                    volume_ml=float(row_value(source_admin, "volume_ml", 0.0) or 0.0),
                )
                key = (local_order_id, local_planned.isoformat())
                local_admin_rows.append((key, admin))

        # Сначала полностью подготавливаем новый пакет. Так ошибка в исходных
        # данных не оставит текущий лист частично помеченным на удаление.
        if replace_existing:
            for row in range(len(self.model.orders) - 1, -1, -1):
                order = self.model.orders[row]
                if order is not None:
                    self._mark_local_order_row_deleted(
                        row,
                        order,
                        was_committed=self._is_committed_value(getattr(order, "is_committed", 0)),
                    )

        for local_order in local_orders:
            self._insert_local_order_after_add(local_order)

        copied_admin_keys = []
        for key, admin in local_admin_rows:
            self.model.admin_map[key] = admin
            copied_admin_keys.append(key)
        if copied_admin_keys:
            self._mark_local_admin_dirty(copied_admin_keys)
            self._emit_admin_cell_changes(copied_admin_keys)
            self.localBalanceChanged.emit()
        return True

    def _clear_local_times(self):
        if self.model is None:
            return
        changed_keys = []
        preserved_fact = False
        for key, admin in list(self.model.admin_map.items()):
            if admin is None or str(getattr(admin, "status", "") or "") in {"deleted", "cancelled"}:
                continue
            if (
                self._is_committed_value(getattr(admin, "is_committed", 0))
                and str(getattr(admin, "comment", "") or "") in {NURSE_MARK_EXECUTED, NURSE_MARK_NOT_EXECUTED}
            ):
                preserved_fact = True
                continue
            baseline = self._draft_baseline_admin_map.get(key)
            if baseline is None:
                self.model.admin_map.pop(key, None)
            else:
                tombstone = deepcopy(admin)
                tombstone.id = self._allocate_local_admin_id()
                tombstone.status = "deleted"
                tombstone.is_committed = 0
                tombstone.comment = ""
                tombstone.actual_time = None
                tombstone.performer_id = None
                self.model.admin_map[key] = tombstone
            changed_keys.append(key)
        if changed_keys:
            self._emit_admin_cell_changes(changed_keys)
        if preserved_fact:
            self._show_warning(
                "Выполненные и отмеченные как невыполненные ячейки оставлены как медицинский факт."
            )

    def _clear_local_orders(self):
        if self.model is None:
            return
        blocked = False
        for row in range(len(self.model.orders) - 1, -1, -1):
            order = self.model.orders[row]
            if order is None or getattr(order, "_pending_delete", False):
                continue
            if int(getattr(order, "id", 0) or 0) > 0 and self._order_has_committed_execution(order.id):
                blocked = True
                continue
            self._mark_local_order_row_deleted(
                row,
                order,
                was_committed=self._is_committed_value(getattr(order, "is_committed", 0)),
            )
        if blocked:
            self._show_warning(
                "Назначения с выполненными введениями оставлены как медицинский факт. "
                "Для них можно убрать только будущие ячейки."
            )

    def _set_local_draft_save_pending(self, pending: bool):
        self._local_draft_save_pending = pending
        self.draftSavePendingChanged.emit(pending)

    def _draft_save_context(self):
        shift_start = ShiftService.get_day_period(self.shift_date)[0] if self.shift_date is not None else None
        return id(self.service), self.admission_id, shift_start

    def _draft_save_outcome_unknown(self):
        return self._draft_save_context() in self._unknown_draft_save_contexts

    def finalize_card(self):
        save_started = time.perf_counter()
        if not self.admission_id or self._forced_read_only: return
        if self._draft_save_context() in self._detached_draft_writes:
            return
        if self._post_finalize_projection_pending or self._draft_save_outcome_unknown():
            return
        if self._local_draft_save_pending:
            if self._can_queue_followup_draft():
                self._queue_followup_draft()
            return
        save_context = self._draft_save_context()
        if getattr(self, "_pending_doctor_mark_writes", None):
            self._show_warning("Дождитесь подтверждения отметок перед сохранением назначений.")
            return
        if not self._has_local_draft_changes():
            if self._legacy_central_draft_detected:
                target_admission_id = self.admission_id
                target_shift_date = self.shift_date

                def legacy_success():
                    self.draftStatusChanged.emit(False)
                    self._set_local_draft_save_pending(False)
                    if not self._is_current_context(target_admission_id, target_shift_date):
                        return
                    self._legacy_central_draft_detected = False
                    self._cached_has_drafts = False
                    self._refresh_model(source="post_finalize")
                    self.localDraftResolutionFinished.emit(True)

                def legacy_error(exc):
                    if service_write_failure_state(exc) == "unknown":
                        self._unknown_draft_save_contexts.add(save_context)
                    self._set_local_draft_save_pending(False)
                    self.check_drafts()
                    self.localDraftResolutionFinished.emit(False)

                operation = clinical_write(
                    self.service, "finalize_order_card", target_admission_id, shift_date=target_shift_date,
                    expected_revisions=self._visible_order_revision_map(),
                )
                self._enqueue_legacy_draft_write(f"orders_finalize_legacy:{target_admission_id}", operation,
                                                 legacy_success, legacy_error)
            return
        payload = self._build_local_draft_payload()
        if not payload:
            return
        self._submit_local_draft(payload, save_context, save_started=save_started)

    def _submit_local_draft(self, payload, save_context, accepted=None, save_started=None):
        target_admission_id = self.admission_id
        target_shift_date = self.shift_date
        service = self.service
        method = "commit_local_order_draft_for_refresh" if callable(
            getattr(service, "commit_local_order_draft_for_refresh", None)
        ) else "commit_local_order_draft"
        operation = accepted["operation"] if accepted is not None else clinical_write(
            service, method, target_admission_id, target_shift_date,
            orders=payload["orders"], deleted_order_ids=payload["deleted_order_ids"],
            admin_map=payload["admin_map"], dirty_admin_keys=payload["dirty_admin_keys"],
            baseline_admin_map=payload["baseline_admin_map"], expected_revisions=payload["expected_revisions"],
            expected_active_order_ids=payload["expected_active_order_ids"],
        )

        requested(operation, save_started)
        operation.on_journaled = lambda _: self._update_draft_intake_indicator(save_context)

        def after_success(result):
            if self._finish_detached_draft_write(save_context, operation):
                return
            if service is not self.service or not self._is_current_context(target_admission_id, target_shift_date):
                return
            current = self._build_local_draft_payload()
            queued = self._queued_local_draft
            followup_write = self._queued_local_draft_write
            self._queued_local_draft_write = None
            self._submitted_local_draft_operation = None
            self._queued_local_draft = self._submitted_local_draft = None
            changed_orders, changed_cells = self._draft_changes_after_submission(
                payload, self._visible_draft_orders(current), current["admin_map"],
            )
            if changed_orders or changed_cells or queued is not None:
                projection = result.get("draft_projection") if isinstance(result, dict) else None
                if projection is None:
                    self._unknown_draft_save_contexts.add(save_context)
                    self._set_local_draft_save_pending(False)
                    self.check_drafts()
                    self.localDraftResolutionFinished.emit(False)
                    self._show_warning(
                        "Предыдущее сохранение подтверждено без данных для обновления черновика. "
                        "Проверьте лист перед повторным сохранением."
                    )
                    return
                ids = result["order_id_map"]
                revision = int(result["committed_change_id"])
                self._last_polled_change_id = max(self._last_polled_change_id, revision)
                self._last_polled_context_key = self._current_context_key()
                rebased, structure_changed = self._rebase_followup_draft(payload, current, projection, ids)
                self._apply_rebased_draft(projection, rebased, structure_changed)
                if queued is not None:
                    followup, _ = self._rebase_followup_draft(payload, queued, projection, ids)
                    self._submit_local_draft(followup, save_context, accepted=followup_write)
                else:
                    self._set_local_draft_save_pending(False)
                    self.check_drafts()
                    self.localDraftResolutionFinished.emit(not self.has_drafts())
                return
            self.draftStatusChanged.emit(False)
            self._set_local_draft_save_pending(False)
            from rem_card.app.logger import logger
            logger.info(f"Карта назначений для ID {target_admission_id} успешно сохранена")
            self._reset_local_draft_tracking(clear_baseline=True)
            self._cached_has_drafts = False
            self._discard_deferred_forced_reload_after_guard(discard_reason="post_finalize")
            self._clear_local_cell_draft_guard()
            self._admin_only_snapshot_until = 0.0
            self._clear_pending_reorder()
            self._post_finalize_retry_count = 0
            self._last_applied_snapshot_signature = None
            if isinstance(result, dict) and "committed_change_id" in result:
                self._post_finalize_projection_pending = True
                self._post_finalize_change_id = int(result["committed_change_id"])
                self._last_polled_change_id = max(self._last_polled_change_id, int(result["committed_change_id"]))
                self._last_polled_context_key = self._current_context_key()
                self._snapshot_stale = True
                self.set_forced_read_only(self._forced_read_only)

            snapshot = result.get("snapshot") if isinstance(result, dict) else None
            snapshot_applied = False
            if isinstance(snapshot, dict):
                snapshot_admission_id = int(snapshot.get("admission_id") or 0)
                snapshot_shift_date = snapshot.get("shift_date")
                if (
                    snapshot_admission_id == int(target_admission_id)
                    and snapshot_shift_date == target_shift_date
                    and bool(snapshot.get("only_committed", False))
                ):
                    try:
                        coordinator = self._get_read_coordinator()
                        if coordinator is not None:
                            snapshot = coordinator.accept_committed_orders_snapshot(
                                self._build_orders_context(),
                                snapshot,
                            )
                        snapshot_applied = self._apply_snapshot_data(
                            snapshot=snapshot,
                            admission_id=target_admission_id,
                            shift_date=target_shift_date,
                            context_key=self._current_context_key(),
                        )
                    except Exception:
                        logger.exception(
                            "[OrdersWidget] committed snapshot apply failed admission_id=%s",
                            target_admission_id,
                        )

            if snapshot_applied:
                record_metric(
                    "orders_post_finalize_snapshot_apply",
                    1,
                    admission_id=target_admission_id,
                    source="post_finalize",
                    result="success",
                    path="write_result",
                )
            else:
                if self.model is not None:
                    self.model._set_has_any_draft(False, emit_order_column=True)
                record_metric(
                    "orders_post_finalize_snapshot_apply",
                    1,
                    admission_id=target_admission_id,
                    source="post_finalize",
                    result="fallback",
                    path="async_refresh",
                )
                self._refresh_model(source="post_finalize")
            self.localDraftResolutionFinished.emit(True)

        def after_error(exc, *, wait_for_followup=True):
            if self._finish_detached_draft_write(save_context, operation, exc):
                return
            if service is not self.service or not self._is_current_context(target_admission_id, target_shift_date):
                return
            followup = self._queued_local_draft_write
            state = service_write_failure_state(exc)
            if wait_for_followup and followup is not None and state == "unknown":
                def reconcile_parent(outcome, value):
                    preceding = value.get("preceding_projection") if outcome == "success" and isinstance(value, dict) else None
                    if preceding is not None:
                        after_success(preceding)
                    else:
                        after_error(exc, wait_for_followup=False)

                if "outcome" in followup:
                    reconcile_parent(*followup["outcome"])
                else:
                    followup["reconcile_parent"] = reconcile_parent
                return
            queued = self._queued_local_draft
            self._queued_local_draft_write = self._submitted_local_draft_operation = None
            self._queued_local_draft = self._submitted_local_draft = None
            if state == "unknown":
                self._unknown_draft_save_contexts.add(save_context)
            self._set_local_draft_save_pending(False)
            if isinstance(exc, OrderConflictError):
                coordinator = self._get_read_coordinator()
                conflict_context_hash = None
                if coordinator is not None:
                    coordinator.invalidate_orders_for_admission(
                        target_admission_id,
                        shift_date=target_shift_date,
                        reason=f"write_conflict:{getattr(exc, 'reason', 'unknown')}",
                    )
                    if self._is_current_context(target_admission_id, target_shift_date):
                        conflict_context_hash = self._build_orders_context().hash()
                record_orders_sync_event(
                    "conflict",
                    role="doctor",
                    admission_id=int(target_admission_id or 0),
                    context_hash=conflict_context_hash,
                    reason=str(getattr(exc, "reason", "unknown")),
                    immediate=True,
                )
            self.check_drafts()
            self.localDraftResolutionFinished.emit(False)
            if service is self.service and self._is_current_context(target_admission_id, target_shift_date):
                retry, on_discarded = submit, None
                message = "Не удалось сохранить лист назначений."
                if followup is not None and state == "failed" and is_retryable_clinical_failure(exc):
                    retry, on_discarded = self._failed_draft_chain_actions(queued, followup, submit)
                if queued is not None:
                    message = "Не удалось подтвердить первое сохранение. Проверьте результат перед новым вводом."
                elif accepted is not None and not operation.is_journaled:
                    message = "Повторное сохранение не принято в локальный журнал. Изменения остались в черновике."
                show_clinical_write_failure(
                    self, exc, message=message, retry=retry, discard=operation.discard, on_discarded=on_discarded,
                    refresh=lambda: refresh_clinical_write_context(
                        service, lambda: self._refresh_after_draft_conflict(payload), target_admission_id,
                    ),
                )

        def submit(*, restore_followup=None):
            if self._is_closing or service is not self.service or not self._is_current_context(
                target_admission_id, target_shift_date,
            ):
                return
            if restore_followup is not None:
                self._queued_local_draft, self._queued_local_draft_write = restore_followup
                self._queued_local_draft_write["resume_after_parent"] = True
            self._submitted_local_draft = payload
            self._submitted_local_draft_operation = operation
            self._set_local_draft_save_pending(True)
            self.check_drafts()
            try:
                self._enqueue_write(
                    f"orders_finalize:{target_admission_id}", operation=operation,
                    on_success=after_success, on_error=after_error, block_ui=False,
                    show_error=False, pass_result_to_success=True,
                )
            except Exception:
                self._submitted_local_draft = None
                self._submitted_local_draft_operation = None
                self._set_local_draft_save_pending(False)
                raise

        if accepted is None:
            submit()
        else:
            def finish_accepted(outcome, value):
                resume = accepted.pop("resume_after_parent", False)
                if outcome == "success":
                    after_success(value)
                elif resume and is_retryable_clinical_failure(value) and service_write_failure_state(value) == "failed":
                    submit()
                else:
                    after_error(value)

            self._submitted_local_draft = payload
            self._submitted_local_draft_operation = operation
            accepted["callback"] = finish_accepted
            self.check_drafts()
            if "outcome" in accepted:
                finish_accepted(*accepted.pop("outcome"))

    def _failed_draft_chain_actions(self, queued, followup, submit):
        def retry():
            submit(restore_followup=(queued, followup))

        def parent_removed():
            def discard_followup(outcome, _value):
                if outcome == "error":
                    discard_clinical_write(
                        self, followup["operation"].discard, message="Повторное сохранение листа назначений.",
                    )

            if "outcome" in followup:
                discard_followup(*followup.pop("outcome"))
            else:
                followup["callback"] = discard_followup

        return retry, parent_removed

    def clear_drafts(self):
        if not self.admission_id or self._forced_read_only: return
        if self._local_draft_save_pending:
            return
        if not self._has_local_draft_changes():
            if self._legacy_central_draft_detected:
                target_admission_id = self.admission_id
                target_shift_date = self.shift_date

                def legacy_success():
                    self._local_draft_save_pending = False
                    if not self._is_current_context(target_admission_id, target_shift_date):
                        return
                    self._legacy_central_draft_detected = False
                    self._cached_has_drafts = False
                    self._refresh_model(source="orders_discard_legacy_draft")
                    self.localDraftResolutionFinished.emit(True)

                def legacy_error(_exc):
                    self._local_draft_save_pending = False
                    self.check_drafts()
                    self.localDraftResolutionFinished.emit(False)

                operation = clinical_write(
                    self.service, "clear_order_drafts", target_admission_id, target_shift_date,
                    expected_revisions=self._visible_order_revision_map(),
                )
                self._enqueue_legacy_draft_write(f"orders_discard_legacy:{target_admission_id}", operation,
                                                 legacy_success, legacy_error)
            return
        if not self._restore_local_draft_baseline():
            self.request_refresh(force=True, source="orders_discard_local_draft", priority="HIGH")

    def _enqueue_legacy_draft_write(self, description, operation, on_success, on_error):
        service, admission_id, shift_date = self.service, self.admission_id, self.shift_date

        def is_current():
            return self.service is service and self._is_current_context(admission_id, shift_date)

        def failed(error):
            on_error(error)
            if is_current():
                show_clinical_write_failure(
                    self, error, message="Не удалось изменить лист назначений.", retry=submit, discard=operation.discard,
                    refresh=lambda: refresh_clinical_write_context(service, lambda: self.request_refresh(
                        force=True, source="write_conflict", priority="HIGH",
                    ), admission_id),
                )

        def submit():
            if not is_current():
                return
            self._set_local_draft_save_pending(True)
            self._enqueue_write(description, operation, on_success=on_success, on_error=failed, show_error=False)

        submit()

    def _insert_local_order_after_add(self, order: OrderDTO):
        if order is None or getattr(order, "id", None) is None:
            logger.warning(
                "[OrdersWidget] local order insert skipped: id unavailable admission_id=%s",
                self.admission_id,
            )
            self._schedule_fast_sync()
            return
        self._ensure_model_initialized()
        if self.model is None:
            self._schedule_fast_sync()
            return

        order_id = int(order.id)
        if any(existing and getattr(existing, "id", None) is not None and int(existing.id) == order_id for existing in self.model.orders):
            self._schedule_fast_sync()
            return

        scroll_value = self._capture_table_scroll()
        row = len(self.model.orders)
        draft_changed = False
        local_order = copy(order)
        local_order.sort_order = max(
            (int(getattr(existing, "sort_order", 0) or 0) for existing in self.model.orders if existing is not None),
            default=-1,
        ) + 1
        self.model.beginInsertRows(QModelIndex(), row, row)
        try:
            self.model.orders.append(local_order)
            if hasattr(self.model, "_recompute_draft_flag"):
                draft_changed = bool(self.model._recompute_draft_flag())
        finally:
            self.model.endInsertRows()
        if draft_changed and hasattr(self.model, "_emit_order_column_changes"):
            self.model._emit_order_column_changes()

        self._cached_has_drafts = bool(getattr(self.model, "has_any_draft", False)) or bool(self._pending_reorder_order_ids)
        self._cached_has_orders = any(
            item and item.status != OrderStatus.DELETED
            for item in self.model.orders
        )
        self._cached_has_administrations = self._model_has_administrations()
        self._admin_only_snapshot_until = time.monotonic() + self._admin_only_snapshot_window_sec
        self._apply_table_header_layout()
        self._restore_table_scroll(scroll_value)
        self._mark_local_order_dirty(order_id)
        self.check_drafts()
        self.localBalanceChanged.emit()

    def _replace_local_order_after_edit(self, row: int, order_id: int, updated_order: OrderDTO):
        self._ensure_model_initialized()
        if self.model is None or updated_order is None:
            self._schedule_fast_sync()
            return

        target_row = row
        if target_row < 0 or target_row >= len(self.model.orders) or getattr(self.model.orders[target_row], "id", None) != order_id:
            target_row = next(
                (
                    idx
                    for idx, item in enumerate(self.model.orders)
                    if item and getattr(item, "id", None) == order_id
                ),
                -1,
            )
        if target_row < 0:
            self._schedule_fast_sync()
            return

        local_order = copy(updated_order)
        local_order.id = order_id
        local_order.admission_id = self.admission_id
        self.model.orders[target_row] = local_order
        self._mark_local_order_dirty(order_id)
        if hasattr(self.model, "_recompute_draft_flag"):
            self.model._recompute_draft_flag(emit_order_column=True)
        self._cached_has_drafts = bool(getattr(self.model, "has_any_draft", False))
        self._cached_has_orders = any(
            item and item.status != OrderStatus.DELETED
            for item in self.model.orders
        )
        self._cached_has_administrations = self._model_has_administrations()
        self._last_applied_snapshot_signature = None
        idx_left = self.model.index(target_row, 0)
        idx_right = self.model.index(target_row, max(0, self.model.columnCount() - 1))
        self.model.dataChanged.emit(idx_left, idx_right, [Qt.UserRole])
        self.check_drafts()
        self.localBalanceChanged.emit()

    def on_prescription_input(self, text):
        if self._is_read_only(): return
        from rem_card.ui.doctor_view.components.order_input_handler import OrderInputHandler
        from rem_card.services.prescription_engine import PrescriptionCatalogUnavailable, engine

        target_admission_id = self.admission_id
        target_shift_date = self.shift_date
        input_widget = getattr(self, "input_widget", None)
        revision = getattr(input_widget, "active_submission_revision", None)
        try:
            new_order = OrderInputHandler.parse_input_to_dto(text, self.admission_id)
        except PrescriptionCatalogUnavailable:
            # The input widget keeps the typed draft visible while the managed
            # startup cache is pending.  Do not manufacture a manual order
            # from an empty catalog.
            restore = getattr(input_widget, "restore_input", None)
            if callable(restore):
                restore(text)
            return
        if revision is not None and revision != engine.managed_catalog_revision():
            input_widget.restore_input(text)
            self._show_warning("Справочник изменился. Проверьте назначение перед добавлением.")
            return
        new_order.id = self._allocate_local_order_id()
        new_order.is_committed = 0
        now = datetime.now()
        start, end = self.service.get_day_period(self.shift_date)
        new_order.created_at = now if start <= now < end else start

        if self._is_current_context(target_admission_id, target_shift_date):
            self._insert_local_order_after_add(new_order)

    def has_cvp_order(self) -> bool:
        from rem_card.services.order_service import CVP_QUICK_ORDER_KEY, OrderService

        model_has_cvp = self.model is not None and any(
            str(getattr(order, "drug_key", "") or "") == CVP_QUICK_ORDER_KEY
            or OrderService._is_cvp_order_text(getattr(order, "latin", ""))
            or OrderService._is_cvp_order_text(getattr(order, "_order_text", ""))
            for order in self.model.orders
            if order is not None
        )
        if model_has_cvp:
            return True
        if self._draft_baseline_snapshot is not None:
            return False
        checker = getattr(self.service, "has_cvp_order", None)
        if not callable(checker) or not self.admission_id or not self.shift_date:
            return False
        try:
            return bool(checker(self.admission_id, self.shift_date))
        except Exception as exc:
            logger.warning("CVP order fallback probe failed: %s", exc)
            return False

    def add_cvp_order_if_missing(self):
        if self._is_read_only() or not self.service or not self.admission_id or not self.shift_date:
            return None, False
        from rem_card.services.order_service import CVP_QUICK_ORDER_KEY, CVP_QUICK_ORDER_TEXT, OrderService

        self._ensure_model_initialized()
        if self.model is not None:
            existing = next(
                (
                    order
                    for order in self.model.orders
                    if order is not None
                    and (
                        str(getattr(order, "drug_key", "") or "") == CVP_QUICK_ORDER_KEY
                        or OrderService._is_cvp_order_text(getattr(order, "latin", ""))
                        or OrderService._is_cvp_order_text(getattr(order, "_order_text", ""))
                    )
                ),
                None,
            )
            if existing is not None:
                return existing, False
        if self._draft_baseline_snapshot is None and self.has_cvp_order():
            return None, False

        now = datetime.now()
        start, end = self.service.get_day_period(self.shift_date)
        created_at = now if start <= now < end else start
        order = OrderDTO(
            id=self._allocate_local_order_id(),
            admission_id=int(self.admission_id),
            drug_key=CVP_QUICK_ORDER_KEY,
            latin=CVP_QUICK_ORDER_TEXT,
            type=OrderType.MEDICATION,
            status=OrderStatus.ACTIVE,
            dose_value=0.0,
            dose_unit="",
            frequency=1,
            duration_min=0,
            is_committed=0,
            created_at=created_at,
            last_modified_by="doctor",
        )
        self._insert_local_order_after_add(order)
        return order, True

    def _build_order_edit_dialog(self, order: OrderDTO):
        from rem_card.ui.doctor_view.administration_dialog import (
            DrugCharacteristicsDialog,
            ManualEntryDialog,
            MultiCompCharacteristicsDialog,
        )
        from rem_card.services.prescription_engine import engine

        if not engine.ensure_catalog_ready(force_check=True):
            self._show_warning("Справочники назначений ещё загружаются. Повторите попытку через несколько секунд.")
            return None
        drug_key = str(getattr(order, "drug_key", "") or "").strip()
        drug_data = engine.drugs.get(drug_key, {}) if drug_key else {}
        if drug_data.get("is_multicomp"):
            dialog = MultiCompCharacteristicsDialog(drug_key, parent=self, initial_order=order)
            dialog.title_bar.title_label.setText("Редактирование назначения")
            return dialog
        if drug_data and drug_key.lower() not in ("ruchnoivvod", "ruki"):
            return DrugCharacteristicsDialog(
                drug_key,
                initial_dose=getattr(order, "dose_value", None),
                parent=self,
                initial_order=order,
            )

        dialog = ManualEntryDialog(self, title="Редактирование назначения", initial_order=order)
        if drug_key:
            dialog.drug_key = drug_key
        return dialog

    def _open_order_edit_dialog(self, index):
        if self._is_read_only() or not index.isValid() or index.column() != 0 or not self.model:
            return
        row = index.row()
        if row < 0 or row >= len(self.model.orders):
            return
        order = self.model.orders[row]
        if not order or getattr(order, "_pending_delete", False):
            return
        order_id = getattr(order, "id", None)
        if order_id is None:
            self._show_warning("Назначение еще не сохранено. Обновите список и повторите редактирование.")
            return
        if int(order_id) > 0 and self._order_has_committed_execution(order_id):
            self._show_warning(
                "Назначение уже имеет выполненные введения. Чтобы не изменить медицинский факт, "
                "создайте новое назначение и скорректируйте только будущие ячейки."
            )
            return

        from rem_card.ui.doctor_view.components.order_input_handler import OrderInputHandler
        from rem_card.services.prescription_engine import PrescriptionCatalogUnavailable, engine

        revision = engine.managed_catalog_revision()
        dialog = self._build_order_edit_dialog(order)
        if dialog is None or not dialog.exec():
            return

        try:
            edited_order = OrderInputHandler.parse_input_to_dto(dialog.result_text, self.admission_id)
        except PrescriptionCatalogUnavailable:
            self._show_warning("Справочники назначений ещё загружаются. Изменение не применено.")
            return
        if revision is not None and revision != engine.managed_catalog_revision():
            self._show_warning("Справочник изменился. Откройте редактирование повторно.")
            return
        edited_order.id = int(order_id)
        edited_order.is_committed = 0
        edited_order.status = OrderStatus.ACTIVE
        edited_order.sort_order = getattr(order, "sort_order", 0) or 0
        edited_order.draft_sort_order = getattr(order, "draft_sort_order", None)
        edited_order.created_at = getattr(order, "created_at", None) or datetime.now()
        edited_order.revision = int(getattr(order, "revision", 0) or 0)
        edited_order.last_modified_by = "doctor"
        self._replace_local_order_after_edit(row, int(order_id), edited_order)
