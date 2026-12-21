from __future__ import annotations

import os
import time
from copy import deepcopy
from datetime import datetime, timedelta
from types import MappingProxyType, SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded
from rem_card.data.dto.remcard_dto import AdministrationDTO, OrderDTO, OrderStatus, OrderType
from rem_card.services.clinical_write import ClinicalJournalBusy, ClinicalOrderDependencyPending
from rem_card.services.order_service import OrderConflictError, OrderService
from rem_card.services.read_coordinator import OrdersContext
from rem_card.ui.doctor_view.components.order_template_builder import build_orders_from_template
from rem_card.ui.doctor_view.components.control_panel import ControlPanel
from rem_card.ui.doctor_view.orders_widget import OrdersWidget
from rem_card.ui.shared.components.vital_settings_dialog import VitalSettingsDialog
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.orders_model import OrdersModel


class FakeOrdersService:
    def __init__(self):
        self.cell_write_calls = 0
        self.commit_calls = 0
        self.commit_payloads = []
        self.write_descriptions = []
        self.commit_result = None
        self.vital_settings = {"ad": 1, "pulse": 1, "temp": 1, "spo2": 1, "rr": 0, "cvp": 0}

    @staticmethod
    def get_day_period(value):
        start = value.replace(hour=8, minute=0, second=0, microsecond=0)
        if value.hour < 8:
            start -= timedelta(days=1)
        return start, start + timedelta(days=1)

    def forbidden_cell_write(self, *_args, **_kwargs):
        self.cell_write_calls += 1
        raise AssertionError("cell draft reached persistence")

    def commit_local_order_draft(self, *_args, **_kwargs):
        self.commit_calls += 1
        self.commit_payloads.append(_kwargs)
        return self.commit_result

    def get_vital_settings_cached(self, *_args, **_kwargs):
        return dict(self.vital_settings)

    def save_vital_settings(self, _admission_id, _date, settings):
        self.vital_settings.update({key: value for key, value in settings.items() if not key.startswith("__")})

    def enqueue_write(self, *, description, operation, on_success=None, on_error=None, **_kwargs):
        self.write_descriptions.append(description)
        try:
            result = operation()
        except Exception as exc:
            if on_error:
                on_error(exc)
            return
        if on_success:
            on_success(result)


def _make_widget():
    app = QApplication.instance() or QApplication([])
    del app
    shift = datetime(2026, 7, 13, 8, 0)
    service = FakeOrdersService()
    widget = OrdersWidget(service=service, admission_id=1, shift_date=shift, defer_ui=True)
    widget.model = OrdersModel(service, 1, shift)
    order = OrderDTO(
        id=1,
        admission_id=1,
        drug_key="nacl",
        latin="NaCl",
        type=OrderType.MEDICATION,
        status=OrderStatus.ACTIVE,
        dose_value=500,
        dose_unit="ml",
        duration_min=0,
        is_committed=1,
        revision=4,
        created_at=shift,
    )
    snapshot = {
        "admission_id": 1,
        "shift_date": shift,
        "only_committed": True,
        "orders": [order],
        "admin_rows": [],
        "has_any_draft": False,
        "has_any_orders": True,
        "has_any_administrations": False,
    }
    widget.model.apply_snapshot(snapshot)
    widget._capture_local_draft_baseline(snapshot)
    return widget, service


def _make_mark_widget():
    widget, service = _make_widget()
    queued, written, refreshes, warnings = [], [], [], []
    service.enqueue_write = lambda **request: queued.append(request)
    service.set_doctor_order_mark = lambda *args, **kwargs: written.append((args, kwargs))
    service.cancel_doctor_order_mark = lambda *args, **kwargs: written.append((args, kwargs))
    widget.request_refresh = lambda **kwargs: refreshes.append(kwargs)
    widget._show_warning = warnings.append
    widget._schedule_fast_sync = lambda: None
    widget._schedule_state_sync = lambda: None
    slot = widget.model.time_slots[0]
    key = (1, slot.isoformat())
    widget.model.admin_map[key] = AdministrationDTO(
        id=101, order_id=1, planned_time=slot, cell_role="single", status="planned",
        version=2, is_committed=1,
    )
    return widget, service, key, queued, written, refreshes, warnings


def test_doctor_mark_coalesces_pending_clicks_and_commits_displayed_revision():
    widget, _service, key, queued, written, _refreshes, _warnings = _make_mark_widget()
    try:
        index = widget.model.index(0, 1)
        widget._handle_doctor_order_mark(index)
        for _ in range(7):
            widget._handle_doctor_order_mark(index)
        assert len(queued) == 1
        assert widget._pending_admin_write_count == 1
        request = queued.pop()
        request["operation"]()
        request["on_success"](None)
        assert written[0][0] == (101, "nurse_executed")
        assert written[0][1]["expected_version"] == 2
        assert isinstance(written[0][1]["marked_at"], datetime)
        assert widget.model.admin_map[key].version == 3
        assert not hasattr(widget.model.admin_map[key], "_pending_mark")
        assert widget._pending_admin_write_count == 0
    finally:
        widget.shutdown()


def test_doctor_mark_conflict_requires_fresh_display_before_another_write(monkeypatch):
    from rem_card.services.concurrency import OrderMarkConflictError
    widget, _service, key, queued, written, refreshes, warnings = _make_mark_widget()
    def choose_refresh(parent, title, message, actions):
        warnings.append(message)
        assert [caption for caption, _ in actions] == ["Обновить"]
        return CustomMessageBox.Ok

    monkeypatch.setattr(CustomMessageBox, "warning_with_actions", choose_refresh)
    try:
        index = widget.model.index(0, 1)
        widget._handle_doctor_order_mark(index)
        request = queued.pop()
        request["on_error"](OrderMarkConflictError(
            "Обновите карточку.", reason="displayed_version_changed", current_version=5,
        ))
        assert warnings and refreshes
        assert widget.model.admin_map[key].comment == ""
        assert not widget._balance_mark_overrides
        for version in (2, 3, 4):
            widget.model.admin_map[key].version = version
            widget._handle_doctor_order_mark(index)
        assert not queued and not written
        widget.model.admin_map[key].version = 5
        widget._handle_doctor_order_mark(index)
        assert len(queued) == 1
        queued[0]["operation"]()
        assert written[0][0] == (101, "nurse_executed")
        assert written[0][1]["expected_version"] == 5
        queued[0]["on_success"](None)
    finally:
        widget.shutdown()


def test_doctor_mark_queue_rejection_restores_pending_state():
    widget, service, key, queued, _written, _refreshes, warnings = _make_mark_widget()
    try:
        def reject(**_request):
            raise RuntimeError("Queue is closed")
        service.enqueue_write = reject
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        assert not queued and warnings
        assert not widget._pending_doctor_mark_writes
        assert widget._pending_admin_write_count == 0
        assert widget.model.admin_map[key].comment == ""
        assert not hasattr(widget.model.admin_map[key], "_pending_mark")
    finally:
        widget.shutdown()


