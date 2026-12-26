import heapq
import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha1
from itertools import count
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Optional, Tuple

from rem_card.app.foreground_activity import (
    foreground_read,
    mark_foreground_read_stalled,
    poison_foreground_read,
)
from rem_card.app.logger import logger
from rem_card.app.local_metrics import record_metric
from rem_card.data.dao.sync_cursor import EPOCH_SYNC_TS, is_cursor_newer, make_sync_cursor
from rem_card.services import persistent_snapshot_cache
from rem_card.services.remcard_facade import OrdersSnapshotCancelled, orders_snapshot_caller


READ_CACHE_MAX_PATIENTS = min(10, max(3, int(os.environ.get("REMCARD_READ_CACHE_PATIENTS", "10"))))
READ_CACHE_MAX_TABS_PER_PATIENT = min(4, max(3, int(os.environ.get("REMCARD_READ_CACHE_TABS_PER_PATIENT", "4"))))
READ_MAX_CONCURRENT_LOADS = min(3, max(1, int(os.environ.get("REMCARD_READ_MAX_CONCURRENT_LOADS", "2"))))
READ_LOAD_TIMEOUT_SEC = max(10.0, float(os.environ.get("REMCARD_READ_LOAD_TIMEOUT_SEC", "15")))
READ_ORDERS_DELTA_STALE_THRESHOLD_SEC = max(
    5.0,
    float(os.environ.get("REMCARD_ORDERS_DELTA_STALE_THRESHOLD_SEC", "10")),
)
READ_ORDERS_TELEMETRY_LOG_EVERY = max(10, int(os.environ.get("REMCARD_ORDERS_TELEMETRY_LOG_EVERY", "20")))
READ_ORDERS_TELEMETRY_LOG_INTERVAL_SEC = max(
    60.0,
    float(os.environ.get("REMCARD_ORDERS_TELEMETRY_LOG_INTERVAL_SEC", "300")),
)
READ_MONITOR_STATE_MAX_AGE_SEC = max(
    2.0,
    float(os.environ.get("REMCARD_READ_MONITOR_STATE_MAX_AGE_SEC", "5")),
)
READ_ORDERS_STALL_THRESHOLD_SEC = max(
    0.05,
    float(os.environ.get("REMCARD_ORDERS_STALL_THRESHOLD_SEC", "5")),
)
READ_ORDERS_COALESCE_WAIT_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_ORDERS_COALESCE_WAIT_SEC", "0.25")),
)
READ_ORDERS_POISON_THRESHOLD_SEC = max(
    READ_ORDERS_STALL_THRESHOLD_SEC,
    float(os.environ.get("REMCARD_ORDERS_POISON_THRESHOLD_SEC", "12")),
)
READ_ORDERS_SQL_STEP_TIMEOUT_SEC = max(
    0.5,
    float(os.environ.get("REMCARD_ORDERS_SQL_STEP_TIMEOUT_SEC", "4.5")),
)
READ_ORDERS_RETIRED_REFRESH_MAX = max(20, int(os.environ.get("REMCARD_ORDERS_RETIRED_REFRESH_MAX", "100")))
PATIENT_SNAPSHOT_CACHE_FORMAT_VERSION = 4

_VALID_ROLES = {"doctor", "nurse"}
_VALID_MODES = {"live", "archive"}
_PRIORITY_WEIGHTS = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


class OrdersRefreshCancelled(OrdersSnapshotCancelled):
    """Controlled exit for obsolete orders refresh workers."""