def test_old_mark_callback_cannot_restore_reentered_card():
    from rem_card.services.concurrency import OrderMarkConflictError
    widget, _service, key, queued, _written, refreshes, _warnings = _make_mark_widget()
    try:
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        request = queued.pop()
        widget._reset_cached_state()
        widget.model.admin_map[key].comment = "new visit"
        request["on_error"](OrderMarkConflictError(
            "Обновите карточку.", reason="displayed_version_changed", current_version=5,
        ))
        assert widget.model.admin_map[key].comment == "new visit"
        assert not widget._doctor_mark_required_versions
        assert not refreshes
    finally:
        widget.shutdown()


def _committed_snapshot_for_current_mark(widget, *, change_id=5):
    order = deepcopy(widget.model.orders[0])
    order.is_committed = 1
    admin = next(iter(widget.model.admin_map.values()))
    return {
        "admission_id": widget.admission_id,
        "shift_date": widget.shift_date,
        "only_committed": True,
        "orders": [order],
        "admin_rows": [
            {
                "id": 101,
                "order_id": order.id,
                "chain_id": admin.chain_id,
                "big_chain_id": admin.big_chain_id,
                "cell_role": admin.cell_role,
                "planned_time": admin.planned_time.isoformat(),
                "actual_time": None,
                "performer_id": None,
                "status": admin.status,
                "version": 1,
                "is_committed": 1,
                "comment": admin.comment,
                "volume_ml": admin.volume_ml,
                "updated_at": "2026-07-13T08:01:00",
                "last_modified_by": None,
            }
        ],
        "has_any_draft": False,
        "has_any_orders": True,
        "has_any_administrations": True,
        "change_id": change_id,
        "version": change_id,
        "source": "post_finalize",
        "load_trace_id": "test-write-result",
    }


def _authoritative_mark(widget, admin, mark):
    snapshot = _committed_snapshot_for_current_mark(widget)
    before = snapshot["admin_rows"][0]
    before.update(
        id=admin.id, version=admin.version, comment=admin.comment,
        actual_time=admin.actual_time.isoformat() if admin.actual_time else None,
        performer_id=admin.performer_id,
    )
    after = dict(before, version=admin.version + 1, comment=mark,
                 actual_time="2026-07-13T08:01:02.345678" if mark else None,
                 performer_id=77 if mark else None)
    return {"before": before, "after": after}


def _capture_mark_baseline(widget):
    snapshot = _committed_snapshot_for_current_mark(widget)
    admin = next(iter(widget.model.admin_map.values()))
    snapshot["admin_rows"][0].update(
        version=admin.version, comment=admin.comment,
        actual_time=admin.actual_time.isoformat() if admin.actual_time else None,
        performer_id=admin.performer_id,
    )
    widget._capture_local_draft_baseline(snapshot)
    return snapshot


@pytest.mark.parametrize("existing_draft", [False, True])
def test_own_mark_clear_rebases_exact_token_before_snapshot_and_preserves_order_draft(existing_draft):
    widget, service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        _capture_mark_baseline(widget)
        if existing_draft:
            widget.model.orders[0].dose_value = 750
            widget._mark_local_order_dirty(1)
        for mark in ("nurse_executed", "nurse_not_executed", ""):
            before = deepcopy(widget.model.admin_map[key])
            acknowledgement = _authoritative_mark(widget, before, mark)
            widget._handle_doctor_order_mark(widget.model.index(0, 1))
            request = queued.pop()
            request["operation"]()
            request["on_success"](acknowledgement)
            expected = widget.model._row_to_admin_dto(acknowledgement["after"])
            assert OrderService._draft_admin_token(widget.model.admin_map[key]) == OrderService._draft_admin_token(expected)
            assert OrderService._draft_admin_token(widget._draft_baseline_admin_map[key]) == OrderService._draft_admin_token(expected)
        assert widget.model.orders[0].dose_value == (750 if existing_draft else 500)
        assert widget._local_draft_dirty_order_ids == ({1} if existing_draft else set())
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        assert len(queued) == 1
        queued[0]["operation"]()
        payload = service.commit_payloads[-1]
        assert payload["admin_map"][key].status == "deleted"
        assert payload["baseline_admin_map"][key].version == 5
        assert payload["baseline_admin_map"][key].actual_time is None
        assert payload["baseline_admin_map"][key].performer_id is None
    finally:
        widget.shutdown()


def test_own_clear_ack_keeps_cell_edit_made_while_mark_was_pending():
    widget, service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        widget.model.admin_map[key].comment = "nurse_not_executed"
        _capture_mark_baseline(widget)
        before = deepcopy(widget.model.admin_map[key])
        acknowledgement = _authoritative_mark(widget, before, "")
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        request = queued.pop()
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        assert widget.model.admin_map[key].status == "deleted"
        request["on_success"](acknowledgement)
        assert widget.model.admin_map[key].status == "deleted"
        assert widget._local_draft_dirty_admin_keys == {key}
        assert widget._draft_baseline_admin_map[key].status == "planned"
        assert widget._draft_baseline_admin_map[key].version == 3
        assert widget._restore_local_draft_baseline()
        assert widget.model.admin_map[key].status == "planned"
        assert widget.model.admin_map[key].version == 3
        assert widget.model.admin_map[key].comment == ""
    finally:
        widget.shutdown()


def test_finalize_waits_for_pending_own_mark_instead_of_capturing_old_baseline():
    widget, _service, _key, queued, _written, _refreshes, warnings = _make_mark_widget()
    try:
        _capture_mark_baseline(widget)
        widget._mark_local_order_dirty(1)
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        widget.finalize_card()
        assert len(queued) == 1
        assert warnings == ["Дождитесь подтверждения отметок перед сохранением назначений."]
        assert not widget._local_draft_save_pending
    finally:
        widget.shutdown()


def test_own_ack_cannot_rebase_a_baseline_with_unseen_external_changes():
    widget, _service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        _capture_mark_baseline(widget)
        original = deepcopy(widget._draft_baseline_admin_map[key])
        widget._mark_local_order_dirty(1)
        widget.model.admin_map[key].version += 1
        widget.model.admin_map[key].performer_id = 88
        before = deepcopy(widget.model.admin_map[key])
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        queued[0]["on_success"](_authoritative_mark(widget, before, "nurse_executed"))
        assert widget._draft_baseline_admin_map[key] == original
        assert widget._local_draft_dirty_order_ids == {1}
    finally:
        widget.shutdown()


def test_admin_only_snapshot_advances_baseline_and_stale_snapshot_cannot_undo_own_ack():
    widget, _service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        before_snapshot = _capture_mark_baseline(widget)
        before = deepcopy(widget.model.admin_map[key])
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        acknowledgement = _authoritative_mark(widget, before, "nurse_executed")
        queued[0]["on_success"](acknowledgement)
        widget._queue_forced_reload_after_stale_snapshot = lambda **_kwargs: None
        assert not widget._apply_snapshot_data(
            snapshot=before_snapshot, admission_id=1, shift_date=widget.shift_date,
        )
        assert widget._draft_baseline_admin_map[key].version == 3
        fresh = deepcopy(before_snapshot)
        fresh["admin_rows"] = [dict(acknowledgement["after"], version=4, comment="nurse_not_executed", performer_id=99)]
        assert widget._apply_snapshot_data(snapshot=fresh, admission_id=1, shift_date=widget.shift_date)
        assert widget._draft_baseline_admin_map[key].version == 4
        assert widget._draft_baseline_admin_map[key].performer_id == 99
    finally:
        widget.shutdown()


def test_snapshot_during_existing_draft_cannot_silently_rebase_foreign_version():
    widget, _service, key, _queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        snapshot = _capture_mark_baseline(widget)
        widget.model.orders[0].dose_value = 750
        widget._mark_local_order_dirty(1)
        snapshot["admin_rows"][0].update(version=9, comment="nurse_executed", performer_id=99)
        widget._queue_forced_reload_after_stale_snapshot = lambda **_kwargs: None
        widget._apply_snapshot_data(snapshot=snapshot, admission_id=1, shift_date=widget.shift_date)
        assert widget._draft_baseline_admin_map[key].version == 2
        assert widget.model.orders[0].dose_value == 750
    finally:
        widget.shutdown()


def test_ack_cursor_rejects_missing_old_row_without_advancing_poll_cursor():
    widget, _service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        snapshot = _capture_mark_baseline(widget)
        before = deepcopy(widget.model.admin_map[key])
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        acknowledgement = _authoritative_mark(widget, before, "nurse_executed")
        acknowledgement["after"].update(admission_id=1, _change_id=11)
        queued[0]["on_success"](acknowledgement)
        assert widget._last_polled_change_id == 0
        snapshot.update(admin_rows=[], change_id=10)
        reloads = []
        widget._queue_forced_reload_after_stale_snapshot = lambda **kwargs: reloads.append(kwargs)
        assert not widget._apply_snapshot_data(snapshot=snapshot, admission_id=1, shift_date=widget.shift_date)
        assert key in widget.model.admin_map
        assert widget._draft_baseline_admin_map[key].version == 3
        assert reloads == [{"reason": "snapshot_before_doctor_mark"}]
    finally:
        widget.shutdown()


def test_later_delete_snapshot_passes_ack_cursor_and_context_reset_clears_fence():
    widget, _service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        snapshot = _capture_mark_baseline(widget)
        before = deepcopy(widget.model.admin_map[key])
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        acknowledgement = _authoritative_mark(widget, before, "nurse_executed")
        acknowledgement["after"].update(admission_id=1, _change_id=11)
        queued[0]["on_success"](acknowledgement)
        snapshot.update(admin_rows=[], change_id=12, version=12, has_any_administrations=False)
        widget._queue_forced_reload_after_stale_snapshot = lambda **_kwargs: pytest.fail("later delete rejected")
        assert widget._apply_snapshot_data(snapshot=snapshot, admission_id=1, shift_date=widget.shift_date)
        assert widget.model.admin_map == widget._draft_baseline_admin_map == {}
        widget._reset_cached_state()
        assert widget._committed_doctor_mark_rows == {}
        assert widget._committed_doctor_mark_change_id == 0
    finally:
        widget.shutdown()


@pytest.mark.parametrize("invalid_result", [None, {"before": {}, "after": {}}])
def test_unconfirmed_mark_does_not_promote_synthetic_baseline(invalid_result):
    widget, _service, key, queued, _written, _refreshes, _warnings = _make_mark_widget()
    try:
        snapshot = _capture_mark_baseline(widget)
        before = deepcopy(widget.model.admin_map[key])
        widget._handle_doctor_order_mark(widget.model.index(0, 1))
        queued[0]["on_success"](invalid_result)
        assert widget._draft_baseline_admin_map[key] == before
        assert not getattr(widget, "_committed_doctor_mark_rows", {})
        authoritative = _authoritative_mark(widget, before, "nurse_executed")
        snapshot.update(admin_rows=[authoritative["after"]], change_id=20, version=20)
        assert widget._apply_snapshot_data(snapshot=snapshot, admission_id=1, shift_date=widget.shift_date)
        assert widget._draft_baseline_admin_map[key].performer_id == 77
        assert widget._draft_baseline_admin_map[key].actual_time == datetime(2026, 7, 13, 8, 1, 2, 345678)
    finally:
        widget.shutdown()


def test_cell_click_is_local_and_toggle_back_collapses_to_noop():
    widget, service = _make_widget()
    try:
        widget._enqueue_write = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("draft click enqueued a write")
        )
        index = widget.model.index(0, 1)
        widget._handle_cell_action(index, "orders_left_click", service.forbidden_cell_write)

        assert service.cell_write_calls == 0
        assert len(widget.model.admin_map) == 1
        assert len(widget._local_draft_dirty_admin_keys) == 1
        assert widget.has_drafts()

        widget._recent_admin_cell_clicks.clear()
        widget._handle_cell_action(index, "orders_left_click", service.forbidden_cell_write)

        assert service.cell_write_calls == 0
        assert widget.model.admin_map == {}
        assert widget._local_draft_dirty_admin_keys == set()
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


def test_discard_restores_baseline_without_queue_or_database():
    widget, service = _make_widget()
    try:
        queued = []
        widget._enqueue_write = lambda *args, **kwargs: queued.append((args, kwargs))
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        assert widget.has_drafts()

        widget.clear_drafts()

        assert queued == []
        assert widget.model.admin_map == {}
        assert len(widget.model.orders) == 1
        assert widget.model.orders[0].is_committed == 1
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


def test_save_submits_exactly_one_write_task():
    widget, service = _make_widget()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        queued = []

        def capture(description, operation, **kwargs):
            queued.append((description, operation, kwargs))

        widget._enqueue_write = capture
        widget.finalize_card()

        assert len(queued) == 1
        assert queued[0][0] == "orders_finalize:1"
        queued[0][1]()
        assert service.commit_calls == 1
    finally:
        widget.shutdown()


def _draft_ack(widget, order, rows=(), *, id_map=None, written=(), change_id=18):
    return {
        "order_id_map": id_map or {order.id: order.id},
        "committed_change_id": change_id,
        "draft_projection": {
            "admission_id": widget.admission_id,
            "shift_date": widget.shift_date,
            "only_committed": True,
            "orders": [order],
            "admin_rows": list(rows),
            "written_admin_keys": list(written),
        },
    }


def _planned_admin_row(order_id, key, *, row_id=51, comment=""):
    return {
        "id": row_id, "order_id": order_id, "planned_time": key[1],
        "status": "planned", "cell_role": "single", "is_committed": 1,
        "version": 1, "comment": comment,
    }