@dataclass(frozen=True)
class SnapshotContext:
    source_db: str
    admission_id: int
    shift_date: datetime
    role: str
    mode: str
    variant: str

    def __post_init__(self):
        normalized_shift_date = self._normalize_shift_date(self.shift_date)
        normalized_role = self._normalize_role(self.role)
        normalized_mode = self._normalize_mode(self.mode)
        normalized_variant = str(self.variant or "").strip().lower()
        normalized_source_db = self._normalize_source_db(self.source_db, normalized_mode)
        object.__setattr__(self, "shift_date", normalized_shift_date)
        object.__setattr__(self, "role", normalized_role)
        object.__setattr__(self, "mode", normalized_mode)
        object.__setattr__(self, "variant", normalized_variant)
        object.__setattr__(self, "source_db", normalized_source_db)
        object.__setattr__(self, "admission_id", int(self.admission_id))

    @staticmethod
    def _normalize_shift_date(value: datetime) -> datetime:
        if not isinstance(value, datetime):
            raise TypeError("shift_date must be a datetime")
        return value.replace(microsecond=0)

    @staticmethod
    def _normalize_role(value: str) -> str:
        role = str(value or "").strip().lower()
        if role not in _VALID_ROLES:
            raise ValueError(f"Unsupported role: {value!r}")
        return role

    @staticmethod
    def _normalize_mode(value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode not in _VALID_MODES:
            raise ValueError(f"Unsupported mode: {value!r}")
        return mode

    @staticmethod
    def _normalize_source_db(value: str, mode: str) -> str:
        if mode == "live":
            return "live"
        raw = str(value or "").strip()
        return os.path.abspath(raw) if raw else "archive"

    def shift_key(self) -> str:
        return self.shift_date.isoformat(timespec="seconds")

    def hash(self) -> str:
        payload = "|".join(
            [
                self.source_db,
                str(self.admission_id),
                self.shift_key(),
                self.role,
                self.mode,
                self.variant,
            ]
        )
        return sha1(payload.encode("utf-8")).hexdigest()[:16]

    def cache_key(self) -> Tuple[str, int, str, str, str, str, str]:
        return (
            self.source_db,
            self.admission_id,
            self.shift_key(),
            self.role,
            self.mode,
            self.variant,
            self.hash(),
        )


@dataclass(frozen=True)
class OrdersContext(SnapshotContext):
    @staticmethod
    def _normalize_shift_date(value: datetime) -> datetime:
        normalized = SnapshotContext._normalize_shift_date(value)
        shift_start = normalized.replace(hour=8, minute=0, second=0, microsecond=0)
        if normalized.hour < 8:
            shift_start -= timedelta(days=1)
        return shift_start


@dataclass(frozen=True)
class PatientSnapshotContext(SnapshotContext):
    @staticmethod
    def _normalize_shift_date(value: datetime) -> datetime:
        normalized = SnapshotContext._normalize_shift_date(value)
        shift_start = normalized.replace(hour=8, minute=0, second=0, microsecond=0)
        if normalized.hour < 8:
            shift_start -= timedelta(days=1)
        return shift_start


@dataclass(frozen=True)
class OrdersCachedDeltaResult:
    snapshot: Optional[Dict[str, Any]] = None
    delta_attempted: bool = False
    delta_applied: int = 0
    delta_failure_reason: str = "0"
    delta_time_ms: float = 0.0
    delta_base: str = "none"
    required_version: int = 0


class OrdersDeltaUnavailable(ValueError):
    def __init__(self, required_version: int, reason: str):
        self.required_version = int(required_version)
        super().__init__(reason)


@dataclass
class OrdersLoadPhaseTimings:
    cache_lookup_ms: float = 0.0
    version_probe_ms: float = 0.0
    delta_attempt_ms: float = 0.0
    load_slot_wait_ms: float = 0.0
    full_build_ms: float = 0.0
    read_scoped_snapshot_ms: float = 0.0
    finalize_ms: float = 0.0
    apply_handoff_ms: float = 0.0

    def metric_fields(self) -> Dict[str, float]:
        return {
            "cache_lookup_ms": round(max(0.0, self.cache_lookup_ms), 3),
            "version_probe_ms": round(max(0.0, self.version_probe_ms), 3),
            "delta_attempt_ms": round(max(0.0, self.delta_attempt_ms), 3),
            "load_slot_wait_ms": round(max(0.0, self.load_slot_wait_ms), 3),
            "full_build_ms": round(max(0.0, self.full_build_ms), 3),
            "read_scoped_snapshot_ms": round(max(0.0, self.read_scoped_snapshot_ms), 3),
            "finalize_ms": round(max(0.0, self.finalize_ms), 3),
            "apply_handoff_ms": round(max(0.0, self.apply_handoff_ms), 3),
        }


def _orders_delta_category(reason) -> str:
    reason = str(reason or "0")
    if reason in {"0", "", "none"}:
        return "none"
    if reason.startswith("stale_base_age_exceeded"):
        return "stale_base"
    if reason.startswith("unsupported_entities:"):
        return "unsupported_scope"
    if reason == "empty_change_rows":
        return "empty_changes"
    if reason == "orders_change_window_incomplete":
        return "history_unavailable"
    if reason == "orders_context_superseded":
        return "superseded"
    if any(token in reason for token in (
        "delta_unknown_order", "delta_no_effect", "delta_without_visible_orders", "empty_delta_rows",
    )):
        return "merge_error"
    return "other_error"


@dataclass
class OrdersTelemetryState:
    first_event_wallclock_ts: str = ""
    first_event_monotonic: float = 0.0
    last_event_monotonic: float = 0.0
    last_summary_monotonic: float = 0.0
    dirty_events: int = 0
    sample_count: int = 0
    total_loads: int = 0
    total_update_loads: int = 0
    cache_hits: int = 0
    delta_applied: int = 0
    delta_skipped_stale: int = 0
    delta_failed: int = 0
    delta_skip_unsupported_scope_count: int = 0
    delta_skip_other_count: int = 0
    delta_fail_merge_error_count: int = 0
    delta_fail_other_count: int = 0
    fallback_after_delta: int = 0
    delta_time_ms_total: float = 0.0
    delta_time_samples: int = 0
    full_reload_count: int = 0
    full_reload_time_ms_total: float = 0.0
    user_open_count: int = 0
    user_open_time_ms_total: float = 0.0
    refresh_load_count: int = 0
    duplicate_load_prevented: int = 0
    race_reject_count: int = 0
    stale_apply_blocked: int = 0


class ChangeLogApplier:
    """Best-effort delta applier for cached snapshots. Must stay conservative."""

    SAFE_ORDERS_DELTA_ENTITIES = {"administrations"}
    # build_orders_snapshot reads only orders + administrations (including
    # draft/presence flags). These tables have separate snapshots/consumers.
    IRRELEVANT_ORDERS_ENTITIES = frozenset({"vitals", "fluids", "oral_intake_events", "lab_orders"})

    def __init__(self, remcard_service):
        self.remcard_service = remcard_service

    def normalize_change_rows(self, rows: Any) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        for row in rows or ():
            if row is None:
                continue
            if hasattr(row, "keys"):
                normalized.append(
                    {
                        "id": int(row["id"]) if row["id"] is not None else None,
                        "entity_name": str(row["entity_name"]) if row["entity_name"] is not None else None,
                        "entity_id": row["entity_id"],
                        "admission_id": row["admission_id"],
                        "action": row["action"],
                        "changed_at": row["changed_at"],
                        "changed_by": row["changed_by"],
                        "version": row["version"],
                    }
                )
            else:
                normalized.append(
                    {
                        "id": int(row[0]) if len(row) > 0 and row[0] is not None else None,
                        "entity_name": str(row[1]) if len(row) > 1 and row[1] is not None else None,
                        "entity_id": row[2] if len(row) > 2 else None,
                        "admission_id": row[3] if len(row) > 3 else None,
                        "action": row[4] if len(row) > 4 else None,
                        "changed_at": row[5] if len(row) > 5 else None,
                        "changed_by": row[6] if len(row) > 6 else None,
                        "version": row[7] if len(row) > 7 else None,
                    }
                )
        return normalized

    def get_orders_delta_plan(
        self,
        *,
        base_snapshot,
        change_rows: Any,
        complete_window: bool = False,
    ) -> Dict[str, Any]:
        rows = self.normalize_change_rows(change_rows)
        base_version = int((base_snapshot or {}).get("version") or 0)
        if not rows and not complete_window:
            return {
                "apply": False,
                "reason": "empty_change_rows",
                "latest_change_id": base_version,
                "rows": [],
                "changed_entities": set(),
            }
        changed_entities = {
            str(row.get("entity_name") or "")
            for row in rows
        }
        latest_change_id = max(
            [base_version]
            + [int(row.get("id") or 0) for row in rows]
        )
        relevant_entities = changed_entities
        if complete_window:
            relevant_entities = changed_entities - self.IRRELEVANT_ORDERS_ENTITIES
        unsupported_entities = relevant_entities - self.SAFE_ORDERS_DELTA_ENTITIES
        if unsupported_entities:
            return {
                "apply": False,
                "reason": f"unsupported_entities:{','.join(sorted(unsupported_entities))}",
                "latest_change_id": latest_change_id,
                "rows": rows,
                "changed_entities": changed_entities,
            }
        return {
            "apply": True,
            "reason": "administrations_only" if relevant_entities else "orders_payload_unchanged",
            "payload_unchanged": not relevant_entities,
            "latest_change_id": latest_change_id,
            "rows": rows,
            "changed_entities": changed_entities,
        }

    def apply_orders_delta(
        self,
        *,
        context: OrdersContext,
        base_snapshot,
        latest_change_id: int,
    ) -> Dict[str, Any]:
        admin_cursor = (base_snapshot or {}).get("orders_admin_cursor") or make_sync_cursor(EPOCH_SYNC_TS, 0)
        delta_rows = self.remcard_service.get_latest_administrations(
            admission_id=context.admission_id,
            shift_date=context.shift_date,
            only_committed=(context.variant == "committed"),
            include_deleted=True,
            include_cancelled=True,
            include_deleted_orders=True,
            updated_after=admin_cursor,
        )
        if not delta_rows:
            raise ValueError("empty_delta_rows")

        merged_rows = self._merge_admin_rows(
            base_snapshot=base_snapshot,
            delta_rows=delta_rows,
        )
        updated_snapshot = dict(base_snapshot or {})
        updated_snapshot["admin_rows"] = merged_rows
        updated_snapshot["has_any_draft"] = self._has_any_draft(
            orders=updated_snapshot.get("orders") or (),
            admin_rows=merged_rows,
        )
        updated_snapshot["has_any_administrations"] = any(
            str(row.get("status") or "") not in ("deleted", "cancelled")
            for row in merged_rows
        )
        updated_snapshot["has_any_orders"] = bool(updated_snapshot.get("orders"))
        updated_snapshot["change_id"] = int(latest_change_id)
        return updated_snapshot

    @staticmethod
    def _has_any_draft(*, orders, admin_rows) -> bool:
        return any(
            int(getattr(order, "is_committed", 0) or 0) == 0
            or getattr(order, "draft_sort_order", None) is not None
            for order in (orders or ())
            if order
        ) or any(
            int(dict(row).get("is_committed", 0) or 0) == 0
            for row in (admin_rows or ())
        )

    def _merge_admin_rows(self, *, base_snapshot, delta_rows) -> List[Dict[str, Any]]:
        visible_order_ids = {
            int(getattr(order, "id"))
            for order in (base_snapshot or {}).get("orders") or ()
            if getattr(order, "id", None) is not None
        }
        if not visible_order_ids:
            raise ValueError("delta_without_visible_orders")

        admin_map: Dict[Tuple[int, str], Dict[str, Any]] = {}
        for row in (base_snapshot or {}).get("admin_rows") or ():
            normalized = dict(row)
            key = self._admin_key(normalized)
            admin_map[key] = normalized

        changed = False
        for row in delta_rows:
            normalized = dict(row)
            order_id = int(normalized.get("order_id") or 0)
            if order_id not in visible_order_ids:
                raise ValueError(f"delta_unknown_order:{order_id}")
            key = self._admin_key(normalized)
            if admin_map.get(key) != normalized:
                admin_map[key] = normalized
                changed = True

        if not changed:
            raise ValueError("delta_no_effect")

        return sorted(
            admin_map.values(),
            key=lambda row: (str(row.get("planned_time") or ""), int(row.get("id") or 0)),
        )

    @staticmethod
    def _admin_key(row: Dict[str, Any]) -> Tuple[int, str]:
        return (
            int(row.get("order_id") or 0),
            str(row.get("planned_time") or ""),
        )


class ReadCoordinator:
    """Read-only orchestration layer for immutable snapshots and lightweight caching."""

    _patient_snapshot_epoch_bootstrap_lock = threading.Lock()

    def __init__(
        self,
        remcard_service,
        *,
        max_cached_patients: int = READ_CACHE_MAX_PATIENTS,
        max_tabs_per_patient: int = READ_CACHE_MAX_TABS_PER_PATIENT,
        max_concurrent_loads: int = READ_MAX_CONCURRENT_LOADS,
    ):
        self.remcard_service = remcard_service
        self.max_cached_patients = max(1, int(max_cached_patients or 1))
        self.max_tabs_per_patient = max(1, int(max_tabs_per_patient or 1))
        self.max_concurrent_loads = max(1, int(max_concurrent_loads or 1))

        self._patient_vitals_cache: "OrderedDict[tuple[str, int, str, str, str, str, str], MappingProxyType]" = OrderedDict()
        self._patient_cache_index: dict[int, OrderedDict[str, None]] = {}
        self._patient_card_cache: "OrderedDict[tuple[str, int, str, str, str, str, str], MappingProxyType]" = OrderedDict()
        self._patient_card_cache_index: dict[int, OrderedDict[str, None]] = {}
        self._patient_scope_cache: "OrderedDict[tuple[str, int, str, str, str, str, str], MappingProxyType]" = OrderedDict()
        self._patient_scope_cache_index: dict[int, OrderedDict[str, None]] = {}
        self._cache_version_validation: dict[tuple, Tuple[int, int]] = {}
        self._patient_snapshot_epoch_lock = threading.RLock()
        self._patient_snapshot_admission_epochs: dict[int, int] = {}
        self._patient_snapshot_key_epochs: dict[tuple[str, tuple], int] = {}

        self._orders_tab_cache: "OrderedDict[tuple[str, int, str, str, str, str, str], MappingProxyType]" = OrderedDict()
        self._orders_cache_index: dict[int, OrderedDict[str, None]] = {}
        self._orders_stale_versions: dict[tuple[str, int, str, str, str, str, str], int] = {}
        self._orders_stale_snapshots: dict[tuple[str, int, str, str, str, str, str], MappingProxyType] = {}
        self._orders_cache_epochs: dict[tuple[str, int, str, str, str, str, str], int] = {}
        self._orders_reads_inflight: dict[tuple, int] = {}
        self._orders_cache_lock = threading.RLock()
        self._change_log_applier = ChangeLogApplier(remcard_service)

        self._load_condition = threading.Condition()
        self._load_waiting: list[tuple[int, int, str, str, str, str]] = []
        self._load_counter = count(1)
        self._trace_counter = count(1)
        self._orders_generation_counter = count(1)
        self._active_loads = 0
        self._active_load_tokens: dict[str, dict[str, Any]] = {}
        self._orders_active_refreshes: dict[tuple[str, int, str, str, str, str, str], dict[str, Any]] = {}
        self._orders_retired_refreshes: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._orders_refresh_lock = threading.Lock()
        self._orders_telemetry = OrdersTelemetryState()
        self._orders_telemetry_lock = threading.Lock()

    def make_orders_context(
        self,
        *,
        source_db: str,
        admission_id: int,
        shift_date: datetime,
        role: str,
        mode: str,
        variant: str,
    ) -> OrdersContext:
        return OrdersContext(
            source_db=source_db,
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            variant=variant,
        )

    def make_patient_snapshot_context(
        self,
        *,
        source_db: str,
        admission_id: int,
        shift_date: datetime,
        role: str,
        mode: str,
        variant: str = "vitals",
    ) -> PatientSnapshotContext:
        return PatientSnapshotContext(
            source_db=source_db,
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            variant=variant,
        )

    def load_patient_vitals_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        ensure_initial_status: bool = False,
        force_refresh: bool = True,
    ):
        context = self.make_patient_snapshot_context(
            source_db=source_db or "live",
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            variant="vitals",
        )
        cache_key = context.cache_key()
        context_hash = context.hash()
        trace_id = self._next_trace_id("patient_vitals", context_hash)
        started = time.perf_counter()

        if context.mode == "live" and not force_refresh:
            cached = self.get_current_cached_vitals(cache_key)
            if cached is not None:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                logger.info(
                    "[ReadCoordinator] patient_vitals cache_hit=1 admission_id=%s role=%s mode=%s version=%s context_hash=%s trace_id=%s elapsed_ms=%.2f",
                    context.admission_id,
                    context.role,
                    context.mode,
                    cached.get("version"),
                    context_hash,
                    cached.get("load_trace_id") or trace_id,
                    elapsed_ms,
                )
                return cached

        load_epoch = self._capture_patient_snapshot_epoch("patient_vitals", cache_key)
        load_strategy = "patient_vitals"
        fallback_used = 0
        try:
            snapshot = self.remcard_service.build_vitals_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
                ensure_initial_status=ensure_initial_status,
            )
        except Exception:
            load_strategy = "legacy_fallback"
            fallback_used = 1
            logger.exception(
                "[ReadCoordinator] coordinator_fail scope=patient_vitals admission_id=%s role=%s mode=%s context_hash=%s trace_id=%s reason=build_vitals_snapshot_failed",
                context.admission_id,
                context.role,
                context.mode,
                context_hash,
                trace_id,
            )
            snapshot = self.remcard_service.build_full_card_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
                include_balance=True,
                balance_only_committed=(context.role == "nurse"),
                ensure_initial_status=ensure_initial_status,
            )
            logger.warning(
                "[ReadCoordinator] fallback_to_legacy scope=patient_vitals admission_id=%s role=%s mode=%s context_hash=%s trace_id=%s reason=build_vitals_snapshot_failed",
                context.admission_id,
                context.role,
                context.mode,
                context_hash,
                trace_id,
            )

        frozen_snapshot = self._finalize_snapshot(
            snapshot=snapshot,
            scope="patient_vitals",
            tab_name="vitals",
            cache_key=cache_key,
            context_hash=context_hash,
            role=context.role,
            mode=context.mode,
            source_db=context.source_db,
            variant=context.variant,
            load_strategy=load_strategy,
            load_trace_id=trace_id,
            source="patient_open",
            stale=False,
            invalidate_reason=None,
        )

        if context.mode == "live":
            stored = self._store_patient_vitals(
                context,
                frozen_snapshot,
                expected_epoch=load_epoch,
            )
            if stored:
                self._mark_cache_validated_if_epoch_current(
                    "patient_vitals",
                    cache_key,
                    load_epoch,
                )

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.info(
            "[ReadCoordinator] patient_vitals loaded admission_id=%s role=%s mode=%s strategy=%s cache_hit=0 fallback=%s version=%s context_hash=%s trace_id=%s elapsed_ms=%.2f",
            context.admission_id,
            context.role,
            context.mode,
            load_strategy,
            fallback_used,
            frozen_snapshot.get("version"),
            context_hash,
            trace_id,
            elapsed_ms,
        )
        return frozen_snapshot

    def load_patient_card_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        ensure_initial_status: bool = False,
        balance_only_committed: bool = False,
        force_refresh: bool = True,
    ):
        context = self.make_patient_snapshot_context(
            source_db=source_db or "live",
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            variant="card_committed" if balance_only_committed else "card_full",
        )
        cache_key = context.cache_key()
        context_hash = context.hash()
        trace_id = self._next_trace_id("patient_card", context_hash)
        started = time.perf_counter()

        if context.mode == "live" and not force_refresh:
            cached = self.get_current_cached_card(cache_key)
            if cached is not None:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                logger.info(
                    "[ReadCoordinator] patient_card cache_hit=1 admission_id=%s role=%s mode=%s version=%s context_hash=%s trace_id=%s elapsed_ms=%.2f",
                    context.admission_id,
                    context.role,
                    context.mode,
                    cached.get("version"),
                    context_hash,
                    cached.get("load_trace_id") or trace_id,
                    elapsed_ms,
                )
                return cached

        load_epoch = self._capture_patient_snapshot_epoch("patient_card", cache_key)
        snapshot = self.remcard_service.build_full_card_snapshot(
            context.admission_id,
            context.shift_date,
            include_change_cursor=True,
            include_balance=True,
            balance_only_committed=balance_only_committed,
            ensure_initial_status=ensure_initial_status,
        )

        frozen_snapshot = self._finalize_snapshot(
            snapshot=snapshot,
            scope="patient_card",
            tab_name="card",
            cache_key=cache_key,
            context_hash=context_hash,
            role=context.role,
            mode=context.mode,
            source_db=context.source_db,
            variant=context.variant,
            load_strategy="patient_card",
            load_trace_id=trace_id,
            source="patient_open",
            stale=False,
            invalidate_reason=None,
        )

        if context.mode == "live":
            stored = self._store_patient_card(
                context,
                frozen_snapshot,
                expected_epoch=load_epoch,
            )
            if stored:
                self._mark_cache_validated_if_epoch_current(
                    "patient_card",
                    cache_key,
                    load_epoch,
                )

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.info(
            "[ReadCoordinator] patient_card loaded admission_id=%s role=%s mode=%s cache_hit=0 version=%s context_hash=%s trace_id=%s elapsed_ms=%.2f",
            context.admission_id,
            context.role,
            context.mode,
            frozen_snapshot.get("version"),
            context_hash,
            trace_id,
            elapsed_ms,
        )
        return frozen_snapshot

    def load_balance_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        balance_only_committed: bool = False,
        force_refresh: bool = True,
    ):
        return self._load_patient_scope_snapshot(
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="balance",
            variant="balance_committed" if balance_only_committed else "balance_full",
            force_refresh=force_refresh,
            build_snapshot=lambda context: self.remcard_service.build_balance_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
                balance_only_committed=balance_only_committed,
            ),
        )

    def load_diet_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        force_refresh: bool = True,
    ):
        return self._load_patient_scope_snapshot(
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="diet",
            force_refresh=force_refresh,
            build_snapshot=lambda context: self.remcard_service.build_diet_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
            ),
        )

    def load_patient_header_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        force_refresh: bool = True,
    ):
        return self._load_patient_scope_snapshot(
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="patient_header",
            force_refresh=force_refresh,
            build_snapshot=lambda context: self.remcard_service.build_patient_header_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
            ),
        )

    def load_status_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        force_refresh: bool = True,
    ):
        return self._load_patient_scope_snapshot(
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="status",
            force_refresh=force_refresh,
            build_snapshot=lambda context: self.remcard_service.build_status_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
            ),
        )

    def load_ivl_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        force_refresh: bool = True,
    ):
        return self._load_patient_scope_snapshot(
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="ivl",
            force_refresh=force_refresh,
            build_snapshot=lambda context: self.remcard_service.build_ivl_snapshot(
                context.admission_id,
                context.shift_date,
                include_change_cursor=True,
            ),
        )

    def load_lab_orders_snapshot(
        self,
        admission_id: int,
        shift_date: datetime,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        force_refresh: bool = True,
    ):
        return self._load_patient_scope_snapshot(
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="lab_orders",
            force_refresh=force_refresh,
            build_snapshot=lambda context: self.remcard_service.build_lab_orders_snapshot(
                context.admission_id,
                shift_date=context.shift_date,
                include_change_cursor=True,
            ),
        )

    def load_beds_snapshot(
        self,
        reference_dt: Optional[datetime] = None,
        *,
        role: str,
        mode: str = "live",
        source_db: Optional[str] = None,
        force_refresh: bool = True,
    ):
        reference_dt = reference_dt or datetime.now()
        return self._load_patient_scope_snapshot(
            admission_id=0,
            shift_date=reference_dt,
            role=role,
            mode=mode,
            source_db=source_db,
            scope="beds",
            force_refresh=force_refresh,
            build_snapshot=lambda _context: self.remcard_service.build_beds_snapshot(
                reference_dt=reference_dt,
                include_change_cursor=True,
            ),
        )

    def _load_patient_scope_snapshot(
        self,
        *,
        admission_id: int,
        shift_date: datetime,
        role: str,
        scope: str,
        build_snapshot,
        mode: str = "live",
        source_db: Optional[str] = None,
        variant: Optional[str] = None,
        force_refresh: bool = True,
    ):
        context = self.make_patient_snapshot_context(
            source_db=source_db or "live",
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            variant=variant or scope,
        )
        cache_key = context.cache_key()
        context_hash = context.hash()
        trace_id = self._next_trace_id(scope, context_hash)
        started = time.perf_counter()

        if context.mode == "live" and not force_refresh:
            cached = self.get_current_cached_patient_scope(cache_key)
            if cached is not None:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                logger.info(
                    "[ReadCoordinator] partial_scope cache_hit=1 scope=%s admission_id=%s role=%s mode=%s version=%s context_hash=%s trace_id=%s elapsed_ms=%.2f",
                    scope,
                    context.admission_id,
                    context.role,
                    context.mode,
                    cached.get("version"),
                    context_hash,
                    cached.get("load_trace_id") or trace_id,
                    elapsed_ms,
                )
                return cached

        load_epoch = self._capture_patient_snapshot_epoch("patient_scope", cache_key)
        snapshot = build_snapshot(context)
        frozen_snapshot = self._finalize_snapshot(
            snapshot=snapshot,
            scope=scope,
            tab_name=scope,
            cache_key=cache_key,
            context_hash=context_hash,
            role=context.role,
            mode=context.mode,
            source_db=context.source_db,
            variant=context.variant,
            load_strategy=f"{scope}_snapshot",
            load_trace_id=trace_id,
            source="partial_refresh",
            stale=False,
            invalidate_reason=None,
        )

        if context.mode == "live":
            stored = self._store_patient_scope(
                context,
                frozen_snapshot,
                expected_epoch=load_epoch,
            )
            if stored:
                self._mark_cache_validated_if_epoch_current(
                    "patient_scope",
                    cache_key,
                    load_epoch,
                )

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.info(
            "[ReadCoordinator] partial_scope loaded scope=%s admission_id=%s role=%s mode=%s cache_hit=0 version=%s content_hash=%s context_hash=%s trace_id=%s elapsed_ms=%.2f",
            scope,
            context.admission_id,
            context.role,
            context.mode,
            frozen_snapshot.get("version"),
            frozen_snapshot.get("content_hash"),
            context_hash,
            trace_id,
            elapsed_ms,
        )
        return frozen_snapshot

    def load_orders_tab(
        self,
        context: OrdersContext,
        *,
        source: str = "refresh",
        priority: str = "HIGH",
        force_refresh: bool = False,
        timeout_sec: float = READ_LOAD_TIMEOUT_SEC,
        _retry: bool = False,
        cancel_check: Optional[Callable[[], bool]] = None,
        committed_change_id: int = 0,
    ):
        """Load orders with one cooperative timeout budget, including retries.

        Only transient SQLite busy/locked failures allow a second full read.
        The budget covers freshness/delta reads, queue waiting and both full
        attempts. It is checked at safe boundaries and service observer polls;
        it cannot forcibly interrupt a synchronous SQLite/OS call.
        """
        context_hash = context.hash()
        request_source = self._normalize_orders_request_source(source)
        request_id = self._next_trace_id("orders", context_hash)
        step_state = self._new_orders_step_state()
        done_event = threading.Event()
        self._start_orders_load_watchdog(
            done_event=done_event,
            context=context,
            context_hash=context_hash,
            request_id=request_id,
            source=request_source,
            priority=priority,
            step_state=step_state,
        )
        with self._orders_cache_read(context.cache_key()), foreground_read(
            "orders",
            admission_id=context.admission_id,
            source=request_source,
            context_hash=context_hash,
            priority=self._normalize_priority(priority),
            request_id=request_id,
            generation=0,
        ):
            try:
                return self._load_orders_tab_impl(
                    context,
                    source=request_source,
                    priority=priority,
                    committed_change_id=committed_change_id,
                    force_refresh=force_refresh,
                    timeout_sec=timeout_sec,
                    _retry=_retry,
                    request_id=request_id,
                    step_state=step_state,
                    done_event=done_event,
                    cancel_check=cancel_check,
                )
            finally:
                done_event.set()

    @staticmethod
    def _cancel_check_requested(cancel_check: Optional[Callable[[], bool]]) -> bool:
        if cancel_check is None:
            return False
        try:
            return bool(cancel_check())
        except Exception as exc:
            logger.debug("[ReadCoordinator] orders cancel_check failed: %s", exc)
            return False

    @staticmethod
    def _orders_snapshot_retry_reason(exc: Exception) -> Optional[str]:
        if not isinstance(exc, sqlite3.OperationalError):
            return None
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            if (int(code) & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                return "transient_sqlite_lock"
            return None
        if str(exc).strip().lower() in {
            "database is locked", "database table is locked", "database schema is locked",
        }:
            return "transient_sqlite_lock"
        return None

    def _record_orders_snapshot_retry_decision(
        self,
        exc: Exception,
        *,
        request_id: str,
        context_hash: str,
        started: float,
        deadline: float,
        already_retried: bool,
        cancel_check: Optional[Callable[[], bool]],
    ) -> bool:
        retry_reason = self._orders_snapshot_retry_reason(exc)
        remaining_sec = max(0.0, deadline - time.perf_counter())
        retired = self._is_orders_refresh_retired(request_id) or {}
        cancelled = self._cancel_check_requested(cancel_check) or str(retired.get("status")) in {
            "cancelled", "poisoned", "expired", "superseded",
        }
        decision = (
            "read_budget_exhausted" if remaining_sec <= 0 else
            "refresh_cancelled" if cancelled else
            "attempt_limit" if already_retried else
            retry_reason or "not_transient_read_error"
        )
        retry_allowed = bool(retry_reason and remaining_sec > 0 and not already_retried and not cancelled)
        record_metric(
            "orders_snapshot_retry_decision", 1,
            request_id=request_id, context_hash=context_hash,
            attempt_count=1, max_attempts=1 if already_retried else 2,
            retry_allowed=int(retry_allowed), reason=decision,
            error_class=type(exc).__name__,
            sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
            elapsed_ms=round((time.perf_counter() - started) * 1000.0, 3),
            remaining_ms=round(remaining_sec * 1000.0, 3),
        )
        return retry_allowed

    def _raise_if_orders_refresh_cancelled(
        self,
        *,
        context: OrdersContext,
        cache_key,
        request_id: str,
        source: str,
        priority: str,
        context_hash: str,
        generation: int,
        started: float,
        step: str,
        cancel_check: Optional[Callable[[], bool]],
        forced_reason: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> None:
        if deadline is not None and time.perf_counter() >= deadline:
            forced_reason = forced_reason or "read_budget_exhausted"
        cancel_requested = bool(forced_reason) or self._cancel_check_requested(cancel_check)
        retired = self._is_orders_refresh_retired(request_id)
        retired_status = str((retired or {}).get("status") or "")
        if not cancel_requested and retired_status not in {"cancelled", "poisoned", "expired", "superseded"}:
            return

        reason = str(forced_reason or ("cancel_check" if cancel_requested else retired_status))
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if active and active.get("request_id") == request_id:
                retired = self._retire_orders_refresh_locked(
                    cache_key,
                    active,
                    status="cancelled",
                    reason=f"cancelled_before_{step}:{reason}",
                    set_done=True,
                )

        self._expire_load_slot(
            request_id,
            reason=f"cancelled_before_{step}:{reason}",
            scope="orders",
            context_hash=context_hash,
            source=source,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.info(
            "[ReadCoordinator] orders_refresh_cancelled_before_expensive_step admission_id=%s source=%s context_hash=%s trace_id=%s generation=%s step=%s reason=%s",
            context.admission_id,
            source,
            context_hash,
            request_id,
            generation,
            step,
            reason,
        )
        record_metric(
            "orders_refresh_cancelled_before_expensive_step",
            1,
            admission_id=context.admission_id,
            source=self._orders_metric_source(source, cache_hit=False),
            request_source=self._normalize_orders_request_source(source),
            context_hash=context_hash,
            trace_id=request_id,
            request_id=request_id,
            generation=generation,
            priority=self._normalize_priority(priority),
            step=step,
            reason=reason,
            elapsed_ms=round(elapsed_ms, 3),
        )
        raise OrdersRefreshCancelled(
            f"orders refresh cancelled before {step}: request_id={request_id} context_hash={context_hash} reason={reason}"
        )

    @staticmethod
    def _post_finalize_commit_floor(
        context: OrdersContext, *, source: str, force_refresh: bool, committed_change_id: int,
    ) -> int:
        if (force_refresh and source == "post_finalize" and context.role == "doctor"
                and context.mode == "live" and context.variant == "committed"):
            return committed_change_id
        return 0

    def _load_orders_tab_impl(
        self,
        context: OrdersContext,
        *,
        source: str = "refresh",
        priority: str = "HIGH",
        force_refresh: bool = False,
        timeout_sec: float = READ_LOAD_TIMEOUT_SEC,
        _retry: bool = False,
        committed_change_id: int = 0,
        request_id: Optional[str] = None,
        step_state: Optional[dict[str, Any]] = None,
        done_event: Optional[threading.Event] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ):
        context_hash = context.hash()
        trace_id = request_id or self._next_trace_id("orders", context_hash)
        source = self._normalize_orders_request_source(source)
        started = time.perf_counter()
        deadline = started + max(0.0, float(timeout_sec or READ_LOAD_TIMEOUT_SEC))
        cache_key = context.cache_key()
        phase_timings = OrdersLoadPhaseTimings()
        step_state = step_state or self._new_orders_step_state()
        done_event = done_event or threading.Event()
        self._raise_if_orders_refresh_cancelled(
            context=context,
            cache_key=cache_key,
            request_id=trace_id,
            source=source,
            priority=priority,
            context_hash=context_hash,
            generation=0,
            started=started,
            step="before_cache_delta",
            cancel_check=cancel_check,
            deadline=deadline,
        )
        def check_early_step(step: str) -> None:
            self._raise_if_orders_refresh_cancelled(
                context=context, cache_key=cache_key, request_id=trace_id,
                source=source, priority=priority, context_hash=context_hash,
                generation=0, started=started, step=step,
                cancel_check=cancel_check, deadline=deadline,
            )

        delta_result = self._load_orders_cached_or_delta(
            context=context,
            source=source,
            priority=priority,
            force_refresh=force_refresh,
            started=started,
            trace_id=trace_id,
            context_hash=context_hash,
            cache_key=cache_key,
            phase_timings=phase_timings,
            check_step=check_early_step,
        )
        if delta_result.snapshot is not None:
            self._raise_if_orders_refresh_cancelled(
                context=context, cache_key=cache_key, request_id=trace_id,
                source=source, priority=priority, context_hash=context_hash,
                generation=0, started=started, step="before_cached_handoff",
                cancel_check=cancel_check, deadline=deadline,
            )
            return delta_result.snapshot
        delta_attempted = delta_result.delta_attempted
        delta_applied = delta_result.delta_applied
        delta_failure_reason = delta_result.delta_failure_reason
        delta_time_ms = delta_result.delta_time_ms
        committed_change_id = self._post_finalize_commit_floor(
            context, source=source, force_refresh=force_refresh, committed_change_id=committed_change_id,
        )
        required_version = max(int(delta_result.required_version or 0), committed_change_id)

        with self._orders_cache_lock:
            stale_version = int(self._orders_stale_versions.get(cache_key) or 0)
            stale_snapshot_for_validation = self._orders_stale_snapshots.get(cache_key)
            full_cache_epoch = int(self._orders_cache_epochs.get(cache_key) or 0)
        active_guard = self._begin_orders_refresh(
            context=context,
            context_hash=context_hash,
            request_id=trace_id,
            source=source,
            priority=priority,
            done_event=done_event,
            committed_change_id=committed_change_id,
        )
        if not active_guard["started"]:
            coalesced = self._coalesced_orders_snapshot(
                context=context,
                active=active_guard,
                source=source,
                priority=priority,
                started=started,
                request_id=trace_id,
                required_version=required_version,
                deadline=deadline,
            )
            self._raise_if_orders_refresh_cancelled(
                context=context, cache_key=cache_key, request_id=trace_id,
                source=source, priority=priority, context_hash=context_hash,
                generation=0, started=started, step="before_coalesced_handoff",
                cancel_check=cancel_check, deadline=deadline,
            )
            if coalesced is not None:
                return coalesced
            raise TimeoutError(
                f"Orders refresh already active and no cached snapshot is available context_hash={context_hash}"
            )

        generation = int(active_guard.get("generation") or 0)
        try:
            self._raise_if_orders_refresh_cancelled(
                context=context,
                cache_key=cache_key,
                request_id=trace_id,
                source=source,
                priority=priority,
                context_hash=context_hash,
                generation=generation,
                started=started,
                step="before_build_orders_snapshot",
                cancel_check=cancel_check,
                deadline=deadline,
            )
            load_slot_wait_started = time.perf_counter()
            with self._load_slot(
                priority=priority,
                scope="orders",
                context_hash=context_hash,
                source=source,
                timeout_sec=max(0.000001, deadline - time.perf_counter()),
                trace_id=trace_id,
            ):
                phase_timings.load_slot_wait_ms = (
                    time.perf_counter() - load_slot_wait_started
                ) * 1000.0
                snapshot, fallback_used = self._build_orders_snapshot_with_retry(
                    context, source=source, priority=priority, trace_id=trace_id,
                    generation=generation, started=started, deadline=deadline,
                    already_retried=_retry, phase_timings=phase_timings,
                    step_state=step_state, cancel_check=cancel_check,
                )
        except OrdersRefreshCancelled:
            # A service may cancel directly, before the observer retires the
            # refresh. Do not leave that request available for coalescing.
            with self._orders_refresh_lock:
                active = self._orders_active_refreshes.get(cache_key)
                if active and active.get("request_id") == trace_id:
                    self._retire_orders_refresh_locked(
                        cache_key, active, status="cancelled",
                        reason="build_snapshot_cancelled", set_done=True,
                    )
            raise
        except Exception:
            self._expire_orders_refresh(
                context.cache_key(),
                request_id=trace_id,
                reason="build_snapshot_error",
                context_hash=context_hash,
            )
            raise

        internal_step_started = self._record_orders_internal_step_start(
            step_state,
            "content_hash_finalize",
            admission_id=context.admission_id,
            source=source,
            context_hash=context_hash,
            trace_id=trace_id,
            generation=generation,
            cache_key=cache_key,
        )
        try:
            self._raise_if_orders_refresh_cancelled(
                context=context,
                cache_key=cache_key,
                request_id=trace_id,
                source=source,
                priority=priority,
                context_hash=context_hash,
                generation=generation,
                started=started,
                step="before_content_hash_finalize",
                cancel_check=cancel_check,
                deadline=deadline,
            )
            frozen_snapshot = self._finalize_snapshot(
                snapshot=snapshot,
                scope="orders_tab",
                tab_name="orders",
                cache_key=cache_key,
                context_hash=context_hash,
                role=context.role,
                mode=context.mode,
                source_db=context.source_db,
                variant=context.variant,
                load_strategy="orders_snapshot",
                load_trace_id=trace_id,
                source=source,
                stale=False,
                invalidate_reason=None,
                generation=generation,
            )
        except OrdersRefreshCancelled:
            self._record_orders_internal_step_end(
                step_state,
                "content_hash_finalize",
                internal_step_started,
                admission_id=context.admission_id,
                source=source,
                context_hash=context_hash,
                trace_id=trace_id,
                generation=generation,
                status="cancelled",
                cache_key=cache_key,
            )
            raise
        except Exception:
            self._record_orders_internal_step_end(
                step_state,
                "content_hash_finalize",
                internal_step_started,
                admission_id=context.admission_id,
                source=source,
                context_hash=context_hash,
                trace_id=trace_id,
                generation=generation,
                status="error",
                cache_key=cache_key,
            )
            self._expire_orders_refresh(
                cache_key,
                request_id=trace_id,
                reason="content_hash_finalize_error",
                context_hash=context_hash,
            )
            raise
        self._record_orders_internal_step_end(
            step_state,
            "content_hash_finalize",
            internal_step_started,
            admission_id=context.admission_id,
            source=source,
            context_hash=context_hash,
            trace_id=trace_id,
            generation=generation,
            cache_key=cache_key,
        )
        phase_timings.finalize_ms += (time.perf_counter() - internal_step_started) * 1000.0

        retired_refresh = self._is_orders_refresh_retired(trace_id)
        retired_status = str((retired_refresh or {}).get("status") or "")
        if retired_status in {"poisoned", "expired", "superseded", "cancelled"}:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            logger.warning(
                "[ReadCoordinator] orders_refresh_late_result_ignored admission_id=%s source=%s context_hash=%s trace_id=%s generation=%s retired_status=%s",
                context.admission_id,
                source,
                context_hash,
                trace_id,
                generation,
                retired_status,
            )
            record_metric(
                "orders_refresh_late_result_ignored",
                1,
                admission_id=context.admission_id,
                source=self._orders_metric_source(source, cache_hit=False),
                request_source=self._normalize_orders_request_source(source),
                context_hash=context_hash,
                trace_id=trace_id,
                request_id=trace_id,
                generation=generation,
                retired_status=retired_status,
                elapsed_ms=round(elapsed_ms, 3),
                last_started_step=(retired_refresh or {}).get("last_started_step"),
                last_finished_step=(retired_refresh or {}).get("last_finished_step"),
            )
            self._record_orders_load_telemetry(
                source=source,
                cache_hit=False,
                delta_applied=bool(delta_applied),
                delta_failure_reason=delta_failure_reason,
                delta_time_ms=delta_time_ms,
                elapsed_ms=elapsed_ms,
                fallback_after_delta=bool(delta_attempted and not delta_applied),
                admission_id=context.admission_id,
                context_hash=context_hash,
                trace_id=trace_id,
                priority=priority,
                fallback_used=fallback_used,
                base="late_ignored",
                version=int(frozen_snapshot.get("version") or 0),
                generation=generation,
                phase_timings=phase_timings,
            )
            self._raise_if_orders_refresh_cancelled(
                context=context,
                cache_key=cache_key,
                request_id=trace_id,
                source=source,
                priority=priority,
                context_hash=context_hash,
                generation=generation,
                started=started,
                step="before_store_apply_handoff",
                cancel_check=cancel_check,
                deadline=deadline,
            )
            raise OrdersRefreshCancelled(
                f"orders refresh retired before store/apply handoff: "
                f"request_id={trace_id} context_hash={context_hash} retired_status={retired_status}"
            )

        if stale_version > 0:
            new_version = int(frozen_snapshot.get("version") or 0)
            if new_version <= stale_version:
                if self._orders_snapshot_content_changed(stale_snapshot_for_validation, frozen_snapshot):
                    logger.warning(
                        "[ReadCoordinator] version_violation_content_changed scope=orders admission_id=%s old_version=%s new_version=%s context_hash=%s trace_id=%s action=accept_snapshot",
                        context.admission_id,
                        stale_version,
                        new_version,
                        context_hash,
                        trace_id,
                    )
                else:
                    logger.info(
                        "[ReadCoordinator] version_unchanged scope=orders admission_id=%s old_version=%s new_version=%s context_hash=%s trace_id=%s action=accept_snapshot",
                        context.admission_id,
                        stale_version,
                        new_version,
                        context_hash,
                        trace_id,
                    )

        apply_handoff_started = time.perf_counter()
        self._raise_if_orders_refresh_cancelled(
            context=context,
            cache_key=cache_key,
            request_id=trace_id,
            source=source,
            priority=priority,
            context_hash=context_hash,
            generation=generation,
            started=started,
            step="before_store_apply_handoff",
            cancel_check=cancel_check,
            deadline=deadline,
        )
        try:
            if context.mode == "live":
                stored = self._store_orders_tab(
                    context,
                    frozen_snapshot,
                    expected_epoch=full_cache_epoch,
                    refresh_request_id=trace_id,
                    required_version=required_version,
                )
                if not stored:
                    newer_snapshot = self.get_cached_tab(context)
                    if (
                        newer_snapshot is None
                        or int(newer_snapshot.get("version") or 0) < required_version
                    ):
                        raise OrdersRefreshCancelled(
                            f"orders snapshot rejected below required version context_hash={context_hash}"
                        )
                    frozen_snapshot = newer_snapshot
        except Exception:
            self._expire_orders_refresh(
                cache_key,
                request_id=trace_id,
                reason="store_snapshot_error",
                context_hash=context_hash,
            )
            raise
        phase_timings.apply_handoff_ms = (
            time.perf_counter() - apply_handoff_started
        ) * 1000.0

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        phase_fields = phase_timings.metric_fields()
        logger.info(
            "[ReadCoordinator] orders_load_time_ms=%.2f orders_cache_hit=0 orders_source=%s orders_fallback=%s orders_delta_applied=%s orders_delta_failed=%s orders_delta_time_ms=%.2f orders_fallback_after_delta=%s context_hash=%s trace_id=%s priority=%s version=%s cache_lookup_ms=%.2f version_probe_ms=%.2f delta_attempt_ms=%.2f load_slot_wait_ms=%.2f full_build_ms=%.2f finalize_ms=%.2f apply_handoff_ms=%.2f",
            elapsed_ms,
            source,
            fallback_used,
            delta_applied,
            delta_failure_reason,
            delta_time_ms,
            int(delta_attempted and not delta_applied),
            context_hash,
            trace_id,
            self._normalize_priority(priority),
            frozen_snapshot.get("version"),
            phase_fields["cache_lookup_ms"],
            phase_fields["version_probe_ms"],
            phase_fields["delta_attempt_ms"],
            phase_fields["load_slot_wait_ms"],
            phase_fields["full_build_ms"],
            phase_fields["finalize_ms"],
            phase_fields["apply_handoff_ms"],
        )
        self._record_orders_load_telemetry(
            source=source,
            cache_hit=False,
            delta_applied=bool(delta_applied),
            delta_failure_reason=delta_failure_reason,
            delta_time_ms=delta_time_ms,
            elapsed_ms=elapsed_ms,
            fallback_after_delta=bool(delta_attempted and not delta_applied),
            admission_id=context.admission_id,
            context_hash=context_hash,
            trace_id=trace_id,
            priority=priority,
            fallback_used=fallback_used,
            base="fresh",
            version=int(frozen_snapshot.get("version") or 0),
            generation=generation,
            phase_timings=phase_timings,
        )
        self._finish_orders_refresh(context.cache_key(), request_id=trace_id)
        return frozen_snapshot

    def _build_orders_snapshot_with_retry(
        self,
        context: OrdersContext,
        *,
        source: str,
        priority: str,
        trace_id: str,
        generation: int,
        started: float,
        deadline: float,
        already_retried: bool,
        phase_timings: OrdersLoadPhaseTimings,
        step_state: dict[str, Any],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Tuple[Any, int]:
        context_hash = context.hash()
        cache_key = context.cache_key()
        fallback_used = 0
        observer = self._orders_step_observer(
            step_state, cache_key=cache_key, request_id=trace_id, cancel_check=cancel_check,
            cancel_context={
                "context": context, "cache_key": cache_key, "request_id": trace_id,
                "source": source, "priority": priority, "context_hash": context_hash,
                "generation": generation, "started": started, "deadline": deadline,
            },
        )

        def measured_observer(event, step, fields):
            if event == "end" and step == "read_scoped_snapshot":
                phase_timings.read_scoped_snapshot_ms += max(0.0, float(fields.get("elapsed_ms") or 0.0))
            observer(event, step, fields)

        try:
            self._raise_if_orders_refresh_cancelled(
                context=context,
                cache_key=cache_key,
                request_id=trace_id,
                source=source,
                priority=priority,
                context_hash=context_hash,
                generation=generation,
                started=started,
                step="before_build_orders_snapshot",
                cancel_check=cancel_check,
                deadline=deadline,
            )
            build_started = time.perf_counter()
            with orders_snapshot_caller(
                "read_coordinator",
                context_hash=context_hash,
                request_source=source,
                step_observer=measured_observer,
            ):
                snapshot = self.remcard_service.build_orders_snapshot(
                    context.admission_id,
                    context.shift_date,
                    only_committed=(context.variant == "committed"),
                    include_change_cursor=True,
                )
            build_elapsed_ms = (time.perf_counter() - build_started) * 1000.0
            phase_timings.full_build_ms += build_elapsed_ms
            logger.info(
                "[ReadCoordinator] build_orders_snapshot_time_ms=%.2f path=read_coordinator admission_id=%s source=%s context_hash=%s trace_id=%s generation=%s",
                build_elapsed_ms,
                context.admission_id,
                source,
                context_hash,
                trace_id,
                generation,
            )
            record_metric(
                "build_orders_snapshot_time_ms",
                round(build_elapsed_ms, 3),
                admission_id=context.admission_id,
                source=self._orders_metric_source(source, cache_hit=False),
                path="read_coordinator",
                attempt=1,
                context_hash=context_hash,
                trace_id=trace_id,
                request_id=trace_id,
                generation=generation,
                status="ok",
            )
        except OrdersRefreshCancelled:
            raise
        except Exception as exc:
            failed_elapsed_ms = (time.perf_counter() - build_started) * 1000.0 if "build_started" in locals() else 0.0
            phase_timings.full_build_ms += failed_elapsed_ms
            record_metric(
                "build_orders_snapshot_time_ms",
                round(failed_elapsed_ms, 3),
                admission_id=context.admission_id,
                source=self._orders_metric_source(source, cache_hit=False),
                path="read_coordinator",
                attempt=1,
                context_hash=context_hash,
                trace_id=trace_id,
                request_id=trace_id,
                generation=generation,
                status="error",
            )
            logger.exception(
                "[ReadCoordinator] coordinator_fail scope=orders admission_id=%s source=%s priority=%s context_hash=%s trace_id=%s generation=%s reason=build_orders_snapshot_failed",
                context.admission_id,
                source,
                self._normalize_priority(priority),
                context_hash,
                trace_id,
                generation,
            )
            retry_allowed = self._record_orders_snapshot_retry_decision(
                exc, request_id=trace_id, context_hash=context_hash,
                started=started, deadline=deadline, already_retried=already_retried,
                cancel_check=cancel_check,
            )
            self._raise_if_orders_refresh_cancelled(
                context=context,
                cache_key=cache_key,
                request_id=trace_id,
                source=source,
                priority=priority,
                context_hash=context_hash,
                generation=generation,
                started=started,
                step="before_legacy_fallback",
                cancel_check=cancel_check,
                deadline=deadline,
            )
            if not retry_allowed:
                raise
            fallback_used = 1
            fallback_started = time.perf_counter()
            fallback_status = "error"
            try:
                with orders_snapshot_caller(
                    "legacy_fallback",
                    context_hash=context_hash,
                    request_source=source,
                    step_observer=measured_observer,
                ):
                    snapshot = self.remcard_service.build_orders_snapshot(
                        context.admission_id,
                        context.shift_date,
                        only_committed=(context.variant == "committed"),
                        include_change_cursor=True,
                    )
                fallback_status = "ok"
            except OrdersSnapshotCancelled:
                fallback_status = "cancelled"
                raise
            finally:
                fallback_elapsed_ms = (time.perf_counter() - fallback_started) * 1000.0
                phase_timings.full_build_ms += fallback_elapsed_ms
                record_metric(
                    "build_orders_snapshot_time_ms",
                    round(fallback_elapsed_ms, 3),
                    admission_id=context.admission_id,
                    source=self._orders_metric_source(source, cache_hit=False),
                    path="legacy_fallback",
                    context_hash=context_hash,
                    trace_id=trace_id,
                    request_id=trace_id,
                    generation=generation,
                    status=fallback_status,
                    attempt=2,
                )
            logger.warning(
                "[ReadCoordinator] fallback_to_legacy scope=orders admission_id=%s source=%s priority=%s context_hash=%s trace_id=%s generation=%s reason=build_orders_snapshot_failed",
                context.admission_id,
                source,
                self._normalize_priority(priority),
                context_hash,
                trace_id,
                generation,
            )
        return snapshot, fallback_used

    def _load_orders_cached_or_delta(
        self,
        *,
        context: OrdersContext,
        source: str,
        priority: str,
        force_refresh: bool,
        started: float,
        trace_id: str,
        context_hash: str,
        cache_key: Tuple[Any, ...],
        phase_timings: OrdersLoadPhaseTimings,
        check_step: Optional[Callable[[str], None]] = None,
    ) -> OrdersCachedDeltaResult:
        cache_epoch = self._capture_orders_cache_epoch(cache_key)
        cache_lookup_started = time.perf_counter()
        base_snapshot, delta_base = self._orders_base_snapshot(
            context=context,
            force_refresh=force_refresh,
            cache_key=cache_key,
            context_hash=context_hash,
            trace_id=trace_id,
        )
        phase_timings.cache_lookup_ms = (
            time.perf_counter() - cache_lookup_started
        ) * 1000.0
        if base_snapshot is None or force_refresh:
            return OrdersCachedDeltaResult(delta_base=delta_base)

        if check_step is not None:
            check_step("before_orders_read_scope")

        # Reuse only the connection, not a transaction or a snapshot cursor:
        # later SELECTs must still observe writes committed after the probe.
        db = getattr(getattr(self.remcard_service, "orders_dao", None), "db", None)
        read_scope = getattr(db, "central_read_scope", None)
        version_probe_started = time.perf_counter()
        with ExitStack() as scopes:
            if callable(read_scope):
                try:
                    scopes.enter_context(read_scope("orders_cache_delta"))
                except OrdersRefreshCancelled:
                    raise
                except Exception:
                    # Scope setup is optional: the authoritative probe retains
                    # its own retry/local-fallback policy when opening fails.
                    logger.debug("Orders read connection reuse unavailable", exc_info=True)
            return self._load_orders_current_or_delta(
                context=context,
                base_snapshot=base_snapshot,
                delta_base=delta_base,
                cache_epoch=cache_epoch,
                version_probe_started=version_probe_started,
                source=source,
                priority=priority,
                started=started,
                trace_id=trace_id,
                context_hash=context_hash,
                phase_timings=phase_timings,
                check_step=check_step,
            )

    def _load_orders_current_or_delta(
        self,
        *,
        context: OrdersContext,
        base_snapshot,
        delta_base: str,
        cache_epoch: int,
        version_probe_started: float,
        source: str,
        priority: str,
        started: float,
        trace_id: str,
        context_hash: str,
        phase_timings: OrdersLoadPhaseTimings,
        check_step: Optional[Callable[[str], None]] = None,
    ) -> OrdersCachedDeltaResult:
        # Keep cache lookup memory-only and perform exactly one authoritative
        # freshness probe for this early path.  The result is reused as the
        # delta cursor floor and is never replaced by a monitor cursor.
        if check_step is not None:
            check_step("before_orders_version_probe")
        current_change_id = self._get_orders_current_change_id(context)
        phase_timings.version_probe_ms = (
            time.perf_counter() - version_probe_started
        ) * 1000.0
        if check_step is not None:
            check_step("after_orders_version_probe")
        base_version = int(base_snapshot.get("version") or 0)
        if current_change_id <= base_version:
            accepted_snapshot = self._resolve_orders_early_snapshot(
                context,
                base_snapshot,
                expected_epoch=cache_epoch,
            )
            if accepted_snapshot is None:
                return OrdersCachedDeltaResult(
                    delta_failure_reason="cache_epoch_changed",
                    delta_base=delta_base,
                    required_version=current_change_id,
                )
            if context.mode == "live" and delta_base != "cache":
                if check_step is not None:
                    check_step("before_current_orders_store")
                stored = self._store_orders_tab(
                    context,
                    accepted_snapshot,
                    expected_epoch=cache_epoch,
                    check_step=check_step,
                )
                if not stored:
                    accepted_snapshot = self.get_cached_tab(context)
                    if accepted_snapshot is None:
                        return OrdersCachedDeltaResult(
                            delta_failure_reason="cache_epoch_changed",
                            delta_base=delta_base,
                            required_version=current_change_id,
                        )
            if check_step is not None:
                check_step("before_current_orders_handoff")
            return self._orders_current_base_result(
                context=context,
                base_snapshot=accepted_snapshot,
                delta_base=delta_base,
                source=source,
                priority=priority,
                started=started,
                trace_id=trace_id,
                context_hash=context_hash,
                phase_timings=phase_timings,
                required_version=current_change_id,
            )

        stale_age_sec = self._snapshot_age_sec(base_snapshot)
        stale_skip_reason = self._orders_delta_stale_skip_reason(delta_base, stale_age_sec)
        if stale_skip_reason:
            logger.info(
                "[ReadCoordinator] orders_delta_skip reason=%s threshold_sec=%.2f context_hash=%s trace_id=%s priority=%s base=%s",
                stale_skip_reason,
                READ_ORDERS_DELTA_STALE_THRESHOLD_SEC,
                context_hash,
                trace_id,
                self._normalize_priority(priority),
                delta_base,
            )
            return OrdersCachedDeltaResult(
                delta_attempted=True,
                delta_failure_reason=stale_skip_reason,
                delta_base=delta_base,
                required_version=current_change_id,
            )

        result = self._try_orders_delta_result(
            context=context,
            base_snapshot=base_snapshot,
            current_change_id=current_change_id,
            delta_base=delta_base,
            source=source,
            priority=priority,
            started=started,
            trace_id=trace_id,
            context_hash=context_hash,
            expected_epoch=cache_epoch,
            phase_timings=phase_timings,
            check_step=check_step,
        )
        if result.required_version <= 0:
            result = OrdersCachedDeltaResult(
                snapshot=result.snapshot,
                delta_attempted=result.delta_attempted,
                delta_applied=result.delta_applied,
                delta_failure_reason=result.delta_failure_reason,
                delta_time_ms=result.delta_time_ms,
                delta_base=result.delta_base,
                required_version=current_change_id,
            )
        return result

    def _orders_base_snapshot(
        self,
        *,
        context: OrdersContext,
        force_refresh: bool,
        cache_key: Tuple[Any, ...],
        context_hash: str,
        trace_id: str,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        if context.mode != "live" or force_refresh:
            return None, "none"

        cached = self.get_cached_tab(context)
        if cached is not None:
            return cached, "cache"

        with self._orders_cache_lock:
            stale = self._orders_stale_snapshots.get(cache_key)
        if stale is not None:
            logger.info(
                "[ReadCoordinator] orders_cache_lookup hit=0 stale_base=1 context_hash=%s trace_id=%s",
                context_hash,
                stale.get("load_trace_id") or trace_id,
            )
            return stale, "stale_base"
        return None, "none"

    def _orders_current_base_result(
        self,
        *,
        context: OrdersContext,
        base_snapshot: Dict[str, Any],
        delta_base: str,
        source: str,
        priority: str,
        started: float,
        trace_id: str,
        context_hash: str,
        phase_timings: OrdersLoadPhaseTimings,
        required_version: int,
    ) -> OrdersCachedDeltaResult:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        result_trace_id = base_snapshot.get("load_trace_id") or trace_id
        phase_fields = phase_timings.metric_fields()
        logger.info(
            "[ReadCoordinator] orders_load_time_ms=%.2f orders_cache_hit=1 orders_source=%s orders_fallback=0 orders_delta_applied=0 orders_delta_failed=0 orders_delta_time_ms=0.00 orders_fallback_after_delta=0 context_hash=%s trace_id=%s priority=%s base=%s version=%s cache_lookup_ms=%.2f version_probe_ms=%.2f delta_attempt_ms=%.2f load_slot_wait_ms=%.2f full_build_ms=%.2f finalize_ms=%.2f apply_handoff_ms=%.2f",
            elapsed_ms,
            source,
            context_hash,
            result_trace_id,
            self._normalize_priority(priority),
            delta_base,
            base_snapshot.get("version"),
            phase_fields["cache_lookup_ms"],
            phase_fields["version_probe_ms"],
            phase_fields["delta_attempt_ms"],
            phase_fields["load_slot_wait_ms"],
            phase_fields["full_build_ms"],
            phase_fields["finalize_ms"],
            phase_fields["apply_handoff_ms"],
        )
        self._record_orders_load_telemetry(
            source=source,
            cache_hit=True,
            delta_applied=False,
            delta_failure_reason="0",
            delta_time_ms=0.0,
            elapsed_ms=elapsed_ms,
            fallback_after_delta=False,
            admission_id=context.admission_id,
            context_hash=context_hash,
            trace_id=result_trace_id,
            request_id=trace_id,
            priority=priority,
            fallback_used=0,
            base=delta_base,
            version=int(base_snapshot.get("version") or 0),
            phase_timings=phase_timings,
        )
        return OrdersCachedDeltaResult(
            snapshot=base_snapshot,
            delta_base=delta_base,
            required_version=required_version,
        )

    def _orders_delta_stale_skip_reason(self, delta_base: str, stale_age_sec: Optional[float]) -> str:
        if delta_base != "stale_base" or stale_age_sec is None:
            return ""
        if stale_age_sec <= READ_ORDERS_DELTA_STALE_THRESHOLD_SEC:
            return ""
        return f"stale_base_age_exceeded:{stale_age_sec:.2f}"

    def _try_orders_delta_result(
        self,
        *,
        context: OrdersContext,
        base_snapshot: Dict[str, Any],
        current_change_id: int,
        delta_base: str,
        source: str,
        priority: str,
        started: float,
        trace_id: str,
        context_hash: str,
        expected_epoch: int,
        phase_timings: OrdersLoadPhaseTimings,
        check_step: Optional[Callable[[str], None]] = None,
    ) -> OrdersCachedDeltaResult:
        delta_started = time.perf_counter()
        try:
            delta_snapshot, delta_published = self._try_apply_orders_delta(
                context=context,
                base_snapshot=base_snapshot,
                current_change_id=current_change_id,
                source=source,
                trace_id=trace_id,
                expected_epoch=expected_epoch,
                phase_timings=phase_timings,
                check_step=check_step,
            )
        except OrdersRefreshCancelled:
            raise
        except Exception as exc:
            return self._orders_delta_failure_result(
                exc=exc,
                delta_started=delta_started,
                delta_base=delta_base,
                priority=priority,
                trace_id=trace_id,
                context_hash=context_hash,
                phase_timings=phase_timings,
            )

        delta_time_ms = (time.perf_counter() - delta_started) * 1000.0
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        result_trace_id = delta_snapshot.get("load_trace_id") or trace_id
        delta_applied = int(bool(delta_published) and delta_snapshot.get("load_strategy") != "orders_cursor_advance")
        delta_failure_reason = "0"
        metric_base = delta_base if delta_published else "accepted_newer"
        phase_fields = phase_timings.metric_fields()
        logger.info(
            "[ReadCoordinator] orders_load_time_ms=%.2f orders_cache_hit=1 orders_source=%s orders_fallback=0 orders_delta_applied=%s orders_delta_failed=%s orders_delta_time_ms=%.2f orders_fallback_after_delta=0 context_hash=%s trace_id=%s priority=%s base=%s version=%s cache_lookup_ms=%.2f version_probe_ms=%.2f delta_attempt_ms=%.2f load_slot_wait_ms=%.2f full_build_ms=%.2f finalize_ms=%.2f apply_handoff_ms=%.2f",
            elapsed_ms,
            source,
            delta_applied,
            delta_failure_reason,
            delta_time_ms,
            context_hash,
            result_trace_id,
            self._normalize_priority(priority),
            metric_base,
            delta_snapshot.get("version"),
            phase_fields["cache_lookup_ms"],
            phase_fields["version_probe_ms"],
            phase_fields["delta_attempt_ms"],
            phase_fields["load_slot_wait_ms"],
            phase_fields["full_build_ms"],
            phase_fields["finalize_ms"],
            phase_fields["apply_handoff_ms"],
        )
        self._record_orders_load_telemetry(
            source=source,
            cache_hit=True,
            delta_applied=bool(delta_applied),
            delta_failure_reason=delta_failure_reason,
            delta_time_ms=delta_time_ms,
            elapsed_ms=elapsed_ms,
            fallback_after_delta=False,
            admission_id=context.admission_id,
            context_hash=context_hash,
            trace_id=result_trace_id,
            request_id=trace_id,
            priority=priority,
            fallback_used=0,
            base=metric_base,
            version=int(delta_snapshot.get("version") or 0),
            phase_timings=phase_timings,
        )
        return OrdersCachedDeltaResult(
            snapshot=delta_snapshot,
            delta_attempted=True,
            delta_applied=delta_applied,
            delta_failure_reason="0",
            delta_time_ms=delta_time_ms,
            delta_base=metric_base,
            required_version=current_change_id,
        )

    def _orders_delta_failure_result(
        self,
        *,
        exc: Exception,
        delta_started: float,
        delta_base: str,
        priority: str,
        trace_id: str,
        context_hash: str,
        phase_timings: Optional[OrdersLoadPhaseTimings] = None,
    ) -> OrdersCachedDeltaResult:
        delta_time_ms = (time.perf_counter() - delta_started) * 1000.0
        if phase_timings is not None and phase_timings.delta_attempt_ms <= 0:
            phase_timings.delta_attempt_ms = delta_time_ms
        delta_failure_reason = str(exc) or exc.__class__.__name__
        logger.log(
            self._orders_delta_fallback_log_level(delta_failure_reason),
            "[ReadCoordinator] orders_delta_applied=0 orders_delta_failed=%s orders_delta_time_ms=%.2f orders_fallback_after_delta=1 context_hash=%s trace_id=%s priority=%s base=%s",
            delta_failure_reason,
            delta_time_ms,
            context_hash,
            trace_id,
            self._normalize_priority(priority),
            delta_base,
        )
        return OrdersCachedDeltaResult(
            delta_attempted=True,
            delta_failure_reason=delta_failure_reason,
            delta_time_ms=delta_time_ms,
            delta_base=delta_base,
            required_version=int(getattr(exc, "required_version", 0)),
        )

    def get_cached_tab(self, context: OrdersContext, *, allow_stale: bool = False):
        cache_key = context.cache_key()
        with self._orders_cache_lock:
            snapshot = self._orders_tab_cache.get(cache_key)
            if snapshot is not None:
                self._orders_tab_cache.move_to_end(cache_key)
        if snapshot is None:
            logger.info(
                "[ReadCoordinator] orders_cache_lookup hit=0 stale=0 context_hash=%s",
                context.hash(),
            )
            return None
        is_stale = bool(snapshot.get("stale"))
        logger.info(
            "[ReadCoordinator] orders_cache_lookup hit=1 stale=%s context_hash=%s trace_id=%s",
            int(is_stale),
            context.hash(),
            snapshot.get("load_trace_id"),
        )
        if is_stale and not allow_stale:
            return None
        return snapshot

    def _capture_orders_cache_epoch(self, cache_key) -> int:
        with self._orders_cache_lock:
            return int(self._orders_cache_epochs.get(cache_key) or 0)

    @contextmanager
    def _orders_cache_read(self, cache_key):
        # Early cache/delta work precedes active-refresh registration. Keep its
        # fence alive through LRU eviction until the whole load has settled.
        with self._orders_cache_lock:
            self._orders_reads_inflight[cache_key] = self._orders_reads_inflight.get(cache_key, 0) + 1
        try:
            yield
        finally:
            with self._orders_cache_lock:
                remaining = self._orders_reads_inflight[cache_key] - 1
                if remaining:
                    self._orders_reads_inflight[cache_key] = remaining
                else:
                    self._orders_reads_inflight.pop(cache_key, None)
                    if cache_key not in self._orders_tab_cache and cache_key not in self._orders_stale_snapshots:
                        self._orders_cache_epochs.pop(cache_key, None)
                        self._orders_stale_versions.pop(cache_key, None)

    def _evict_orders_cache_state_unlocked(self, cache_key, snapshot) -> None:
        self._orders_stale_snapshots.pop(cache_key, None)
        if self._orders_reads_inflight.get(cache_key, 0):
            self._orders_stale_versions[cache_key] = max(
                int(self._orders_stale_versions.get(cache_key) or 0),
                int((snapshot or {}).get("version") or 0),
            )
        else:
            self._orders_stale_versions.pop(cache_key, None)
            self._orders_cache_epochs.pop(cache_key, None)

    def _bump_orders_cache_epoch_unlocked(self, cache_key) -> int:
        next_epoch = int(self._orders_cache_epochs.get(cache_key) or 0) + 1
        self._orders_cache_epochs[cache_key] = next_epoch
        return next_epoch

    def _resolve_orders_early_snapshot(
        self,
        context: OrdersContext,
        candidate,
        *,
        expected_epoch: int,
    ):
        cache_key = context.cache_key()
        candidate_version = int((candidate or {}).get("version") or 0)
        with self._orders_cache_lock:
            current_epoch = int(self._orders_cache_epochs.get(cache_key) or 0)
            current = self._orders_tab_cache.get(cache_key)
            current_version = int((current or {}).get("version") or 0)
            required_version = max(
                current_version,
                int(self._orders_stale_versions.get(cache_key) or 0),
            )
            if current_epoch != int(expected_epoch) or candidate_version < required_version:
                if current is not None and current_version >= candidate_version:
                    logger.info(
                        "[ReadCoordinator] orders_early_result_fenced context_hash=%s "
                        "candidate_version=%s accepted_version=%s expected_epoch=%s current_epoch=%s",
                        context.hash(),
                        candidate_version,
                        current_version,
                        expected_epoch,
                        current_epoch,
                    )
                    return current
                return None
            return candidate

    def get_cached_or_stale_orders_tab(self, context: OrdersContext):
        cached = self.get_cached_tab(context, allow_stale=True)
        if cached is not None:
            return cached
        with self._orders_cache_lock:
            stale = self._orders_stale_snapshots.get(context.cache_key())
        if stale is not None:
            logger.info(
                "[ReadCoordinator] orders_cache_lookup hit=0 stale_base=1 context_hash=%s trace_id=%s",
                context.hash(),
                stale.get("load_trace_id"),
            )
        return stale

    def invalidate_tab(self, context: OrdersContext, reason: str) -> None:
        cache_key = context.cache_key()
        with self._orders_cache_lock:
            self._bump_orders_cache_epoch_unlocked(cache_key)
            snapshot = self._orders_tab_cache.pop(cache_key, None)
            if snapshot is not None:
                self._orders_stale_snapshots[cache_key] = snapshot
            old_version = int((snapshot or {}).get("version") or self._orders_stale_versions.get(cache_key) or 0)
            if old_version > 0:
                self._orders_stale_versions[cache_key] = old_version
            self._drop_orders_cache_index(context)
        logger.info(
            "[ReadCoordinator] orders_invalidate reason=%s old_version=%s context_hash=%s cache_present=%s stale_base_saved=%s",
            str(reason or "unknown"),
            old_version,
            context.hash(),
            int(snapshot is not None),
            int(snapshot is not None),
        )

    @staticmethod
    def _orders_key_matches_scope(cache_key, admission_id: int, shift_key: Optional[str]) -> bool:
        try:
            if int(cache_key[1]) != int(admission_id):
                return False
            return shift_key is None or str(cache_key[2]) == str(shift_key)
        except (IndexError, TypeError, ValueError):
            return False

    def orders_commit_read_active(self, context: OrdersContext, cursor: int) -> bool:
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(context.cache_key())
            return bool(cursor > 0 and active and active.get("status") == "active"
                        and active.get("committed_change_id") == cursor)

    def invalidate_orders_for_admission(
        self,
        admission_id: int,
        *,
        reason: str,
        shift_date: Optional[datetime] = None,
        finalize_cursor: int = 0,
    ) -> int:
        """Invalidate all variants except a full read already covering this exact commit."""
        normalized_shift_key = None
        if shift_date is not None:
            normalized_shift_key = OrdersContext._normalize_shift_date(shift_date).isoformat(timespec="seconds")

        with self._orders_cache_lock:
            all_keys = set(self._orders_tab_cache)
            all_keys.update(self._orders_stale_snapshots)
            all_keys.update(self._orders_reads_inflight)
        with self._orders_refresh_lock:
            all_keys.update(self._orders_active_refreshes)
        matching_keys = {
            cache_key
            for cache_key in all_keys
            if self._orders_key_matches_scope(cache_key, admission_id, normalized_shift_key)
        }

        active_refreshes = []
        with self._orders_refresh_lock:
            for cache_key in tuple(matching_keys):
                active = self._orders_active_refreshes.get(cache_key)
                if active is not None:
                    # Пропускаем и отмену, и смену эпохи только для чтения,
                    # запущенного после подтверждения этой версии. Публикация
                    # дополнительно проверяет нижнюю границу в _store_orders_tab.
                    if (reason == "change_log_orders" and finalize_cursor > 0
                            and active.get("committed_change_id") == finalize_cursor):
                        matching_keys.remove(cache_key)
                        continue
                    active_refreshes.append((cache_key, dict(active)))
        for cache_key, active in active_refreshes:
            self._poison_orders_refresh(
                cache_key,
                request_id=str(active.get("request_id") or ""),
                reason=str(reason or "orders_admission_invalidated"),
                context_hash=str(active.get("context_hash") or cache_key[-1]),
            )

        invalidated = 0
        for cache_key in matching_keys:
            with self._orders_cache_lock:
                self._bump_orders_cache_epoch_unlocked(cache_key)
                snapshot = self._orders_tab_cache.pop(cache_key, None)
                if snapshot is not None:
                    self._orders_stale_snapshots[cache_key] = snapshot
                    invalidated += 1
                old_version = int(
                    (snapshot or {}).get("version")
                    or self._orders_stale_versions.get(cache_key)
                    or 0
                )
                if old_version > 0:
                    self._orders_stale_versions[cache_key] = old_version
                self._drop_cache_index_by_key(self._orders_cache_index, cache_key)

        logger.info(
            "[ReadCoordinator] orders_admission_invalidate admission_id=%s shift_key=%s reason=%s "
            "matched_contexts=%s invalidated_cache_entries=%s retired_refreshes=%s",
            admission_id,
            normalized_shift_key or "all",
            str(reason or "unknown"),
            len(matching_keys),
            invalidated,
            len(active_refreshes),
        )
        return invalidated

    def invalidate_all_orders(self, *, reason: str) -> int:
        with self._orders_refresh_lock:
            active_keys = set(self._orders_active_refreshes)
        with self._orders_cache_lock:
            cached_keys = set(self._orders_tab_cache) | set(self._orders_stale_snapshots) | set(self._orders_reads_inflight)
        admission_ids = {
            int(cache_key[1])
            for cache_key in (cached_keys | active_keys)
            if len(cache_key) > 1
        }
        return sum(
            self.invalidate_orders_for_admission(admission_id, reason=reason)
            for admission_id in admission_ids
        )

    def accept_committed_orders_snapshot(self, context: OrdersContext, snapshot) -> MappingProxyType:
        """Publish an authoritative post-write snapshot into the exact UI context."""
        if not isinstance(context, OrdersContext):
            raise TypeError("context must be OrdersContext")
        payload = dict(snapshot or {})
        if int(payload.get("admission_id") or 0) != int(context.admission_id):
            raise ValueError("orders snapshot admission does not match context")
        snapshot_shift = payload.get("shift_date")
        if snapshot_shift is None:
            raise ValueError("orders snapshot shift_date is missing")
        if OrdersContext._normalize_shift_date(snapshot_shift) != context.shift_date:
            raise ValueError("orders snapshot shift does not match context")
        if not bool(payload.get("only_committed", False)):
            raise ValueError("post-write orders snapshot must be committed")

        self.invalidate_orders_for_admission(
            context.admission_id,
            shift_date=context.shift_date,
            reason="orders_write_committed",
        )
        trace_id = str(payload.get("load_trace_id") or self._next_trace_id("orders-commit", context.hash()))
        frozen_snapshot = self._finalize_snapshot(
            snapshot=payload,
            scope="orders_tab",
            tab_name="orders",
            cache_key=context.cache_key(),
            context_hash=context.hash(),
            role=context.role,
            mode=context.mode,
            source_db=context.source_db,
            variant=context.variant,
            load_strategy="commit_snapshot",
            load_trace_id=trace_id,
            source="post_finalize",
            stale=False,
            invalidate_reason=None,
        )
        if context.mode == "live":
            stored = self._store_orders_tab(context, frozen_snapshot)
            if not stored:
                current_snapshot = self.get_cached_tab(context)
                if current_snapshot is None:
                    raise ValueError("committed orders snapshot is below required cache version")
                frozen_snapshot = current_snapshot
        logger.info(
            "[ReadCoordinator] orders_write_snapshot_accepted admission_id=%s role=%s version=%s "
            "context_hash=%s trace_id=%s",
            context.admission_id,
            context.role,
            frozen_snapshot.get("version"),
            context.hash(),
            trace_id,
        )
        return frozen_snapshot

    def record_orders_ui_event(self, event_name: str, *, role: str, context_hash: Optional[str] = None) -> None:
        event = str(event_name or "").strip().lower()
        normalized_role = str(role or "").strip().lower() or "unknown"
        now = time.monotonic()
        with self._orders_telemetry_lock:
            state = self._orders_telemetry
            if state.first_event_monotonic <= 0:
                state.first_event_monotonic = now
                state.first_event_wallclock_ts = datetime.now().isoformat(timespec="seconds")
            state.last_event_monotonic = now
            state.dirty_events += 1
            state.sample_count += 1
            if event == "duplicate_load_prevented":
                state.duplicate_load_prevented += 1
            elif event == "race_reject":
                state.race_reject_count += 1
            elif event == "stale_apply_blocked":
                state.stale_apply_blocked += 1
            self._maybe_log_orders_telemetry_summary_locked()
        logger.info(
            "[ReadCoordinator] orders_ui_event=%s role=%s context_hash=%s",
            event or "unknown",
            normalized_role,
            context_hash or "unknown",
        )

    def get_orders_telemetry_snapshot(self) -> Dict[str, Any]:
        with self._orders_telemetry_lock:
            return self._build_orders_telemetry_snapshot_locked()

    def _get_observed_change_state(self) -> Optional[Tuple[int, int]]:
        getter = getattr(self.remcard_service, "get_observed_change_state", None)
        if not callable(getter):
            return None
        try:
            state = getter()
            if not state:
                return None
            change_id = int(state.get("change_id") or 0)
            state_epoch = int(state.get("state_epoch") or 0)
            refresh_request_seq = int(state.get("refresh_request_seq") or 0)
            refresh_observed_seq = int(state.get("refresh_observed_seq") or 0)
            observed_monotonic = float(state.get("observed_monotonic") or 0.0)
        except Exception as exc:
            logger.debug("[ReadCoordinator] observed_change_state_unavailable error=%s", exc)
            return None
        if observed_monotonic <= 0:
            return None
        if (time.monotonic() - observed_monotonic) > READ_MONITOR_STATE_MAX_AGE_SEC:
            return None
        if refresh_request_seq != refresh_observed_seq:
            return None
        return state_epoch, change_id

    def _cache_validation_covers_monitor(self, cache_key) -> Tuple[bool, Optional[int]]:
        observed = self._get_observed_change_state()
        if observed is None:
            return False, None
        validated = self._cache_version_validation.get(cache_key)
        if not validated:
            return False, observed[1]
        return (
            int(validated[0]) == int(observed[0])
            and int(validated[1]) >= int(observed[1]),
            observed[1],
        )

    def _confirmed_cache_version(self, admission_id: Optional[int]) -> int:
        getter = getattr(self.remcard_service, "get_confirmed_change_id", None)
        if callable(getter):
            return int(getter(admission_id=admission_id))
        return int(self.remcard_service.get_latest_change_id(admission_id=admission_id) or 0)

    def _mark_cache_validated_by_monitor(self, cache_key) -> None:
        observed = self._get_observed_change_state()
        if observed is not None:
            self._cache_version_validation[cache_key] = observed

    def _drop_cache_validation(self, cache_key) -> None:
        self._cache_version_validation.pop(cache_key, None)

    def _patient_snapshot_epoch_state(self):
        """Return lazily initialized epoch state.

        A few regression checks construct the coordinator via ``object.__new__``.
        Keeping this state lazy preserves those narrow test doubles while normal
        application instances still initialize it eagerly in ``__init__``.
        """
        lock = getattr(self, "_patient_snapshot_epoch_lock", None)
        if (
            lock is None
            or not hasattr(self, "_patient_snapshot_admission_epochs")
            or not hasattr(self, "_patient_snapshot_key_epochs")
        ):
            with self._patient_snapshot_epoch_bootstrap_lock:
                lock = getattr(self, "_patient_snapshot_epoch_lock", None)
                if lock is None:
                    lock = threading.RLock()
                    self._patient_snapshot_epoch_lock = lock
                if not hasattr(self, "_patient_snapshot_admission_epochs"):
                    self._patient_snapshot_admission_epochs = {}
                if not hasattr(self, "_patient_snapshot_key_epochs"):
                    self._patient_snapshot_key_epochs = {}
        return (
            lock,
            self._patient_snapshot_admission_epochs,
            self._patient_snapshot_key_epochs,
        )

    @staticmethod
    def _patient_snapshot_epoch_key(namespace: str, cache_key) -> tuple[str, tuple]:
        return str(namespace), tuple(cache_key)

    @staticmethod
    def _patient_snapshot_admission_id(cache_key) -> int:
        try:
            return int(cache_key[1])
        except Exception:
            return 0

    def _capture_patient_snapshot_epoch(self, namespace: str, cache_key) -> tuple[int, int]:
        lock, admission_epochs, key_epochs = self._patient_snapshot_epoch_state()
        admission_id = self._patient_snapshot_admission_id(cache_key)
        epoch_key = self._patient_snapshot_epoch_key(namespace, cache_key)
        with lock:
            return (
                int(admission_epochs.get(admission_id, 0)),
                int(key_epochs.get(epoch_key, 0)),
            )

    def _patient_snapshot_epoch_is_current_unlocked(
        self,
        namespace: str,
        cache_key,
        expected_epoch: tuple[int, int],
    ) -> bool:
        _lock, admission_epochs, key_epochs = self._patient_snapshot_epoch_state()
        admission_id = self._patient_snapshot_admission_id(cache_key)
        epoch_key = self._patient_snapshot_epoch_key(namespace, cache_key)
        return expected_epoch == (
            int(admission_epochs.get(admission_id, 0)),
            int(key_epochs.get(epoch_key, 0)),
        )

    def _bump_patient_snapshot_key_epoch_unlocked(self, namespace: str, cache_key) -> None:
        _lock, _admission_epochs, key_epochs = self._patient_snapshot_epoch_state()
        epoch_key = self._patient_snapshot_epoch_key(namespace, cache_key)
        key_epochs[epoch_key] = int(key_epochs.get(epoch_key, 0)) + 1

    def _bump_patient_snapshot_admission_epoch_unlocked(self, admission_id: int) -> None:
        _lock, admission_epochs, key_epochs = self._patient_snapshot_epoch_state()
        target_admission_id = int(admission_id)
        admission_epochs[target_admission_id] = int(admission_epochs.get(target_admission_id, 0)) + 1

        # A new admission epoch supersedes all exact-key tombstones for that
        # admission, so they can be discarded without admitting an older load.
        for epoch_key in list(key_epochs):
            try:
                key_admission_id = int(epoch_key[1][1])
            except Exception:
                continue
            if key_admission_id == target_admission_id:
                key_epochs.pop(epoch_key, None)

    def _mark_cache_validated_if_epoch_current(
        self,
        namespace: str,
        cache_key,
        expected_epoch: tuple[int, int],
    ) -> None:
        observed = self._get_observed_change_state()
        if observed is None:
            return
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if self._patient_snapshot_epoch_is_current_unlocked(namespace, cache_key, expected_epoch):
                self._cache_version_validation[cache_key] = observed

    @staticmethod
    def _is_current_patient_snapshot_cache(snapshot) -> bool:
        try:
            return int((snapshot or {}).get("snapshot_cache_format_version") or 0) == PATIENT_SNAPSHOT_CACHE_FORMAT_VERSION
        except Exception:
            return False

    def _discard_stale_persistent_patient_snapshot(self, namespace: str, cache_key, snapshot) -> bool:
        if self._is_current_patient_snapshot_cache(snapshot):
            return False
        persistent_snapshot_cache.delete_snapshot(namespace, cache_key)
        logger.info(
            "[ReadCoordinator] discarded stale persistent %s snapshot admission_id=%s version=%s",
            namespace,
            cache_key[1] if len(cache_key) > 1 else "unknown",
            (snapshot or {}).get("version") if isinstance(snapshot, dict) else None,
        )
        return True

    def get_cached_vitals(self, cache_key):
        read_epoch = self._capture_patient_snapshot_epoch("patient_vitals", cache_key)
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if not self._patient_snapshot_epoch_is_current_unlocked("patient_vitals", cache_key, read_epoch):
                return None
            snapshot = self._patient_vitals_cache.get(cache_key)
            if snapshot is not None:
                self._patient_vitals_cache.move_to_end(cache_key)
                return snapshot
        if snapshot is None:
            persisted = persistent_snapshot_cache.load_snapshot("patient_vitals", cache_key)
            if persisted is None:
                return None
            if self._discard_stale_persistent_patient_snapshot("patient_vitals", cache_key, persisted):
                return None
            snapshot = MappingProxyType(dict(persisted or {}))
            if not self._store_patient_vitals_by_key(
                cache_key,
                snapshot,
                persist=False,
                expected_epoch=read_epoch,
            ):
                return None
            logger.info(
                "[ReadCoordinator] patient_vitals persistent_cache_hit=1 admission_id=%s version=%s",
                cache_key[1] if len(cache_key) > 1 else "unknown",
                snapshot.get("version"),
            )
            return snapshot
        return None

    def get_current_cached_vitals(self, cache_key):
        snapshot = self.get_cached_vitals(cache_key)
        if snapshot is None:
            return None

        try:
            admission_id = int(cache_key[1])
            cached_version = int(snapshot.get("version") or 0)
            monitor_current, observed_change_id = self._cache_validation_covers_monitor(cache_key)
            if monitor_current:
                logger.info(
                    "[ReadCoordinator] patient_vitals cache_current=1 admission_id=%s version=%s source=monitor observed_change_id=%s",
                    admission_id,
                    cached_version,
                    observed_change_id,
                )
                return snapshot
            current_version = self._confirmed_cache_version(admission_id)
        except Exception as exc:
            logger.warning(
                "[ReadCoordinator] patient_vitals cache_version_check_failed key=%s error=%s",
                cache_key,
                exc,
            )
            return None

        if current_version <= cached_version:
            self._mark_cache_validated_by_monitor(cache_key)
            logger.info(
                "[ReadCoordinator] patient_vitals cache_current=1 admission_id=%s version=%s source=db",
                admission_id,
                cached_version,
            )
            return snapshot

        self._drop_cache_validation(cache_key)
        logger.info(
            "[ReadCoordinator] patient_vitals cache_stale=1 admission_id=%s cached_version=%s current_version=%s action=preserve_for_swr",
            admission_id,
            cached_version,
            current_version,
        )
        return None

    def get_cached_card(self, cache_key):
        read_epoch = self._capture_patient_snapshot_epoch("patient_card", cache_key)
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if not self._patient_snapshot_epoch_is_current_unlocked("patient_card", cache_key, read_epoch):
                return None
            snapshot = self._patient_card_cache.get(cache_key)
            if snapshot is not None:
                self._patient_card_cache.move_to_end(cache_key)
                return snapshot
        if snapshot is None:
            persisted = persistent_snapshot_cache.load_snapshot("patient_card", cache_key)
            if persisted is None:
                return None
            if self._discard_stale_persistent_patient_snapshot("patient_card", cache_key, persisted):
                return None
            snapshot = MappingProxyType(dict(persisted or {}))
            if not self._store_patient_card_by_key(
                cache_key,
                snapshot,
                persist=False,
                expected_epoch=read_epoch,
            ):
                return None
            logger.info(
                "[ReadCoordinator] patient_card persistent_cache_hit=1 admission_id=%s version=%s",
                cache_key[1] if len(cache_key) > 1 else "unknown",
                snapshot.get("version"),
            )
            return snapshot
        return None

    def get_current_cached_card(self, cache_key):
        snapshot = self.get_cached_card(cache_key)
        if snapshot is None:
            return None

        try:
            admission_id = int(cache_key[1])
            cached_version = int(snapshot.get("version") or 0)
            monitor_current, observed_change_id = self._cache_validation_covers_monitor(cache_key)
            if monitor_current:
                logger.info(
                    "[ReadCoordinator] patient_card cache_current=1 admission_id=%s version=%s source=monitor observed_change_id=%s",
                    admission_id,
                    cached_version,
                    observed_change_id,
                )
                return snapshot
            current_version = self._confirmed_cache_version(admission_id)
        except Exception as exc:
            logger.warning(
                "[ReadCoordinator] patient_card cache_version_check_failed key=%s error=%s",
                cache_key,
                exc,
            )
            return None

        if current_version <= cached_version:
            self._mark_cache_validated_by_monitor(cache_key)
            logger.info(
                "[ReadCoordinator] patient_card cache_current=1 admission_id=%s version=%s source=db",
                admission_id,
                cached_version,
            )
            return snapshot

        self._drop_cache_validation(cache_key)
        logger.info(
            "[ReadCoordinator] patient_card cache_stale=1 admission_id=%s cached_version=%s current_version=%s action=preserve_for_swr",
            admission_id,
            cached_version,
            current_version,
        )
        return None

    def get_cached_patient_scope(self, cache_key):
        read_epoch = self._capture_patient_snapshot_epoch("patient_scope", cache_key)
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if not self._patient_snapshot_epoch_is_current_unlocked("patient_scope", cache_key, read_epoch):
                return None
            snapshot = self._patient_scope_cache.get(cache_key)
            if snapshot is not None:
                self._patient_scope_cache.move_to_end(cache_key)
                return snapshot
        if snapshot is None:
            persisted = persistent_snapshot_cache.load_snapshot("patient_scope", cache_key)
            if persisted is None:
                return None
            if self._discard_stale_persistent_patient_snapshot("patient_scope", cache_key, persisted):
                return None
            snapshot = MappingProxyType(dict(persisted or {}))
            if not self._store_patient_scope_by_key(
                cache_key,
                snapshot,
                persist=False,
                expected_epoch=read_epoch,
            ):
                return None
            logger.info(
                "[ReadCoordinator] patient_scope persistent_cache_hit=1 admission_id=%s scope=%s version=%s",
                cache_key[1] if len(cache_key) > 1 else "unknown",
                snapshot.get("scope"),
                snapshot.get("version"),
            )
            return snapshot
        return None

    def get_current_cached_patient_scope(self, cache_key):
        snapshot = self.get_cached_patient_scope(cache_key)
        if snapshot is None:
            return None

        try:
            admission_id = int(cache_key[1])
            cached_version = int(snapshot.get("version") or 0)
            monitor_current, observed_change_id = self._cache_validation_covers_monitor(cache_key)
            if monitor_current:
                logger.info(
                    "[ReadCoordinator] patient_scope cache_current=1 admission_id=%s scope=%s version=%s source=monitor observed_change_id=%s",
                    admission_id,
                    snapshot.get("scope"),
                    cached_version,
                    observed_change_id,
                )
                return snapshot
            current_version = self._confirmed_cache_version(admission_id if admission_id > 0 else None)
        except Exception as exc:
            logger.warning(
                "[ReadCoordinator] patient_scope cache_version_check_failed key=%s error=%s",
                cache_key,
                exc,
            )
            return None

        if current_version <= cached_version:
            self._mark_cache_validated_by_monitor(cache_key)
            logger.info(
                "[ReadCoordinator] patient_scope cache_current=1 admission_id=%s scope=%s version=%s source=db",
                admission_id,
                snapshot.get("scope"),
                cached_version,
            )
            return snapshot

        self._drop_cache_validation(cache_key)
        logger.info(
            "[ReadCoordinator] patient_scope cache_stale=1 admission_id=%s scope=%s cached_version=%s current_version=%s action=preserve_for_swr",
            admission_id,
            snapshot.get("scope"),
            cached_version,
            current_version,
        )
        return None

    def invalidate_patient_vitals(
        self,
        *,
        source_db: str,
        admission_id: int,
        shift_date: datetime,
        role: str,
        mode: str,
    ) -> None:
        context = self.make_patient_snapshot_context(
            source_db=source_db,
            admission_id=admission_id,
            shift_date=shift_date,
            role=role,
            mode=mode,
            variant="vitals",
        )
        cache_key = context.cache_key()
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            self._bump_patient_snapshot_key_epoch_unlocked("patient_vitals", cache_key)
            if cache_key in self._patient_vitals_cache:
                self._patient_vitals_cache.pop(cache_key, None)
                self._drop_cache_validation(cache_key)
                self._drop_patient_cache_index(context)
                logger.info(
                    "[ReadCoordinator] invalidated patient_vitals cache key=%s context_hash=%s",
                    cache_key,
                    context.hash(),
                )
            persistent_snapshot_cache.delete_snapshot("patient_vitals", cache_key)

    def invalidate_patient_vitals_for_admission(self, admission_id: int, *, reason: str = "") -> int:
        if admission_id is None:
            return 0
        target_admission_id = int(admission_id)
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            self._bump_patient_snapshot_admission_epoch_unlocked(target_admission_id)
            removed = 0
            for cache_key in list(self._patient_vitals_cache.keys()):
                if int(cache_key[1]) != target_admission_id:
                    continue
                self._patient_vitals_cache.pop(cache_key, None)
                self._drop_cache_validation(cache_key)
                self._drop_cache_index_by_key(self._patient_cache_index, cache_key)
                removed += 1
            persistent_removed = persistent_snapshot_cache.delete_snapshots_for_admission(
                "patient_vitals",
                target_admission_id,
            )
        if removed:
            logger.info(
                "[ReadCoordinator] invalidated patient_vitals admission_id=%s entries=%s reason=%s",
                target_admission_id,
                removed,
                reason or "unknown",
            )
        return removed + persistent_removed

    def invalidate_patient_card_for_admission(self, admission_id: int, *, reason: str = "") -> int:
        if admission_id is None:
            return 0
        target_admission_id = int(admission_id)
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            self._bump_patient_snapshot_admission_epoch_unlocked(target_admission_id)
            removed = 0
            for cache_key in list(self._patient_card_cache.keys()):
                if int(cache_key[1]) != target_admission_id:
                    continue
                self._patient_card_cache.pop(cache_key, None)
                self._drop_cache_validation(cache_key)
                self._drop_cache_index_by_key(self._patient_card_cache_index, cache_key)
                removed += 1
            persistent_removed = persistent_snapshot_cache.delete_snapshots_for_admission(
                "patient_card",
                target_admission_id,
            )
        if removed:
            logger.info(
                "[ReadCoordinator] invalidated patient_card admission_id=%s entries=%s reason=%s",
                target_admission_id,
                removed,
                reason or "unknown",
            )
        return removed + persistent_removed

    def validate_reload_version(
        self,
        *,
        context: SnapshotContext,
        previous_snapshot,
        new_snapshot,
        scope: str,
    ) -> bool:
        old_version = int((previous_snapshot or {}).get("version") or 0)
        new_version = int((new_snapshot or {}).get("version") or 0)
        if old_version > 0 and new_version <= old_version:
            logger.error(
                "[ReadCoordinator] version_violation scope=%s admission_id=%s old_version=%s new_version=%s context_hash=%s",
                scope,
                context.admission_id,
                old_version,
                new_version,
                context.hash(),
            )
            return False
        return True

    def _get_orders_current_change_id(self, context: OrdersContext) -> int:
        return int(
            self.remcard_service.get_latest_change_id(
                admission_id=context.admission_id,
                include_global=False,
            )
            or 0
        )

    def _try_apply_orders_delta(
        self,
        *,
        context: OrdersContext,
        base_snapshot,
        current_change_id: int,
        source: str,
        trace_id: str,
        expected_epoch: int,
        phase_timings: OrdersLoadPhaseTimings,
        check_step: Optional[Callable[[str], None]] = None,
    ):
        delta_work_started = time.perf_counter()
        if check_step is not None:
            check_step("before_orders_change_rows")
        change_rows, complete_window, window_floor = self._orders_change_window(
            context, base_snapshot, current_change_id,
        )
        if check_step is not None:
            check_step("after_orders_change_rows")
        delta_plan = self._change_log_applier.get_orders_delta_plan(
            base_snapshot=base_snapshot,
            change_rows=change_rows,
            complete_window=complete_window,
        )
        required_version = max(
            int(current_change_id or 0), int(delta_plan.get("latest_change_id") or 0), window_floor,
        )
        try:
            if not delta_plan.get("apply"):
                raise ValueError(delta_plan.get("reason") or "delta_not_safe")

            payload_unchanged = bool(delta_plan.get("payload_unchanged"))
            if payload_unchanged:
                updated_snapshot = dict(base_snapshot)
                updated_snapshot["change_id"] = required_version
            else:
                if check_step is not None:
                    check_step("before_admin_delta")
                updated_snapshot = self._change_log_applier.apply_orders_delta(
                    context=context,
                    base_snapshot=base_snapshot,
                    latest_change_id=required_version,
                )
                if check_step is not None:
                    check_step("after_admin_delta")
            phase_timings.delta_attempt_ms += (
                time.perf_counter() - delta_work_started
            ) * 1000.0
            finalize_started = time.perf_counter()
            try:
                delta_snapshot = self._finalize_snapshot(
                    snapshot=updated_snapshot,
                    scope="orders_tab",
                    tab_name="orders",
                    cache_key=context.cache_key(),
                    context_hash=context.hash(),
                    role=context.role,
                    mode=context.mode,
                    source_db=context.source_db,
                    variant=context.variant,
                    load_strategy="orders_cursor_advance" if payload_unchanged else "orders_delta",
                    load_trace_id=trace_id,
                    source=source,
                    stale=False,
                    invalidate_reason=None,
                )
            finally:
                phase_timings.finalize_ms += (
                    time.perf_counter() - finalize_started
                ) * 1000.0
            if not self.validate_reload_version(
                context=context,
                previous_snapshot=base_snapshot,
                new_snapshot=delta_snapshot,
                scope="orders_delta",
            ):
                raise ValueError("version_violation_after_delta")

            if check_step is not None:
                check_step("before_delta_orders_store")
            apply_handoff_started = time.perf_counter()
            try:
                if context.mode == "live":
                    stored = self._store_orders_tab(
                        context,
                        delta_snapshot,
                        expected_epoch=expected_epoch,
                        check_step=check_step,
                    )
                    if not stored:
                        accepted_snapshot = self.get_cached_tab(context)
                        if (
                            accepted_snapshot is None
                            or int(accepted_snapshot.get("version") or 0) < required_version
                        ):
                            raise ValueError("orders_context_superseded")
                        return accepted_snapshot, False
            finally:
                phase_timings.apply_handoff_ms += (
                    time.perf_counter() - apply_handoff_started
                ) * 1000.0
            return delta_snapshot, True
        except OrdersRefreshCancelled:
            raise
        except Exception as exc:
            # Once change rows reveal a newer cursor, every full fallback must
            # retain that floor, including unsupported/empty/failed deltas.
            raise OrdersDeltaUnavailable(required_version, str(exc) or type(exc).__name__) from exc

    def _orders_change_window(self, context, base_snapshot, current_change_id):
        base_version = int(base_snapshot.get("version") or 0)
        read_window = getattr(self.remcard_service, "get_orders_change_window", None)
        if not callable(read_window):
            # Legacy adapters retain their old administration delta contract;
            # they may never authorize ignoring an entity or advancing a no-op.
            return self.remcard_service.get_changes_since(
                base_version, admission_id=context.admission_id, include_global=False,
            ), False, int(current_change_id)
        window = read_window(
            base_version, admission_id=context.admission_id, required_version=current_change_id,
        )
        floor = max(int(current_change_id), int(window.get("watermark") or 0))
        if (
            not window.get("complete") or floor <= base_version
            or int(window.get("watermark") or 0) < int(current_change_id)
            or int(window.get("retained_min") or 0) > base_version + 1
            or int(window.get("event_count") or 0) != floor - base_version
        ):
            raise OrdersDeltaUnavailable(floor, "orders_change_window_incomplete")
        try:
            snapshot_shift = OrdersContext._normalize_shift_date(base_snapshot.get("shift_date"))
        except (TypeError, ValueError):
            raise OrdersDeltaUnavailable(floor, "orders_change_window_context_mismatch") from None
        if (
            window.get("base_version") != base_version or window.get("admission_id") != context.admission_id
            or base_snapshot.get("cache_key") != context.cache_key()
            or base_snapshot.get("admission_id") != context.admission_id
            or snapshot_shift != context.shift_date
            or bool(base_snapshot.get("only_committed")) != (context.variant == "committed")
        ):
            raise OrdersDeltaUnavailable(floor, "orders_change_window_context_mismatch")
        rows = window.get("rows") or []
        if any(row.get("admission_id") != context.admission_id for row in rows):
            raise OrdersDeltaUnavailable(floor, "orders_change_window_unscoped_event")
        return rows, True, floor

    @staticmethod
    def _orders_delta_fallback_log_level(reason: str) -> int:
        normalized = str(reason or "")
        expected_prefixes = (
            "empty_change_rows",
            "empty_delta_rows",
            "delta_no_effect",
            "unsupported_entities:",
            "orders_change_window_incomplete",
        )
        if normalized in expected_prefixes or normalized.startswith(expected_prefixes):
            return logging.INFO
        return logging.WARNING

    def _store_patient_vitals(
        self,
        context: PatientSnapshotContext,
        snapshot,
        *,
        expected_epoch: Optional[tuple[int, int]] = None,
    ) -> bool:
        return self._store_patient_vitals_by_key(
            context.cache_key(),
            snapshot,
            persist=True,
            expected_epoch=expected_epoch,
        )

    def _store_patient_vitals_by_key(
        self,
        cache_key,
        snapshot,
        *,
        persist: bool,
        expected_epoch: Optional[tuple[int, int]] = None,
    ) -> bool:
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if expected_epoch is not None and not self._patient_snapshot_epoch_is_current_unlocked(
                "patient_vitals",
                cache_key,
                expected_epoch,
            ):
                logger.info("[ReadCoordinator] rejected stale patient_vitals store key=%s", cache_key)
                return False
            self._patient_vitals_cache[cache_key] = snapshot
            self._patient_vitals_cache.move_to_end(cache_key)
            self._track_patient_cache_key(self._patient_cache_index, cache_key)
            if persist and str(cache_key[0]) == "live" and str(cache_key[4]) == "live":
                persistent_snapshot_cache.schedule_store_snapshot(
                    "patient_vitals",
                    cache_key,
                    dict(snapshot or {}),
                    expires_at=persistent_snapshot_cache.expiry_from_cache_key(cache_key),
                )
            while len(self._patient_vitals_cache) > self.max_cached_patients:
                evicted_key, _ = self._patient_vitals_cache.popitem(last=False)
                self._drop_cache_validation(evicted_key)
                self._drop_cache_index_by_key(self._patient_cache_index, evicted_key)
                logger.info("[ReadCoordinator] evicted patient_vitals cache key=%s", evicted_key)
            return True

    def _store_patient_card(
        self,
        context: PatientSnapshotContext,
        snapshot,
        *,
        expected_epoch: Optional[tuple[int, int]] = None,
    ) -> bool:
        return self._store_patient_card_by_key(
            context.cache_key(),
            snapshot,
            persist=True,
            expected_epoch=expected_epoch,
        )

    def _store_patient_card_by_key(
        self,
        cache_key,
        snapshot,
        *,
        persist: bool,
        expected_epoch: Optional[tuple[int, int]] = None,
    ) -> bool:
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if expected_epoch is not None and not self._patient_snapshot_epoch_is_current_unlocked(
                "patient_card",
                cache_key,
                expected_epoch,
            ):
                logger.info("[ReadCoordinator] rejected stale patient_card store key=%s", cache_key)
                return False
            self._patient_card_cache[cache_key] = snapshot
            self._patient_card_cache.move_to_end(cache_key)
            self._track_patient_cache_key(self._patient_card_cache_index, cache_key)
            if persist and str(cache_key[0]) == "live" and str(cache_key[4]) == "live":
                persistent_snapshot_cache.schedule_store_snapshot(
                    "patient_card",
                    cache_key,
                    dict(snapshot or {}),
                    expires_at=persistent_snapshot_cache.expiry_from_cache_key(cache_key),
                )
            while len(self._patient_card_cache) > self.max_cached_patients:
                evicted_key, _ = self._patient_card_cache.popitem(last=False)
                self._drop_cache_validation(evicted_key)
                self._drop_cache_index_by_key(self._patient_card_cache_index, evicted_key)
                logger.info("[ReadCoordinator] evicted patient_card cache key=%s", evicted_key)
            return True

    def _store_patient_scope(
        self,
        context: PatientSnapshotContext,
        snapshot,
        *,
        expected_epoch: Optional[tuple[int, int]] = None,
    ) -> bool:
        return self._store_patient_scope_by_key(
            context.cache_key(),
            snapshot,
            persist=True,
            expected_epoch=expected_epoch,
        )

    def _store_patient_scope_by_key(
        self,
        cache_key,
        snapshot,
        *,
        persist: bool,
        expected_epoch: Optional[tuple[int, int]] = None,
    ) -> bool:
        lock, _admission_epochs, _key_epochs = self._patient_snapshot_epoch_state()
        with lock:
            if expected_epoch is not None and not self._patient_snapshot_epoch_is_current_unlocked(
                "patient_scope",
                cache_key,
                expected_epoch,
            ):
                logger.info("[ReadCoordinator] rejected stale patient_scope store key=%s", cache_key)
                return False
            self._patient_scope_cache[cache_key] = snapshot
            self._patient_scope_cache.move_to_end(cache_key)
            self._track_patient_cache_key(self._patient_scope_cache_index, cache_key)
            if persist and str(cache_key[0]) == "live" and str(cache_key[4]) == "live":
                persistent_snapshot_cache.schedule_store_snapshot(
                    "patient_scope",
                    cache_key,
                    dict(snapshot or {}),
                    expires_at=persistent_snapshot_cache.expiry_from_cache_key(cache_key),
                )
            while len(self._patient_scope_cache) > self.max_cached_patients * self.max_tabs_per_patient:
                evicted_key, _ = self._patient_scope_cache.popitem(last=False)
                self._drop_cache_validation(evicted_key)
                self._drop_cache_index_by_key(self._patient_scope_cache_index, evicted_key)
                logger.info("[ReadCoordinator] evicted patient_scope cache key=%s", evicted_key)
            return True

    def _store_orders_tab(
        self,
        context: OrdersContext,
        snapshot,
        *,
        expected_epoch: Optional[int] = None,
        required_version: int = 0,
        refresh_request_id: Optional[str] = None,
        check_step: Optional[Callable[[str], None]] = None,
    ) -> bool:
        cache_key = context.cache_key()
        candidate_version = int((snapshot or {}).get("version") or 0)
        # Always acquire cache before refresh. Retirement and publication must
        # be ordered atomically, including supersession without invalidation.
        with self._orders_cache_lock:
            if check_step is not None:
                check_step("before_atomic_orders_store")
            with self._orders_refresh_lock:
                if refresh_request_id is not None:
                    active = self._orders_active_refreshes.get(cache_key)
                    if (
                        not active
                        or active.get("request_id") != refresh_request_id
                        or active.get("status") not in {"active", "stalled"}
                    ):
                        raise OrdersRefreshCancelled(
                            f"orders refresh retired before atomic store request_id={refresh_request_id}"
                        )
                current_epoch = int(self._orders_cache_epochs.get(cache_key) or 0)
                current_version = int((self._orders_tab_cache.get(cache_key) or {}).get("version") or 0)
                required_version = max(
                    int(required_version or 0),
                    current_version,
                    int(self._orders_stale_versions.get(cache_key) or 0),
                )
                if expected_epoch is not None and current_epoch != int(expected_epoch):
                    return False
                if required_version > 0 and candidate_version < required_version:
                    logger.warning(
                        "[ReadCoordinator] orders_store_rejected context_hash=%s candidate_version=%s "
                        "required_version=%s expected_epoch=%s current_epoch=%s",
                        context.hash(),
                        candidate_version,
                        required_version,
                        expected_epoch,
                        current_epoch,
                    )
                    return False
                self._orders_tab_cache[cache_key] = snapshot
                self._orders_tab_cache.move_to_end(cache_key)
                self._orders_stale_snapshots.pop(cache_key, None)
                self._orders_stale_versions.pop(cache_key, None)
                self._track_patient_cache_entry(self._orders_cache_index, context)
                while len(self._orders_tab_cache) > self.max_cached_patients:
                    evicted_key, evicted_snapshot = self._orders_tab_cache.popitem(last=False)
                    self._drop_cache_index_by_key(self._orders_cache_index, evicted_key)
                    self._evict_orders_cache_state_unlocked(evicted_key, evicted_snapshot)
                    logger.info(
                        "[ReadCoordinator] evicted orders cache key=%s context_hash=%s",
                        evicted_key,
                        str(evicted_key[-1]),
                    )
        return True

    @classmethod
    def _snapshot_content_hash(cls, payload: Dict[str, Any]) -> str:
        stable_payload = cls._stable_snapshot_value(payload)
        encoded = json.dumps(stable_payload, sort_keys=True, ensure_ascii=False, default=str)
        return sha1(encoded.encode("utf-8", errors="replace")).hexdigest()

    @classmethod
    def _stable_snapshot_value(cls, value):
        if isinstance(value, MappingProxyType):
            return cls._stable_snapshot_value(dict(value))
        if isinstance(value, dict):
            return {
                str(key): cls._stable_snapshot_value(item)
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            }
        if isinstance(value, (list, tuple, set)):
            return [cls._stable_snapshot_value(item) for item in value]
        if isinstance(value, datetime):
            return value.isoformat(timespec="microseconds")
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if hasattr(value, "__dict__"):
            return {
                "__class__": value.__class__.__name__,
                **{
                    str(key): cls._stable_snapshot_value(item)
                    for key, item in sorted(vars(value).items(), key=lambda pair: str(pair[0]))
                    if not str(key).startswith("_")
                },
            }
        return repr(value)

    def _normalize_snapshot_payload(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(snapshot or {})
        tuple_fields = (
            "vitals",
            "vitals_extended",
            "fluids",
            "chart_active_intervals",
            "orders",
            "patients",
            "events",
            "timeline",
            "active_intervals",
        )
        dict_fields = (
            "latest_values",
            "settings",
            "runtime_snapshot",
            "totals",
            "summary",
            "balance_runtime",
            "balance_calc",
        )
        for field in tuple_fields:
            if field in payload:
                payload[field] = tuple(payload.get(field) or ())
        for field in dict_fields:
            if payload.get(field):
                payload[field] = dict(payload.get(field) or {})
        if payload.get("effective_bounds"):
            payload["effective_bounds"] = tuple(payload.get("effective_bounds"))
        if "admin_rows" in payload:
            payload["admin_rows"] = tuple(dict(row) for row in (payload.get("admin_rows") or ()))
            payload["orders_admin_cursor"] = self._compute_admin_sync_cursor(payload.get("admin_rows") or ())
        return payload

    def _finalize_snapshot(
        self,
        *,
        snapshot: Dict[str, Any],
        scope: str,
        tab_name: str,
        cache_key,
        context_hash: str,
        role: str,
        mode: str,
        source_db: str,
        variant: str,
        load_strategy: str,
        load_trace_id: str,
        source: str,
        stale: bool,
        invalidate_reason: Optional[str],
        generation: Optional[int] = None,
    ):
        payload = self._normalize_snapshot_payload(snapshot)
        version = int(payload.get("change_id") or 0)
        content_hash = self._snapshot_content_hash(payload)
        payload["version"] = version
        payload["last_change_id"] = version
        payload["content_hash"] = content_hash
        payload["snapshot_cache_format_version"] = PATIENT_SNAPSHOT_CACHE_FORMAT_VERSION
        payload["dedup_signature"] = (
            int(payload.get("admission_id") or 0),
            scope,
            version,
            content_hash,
        )
        payload["timestamp"] = datetime.now().isoformat(timespec="milliseconds")
        payload["scope"] = scope
        payload["tab_name"] = tab_name
        payload["role"] = role
        payload["mode"] = mode
        payload["source_db"] = source_db
        payload["variant"] = variant
        payload["cache_key"] = cache_key
        payload["context_hash"] = context_hash
        payload["load_strategy"] = load_strategy
        payload["load_trace_id"] = load_trace_id
        if generation is not None:
            payload["generation"] = int(generation)
        payload["source"] = source
        payload["stale"] = bool(stale)
        payload["invalidate_reason"] = invalidate_reason
        return MappingProxyType(payload)

    def _track_patient_cache_entry(
        self,
        index_store: dict[int, OrderedDict[str, None]],
        context: SnapshotContext,
    ) -> None:
        patient_tabs = index_store.setdefault(int(context.admission_id), OrderedDict())
        context_hash = context.hash()
        patient_tabs[context_hash] = None
        patient_tabs.move_to_end(context_hash)
        while len(patient_tabs) > self.max_tabs_per_patient:
            old_hash, _ = patient_tabs.popitem(last=False)
            self._evict_context_hash(index_store, int(context.admission_id), old_hash)

    def _track_patient_cache_key(self, index_store: dict[int, OrderedDict[str, None]], cache_key) -> None:
        patient_tabs = index_store.setdefault(int(cache_key[1]), OrderedDict())
        context_hash = str(cache_key[-1])
        patient_tabs[context_hash] = None
        patient_tabs.move_to_end(context_hash)
        while len(patient_tabs) > self.max_tabs_per_patient:
            old_hash, _ = patient_tabs.popitem(last=False)
            self._evict_context_hash(index_store, int(cache_key[1]), old_hash)

    def _evict_context_hash(
        self,
        index_store: dict[int, OrderedDict[str, None]],
        admission_id: int,
        context_hash: str,
    ) -> None:
        if index_store is self._patient_cache_index:
            target_cache = self._patient_vitals_cache
        elif index_store is self._patient_card_cache_index:
            target_cache = self._patient_card_cache
        elif index_store is self._patient_scope_cache_index:
            target_cache = self._patient_scope_cache
        else:
            target_cache = self._orders_tab_cache
        for cache_key in list(target_cache.keys()):
            if int(cache_key[1]) == int(admission_id) and str(cache_key[-1]) == str(context_hash):
                evicted_snapshot = target_cache.pop(cache_key, None)
                self._drop_cache_validation(cache_key)
                if target_cache is self._orders_tab_cache:
                    self._evict_orders_cache_state_unlocked(cache_key, evicted_snapshot)
                logger.info(
                    "[ReadCoordinator] evicted cached tab admission_id=%s context_hash=%s",
                    admission_id,
                    context_hash,
                )

    def _drop_patient_cache_index(self, context: SnapshotContext) -> None:
        patient_tabs = self._patient_cache_index.get(int(context.admission_id))
        if not patient_tabs:
            return
        patient_tabs.pop(context.hash(), None)
        if not patient_tabs:
            self._patient_cache_index.pop(int(context.admission_id), None)

    def _drop_patient_card_cache_index(self, context: SnapshotContext) -> None:
        patient_tabs = self._patient_card_cache_index.get(int(context.admission_id))
        if not patient_tabs:
            return
        patient_tabs.pop(context.hash(), None)
        if not patient_tabs:
            self._patient_card_cache_index.pop(int(context.admission_id), None)

    def _drop_orders_cache_index(self, context: OrdersContext) -> None:
        patient_tabs = self._orders_cache_index.get(int(context.admission_id))
        if not patient_tabs:
            return
        patient_tabs.pop(context.hash(), None)
        if not patient_tabs:
            self._orders_cache_index.pop(int(context.admission_id), None)

    def _drop_cache_index_by_key(self, index_store: dict[int, OrderedDict[str, None]], cache_key) -> None:
        admission_id = int(cache_key[1])
        context_hash = str(cache_key[-1])
        patient_tabs = index_store.get(admission_id)
        if not patient_tabs:
            return
        patient_tabs.pop(context_hash, None)
        if not patient_tabs:
            index_store.pop(admission_id, None)

    @classmethod
    def _orders_snapshot_content_changed(cls, previous_snapshot, new_snapshot) -> bool:
        if previous_snapshot is None or new_snapshot is None:
            return False
        return cls._orders_snapshot_fingerprint(previous_snapshot) != cls._orders_snapshot_fingerprint(new_snapshot)

    @staticmethod
    def _orders_snapshot_fingerprint(snapshot) -> Tuple[Tuple[Any, ...], Tuple[Any, ...], bool, bool, bool]:
        orders = tuple(
            sorted(
                (
                    int(getattr(order, "id", 0) or 0),
                    int(getattr(order, "sort_order", 0) or 0),
                    str(getattr(order, "draft_sort_order", "") or ""),
                    str(getattr(order, "status", "") or ""),
                    int(getattr(order, "is_committed", 0) or 0),
                    str(getattr(order, "updated_at", "") or ""),
                    str(getattr(order, "latin", "") or ""),
                    str(getattr(order, "comment", "") or ""),
                )
                for order in (snapshot or {}).get("orders") or ()
                if order is not None
            )
        )
        admin_rows = tuple(
            sorted(
                (
                    int(dict(row).get("id") or 0),
                    int(dict(row).get("order_id") or 0),
                    str(dict(row).get("planned_time") or ""),
                    str(dict(row).get("status") or ""),
                    int(dict(row).get("is_committed", 0) or 0),
                    str(dict(row).get("updated_at") or ""),
                    str(dict(row).get("comment") or ""),
                )
                for row in (snapshot or {}).get("admin_rows") or ()
                if row is not None
            )
        )
        return (
            orders,
            admin_rows,
            bool((snapshot or {}).get("has_any_draft", False)),
            bool((snapshot or {}).get("has_any_administrations", False)),
            bool((snapshot or {}).get("has_any_orders", False)),
        )

    def _record_orders_load_telemetry(
        self,
        *,
        source: str,
        cache_hit: bool,
        delta_applied: bool,
        delta_failure_reason: str,
        delta_time_ms: float,
        elapsed_ms: float,
        fallback_after_delta: bool,
        admission_id: Optional[int] = None,
        context_hash: Optional[str] = None,
        trace_id: Optional[str] = None,
        request_id: Optional[str] = None,
        priority: Optional[str] = None,
        fallback_used: Optional[int] = None,
        base: Optional[str] = None,
        version: Optional[int] = None,
        generation: Optional[int] = None,
        phase_timings: Optional[OrdersLoadPhaseTimings] = None,
    ) -> None:
        normalized_source = str(source or "refresh").strip().lower() or "refresh"
        metric_source = self._orders_metric_source(normalized_source, cache_hit=cache_hit)
        phase_fields = (phase_timings or OrdersLoadPhaseTimings()).metric_fields()
        delta_category = _orders_delta_category(delta_failure_reason)
        record_metric(
            "orders_load_time_ms",
            round(float(elapsed_ms or 0.0), 3),
            admission_id=admission_id,
            source=metric_source,
            request_source=normalized_source,
            cache_hit=int(bool(cache_hit)),
            full_reload=int(not cache_hit and not delta_applied),
            delta_applied=int(bool(delta_applied)),
            delta_failed=int(delta_category in {"merge_error", "other_error"}),
            delta_reason=delta_category,
            delta_time_ms=round(float(delta_time_ms or 0.0), 3),
            fallback_after_delta=int(bool(fallback_after_delta)),
            fallback_used=None if fallback_used is None else int(bool(fallback_used)),
            base=base,
            version=version,
            context_hash=context_hash,
            trace_id=trace_id,
            request_id=request_id or trace_id,
            generation=0 if generation is None else int(generation),
            priority=self._normalize_priority(priority or "HIGH"),
            **phase_fields,
        )
        now = time.monotonic()
        with self._orders_telemetry_lock:
            state = self._orders_telemetry
            if state.first_event_monotonic <= 0:
                state.first_event_monotonic = now
                state.first_event_wallclock_ts = datetime.now().isoformat(timespec="seconds")
            state.last_event_monotonic = now
            state.dirty_events += 1
            state.sample_count += 1
            state.total_loads += 1
            if normalized_source not in {"user", "click"}:
                state.total_update_loads += 1
            if cache_hit:
                state.cache_hits += 1
            if normalized_source in {"user", "click"}:
                state.user_open_count += 1
                state.user_open_time_ms_total += max(0.0, float(elapsed_ms or 0.0))
            if normalized_source in {"refresh", "monitor", "post_finalize"}:
                state.refresh_load_count += 1
            if delta_applied:
                state.delta_applied += 1
                state.delta_time_ms_total += max(0.0, float(delta_time_ms or 0.0))
                state.delta_time_samples += 1
            else:
                if delta_category == "stale_base":
                    state.delta_skipped_stale += 1
                elif delta_category == "unsupported_scope":
                    state.delta_skip_unsupported_scope_count += 1
                elif delta_category in {"empty_changes", "superseded", "history_unavailable"}:
                    state.delta_skip_other_count += 1
                elif delta_category in {"merge_error", "other_error"}:
                    state.delta_failed += 1
                    if delta_category == "merge_error":
                        state.delta_fail_merge_error_count += 1
                    else:
                        state.delta_fail_other_count += 1
            if fallback_after_delta:
                state.fallback_after_delta += 1
            if not cache_hit:
                state.full_reload_count += 1
                state.full_reload_time_ms_total += max(0.0, float(elapsed_ms or 0.0))
            self._maybe_log_orders_telemetry_summary_locked()

    def _build_orders_telemetry_snapshot_locked(self) -> Dict[str, Any]:
        state = self._orders_telemetry
        total_update_loads = max(1, int(state.total_update_loads or 0))
        total_loads = max(1, int(state.total_loads or 0))
        delta_samples = max(1, int(state.delta_time_samples or 0))
        full_reload_count = max(1, int(state.full_reload_count or 0))
        user_open_count = max(1, int(state.user_open_count or 0))
        elapsed_sec = max(1e-6, float((state.last_event_monotonic or 0.0) - (state.first_event_monotonic or 0.0)))
        elapsed_minutes = max(elapsed_sec / 60.0, 1.0)
        return {
            "telemetry_window_start_ts": state.first_event_wallclock_ts or "",
            "telemetry_window_duration_sec": round(
                elapsed_sec if state.total_loads or state.sample_count else 0.0,
                3,
            ),
            "samples_count": int(state.sample_count),
            "total_loads": int(state.total_loads),
            "total_update_loads": int(state.total_update_loads),
            "delta_apply_rate": float(state.delta_applied) / float(total_update_loads),
            "delta_skip_rate": float(state.delta_skipped_stale + state.delta_skip_unsupported_scope_count
                                     + state.delta_skip_other_count) / float(total_update_loads),
            "delta_fail_rate": float(state.delta_failed) / float(total_update_loads),
            "avg_delta_time_ms": float(state.delta_time_ms_total) / float(delta_samples),
            "avg_full_reload_time_ms": float(state.full_reload_time_ms_total) / float(full_reload_count),
            "avg_orders_open_time_ms": float(state.user_open_time_ms_total) / float(user_open_count),
            "cache_hit_rate": float(state.cache_hits) / float(total_loads),
            "reloads_per_minute": float(state.refresh_load_count) / elapsed_minutes,
            "duplicate_load_prevented": int(state.duplicate_load_prevented),
            "race_reject_count": int(state.race_reject_count),
            "stale_apply_blocked": int(state.stale_apply_blocked),
            "fallback_after_delta": int(state.fallback_after_delta),
            "delta_applied": int(state.delta_applied),
            "delta_skipped_stale": int(state.delta_skipped_stale),
            "delta_skip_stale_base_count": int(state.delta_skipped_stale),
            "delta_skip_unsupported_scope_count": int(state.delta_skip_unsupported_scope_count),
            "delta_skip_other_count": int(state.delta_skip_other_count),
            "delta_failed": int(state.delta_failed),
            "delta_fail_merge_error_count": int(state.delta_fail_merge_error_count),
            "delta_fail_other_count": int(state.delta_fail_other_count),
            "cache_hits": int(state.cache_hits),
            "refresh_load_count": int(state.refresh_load_count),
        }

    def _maybe_log_orders_telemetry_summary_locked(self) -> None:
        state = self._orders_telemetry
        if state.dirty_events <= 0:
            return
        now = time.monotonic()
        if state.first_event_monotonic <= 0:
            state.first_event_monotonic = now
        should_log = False
        if state.dirty_events >= READ_ORDERS_TELEMETRY_LOG_EVERY:
            should_log = True
        elif state.last_summary_monotonic <= 0:
            should_log = (now - state.first_event_monotonic) >= READ_ORDERS_TELEMETRY_LOG_INTERVAL_SEC
        elif (now - state.last_summary_monotonic) >= READ_ORDERS_TELEMETRY_LOG_INTERVAL_SEC:
            should_log = True
        if not should_log:
            return
        summary = self._build_orders_telemetry_snapshot_locked()
        logger.info(
            "[ReadCoordinator] ORDERS_TELEMETRY_SUMMARY window_start_ts=%s window_duration_sec=%.1f samples_count=%s total_loads=%s total_update_loads=%s delta_apply_rate=%.3f delta_skip_rate=%.3f delta_fail_rate=%.3f avg_delta_time_ms=%.2f avg_full_reload_time_ms=%.2f avg_orders_open_time_ms=%.2f cache_hit_rate=%.3f reloads_per_minute=%.2f duplicate_load_prevented=%s race_reject_count=%s stale_apply_blocked=%s fallback_after_delta=%s delta_skip_stale_base_count=%s delta_skip_unsupported_scope_count=%s delta_fail_merge_error_count=%s delta_fail_other_count=%s",
            summary["telemetry_window_start_ts"],
            summary["telemetry_window_duration_sec"],
            summary["samples_count"],
            summary["total_loads"],
            summary["total_update_loads"],
            summary["delta_apply_rate"],
            summary["delta_skip_rate"],
            summary["delta_fail_rate"],
            summary["avg_delta_time_ms"],
            summary["avg_full_reload_time_ms"],
            summary["avg_orders_open_time_ms"],
            summary["cache_hit_rate"],
            summary["reloads_per_minute"],
            summary["duplicate_load_prevented"],
            summary["race_reject_count"],
            summary["stale_apply_blocked"],
            summary["fallback_after_delta"],
            summary["delta_skip_stale_base_count"],
            summary["delta_skip_unsupported_scope_count"],
            summary["delta_fail_merge_error_count"],
            summary["delta_fail_other_count"],
        )
        state.last_summary_monotonic = now
        state.dirty_events = 0

    def _compute_admin_sync_cursor(self, rows) -> Dict[str, Any]:
        cursor = make_sync_cursor(EPOCH_SYNC_TS, 0)
        for row in rows or ():
            normalized = dict(row)
            row_updated_at = str(normalized.get("updated_at") or cursor["updated_at"])
            row_id = int(normalized.get("id") or 0)
            if is_cursor_newer(row_updated_at, row_id, cursor["updated_at"], cursor["id"]):
                cursor = make_sync_cursor(row_updated_at, row_id)
        return cursor

    @staticmethod
    def _snapshot_age_sec(snapshot) -> Optional[float]:
        raw_timestamp = str((snapshot or {}).get("timestamp") or "").strip()
        if not raw_timestamp:
            return None
        try:
            parsed = datetime.fromisoformat(raw_timestamp)
        except Exception:
            return None
        now = datetime.now(parsed.tzinfo) if parsed.tzinfo else datetime.now()
        return max(0.0, (now - parsed).total_seconds())

    def _next_trace_id(self, scope: str, context_hash: str) -> str:
        return f"{scope}-{next(self._trace_counter):06d}-{context_hash[:6]}"

    @staticmethod
    def _normalize_orders_request_source(source: str) -> str:
        value = str(source or "monitor").strip().lower() or "monitor"
        if value in {"user", "click"}:
            return "click"
        if value == "post_finalize":
            return "post_finalize"
        if value == "cache":
            return "cache"
        if value in {"refresh", "monitor", "local_silent_sync", "stale_snapshot", "poll_external_updates"}:
            return "monitor"
        return "monitor"

    def _orders_metric_source(self, source: str, *, cache_hit: bool) -> str:
        if cache_hit:
            return "cache"
        return self._normalize_orders_request_source(source)

    @staticmethod
    def _new_orders_step_state() -> dict[str, Any]:
        return {
            "lock": threading.Lock(),
            "last_started_step": None,
            "last_finished_step": None,
            "last_step_status": None,
            "last_step_started_monotonic": 0.0,
            "last_step_finished_monotonic": 0.0,
        }

    @staticmethod
    def _orders_step_snapshot(step_state: dict[str, Any]) -> dict[str, Any]:
        lock = step_state.get("lock")
        if lock is None:
            return dict(step_state)
        with lock:
            return {
                "last_started_step": step_state.get("last_started_step"),
                "last_finished_step": step_state.get("last_finished_step"),
                "last_step_status": step_state.get("last_step_status"),
                "last_step_started_monotonic": step_state.get("last_step_started_monotonic"),
                "last_step_finished_monotonic": step_state.get("last_step_finished_monotonic"),
            }

    def _mark_orders_step(self, step_state: dict[str, Any], event: str, step: str, **fields) -> None:
        lock = step_state.get("lock")
        if lock is None:
            return
        now = time.monotonic()
        with lock:
            if event == "start":
                step_state["last_started_step"] = step
                step_state["last_step_started_monotonic"] = now
            elif event == "end":
                step_state["last_finished_step"] = step
                step_state["last_step_finished_monotonic"] = now
                step_state["last_step_status"] = fields.get("status") or "ok"

    def _mark_orders_refresh_step(self, cache_key, *, request_id: Optional[str], event: str, step: str, **fields) -> None:
        if cache_key is None or not request_id:
            return
        now = time.monotonic()
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if not active or active.get("request_id") != request_id:
                return
            if event == "start":
                active["last_started_step"] = step
                active["last_step_started_monotonic"] = now
            elif event == "end":
                active["last_finished_step"] = step
                active["last_step_finished_monotonic"] = now
                active["last_step_status"] = fields.get("status") or "ok"

    def _orders_step_observer(
        self,
        step_state: dict[str, Any],
        *,
        cache_key=None,
        request_id: Optional[str] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        cancel_context: Optional[dict[str, Any]] = None,
    ):
        def observer(event: str, step: str, fields: dict[str, Any]) -> None:
            forced_reason = None
            if event == "poll" and cancel_context:
                elapsed_ms = float((fields or {}).get("elapsed_ms") or 0.0)
                threshold_ms = READ_ORDERS_SQL_STEP_TIMEOUT_SEC * 1000.0
                if threshold_ms > 0 and elapsed_ms >= threshold_ms:
                    forced_reason = f"sql_step_timeout:{step}"
            if event in {"start", "poll"} and cancel_context:
                self._raise_if_orders_refresh_cancelled(
                    context=cancel_context["context"],
                    cache_key=cancel_context.get("cache_key"),
                    request_id=str(cancel_context.get("request_id") or request_id or ""),
                    source=str(cancel_context.get("source") or "refresh"),
                    priority=str(cancel_context.get("priority") or "MEDIUM"),
                    context_hash=str(cancel_context.get("context_hash") or ""),
                    generation=int(cancel_context.get("generation") or 0),
                    started=float(cancel_context.get("started") or time.perf_counter()),
                    step=f"before_{step}" if event == "start" else f"during_{step}",
                    cancel_check=cancel_check,
                    forced_reason=forced_reason,
                    deadline=cancel_context.get("deadline"),
                )
            self._mark_orders_step(step_state, event, step, **(fields or {}))
            self._mark_orders_refresh_step(cache_key, request_id=request_id, event=event, step=step, **(fields or {}))

        return observer

    def _record_orders_internal_step_start(
        self,
        step_state: dict[str, Any],
        step: str,
        *,
        admission_id: int,
        source: str,
        context_hash: str,
        trace_id: str,
        generation: int,
        cache_key=None,
    ) -> float:
        started = time.perf_counter()
        self._mark_orders_step(step_state, "start", step)
        self._mark_orders_refresh_step(cache_key, request_id=trace_id, event="start", step=step)
        logger.info(
            "[ReadCoordinator] orders_snapshot_step_start step=%s admission_id=%s source=%s context_hash=%s trace_id=%s generation=%s",
            step,
            admission_id,
            source,
            context_hash,
            trace_id,
            generation,
        )
        record_metric(
            "orders_snapshot_step_start",
            1,
            admission_id=admission_id,
            source=self._orders_metric_source(source, cache_hit=False),
            request_source=self._normalize_orders_request_source(source),
            step=step,
            caller="read_coordinator",
            context_hash=context_hash,
            trace_id=trace_id,
            request_id=trace_id,
            generation=generation,
        )
        return started

    def _record_orders_internal_step_end(
        self,
        step_state: dict[str, Any],
        step: str,
        started: float,
        *,
        admission_id: int,
        source: str,
        context_hash: str,
        trace_id: str,
        generation: int,
        status: str = "ok",
        cache_key=None,
    ) -> None:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._mark_orders_step(step_state, "end", step, status=status)
        self._mark_orders_refresh_step(cache_key, request_id=trace_id, event="end", step=step, status=status)
        logger.info(
            "[ReadCoordinator] orders_snapshot_step_end step=%s admission_id=%s source=%s context_hash=%s trace_id=%s generation=%s status=%s elapsed_ms=%.2f",
            step,
            admission_id,
            source,
            context_hash,
            trace_id,
            generation,
            status,
            elapsed_ms,
        )
        record_metric(
            "orders_snapshot_step_end",
            round(elapsed_ms, 3),
            admission_id=admission_id,
            source=self._orders_metric_source(source, cache_hit=False),
            request_source=self._normalize_orders_request_source(source),
            step=step,
            caller="read_coordinator",
            context_hash=context_hash,
            trace_id=trace_id,
            request_id=trace_id,
            generation=generation,
            status=status,
        )

    @staticmethod
    def _orders_priority_rank(priority: str) -> int:
        return {"LOW": 0, "MEDIUM": 1, "HIGH": 2}.get(str(priority or "MEDIUM").upper(), 1)

    def _orders_refresh_rank(self, source: str, priority: str) -> int:
        source_rank = {
            "cache": 0,
            "monitor": 0,
            "click": 2,
            "post_finalize": 3,
        }.get(self._normalize_orders_request_source(source), 0)
        return source_rank * 10 + self._orders_priority_rank(priority)

    def _remember_retired_orders_refresh_locked(
        self,
        active: dict[str, Any],
        *,
        status: str,
        reason: str,
        replacement_request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        retired = dict(active or {})
        retired.update(
            {
                "status": status,
                "retired_reason": reason,
                "retired_monotonic": time.monotonic(),
                "replacement_request_id": replacement_request_id,
            }
        )
        request_id = str(retired.get("request_id") or "")
        if request_id:
            self._orders_retired_refreshes[request_id] = retired
            self._orders_retired_refreshes.move_to_end(request_id)
            while len(self._orders_retired_refreshes) > READ_ORDERS_RETIRED_REFRESH_MAX:
                self._orders_retired_refreshes.popitem(last=False)
        return retired

    def _retire_orders_refresh_locked(
        self,
        cache_key,
        active: dict[str, Any],
        *,
        status: str,
        reason: str,
        replacement_request_id: Optional[str] = None,
        set_done: bool = False,
    ) -> dict[str, Any]:
        current = self._orders_active_refreshes.get(cache_key)
        if current and current.get("request_id") == active.get("request_id"):
            self._orders_active_refreshes.pop(cache_key, None)
        retired = self._remember_retired_orders_refresh_locked(
            active,
            status=status,
            reason=reason,
            replacement_request_id=replacement_request_id,
        )
        if set_done:
            done_event = active.get("done_event")
            if isinstance(done_event, threading.Event):
                done_event.set()
        return retired

    def _is_orders_refresh_retired(self, request_id: str) -> Optional[dict[str, Any]]:
        with self._orders_refresh_lock:
            retired = self._orders_retired_refreshes.get(str(request_id or ""))
            return dict(retired) if retired else None

    def _record_orders_refresh_retired_metric(
        self,
        metric_name: str,
        retired: dict[str, Any],
        *,
        context_hash: Optional[str] = None,
        replacement_request_id: Optional[str] = None,
    ) -> None:
        record_metric(
            metric_name,
            1,
            admission_id=retired.get("admission_id"),
            source=retired.get("source"),
            request_source=retired.get("source"),
            context_hash=context_hash or retired.get("context_hash"),
            request_id=retired.get("request_id"),
            generation=retired.get("generation"),
            priority=retired.get("priority"),
            status=retired.get("status"),
            reason=retired.get("retired_reason"),
            replacement_request_id=replacement_request_id or retired.get("replacement_request_id"),
            last_started_step=retired.get("last_started_step"),
            last_finished_step=retired.get("last_finished_step"),
        )

    def _expire_orders_refresh(
        self,
        cache_key,
        *,
        request_id: str,
        reason: str,
        context_hash: Optional[str] = None,
    ) -> bool:
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if not active or active.get("request_id") != request_id:
                return False
            retired = self._retire_orders_refresh_locked(
                cache_key,
                active,
                status="expired",
                reason=reason,
            )
        self._record_orders_refresh_retired_metric(
            "orders_refresh_expired",
            retired,
            context_hash=context_hash,
        )
        return True

    def _poison_orders_refresh(
        self,
        cache_key,
        *,
        request_id: str,
        reason: str,
        context_hash: Optional[str] = None,
        replacement_request_id: Optional[str] = None,
    ) -> bool:
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if not active or active.get("request_id") != request_id:
                return False
            retired = self._retire_orders_refresh_locked(
                cache_key,
                active,
                status="poisoned" if reason != "superseded" else "superseded",
                reason=reason,
                replacement_request_id=replacement_request_id,
                set_done=True,
            )
        poison_foreground_read(
            "orders",
            request_id=request_id,
            source=str(retired.get("source") or "monitor"),
            reason=reason,
            context_hash=context_hash or retired.get("context_hash"),
            priority=retired.get("priority"),
            generation=retired.get("generation"),
            last_started_step=retired.get("last_started_step"),
            last_finished_step=retired.get("last_finished_step"),
        )
        self._record_orders_refresh_retired_metric(
            "orders_refresh_superseded" if reason == "superseded" else "orders_refresh_poisoned",
            retired,
            context_hash=context_hash,
            replacement_request_id=replacement_request_id,
        )
        self._expire_load_slot(
            request_id,
            reason=reason,
            scope="orders",
            context_hash=context_hash or str(retired.get("context_hash") or ""),
            source=str(retired.get("source") or "monitor"),
        )
        return True

    def _mark_orders_refresh_stalled(self, cache_key, *, request_id: str, step_snapshot: dict[str, Any]) -> bool:
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if not active or active.get("request_id") != request_id:
                return False
            active["status"] = "stalled"
            active["stalled_monotonic"] = time.monotonic()
            active["last_started_step"] = step_snapshot.get("last_started_step")
            active["last_finished_step"] = step_snapshot.get("last_finished_step")
            active["last_step_status"] = step_snapshot.get("last_step_status")
        return True

    def _start_orders_load_watchdog(
        self,
        *,
        done_event: threading.Event,
        context: OrdersContext,
        context_hash: str,
        request_id: str,
        source: str,
        priority: str,
        step_state: dict[str, Any],
    ) -> None:
        threshold_sec = float(READ_ORDERS_STALL_THRESHOLD_SEC or 0.0)
        if threshold_sec <= 0:
            return

        started = time.monotonic()

        def watchdog() -> None:
            if done_event.wait(threshold_sec):
                return
            elapsed_ms = (time.monotonic() - started) * 1000.0
            step_snapshot = self._orders_step_snapshot(step_state)
            cache_key = context.cache_key()
            self._mark_orders_refresh_stalled(cache_key, request_id=request_id, step_snapshot=step_snapshot)
            mark_foreground_read_stalled(
                "orders",
                request_id=request_id,
                source=source,
                context_hash=context_hash,
                priority=self._normalize_priority(priority),
                last_started_step=step_snapshot.get("last_started_step"),
                last_finished_step=step_snapshot.get("last_finished_step"),
            )
            fields = {
                "admission_id": context.admission_id,
                "source": self._orders_metric_source(source, cache_hit=False),
                "request_source": self._normalize_orders_request_source(source),
                "context_hash": context_hash,
                "trace_id": request_id,
                "request_id": request_id,
                "priority": self._normalize_priority(priority),
                "threshold_ms": round(threshold_sec * 1000.0, 3),
                "last_started_step": step_snapshot.get("last_started_step"),
                "last_finished_step": step_snapshot.get("last_finished_step"),
                "last_step_status": step_snapshot.get("last_step_status"),
            }
            logger.warning(
                "[ReadCoordinator] orders_load_stalled elapsed_ms=%.2f threshold_ms=%.2f admission_id=%s source=%s context_hash=%s trace_id=%s last_started_step=%s last_finished_step=%s",
                elapsed_ms,
                threshold_sec * 1000.0,
                context.admission_id,
                source,
                context_hash,
                request_id,
                fields["last_started_step"],
                fields["last_finished_step"],
            )
            record_metric("orders_load_stalled", round(elapsed_ms, 3), **fields)
            record_metric(
                "foreground_read_stalled",
                round(elapsed_ms, 3),
                activity_name="orders",
                active_count=1,
                **fields,
            )
            poison_delay_sec = max(0.0, READ_ORDERS_POISON_THRESHOLD_SEC - threshold_sec)
            if done_event.wait(poison_delay_sec):
                return
            poisoned = self._poison_orders_refresh(
                cache_key,
                request_id=request_id,
                reason="stalled_timeout",
                context_hash=context_hash,
            )
            if not poisoned:
                poison_foreground_read(
                    "orders",
                    request_id=request_id,
                    source=source,
                    reason="stalled_timeout",
                    context_hash=context_hash,
                    priority=self._normalize_priority(priority),
                    last_started_step=step_snapshot.get("last_started_step"),
                    last_finished_step=step_snapshot.get("last_finished_step"),
                )
                self._expire_load_slot(
                    request_id,
                    reason="stalled_timeout",
                    scope="orders",
                    context_hash=context_hash,
                    source=source,
                )
            if poisoned:
                record_metric(
                    "foreground_read_poisoned",
                    round((time.monotonic() - started) * 1000.0, 3),
                    activity_name="orders",
                    admission_id=context.admission_id,
                    source=self._orders_metric_source(source, cache_hit=False),
                    request_source=self._normalize_orders_request_source(source),
                    context_hash=context_hash,
                    trace_id=request_id,
                    request_id=request_id,
                    priority=self._normalize_priority(priority),
                    last_started_step=step_snapshot.get("last_started_step"),
                    last_finished_step=step_snapshot.get("last_finished_step"),
                )

        threading.Thread(target=watchdog, name="OrdersLoadWatchdog", daemon=True).start()

    def _begin_orders_refresh(
        self,
        *,
        context: OrdersContext,
        context_hash: str,
        request_id: str,
        source: str,
        priority: str,
        done_event: threading.Event,
        committed_change_id: int = 0,
    ) -> dict[str, Any]:
        cache_key = context.cache_key()
        incoming_source = self._normalize_orders_request_source(source)
        incoming_priority = self._normalize_priority(priority)
        poison_after_lock = None
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if active is not None:
                active_status = str(active.get("status") or "active")
                elapsed_sec = max(0.0, time.monotonic() - float(active.get("started_monotonic") or 0.0))
                if active_status == "stalled" and elapsed_sec >= READ_ORDERS_POISON_THRESHOLD_SEC:
                    poison_after_lock = self._retire_orders_refresh_locked(
                        cache_key,
                        active,
                        status="poisoned",
                        reason="stalled_timeout",
                        replacement_request_id=request_id,
                        set_done=True,
                    )
                elif active_status in {"cancelled", "poisoned", "expired", "superseded", "finished"}:
                    self._orders_active_refreshes.pop(cache_key, None)
                elif self._orders_should_supersede_active_refresh(active, incoming_source, incoming_priority):
                    poison_after_lock = self._retire_orders_refresh_locked(
                        cache_key,
                        active,
                        status="superseded",
                        reason="superseded",
                        replacement_request_id=request_id,
                        set_done=True,
                    )
                else:
                    return {**active, "started": False}

            generation = next(self._orders_generation_counter)
            active = {
                "started": True,
                "status": "active",
                "cache_key": cache_key,
                "admission_id": context.admission_id,
                "context_hash": context_hash,
                "request_id": request_id,
                "generation": generation,
                "source": incoming_source,
                "committed_change_id": committed_change_id,
                "priority": incoming_priority,
                "started_at": datetime.now().isoformat(timespec="milliseconds"),
                "done_event": done_event,
                "started_monotonic": time.monotonic(),
                "last_started_step": None,
                "last_finished_step": None,
                "last_step_status": None,
            }
            self._orders_active_refreshes[cache_key] = active
        if poison_after_lock is not None:
            retired_reason = str(poison_after_lock.get("retired_reason") or poison_after_lock.get("status") or "superseded")
            poison_foreground_read(
                "orders",
                request_id=str(poison_after_lock.get("request_id") or ""),
                source=str(poison_after_lock.get("source") or "monitor"),
                reason=retired_reason,
                context_hash=poison_after_lock.get("context_hash"),
                priority=poison_after_lock.get("priority"),
                generation=poison_after_lock.get("generation"),
                last_started_step=poison_after_lock.get("last_started_step"),
                last_finished_step=poison_after_lock.get("last_finished_step"),
            )
            self._record_orders_refresh_retired_metric(
                "orders_refresh_superseded" if retired_reason == "superseded" else "orders_refresh_poisoned",
                poison_after_lock,
                context_hash=context_hash,
                replacement_request_id=request_id,
            )
            self._expire_load_slot(
                str(poison_after_lock.get("request_id") or ""),
                reason=retired_reason,
                scope="orders",
                context_hash=str(poison_after_lock.get("context_hash") or context_hash),
                source=str(poison_after_lock.get("source") or "monitor"),
            )
        return active

    def _orders_should_supersede_active_refresh(
        self,
        active: dict[str, Any],
        incoming_source: str,
        incoming_priority: str,
    ) -> bool:
        active_status = str(active.get("status") or "active")
        active_source = str(active.get("source") or "monitor")
        active_priority = str(active.get("priority") or "MEDIUM")
        incoming_visible = incoming_source in {"click", "post_finalize"}
        active_visible = active_source in {"click", "post_finalize"}
        if incoming_visible and not active_visible:
            return True
        if active_status == "stalled" and incoming_visible:
            return self._orders_refresh_rank(incoming_source, incoming_priority) >= self._orders_refresh_rank(
                active_source,
                active_priority,
            )
        return False

    def _finish_orders_refresh(self, cache_key, *, request_id: str) -> None:
        with self._orders_refresh_lock:
            active = self._orders_active_refreshes.get(cache_key)
            if active and active.get("request_id") == request_id:
                self._retire_orders_refresh_locked(
                    cache_key,
                    active,
                    status="finished",
                    reason="finished",
                )

    def _coalesced_orders_snapshot(
        self,
        *,
        context: OrdersContext,
        active: dict[str, Any],
        source: str,
        priority: str,
        started: float,
        request_id: str,
        required_version: int = 0,
        deadline: Optional[float] = None,
    ):
        active_done = active.get("done_event")
        wait_sec = READ_ORDERS_COALESCE_WAIT_SEC
        if deadline is not None:
            wait_sec = min(wait_sec, max(0.0, deadline - time.perf_counter()))
        if isinstance(active_done, threading.Event) and wait_sec > 0:
            active_done.wait(wait_sec)
        if deadline is not None and time.perf_counter() >= deadline:
            return None
        snapshot = self.get_cached_or_stale_orders_tab(context)
        if snapshot is not None and int(snapshot.get("version") or 0) < int(required_version or 0):
            logger.info(
                "[ReadCoordinator] orders_refresh_coalesced_below_required_version "
                "context_hash=%s request_id=%s version=%s required_version=%s",
                context.hash(), request_id, snapshot.get("version"), required_version,
            )
            record_metric(
                "orders_refresh_coalesced_below_required_version", 1,
                admission_id=context.admission_id, context_hash=context.hash(),
                request_id=request_id, active_request_id=active.get("request_id"),
                version=int(snapshot.get("version") or 0), required_version=int(required_version),
            )
            return None
        if snapshot is None:
            logger.warning(
                "[ReadCoordinator] orders_refresh_coalesced_no_snapshot admission_id=%s source=%s active_request_id=%s request_id=%s context_hash=%s",
                context.admission_id,
                source,
                active.get("request_id"),
                request_id,
                context.hash(),
            )
            record_metric(
                "orders_refresh_coalesced_no_snapshot",
                1,
                admission_id=context.admission_id,
                source=self._orders_metric_source(source, cache_hit=False),
                request_source=self._normalize_orders_request_source(source),
                context_hash=context.hash(),
                active_request_id=active.get("request_id"),
                request_id=request_id,
                active_status=active.get("status"),
                priority=self._normalize_priority(priority),
            )
            return None

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        base = "stale_base" if context.cache_key() in self._orders_stale_snapshots else "cache"
        logger.info(
            "[ReadCoordinator] orders_refresh_coalesced admission_id=%s source=%s active_request_id=%s request_id=%s context_hash=%s base=%s active_status=%s",
            context.admission_id,
            source,
            active.get("request_id"),
            request_id,
            context.hash(),
            base,
            active.get("status"),
        )
        record_metric(
            "orders_refresh_coalesced",
            1,
            admission_id=context.admission_id,
            source=self._orders_metric_source(source, cache_hit=False),
            request_source=self._normalize_orders_request_source(source),
            context_hash=context.hash(),
            active_request_id=active.get("request_id"),
            request_id=request_id,
            active_generation=active.get("generation"),
            active_status=active.get("status"),
            priority=self._normalize_priority(priority),
            base=base,
        )
        self.record_orders_ui_event("duplicate_load_prevented", role=context.role, context_hash=context.hash())
        self._record_orders_load_telemetry(
            source=source,
            cache_hit=True,
            delta_applied=False,
            delta_failure_reason="0",
            delta_time_ms=0.0,
            elapsed_ms=elapsed_ms,
            fallback_after_delta=False,
            admission_id=context.admission_id,
            context_hash=context.hash(),
            trace_id=snapshot.get("load_trace_id") or active.get("request_id") or request_id,
            request_id=request_id,
            priority=priority,
            fallback_used=0,
            base=base,
            version=int(snapshot.get("version") or 0),
        )
        return snapshot

    def _load_slot(
        self,
        *,
        priority: str,
        scope: str,
        context_hash: str,
        source: str,
        timeout_sec: float,
        trace_id: str,
    ):
        priority_name = self._normalize_priority(priority)
        priority_weight = _PRIORITY_WEIGHTS[priority_name]
        request_seq = next(self._load_counter)
        payload = (priority_weight, request_seq, trace_id, scope, context_hash, source)
        deadline = time.monotonic() + float(timeout_sec or READ_LOAD_TIMEOUT_SEC)

        class _LoadGuard:
            def __init__(self, coordinator):
                self.coordinator = coordinator

            def __enter__(self_inner):
                with self._load_condition:
                    heapq.heappush(self._load_waiting, payload)
                    while True:
                        head = self._load_waiting[0] if self._load_waiting else None
                        is_head = bool(head and head[1] == request_seq)
                        if is_head and len(self._active_load_tokens) < self.max_concurrent_loads:
                            heapq.heappop(self._load_waiting)
                            self._active_load_tokens[trace_id] = {
                                "scope": scope,
                                "priority": priority_name,
                                "source": source,
                                "context_hash": context_hash,
                                "started_monotonic": time.monotonic(),
                            }
                            self._active_loads = len(self._active_load_tokens)
                            logger.info(
                                "[ReadCoordinator] load_start scope=%s priority=%s source=%s context_hash=%s trace_id=%s active=%s",
                                scope,
                                priority_name,
                                source,
                                context_hash,
                                trace_id,
                                self._active_loads,
                            )
                            return trace_id
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self._remove_waiting_request(request_seq)
                            logger.error(
                                "[ReadCoordinator] load_timeout scope=%s priority=%s source=%s context_hash=%s trace_id=%s timeout_sec=%.1f",
                                scope,
                                priority_name,
                                source,
                                context_hash,
                                trace_id,
                                float(timeout_sec or READ_LOAD_TIMEOUT_SEC),
                            )
                            raise TimeoutError(
                                f"ReadCoordinator load timeout scope={scope} priority={priority_name} context_hash={context_hash}"
                            )
                        self._load_condition.wait(timeout=remaining)

            def __exit__(self_inner, exc_type, exc, tb):
                with self._load_condition:
                    released = self._active_load_tokens.pop(trace_id, None) is not None
                    self._active_loads = len(self._active_load_tokens)
                    logger.info(
                        "[ReadCoordinator] load_finish scope=%s priority=%s source=%s context_hash=%s trace_id=%s active=%s released=%s",
                        scope,
                        priority_name,
                        source,
                        context_hash,
                        trace_id,
                        self._active_loads,
                        int(released),
                    )
                    self._load_condition.notify_all()

        return _LoadGuard(self)

    def _expire_load_slot(
        self,
        trace_id: str,
        *,
        reason: str,
        scope: str,
        context_hash: str,
        source: str,
    ) -> bool:
        if not trace_id:
            return False
        with self._load_condition:
            payload = self._active_load_tokens.pop(str(trace_id), None)
            if payload is None:
                return False
            self._active_loads = len(self._active_load_tokens)
            logger.warning(
                "[ReadCoordinator] load_slot_expired scope=%s source=%s context_hash=%s trace_id=%s reason=%s active=%s",
                scope,
                source,
                context_hash,
                trace_id,
                reason,
                self._active_loads,
            )
            record_metric(
                "read_load_slot_expired",
                1,
                scope=scope,
                source=source,
                context_hash=context_hash,
                trace_id=trace_id,
                request_id=trace_id,
                reason=reason,
                active=self._active_loads,
            )
            self._load_condition.notify_all()
            return True

    def _remove_waiting_request(self, request_seq: int) -> None:
        remaining = [entry for entry in self._load_waiting if entry[1] != request_seq]
        if len(remaining) != len(self._load_waiting):
            self._load_waiting = remaining
            heapq.heapify(self._load_waiting)

    @staticmethod
    def _normalize_priority(value: str) -> str:
        name = str(value or "MEDIUM").strip().upper()
        if name not in _PRIORITY_WEIGHTS:
            return "MEDIUM"
        return name