def test_clear_pending_new_order_survives_ack_and_can_be_undone():
    widget, service = _make_widget()
    requests = []
    service.enqueue_write = lambda **request: requests.append(request)
    try:
        original = deepcopy(widget.model.orders[0])
        widget._insert_local_orders_batch([original], replace_existing=True)
        submitted = deepcopy(widget.model.orders[0])
        widget.finalize_card()
        widget._clear_local_orders()
        assert widget.model.orders == []
        assert widget.has_drafts()
        assert widget._should_preserve_local_cell_draft({})
        local_id = submitted.id
        submitted.id, submitted.is_committed, submitted.revision = 42, 1, 0
        requests[0]["on_success"](_draft_ack(widget, submitted, id_map={local_id: 42, original.id: original.id}))
        assert widget.model.orders == []
        assert widget._build_local_draft_payload()["deleted_order_ids"] == (42,)
        assert widget.has_drafts()

        widget.clear_drafts()

        assert [order.id for order in widget.model.orders] == [42]
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


def test_followup_save_freezes_click_and_rebases_new_order_and_cell_versions():
    widget, service = _make_widget()
    control = ControlPanel()
    widget.draftStatusChanged.connect(control.set_save_active)
    widget.draftSavePendingChanged.connect(control.set_save_pending)
    widget.draftFollowupAvailableChanged.connect(control.set_save_followup_available)
    control.btn_save.clicked.connect(widget.finalize_card)
    requests = []
    service.enqueue_write = lambda **request: requests.append(request)
    try:
        widget._insert_local_orders_batch([widget.model.orders[0]], replace_existing=True)
        saved = deepcopy(widget.model.orders[0])
        local_id, real_id = saved.id, 42
        keys = [(real_id, slot.isoformat()) for slot in widget.model.time_slots[:3]]

        def plan(column):
            widget._handle_cell_action(widget.model.index(0, column), "orders_left_click", service.forbidden_cell_write)

        plan(1)
        control.btn_save.click()
        assert not control.btn_save.isEnabled()
        widget._clear_local_times()
        plan(2)
        assert control.btn_save.isEnabled()
        control.btn_save.click()
        assert len(requests) == 1
        assert not control.btn_save.isEnabled()
        plan(3)

        saved.id, saved.is_committed = real_id, 1
        requests[0]["on_success"](_draft_ack(
            widget, saved, [_planned_admin_row(real_id, keys[0])],
            id_map={local_id: real_id, 1: 1}, written=keys[:1],
        ))
        assert len(requests) == 2
        assert set(widget.model.admin_map) == set(keys[1:])
        write = requests[1]["operation"].kwargs
        assert set(write["dirty_admin_keys"]) == set(keys[:2])
        assert set(write["admin_map"]) == {keys[1]}
        assert write["baseline_admin_map"][keys[0]].id == 51
        assert write["orders"][0].id == real_id
        assert write["expected_active_order_ids"] == (real_id,)

        requests[1]["on_success"](_draft_ack(
            widget, saved, [_planned_admin_row(real_id, keys[1], row_id=52)],
            written=keys[:2], change_id=19,
        ))
        assert set(widget.model.admin_map) == set(keys[1:])
        assert set(widget._local_draft_dirty_admin_keys) == {keys[2]}
        assert widget.has_drafts() and control.btn_save.isEnabled()
    finally:
        widget.shutdown()
        control.close()


def test_followup_does_not_accept_peer_cell_version_from_first_projection():
    widget, service = _make_widget()
    requests = []
    service.enqueue_write = lambda **request: requests.append(request)
    try:
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        widget._handle_cell_action(widget.model.index(0, 2), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        first, second = [(1, slot.isoformat()) for slot in widget.model.time_slots[:2]]
        requests[0]["on_success"](_draft_ack(
            widget, deepcopy(widget.model.orders[0]),
            [_planned_admin_row(1, first), _planned_admin_row(1, second, row_id=52, comment="nurse_executed")],
            written=(first,),
        ))
        write = requests[1]["operation"].kwargs
        assert write["dirty_admin_keys"] == (second,)
        assert second not in write["baseline_admin_map"]
    finally:
        widget.shutdown()


def test_followup_preserves_explicit_cell_cancellation():
    widget, service = _make_widget()
    requests = []
    service.enqueue_write = lambda **request: requests.append(request)
    try:
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        key = (1, widget.model.time_slots[0].isoformat())
        widget._recent_admin_cell_clicks.clear()
        widget._handle_cell_action(widget.model.index(0, 1), "orders_middle_click", service.forbidden_cell_write)
        widget.finalize_card()

        requests[0]["on_success"](_draft_ack(
            widget, deepcopy(widget.model.orders[0]), [_planned_admin_row(1, key)], written=(key,),
        ))

        assert widget.model.admin_map[key].status == "cancelled"
        assert requests[1]["operation"].kwargs["admin_map"][key].status == "cancelled"
    finally:
        widget.shutdown()


def test_followup_rejected_by_local_journal_leaves_draft_and_does_not_wait_on_exit():
    widget, service = _make_widget()
    requests, warnings = [], []
    service.data_service = SimpleNamespace(_clinical_writes=object())

    def enqueue(**request):
        requests.append(request)
        return request["operation"].method != "commit_local_order_followup"

    service.enqueue_write = enqueue
    widget._show_warning = warnings.append
    try:
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        widget._clear_local_times()
        widget._handle_cell_action(widget.model.index(0, 2), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()

        assert len(requests) == 2 and len(warnings) == 1
        assert not widget.has_unjournaled_followup()
        assert not widget.has_queued_draft_save()
        assert widget.has_drafts() and widget.is_draft_save_pending()
        assert set(widget.model.admin_map) == {(1, widget.model.time_slots[1].isoformat())}
    finally:
        widget.shutdown()


def test_failed_first_save_keeps_later_draft_and_stops_followup(monkeypatch):
    widget, service = _make_widget()
    requests, failures = [], []
    service.enqueue_write = lambda **request: requests.append(request)
    monkeypatch.setattr(
        "rem_card.ui.doctor_view.order_features.draft_management.show_clinical_write_failure",
        lambda *_args, **kwargs: failures.append(kwargs),
    )
    try:
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        widget._clear_local_times()
        widget._handle_cell_action(widget.model.index(0, 2), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        assert widget.has_queued_draft_save()

        requests[0]["on_error"](RuntimeError("test write failure"))

        assert len(requests) == 1
        assert not widget.has_queued_draft_save()
        assert not widget.is_draft_save_pending()
        assert widget.has_drafts()
        assert set(widget.model.admin_map) == {(1, widget.model.time_slots[1].isoformat())}
        assert len(failures) == 1
    finally:
        widget.shutdown()


def _queue_two_draft_saves(widget, service, *, owner=None):
    requests = []
    service.data_service = SimpleNamespace(_clinical_writes=object())

    def enqueue(**request):
        requests.append(request)
        if owner is not None:
            request["operation"]._owner = owner
        return True

    service.enqueue_write = enqueue
    for column in (1, 2):
        widget._handle_cell_action(widget.model.index(0, column), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
    assert len(requests) == 2 and widget.has_queued_draft_save()
    return requests


@pytest.mark.parametrize("child_failure_timing", ["buffered", "late"])
def test_retry_first_save_resumes_journaled_followup_with_same_id(monkeypatch, child_failure_timing):
    widget, service = _make_widget()
    requests = _queue_two_draft_saves(widget, service, owner=object())
    failures = []
    monkeypatch.setattr(
        "rem_card.ui.doctor_view.order_features.draft_management.show_clinical_write_failure",
        lambda *_args, **kwargs: failures.append(kwargs),
    )
    try:
        first, second = [(1, slot.isoformat()) for slot in widget.model.time_slots[:2]]
        first_write, second_write = [request["operation"] for request in requests]
        child_error = ClinicalOrderDependencyPending("parent not committed")
        if child_failure_timing == "buffered":
            requests[1]["on_error"](child_error)
        requests[0]["on_error"](QueuedWriteDeadlineExceeded("test contention"))

        assert len(failures) == 1
        failures[0]["retry"]()
        assert requests[2]["operation"] is first_write
        requests[2]["on_success"](_draft_ack(
            widget, deepcopy(widget.model.orders[0]), [_planned_admin_row(1, first)], written=(first,),
        ))
        if child_failure_timing == "late":
            requests[1]["on_error"](child_error)

        assert len(requests) == 4 and len(failures) == 1
        assert requests[3]["operation"] is second_write
        assert widget.is_draft_save_pending()
        requests[3]["on_success"](_draft_ack(
            widget, deepcopy(widget.model.orders[0]),
            [_planned_admin_row(1, first), _planned_admin_row(1, second, row_id=52)],
            written=(second,), change_id=19,
        ))
        assert not widget.is_draft_save_pending()
    finally:
        widget.shutdown()


@pytest.mark.parametrize("discard", [True, False])
def test_failed_parent_dialog_distinguishes_cancel_from_dismissal(monkeypatch, discard):
    widget, service = _make_widget()
    removed = []

    def remove(operation_id):
        removed.append(operation_id)
        return True

    requests = _queue_two_draft_saves(widget, service, owner=SimpleNamespace(discard=remove))

    monkeypatch.setattr(
        CustomMessageBox, "warning_with_actions", lambda *_args: CustomMessageBox.Cancel if discard else 0,
    )
    try:
        requests[0]["on_error"](QueuedWriteDeadlineExceeded("test contention"))
        requests[1]["on_error"](ClinicalOrderDependencyPending("parent not committed"))
        deadline = time.monotonic() + 3
        while discard and len(removed) < 2 and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)
        assert removed == ([request["operation"].operation_id for request in requests] if discard else [])
        assert widget.has_drafts() and not widget.is_draft_save_pending()
    finally:
        widget.shutdown()


def test_deferred_followup_admission_failure_keeps_draft_for_same_id_retry(monkeypatch):
    widget, service = _make_widget()
    requests = _queue_two_draft_saves(widget, service)
    failures = []
    monkeypatch.setattr(
        "rem_card.ui.doctor_view.order_features.draft_management.show_clinical_write_failure",
        lambda *_args, **kwargs: failures.append(kwargs),
    )
    try:
        first, second = [(1, slot.isoformat()) for slot in widget.model.time_slots[:2]]
        child = requests[1]["operation"]
        requests[1]["on_error"](ClinicalJournalBusy("test local journal contention"))
        assert not failures
        requests[0]["on_success"](_draft_ack(
            widget, deepcopy(widget.model.orders[0]), [_planned_admin_row(1, first)], written=(first,),
        ))

        assert len(failures) == 1
        assert "не принято в локальный журнал" in failures[0]["message"]
        assert set(widget._local_draft_dirty_admin_keys) == {second}
        assert not widget.is_draft_save_pending()
        failures[0]["retry"]()
        assert len(requests) == 3 and requests[-1]["operation"] is child
    finally:
        widget.shutdown()


@pytest.mark.parametrize("orientation", [Qt.Horizontal, Qt.Vertical])
def test_save_button_keeps_geometry_and_waits_for_current_projection(orientation):
    widget, service = _make_widget()
    control = ControlPanel(orientation=orientation)
    control.resize(control.sizeHint())
    control.layout.activate()
    widget.draftStatusChanged.connect(control.set_save_active)
    widget.draftSavePendingChanged.connect(control.set_save_pending)
    control.btn_save.clicked.connect(widget.finalize_card)
    requests = []
    refresh = []
    service.enqueue_write = lambda **request: requests.append(request)
    widget.request_refresh = lambda **kwargs: refresh.append(kwargs)
    service.commit_local_order_draft_for_refresh = lambda *_a, **_k: {
        "order_id_map": {}, "committed_change_id": 18,
    }
    try:
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.check_drafts()
        original_geometry = control.btn_save.geometry()
        neighbor_geometry = control.btn_clean_sheet.geometry()
        if orientation == Qt.Vertical:
            assert original_geometry.x() == neighbor_geometry.x()
            assert original_geometry.size() == neighbor_geometry.size()

        control.btn_save.click()
        widget.check_drafts()
        control.layout.activate()
        assert control.btn_save.text().strip() == "Сохранение"
        assert not control.btn_save.isEnabled()
        assert control.btn_save.geometry() == original_geometry
        assert control.btn_clean_sheet.geometry() == neighbor_geometry
        control.btn_save.click()
        assert len(requests) == 1

        request = requests[0]
        request["on_success"](request["operation"]())
        assert control.btn_save.text().strip() == "Сохранить"
        assert not control.btn_save.isEnabled()
        assert widget._is_read_only()
        assert refresh[-1]["source"] == "post_finalize"

        def apply(change_id):
            return widget._apply_snapshot_data(
                snapshot=_committed_snapshot_for_current_mark(widget, change_id=change_id),
                admission_id=widget.admission_id, shift_date=widget.shift_date,
            )

        assert not apply(17)
        assert widget._is_read_only()
        assert apply(18)
        assert not widget._is_read_only()
    finally:
        widget.shutdown()
        control.deleteLater()


def test_post_finalize_snapshot_emits_committed_orders_for_balance_before_refresh():
    widget, service = _make_widget()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        service.commit_result = {
            "order_id_map": {},
            "snapshot": _committed_snapshot_for_current_mark(widget, change_id=17),
        }
        payloads = []
        events = []
        widget.committedOrdersBalanceReady.connect(
            lambda payload: (payloads.append(payload), events.append("committed"))
        )
        widget.localBalanceChanged.connect(lambda: events.append("recalculate"))

        widget.finalize_card()

        assert len(payloads) == 1
        assert payloads[0]["change_id"] == 17
        assert payloads[0]["source"] == "post_finalize"
        assert len(payloads[0]["orders"]) == 1
        assert len(payloads[0]["orders"][0].administrations) == 1
        assert events[-2:] == ["committed", "recalculate"]
    finally:
        widget.shutdown()


def test_double_save_queues_once_and_error_keeps_overlay_for_retry(monkeypatch):
    monkeypatch.setattr(CustomMessageBox, "warning_with_actions", lambda *_: CustomMessageBox.Cancel)
    widget, service = _make_widget()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        queued = []

        def capture(description, operation, **kwargs):
            queued.append((description, operation, kwargs))

        widget._enqueue_write = capture
        widget.finalize_card()
        widget.finalize_card()

        assert len(queued) == 1
        assert widget.has_drafts()
        assert len(widget.model.admin_map) == 1

        queued[0][2]["on_error"](OrderConflictError("concurrent nurse change"))

        assert widget.has_drafts()
        assert len(widget.model.admin_map) == 1
        widget.finalize_card()
        assert len(queued) == 2
    finally:
        widget.shutdown()


def test_burst_of_40_distinct_cells_never_queues_persistence():
    widget, service = _make_widget()
    try:
        second = deepcopy(widget.model.orders[0])
        second.id = 2
        second.latin = "Glucose"
        widget.model.beginInsertRows(widget.model.index(-1, -1), 1, 1)
        widget.model.orders.append(second)
        widget.model.endInsertRows()
        widget._enqueue_write = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("burst draft enqueued a write")
        )

        for row in range(2):
            for column in range(1, 21):
                widget._handle_cell_action(
                    widget.model.index(row, column),
                    "orders_left_click",
                    service.forbidden_cell_write,
                )

        assert service.cell_write_calls == 0
        assert len(widget.model.admin_map) == 40
        assert len(widget._local_draft_dirty_admin_keys) == 40
    finally:
        widget.shutdown()


def test_24_hour_chain_is_built_entirely_in_memory():
    widget, service = _make_widget()
    try:
        widget.model.orders[0].duration_min = 24 * 60
        widget._enqueue_write = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("long chain enqueued a write")
        )

        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )

        assert service.cell_write_calls == 0
        assert len(widget.model.admin_map) == 24
        assert len(widget._local_draft_dirty_admin_keys) == 24
        roles = [
            admin.cell_role
            for _key, admin in sorted(widget.model.admin_map.items(), key=lambda item: item[0][1])
        ]
        assert roles[0] == "start"
        assert roles[-1] == "end"
        assert set(roles[1:-1]) == {"body"}
    finally:
        widget.shutdown()


def test_save_applies_snapshot_from_write_result_without_async_refresh():
    widget, service = _make_widget()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        service.commit_result = {
            "order_id_map": {},
            "snapshot": _committed_snapshot_for_current_mark(widget),
        }
        refresh_sources = []
        widget._refresh_model = lambda *, source="refresh": refresh_sources.append(source)

        widget.finalize_card()

        assert service.commit_calls == 1
        assert refresh_sources == []
        assert not widget.has_drafts()
        assert len(widget.model.admin_map) == 1
        committed_admin = next(iter(widget.model.admin_map.values()))
        assert committed_admin.id == 101
        assert committed_admin.is_committed == 1
    finally:
        widget.shutdown()


def test_save_publishes_write_snapshot_to_read_coordinator():
    widget, service = _make_widget()
    accepted = []

    class Coordinator:
        @staticmethod
        def make_orders_context(**kwargs):
            return OrdersContext(**kwargs)

        @staticmethod
        def accept_committed_orders_snapshot(context, snapshot):
            accepted.append((context, snapshot))
            return snapshot

    service.read_coordinator = Coordinator()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        service.commit_result = {
            "order_id_map": {},
            "snapshot": _committed_snapshot_for_current_mark(widget, change_id=28),
        }
        widget._refresh_model = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("authoritative write snapshot triggered reload")
        )

        widget.finalize_card()

        assert len(accepted) == 1
        assert accepted[0][0].role == "doctor"
        assert accepted[0][0].variant == "committed"
        assert accepted[0][1]["change_id"] == 28
    finally:
        widget.shutdown()


def test_conflict_invalidates_cache_and_forces_authoritative_reload(monkeypatch):
    monkeypatch.setattr(CustomMessageBox, "warning_with_actions", lambda *_: CustomMessageBox.Ok)
    widget, service = _make_widget()
    invalidations = []
    refreshes = []

    class Coordinator:
        @staticmethod
        def make_orders_context(**kwargs):
            return OrdersContext(**kwargs)

        @staticmethod
        def invalidate_orders_for_admission(admission_id, *, reason, shift_date=None):
            invalidations.append((admission_id, reason, shift_date))

    service.read_coordinator = Coordinator()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        queued = []
        widget._enqueue_write = lambda *args, **kwargs: queued.append((args, kwargs))
        widget._request_snapshot = lambda **kwargs: refreshes.append(kwargs)

        widget.finalize_card()
        queued[0][1]["on_error"](
            OrderConflictError(reason="administration_version_mismatch")
        )

        assert invalidations == [
            (1, "write_conflict:administration_version_mismatch", widget.shift_date)
        ]
        assert refreshes == [
            {
                "force": True,
                "source": "write_conflict",
                "priority": "HIGH",
                "invalidate_reason": "write_conflict",
            }
        ]
        assert widget.has_drafts()
        assert widget._apply_snapshot_data(
            snapshot=deepcopy(widget._draft_baseline_snapshot), admission_id=1,
            shift_date=widget.shift_date, request_source="write_conflict",
        )
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


@pytest.mark.parametrize("refresh", ["dismiss", "apply", "overlap"])
def test_order_conflict_preserves_changes_made_after_submission(monkeypatch, refresh):
    choice = CustomMessageBox.Cancel if refresh == "dismiss" else CustomMessageBox.Ok
    monkeypatch.setattr(CustomMessageBox, "warning_with_actions", lambda *_: choice)
    widget, service = _make_widget()
    queued, requested, warnings = [], [], []
    widget._enqueue_write = lambda *_args, **kwargs: queued.append(kwargs)
    widget._request_snapshot = lambda **kwargs: requested.append(kwargs)
    widget._show_warning = warnings.append
    try:
        original = deepcopy(widget._draft_baseline_snapshot)
        first, later = [(1, slot.isoformat()) for slot in widget.model.time_slots[:2]]
        widget._handle_cell_action(widget.model.index(0, 1), "orders_left_click", service.forbidden_cell_write)
        widget.finalize_card()
        widget._handle_cell_action(widget.model.index(0, 2), "orders_left_click", service.forbidden_cell_write)

        queued[0]["on_error"](OrderConflictError(reason="administration_version_mismatch"))

        assert widget.has_drafts()
        assert set(widget.model.admin_map) == {first, later}
        snapshot = dict(original, change_id=38, admin_rows=[
            _planned_admin_row(1, first, comment="nurse_not_executed"),
        ])
        assert widget._apply_snapshot_data(snapshot=snapshot, admission_id=1, shift_date=widget.shift_date)
        assert widget.model.admin_map[first].comment != "nurse_not_executed"
        assert later in widget.model.admin_map
        if refresh == "dismiss":
            assert not requested
            return
        assert requested[-1]["source"] == "write_conflict"
        if refresh == "overlap":
            snapshot["admin_rows"].append(_planned_admin_row(1, later, row_id=52, comment="nurse_executed"))
        assert widget._apply_snapshot_data(
            snapshot=MappingProxyType(dict(snapshot, admin_rows=tuple(map(MappingProxyType, snapshot["admin_rows"])))),
            admission_id=1, shift_date=widget.shift_date, request_source="write_conflict",
        )
        assert widget.has_drafts()
        assert later in widget.model.admin_map
        if refresh == "overlap":
            assert warnings
            assert widget.model.admin_map[later].comment != "nurse_executed"
        else:
            assert widget.model.admin_map[first].comment == "nurse_not_executed"
            assert widget._build_local_draft_payload()["dirty_admin_keys"] == (later,)
            widget.clear_drafts()
            assert widget.model.admin_map[first].comment == "nurse_not_executed"
            assert later not in widget.model.admin_map
    finally:
        widget.shutdown()


def test_save_falls_back_to_async_refresh_when_write_snapshot_is_missing():
    widget, service = _make_widget()
    try:
        widget._handle_cell_action(
            widget.model.index(0, 1),
            "orders_left_click",
            service.forbidden_cell_write,
        )
        service.commit_result = {"order_id_map": {}, "snapshot": None}
        refresh_sources = []
        widget._refresh_model = lambda *, source="refresh": refresh_sources.append(source)

        widget.finalize_card()

        assert service.commit_calls == 1
        assert refresh_sources == ["post_finalize"]
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


def test_template_batch_accepts_orders_without_source_ids():
    widget, service = _make_widget()
    try:
        template_engine = SimpleNamespace(
            drugs={
                "template_drug": {
                    "latin": "Medicamentum",
                    "default_dose": 10,
                    "unit": "mg",
                    "admin_type": "bolus",
                }
            },
            forms={},
            admin_types={"bolus": {"name_ru": "в/в болюсно"}},
            dilutions={},
        )
        template_orders = build_orders_from_template(
            template={
                "template_type": "simple",
                "drugs": [{"drug": "template_drug", "dose": 20, "unit": "mg"}],
            },
            engine=template_engine,
            admission_id=1,
            base_time=widget.shift_date,
        )

        assert len(template_orders) == 1
        assert template_orders[0].id is None
        assert widget._insert_local_orders_batch(template_orders)

        inserted = widget.model.orders[-1]
        assert inserted.id < 0
        assert inserted.drug_key == "template_drug"
        assert inserted.dose_value == 20
        assert inserted.is_committed == 0
        assert template_orders[0].id is None
        assert widget.has_drafts()
        assert service.commit_calls == 0
    finally:
        widget.shutdown()


def test_empty_batch_does_not_replace_existing_orders():
    widget, _service = _make_widget()
    try:
        original_order_ids = [order.id for order in widget.model.orders]

        assert not widget._insert_local_orders_batch([], replace_existing=True)

        assert [order.id for order in widget.model.orders] == original_order_ids
        assert widget._local_deleted_orders == {}
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


def test_yesterday_copy_preserves_shifted_schedule_and_chain_locally():
    widget, _service = _make_widget()
    try:
        source_shift = widget.shift_date - timedelta(days=1)
        source = deepcopy(widget.model.orders[0])
        source.id = 77
        source.created_at = source_shift
        source.duration_min = 180
        source_rows = []
        for offset, role in enumerate(("start", "body", "end")):
            source_rows.append(
                {
                    "id": 100 + offset,
                    "order_id": 77,
                    "big_chain_id": "source-chain",
                    "cell_role": role,
                    "planned_time": (source_shift + timedelta(hours=2 + offset)).isoformat(),
                    "status": "planned",
                    "volume_ml": 25.0,
                }
            )
        widget._enqueue_write = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("yesterday copy enqueued a write")
        )

        assert widget._insert_local_orders_batch(
            [source],
            replace_existing=True,
            source_admin_rows=source_rows,
            source_shift_date=source_shift,
        )

        copied_orders = [order for order in widget.model.orders if int(order.id) < 0 and order.status == OrderStatus.ACTIVE]
        assert len(copied_orders) == 1
        copied_order_id = copied_orders[0].id
        copied = sorted(
            (admin for (order_id, _), admin in widget.model.admin_map.items() if order_id == copied_order_id),
            key=lambda admin: admin.planned_time,
        )
        assert [admin.planned_time for admin in copied] == [
            widget.shift_date + timedelta(hours=2 + offset) for offset in range(3)
        ]
        assert [admin.cell_role for admin in copied] == ["start", "body", "end"]
        assert len({admin.big_chain_id for admin in copied}) == 1
        assert copied[0].big_chain_id.startswith("local-copy:")
        assert all(admin.is_committed == 0 for admin in copied)
        assert widget.has_drafts()
    finally:
        widget.shutdown()


def test_legacy_central_draft_switches_doctor_reader_to_full_review_snapshot():
    widget, service = _make_widget()
    try:
        captured = {}

        class Coordinator:
            def make_orders_context(self, **kwargs):
                captured.update(kwargs)
                return SimpleNamespace(cache_key=lambda: (kwargs["variant"], kwargs["admission_id"]))

        service.read_coordinator = Coordinator()
        widget._legacy_central_draft_detected = True

        widget._build_orders_context()

        assert captured["role"] == "doctor"
        assert captured["variant"] == "full"
        assert widget._is_read_only()
    finally:
        widget.shutdown()


def test_legacy_central_draft_save_uses_explicit_legacy_resolution_task():
    widget, _service = _make_widget()
    try:
        widget._legacy_central_draft_detected = True
        widget.model._set_has_any_draft(True, emit_order_column=False)
        queued = []
        widget._enqueue_write = lambda description, operation, **kwargs: queued.append(
            (description, operation, kwargs)
        )

        widget.finalize_card()

        assert len(queued) == 1
        assert queued[0][0] == "orders_finalize_legacy:1"
        assert widget.is_draft_save_pending()
    finally:
        widget.shutdown()


def test_committed_order_delete_disappears_immediately_and_cancel_restores_it():
    widget, service = _make_widget()
    try:
        widget._enqueue_write = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("local delete enqueued a write")
        )
        order = widget.model.orders[0]

        widget._mark_local_order_row_deleted(0, order, was_committed=True)

        assert widget.model.rowCount() == 0
        assert widget.has_drafts()
        assert order.id in widget._local_deleted_orders
        payload = widget._build_local_draft_payload()
        assert len(payload["orders"]) == 1
        assert getattr(payload["orders"][0], "_pending_delete", False)
        assert payload["deleted_order_ids"] == (order.id,)
        assert payload["expected_revisions"] == {order.id: order.revision}
        assert service.commit_calls == 0

        widget.clear_drafts()

        assert widget.model.rowCount() == 1
        assert widget.model.orders[0].id == order.id
        assert widget._local_deleted_orders == {}
        assert not widget.has_drafts()
    finally:
        widget.shutdown()


def test_edited_existing_order_still_becomes_delete_tombstone():
    widget, _service = _make_widget()
    try:
        order = widget.model.orders[0]
        order.is_committed = 0
        order.dose_value = 750

        widget._mark_local_order_row_deleted(0, order, was_committed=False)

        assert widget.model.rowCount() == 0
        assert order.id in widget._local_deleted_orders
        tombstone = widget._local_deleted_orders[order.id][1]
        assert getattr(tombstone, "_pending_delete", False)
        assert widget.has_drafts()
    finally:
        widget.shutdown()


def test_deleting_new_local_cvp_collapses_to_clean_baseline_without_save():
    widget, service = _make_widget()
    try:
        widget._enqueue_write = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("local CVP action enqueued a write")
        )

        cvp_order, created = widget.add_cvp_order_if_missing()

        assert created
        assert cvp_order.id < 0
        assert widget.has_cvp_order()
        assert widget.model.rowCount() == 2
        assert widget.has_drafts()
        assert service.commit_calls == 0

        widget._mark_local_order_row_deleted(1, widget.model.orders[1], was_committed=False)

        assert widget.model.rowCount() == 1
        assert not widget.has_cvp_order()
        assert widget._local_deleted_orders == {}
        assert not widget.has_drafts()
        assert service.commit_calls == 0
    finally:
        widget.shutdown()


def test_deleted_order_is_sent_as_tombstone_only_when_orders_sheet_is_saved():
    widget, service = _make_widget()
    try:
        order = widget.model.orders[0]
        widget._mark_local_order_row_deleted(0, order, was_committed=True)
        queued = []
        widget._enqueue_write = lambda description, operation, **kwargs: queued.append(
            (description, operation, kwargs)
        )

        widget.finalize_card()

        assert len(queued) == 1
        assert service.commit_calls == 0
        queued[0][1]()
        assert service.commit_calls == 1
        saved_orders = service.commit_payloads[0]["orders"]
        assert len(saved_orders) == 1
        assert getattr(saved_orders[0], "_pending_delete", False)
        assert service.commit_payloads[0]["deleted_order_ids"] == (order.id,)
    finally:
        widget.shutdown()


def test_vital_settings_cvp_button_adds_visible_local_order_but_saves_only_setting():
    widget, service = _make_widget()
    try:
        dialog = VitalSettingsDialog(
            service,
            1,
            "2026-07-13",
            cvp_order_exists=widget.has_cvp_order,
            cvp_order_adder=widget.add_cvp_order_if_missing,
        )
        dialog.switches["cvp"].setChecked(True)

        dialog.btn_cvp_order.click()

        assert widget.model.rowCount() == 2
        assert widget.has_cvp_order()
        cvp_order = widget.model.orders[-1]
        assert cvp_order.id < 0
        assert cvp_order.is_committed == 0
        assert widget.has_drafts()
        assert service.write_descriptions == []
        assert service.commit_calls == 0

        dialog.save_settings()

        assert service.write_descriptions == ["save_vital_settings:1:2026-07-13"]
        assert service.vital_settings["cvp"] == 1
        assert service.commit_calls == 0
        assert widget.has_cvp_order()
        assert widget.has_drafts()
    finally:
        widget.shutdown()


def test_manual_cvp_name_variant_is_not_duplicated_by_quick_button():
    widget, _service = _make_widget()
    try:
        manual_cvp = widget.model.orders[0]
        manual_cvp.drug_key = "manual"
        manual_cvp.latin = "ЦВД (см. вод. ст.)"

        existing, created = widget.add_cvp_order_if_missing()

        assert widget.has_cvp_order()
        assert existing is manual_cvp
        assert not created
        assert widget.model.rowCount() == 1
    finally:
        widget.shutdown()


def test_journaled_save_can_leave_and_reports_later_failure_without_touching_other_card(monkeypatch):
    from rem_card.ui.doctor_view.order_features import draft_management

    widget, service = _make_widget()
    requests, failures, indicators = [], [], []
    service.enqueue_write = lambda **request: requests.append(request)
    monkeypatch.setattr(draft_management, "show_detached_clinical_write_failure",
                        lambda _widget, error, **kwargs: failures.append(dict(kwargs, error=error)))
    widget.draftSavePendingChanged.connect(indicators.append)
    try:
        widget._insert_local_orders_batch([widget.model.orders[0]], replace_existing=True)
        widget.finalize_card()
        request, = requests
        operation = request["operation"]
        assert not widget.can_leave_journaled_draft()
        assert indicators[-1] is True

        operation._owner = object()
        operation.on_journaled(None)
        assert indicators[-1] is False
        assert widget.is_draft_save_pending()
        assert widget.can_leave_journaled_draft()

        day = widget.shift_date
        widget.set_context(admission_id=2, shift_date=day)
        assert not widget.is_draft_save_pending()
        widget.set_context(admission_id=1, shift_date=day)
        assert widget._is_read_only()
        widget.set_context(admission_id=2, shift_date=day)
        error = RuntimeError("central write failed")
        error.retry_clinical_write = lambda: True
        request["on_error"](error)
        assert [failure["admission_id"] for failure in failures] == [1]
        assert widget.admission_id == 2 and not widget._is_read_only()
        assert failures[0]["error"].retry_clinical_write()
        request["on_error"](RuntimeError("retry failed"))
        assert [failure["admission_id"] for failure in failures] == [1, 1]
    finally:
        widget.shutdown()


@pytest.mark.parametrize("journal_first", [False, True])
@pytest.mark.parametrize("event", ["echo", "newer", "gap", "inactive", "partial", "wrong_context"])
def test_full_post_save_read_only_covers_its_exact_notification(journal_first, event):
    from rem_card.services.read_coordinator import ReadCoordinator

    widget, service = _make_widget()
    try:
        coordinator = ReadCoordinator(service)
        service.read_coordinator = coordinator
        key = widget._current_context_key()
        widget._last_polled_context_key = ("old",) if event == "wrong_context" else key
        widget._post_finalize_change_id = widget._last_polled_change_id = 100
        widget._post_finalize_projection_pending = True
        coordinator.orders_commit_read_active = lambda context, cursor: (
            event != "inactive" and context.cache_key() == key and cursor == 100
        )
        invalidations = []
        coordinator.invalidate_tab = lambda context, reason: invalidations.append(reason)
        forced = dict(forced=True, force_sources=["orders_finalize:1"], changes=[],
                      last_change_id=100, previous_change_id=100)
        version = 101 if event == "newer" else 100
        journal = dict(
            scope="global", forced=False, changed_entities=["orders"], last_change_id=version,
            previous_change_id=98 if event == "partial" else version - 1, gap_detected=event == "gap",
            changes=[dict(admission_id=1, entity_name="orders", id=version)],
        )
        for payload in ([journal, forced] if journal_first else [forced, journal]):
            widget.handle_data_changes(payload)
        assert invalidations == ([] if event == "echo" else ["change_log_orders"])
        assert widget._pending_change_reload == (event != "echo")
        assert widget._last_polled_change_id == version
    finally:
        widget.close()
