from rem_card.app.db_wait_diagnostics import observe, observed_scope, observed_call, bind_connection, mark_stage
from rem_card.app.connection_diagnostics import connection_observation, connection_phase
from rem_card.app.read_operation_diagnostics import ReadOperationDiagnostics
from rem_card.app import sqlite_connection_diagnostics as connection_diagnostics
import json
import os
import random
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable, Optional
from uuid import uuid4

from rem_card.app.db_lifecycle import (
    DB_CYCLE_META_KEY,
    cancel_manual_rotation,
    find_active_emergency_nurse_sessions,
    find_active_rotation_role_locks,
    manual_rotation_undo_status,
    maybe_rotate_database_if_due,
    rotate_database_now,
)
from rem_card.app.db_runtime_context import DbRuntimeContext, build_network_runtime_context
from rem_card.app.durable_sql_outbox import (
    DeferredWriteCursor,
    DurableSqlOutbox,
    RecordingCursor,
    is_corruption_write_error,
    is_retryable_write_error,
)
from rem_card.app.db_availability import (
    DatabaseClosedError,
    is_database_unavailable_error,
    notify_database_unavailable,
)
from rem_card.app.daily_backup_scheduler import (
    DailyBackupScheduler,
    daily_backup_enabled_from_environment,
    normalize_backup_role,
)
from rem_card.app.client_identity import get_client_id
from rem_card.app.foreground_activity import foreground_activity_snapshot, should_defer_background_io, user_idle_seconds
from rem_card.app.logger import logger
from rem_card.app.local_replica_sync import (
    LocalReplicaSync,
    build_local_replica_path,
)
from rem_card.services.local_replica_health import (
    LocalReplicaRoleHealth,
    build_local_replica_health_path,
)
from rem_card.app.local_replica_worker import DEFAULT_REPLICA_SYNC_TIMEOUT_SEC, MAX_REPLICA_SYNC_TIMEOUT_SEC
from rem_card.app.local_metrics import record_metric
from rem_card.app.maintenance_activity import active_maintenance_snapshot, maintenance_task
from rem_card.app.network_maintenance import find_active_network_sessions, network_maintenance_lock
from rem_card.app.network_write_worker import (
    DEFAULT_NETWORK_WRITE_TIMEOUT_SEC,
    NetworkWriteWorkerClient,
    NetworkWriteWorkerTimeout,
)
from rem_card.app.paths import (
    LOCAL_CACHE_DIR,
    LOCAL_REMCARD_OUTBOX_PATH,
)
from rem_card.app.runtime_paths import (
    get_existing_sqlite_rw_uri,
    is_selected_dev_database_file,
)
from rem_card.app.schema_migration_guard import ensure_unified_schema_with_migration_backup
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.app.startup_check_worker import startup_access_waiter, wait_for_schema_migration
from rem_card.app.startup_db_guard import (
    is_confirmed_db_corruption_reason,
    is_retryable_db_availability_reason,
    recover_shared_db_with_locks,
    recover_runtime_read_journal,
)
from rem_card.app.unified_db_schema import (
    MEDICAL_MIGRATION_SQL,
    SCHEMA_FASTPATH_META_KEY,
    SCHEMA_FASTPATH_REV,
    SCHEMA_MIN_MIGRATION_VERSION,
)
from rem_card.app.sqlite_shared import (
    FileWriteLock,
    QueuedWriteDeadlineExceeded,
    NETWORK_SAFE_DB_PROFILE,
    SQLiteBackupDeferred,
    SQLiteWriteController,
    SQLiteTransactionCleanupError,
    SQLiteBeginBusyError,
    backup_connection,
    backup_meta_path,
    backup_new_database_snapshot,
    configure_connection,
    find_latest_backup,
    list_backup_candidates,
    run_integrity_check,
    run_quick_check,
)
from rem_card.app.version import APP_VERSION


_NETWORK_RUNTIME_CONTEXT = build_network_runtime_context()
BAZA_DIR = _NETWORK_RUNTIME_CONTEXT.baza_dir
BACKUP_HEALTH_DIR = _NETWORK_RUNTIME_CONTEXT.medical_backup_health_dir
BACKUPS_RC_DIR = _NETWORK_RUNTIME_CONTEXT.medical_backups_root_dir
BACKUPS_VALID_DIR = _NETWORK_RUNTIME_CONTEXT.medical_backups_valid_dir
CLIENT_POLICY_PATH = _NETWORK_RUNTIME_CONTEXT.medical_client_policy_path
DB_LOCK_PATH = _NETWORK_RUNTIME_CONTEXT.medical_db_lock_path
DB_ROTATION_LOCK_PATH = _NETWORK_RUNTIME_CONTEXT.medical_db_rotation_lock_path
INVALID_BACKUPS_DIR = _NETWORK_RUNTIME_CONTEXT.medical_invalid_backups_dir
QUARANTINE_DIR = _NETWORK_RUNTIME_CONTEXT.medical_quarantine_dir

GLOBAL_CHANGELOG_ENTITIES = ("patients", "admissions", "beds", "operations", "diet_templates")
RUNTIME_BACKUP_PREFIXES = ("startup_", "periodic_", "backup_", "shutdown_")
MAX_RUNTIME_BACKUPS = max(5, int(os.environ.get("REMCARD_MAX_RUNTIME_BACKUPS", "6")))
RUNTIME_BACKUP_MAX_TOTAL_BYTES = max(
    128 * 1024 * 1024,
    int(float(os.environ.get("REMCARD_RUNTIME_BACKUP_MAX_TOTAL_GB", "0.75")) * 1024 * 1024 * 1024),
)
RUNTIME_BACKUP_RETENTION_DAYS = max(3, int(os.environ.get("REMCARD_RUNTIME_BACKUP_RETENTION_DAYS", "21")))
PERIODIC_BACKUP_INTERVAL_SEC = 10 * 60
PERIODIC_BACKUP_RETRY_SEC = 30.0
AUTO_ROTATION_DB_LOCK_RETRY_DELAYS_SEC = (0.5, 1.5)
RUNTIME_AUTO_BACKUPS_ENABLED = os.environ.get("REMCARD_RUNTIME_AUTO_BACKUPS", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
PERIODIC_BACKUP_FOREGROUND_IDLE_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_PERIODIC_BACKUP_FOREGROUND_IDLE_SEC", "5")),
)
HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC = max(
    PERIODIC_BACKUP_FOREGROUND_IDLE_SEC,
    float(os.environ.get("REMCARD_HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC", "120")),
)
HEAVY_MAINTENANCE_STARTUP_GRACE_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_HEAVY_MAINTENANCE_STARTUP_GRACE_SEC", "900")),
)
MAINTENANCE_DEFER_WARN_SEC = max(
    60.0,
    float(os.environ.get("REMCARD_MAINTENANCE_DEFER_WARN_SEC", "1800")),
)
CENTRAL_IO_LOCK_WAIT_WARN_MS = max(
    0.0,
    float(os.environ.get("REMCARD_CENTRAL_IO_LOCK_WAIT_WARN_MS", "250")),
)
BACKGROUND_INTEGRITY_ENABLED = os.environ.get("REMCARD_BACKGROUND_INTEGRITY_ENABLED", "0") == "1"
INTEGRITY_CHECK_INTERVAL_SEC = max(
    60 * 60,
    int(float(os.environ.get("REMCARD_INTEGRITY_CHECK_INTERVAL_SEC", str(6 * 60 * 60)))),
)
INTEGRITY_START_DELAY_SEC = max(
    60,
    int(float(os.environ.get("REMCARD_INTEGRITY_START_DELAY_SEC", "300"))),
)
INTEGRITY_DEFER_RETRY_SEC = max(
    5.0,
    float(os.environ.get("REMCARD_INTEGRITY_DEFER_RETRY_SEC", "60")),
)
LOCAL_READ_AFTER_WRITE_GRACE_SEC = 1.5
LOCAL_REPLICA_MAX_STALE_SEC = max(
    5.0,
    float(os.environ.get("REMCARD_LOCAL_REPLICA_MAX_STALE_SEC", "60")),
)
LOCAL_REPLICA_SYNC_TIMEOUT_SEC = max(
    2.0,
    min(
        MAX_REPLICA_SYNC_TIMEOUT_SEC,
        float(
            os.environ.get(
                "REMCARD_LOCAL_REPLICA_SYNC_TIMEOUT_SEC",
                str(DEFAULT_REPLICA_SYNC_TIMEOUT_SEC),
            )
        ),
    ),
)
OUTBOX_REPLAY_INTERVAL_SEC = 3.0
OUTBOX_MAX_ATTEMPTS = 80
OUTBOX_MAX_RETRY_DELAY_SEC = 120.0
OUTBOX_HEALTH_LOG_INTERVAL_SEC = max(
    10.0,
    float(os.environ.get("REMCARD_OUTBOX_HEALTH_LOG_INTERVAL_SEC", "60")),
)
OUTBOX_HEALTH_WARN_PENDING = max(
    1,
    int(os.environ.get("REMCARD_OUTBOX_HEALTH_WARN_PENDING", "40")),
)
NETWORK_WRITE_WORKER_ENABLED = os.environ.get("REMCARD_NETWORK_WRITE_WORKER", "1") != "0"
NETWORK_WRITE_WORKER_TIMEOUT_SEC = max(
    5.0,
    min(
        15.0,
        float(
            os.environ.get(
                "REMCARD_NETWORK_WRITE_WORKER_TIMEOUT_SEC",
                str(DEFAULT_NETWORK_WRITE_TIMEOUT_SEC),
            )
        ),
    ),
)
NETWORK_WRITE_LOCAL_COORDINATION_TIMEOUT_SEC = max(
    0.1,
    min(
        2.0,
        float(os.environ.get("REMCARD_NETWORK_WRITE_LOCAL_COORDINATION_TIMEOUT_SEC", "0.5")),
    ),
)
DEFERRED_WRITE_FALLBACK_ENABLED = os.environ.get("REMCARD_DEFERRED_WRITE_FALLBACK", "0") == "1"
READ_LOCK_RETRIES = 2
READ_LOCK_RETRY_DELAY_SEC = 0.08
LOCKED_READ_LOG_INTERVAL_SEC = 15.0
CONNECTION_PROFILE_LOCK_TIMEOUT_SEC = max(
    0.1,
    float(os.environ.get("REMCARD_CONNECTION_PROFILE_LOCK_TIMEOUT_SEC", "12")),
)
CONNECTION_PROFILE_LOCK_RETRY_MIN_SEC = max(
    0.01,
    float(os.environ.get("REMCARD_CONNECTION_PROFILE_LOCK_RETRY_MIN_SEC", "0.05")),
)
CONNECTION_PROFILE_LOCK_RETRY_MAX_SEC = max(
    CONNECTION_PROFILE_LOCK_RETRY_MIN_SEC,
    float(os.environ.get("REMCARD_CONNECTION_PROFILE_LOCK_RETRY_MAX_SEC", "0.15")),
)
STARTUP_QUICKCHECK_TTL_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_STARTUP_QUICKCHECK_TTL_SEC", str(6 * 60 * 60))),
)
STARTUP_GUARD_QUICKCHECK_ENV = "REMCARD_STARTUP_GUARD_QUICKCHECK_OK"
STARTUP_GUARD_QUICKCHECK_MAX_AGE_SEC = 10 * 60
STARTUP_QUICKCHECK_META_KEY = "startup_last_quick_check_ts"
STARTUP_QUICKCHECK_STATE_VERSION = 3
STARTUP_QUICKCHECK_STATE_PATH = os.path.join(BACKUP_HEALTH_DIR, "startup_quick_check_state.json")
STARTUP_QUICKCHECK_BACKGROUND_DELAY_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_STARTUP_QUICKCHECK_BACKGROUND_DELAY_SEC", "20")),
)
STARTUP_QUICKCHECK_BACKGROUND_INTERVAL_SEC = max(
    60.0,
    float(os.environ.get("REMCARD_STARTUP_QUICKCHECK_BACKGROUND_INTERVAL_SEC", str(STARTUP_QUICKCHECK_TTL_SEC))),
)
STARTUP_QUICKCHECK_BACKGROUND_ENABLED = os.environ.get("REMCARD_STARTUP_QUICKCHECK_BACKGROUND_ENABLED", "0") == "1"
STARTUP_QUICKCHECK_IDLE_GRACE_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_STARTUP_QUICKCHECK_IDLE_GRACE_SEC", "3")),
)
STARTUP_QUICKCHECK_SLOW_MS = max(
    1000.0,
    float(os.environ.get("REMCARD_STARTUP_QUICKCHECK_SLOW_MS", "2000")),
)
STARTUP_QUICKCHECK_SLOW_BACKOFF_SEC = max(
    STARTUP_QUICKCHECK_BACKGROUND_INTERVAL_SEC,
    float(os.environ.get("REMCARD_STARTUP_QUICKCHECK_SLOW_BACKOFF_SEC", "600")),
)
BACKGROUND_MAINTENANCE_IO_COOLDOWN_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_BACKGROUND_MAINTENANCE_IO_COOLDOWN_SEC", "20")),
)
SHUTDOWN_BACKUP_MIN_INTERVAL_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_SHUTDOWN_BACKUP_MIN_INTERVAL_SEC", str(6 * 60 * 60))),
)
SHUTDOWN_CENTRAL_IO_LOCK_TIMEOUT_SEC = max(
    0.1,
    float(os.environ.get("REMCARD_SHUTDOWN_CENTRAL_IO_LOCK_TIMEOUT_SEC", "3.0")),
)
CHANGELOG_LIVE_TRIM_ENABLED = os.environ.get("REMCARD_CHANGELOG_LIVE_TRIM_ENABLED", "0") == "1"
CHANGELOG_LIVE_CAP_ROWS = max(20_000, int(os.environ.get("REMCARD_CHANGELOG_LIVE_CAP_ROWS", "120000")))
CHANGELOG_LIVE_TRIM_BATCH = max(1_000, int(os.environ.get("REMCARD_CHANGELOG_LIVE_TRIM_BATCH", "20000")))
CHANGELOG_LIVE_TRIM_INTERVAL_SEC = max(
    10.0,
    float(os.environ.get("REMCARD_CHANGELOG_LIVE_TRIM_INTERVAL_SEC", "90")),
)
CHANGELOG_LIVE_TRIM_ON_STARTUP = os.environ.get("REMCARD_CHANGELOG_LIVE_TRIM_ON_STARTUP", "0") == "1"
CHANGELOG_LIVE_TRIM_STARTUP_GRACE_SEC = max(
    0.0,
    float(os.environ.get("REMCARD_CHANGELOG_LIVE_TRIM_STARTUP_GRACE_SEC", "8.0")),
)
LOCAL_CACHE_RETENTION_DAYS = max(3, int(os.environ.get("REMCARD_LOCAL_CACHE_RETENTION_DAYS", "21")))
LOCAL_CACHE_MAX_FILES = max(20, int(os.environ.get("REMCARD_LOCAL_CACHE_MAX_FILES", "30")))
LOCAL_CACHE_CLEANUP_MIN_INTERVAL_SEC = max(
    60.0,
    float(os.environ.get("REMCARD_LOCAL_CACHE_CLEANUP_MIN_INTERVAL_SEC", "900")),
)


def _is_local_cache_path_writable(db_path: str) -> bool:
    dir_path = os.path.dirname(db_path) or "."
    try:
        os.makedirs(dir_path, exist_ok=True)
        probe = os.path.join(
            dir_path,
            f".remcard_write_probe_{os.getpid()}_{int(time.time() * 1000)}.tmp",
        )
        with open(probe, "wb") as fh:
            fh.write(b"1")
        os.remove(probe)
    except Exception:
        return False

    if os.path.exists(db_path):
        try:
            with open(db_path, "ab"):
                pass
        except Exception:
            return False
    return True


class DatabaseManager:
    def __init__(
        self,
        journal_db_path,
        remcard_db_path=None,
        runtime_context: DbRuntimeContext | None = None,
        role: str | None = None,
    ):
        self.runtime_context = self._resolve_runtime_context(journal_db_path, remcard_db_path, runtime_context)
        self._runtime_role = str(role or "").strip().lower() or "default"
        self.journal_db_path = self.runtime_context.medical_db_path
        self.remcard_db_path = self.runtime_context.medical_db_path
        self.db_path = self.runtime_context.medical_db_path
        self.medical_db_lock_path = self.runtime_context.medical_db_lock_path
        self.medical_backups_valid_dir = self.runtime_context.medical_backups_valid_dir
        self.medical_backups_root_dir = self.runtime_context.medical_backups_root_dir
        self.medical_backup_health_dir = self.runtime_context.medical_backup_health_dir
        self.medical_invalid_backups_dir = self.runtime_context.medical_invalid_backups_dir
        self.medical_quarantine_dir = self.runtime_context.medical_quarantine_dir
        self.medical_db_rotation_lock_path = self.runtime_context.medical_db_rotation_lock_path
        self.medical_client_policy_path = self.runtime_context.medical_client_policy_path
        self.medical_startup_quickcheck_state_path = self.runtime_context.medical_startup_quickcheck_state_path
        self.baza_dir = self.runtime_context.baza_dir
        self._periodic_backup_interval_sec = PERIODIC_BACKUP_INTERVAL_SEC
        self._last_backup_ts = time.time()
        self._periodic_backup_lock = threading.Lock()
        self._periodic_backup_timer: Optional[threading.Timer] = None
        self._startup_ts = time.time()
        self._integrity_stop_evt = threading.Event()
        self._integrity_thread: Optional[threading.Thread] = None
        self._startup_quickcheck_stop_evt = threading.Event()
        self._startup_quickcheck_thread: Optional[threading.Thread] = None
        self._local_first_enabled = (
            str(getattr(self.runtime_context, "mode", "") or "") == "network"
            and os.environ.get("REMCARD_LOCAL_FIRST_SYNC", "1") != "0"
        )
        self._local_sync_interval_sec = max(
            1.0,
            float(os.environ.get("REMCARD_LOCAL_SYNC_INTERVAL_SEC", "2")),
        )
        self._local_replica: Optional[LocalReplicaSync] = None
        self._local_replica_failure_callback: Callable[[dict[str, Any]], None] | None = None
        self._outbox_enabled = os.environ.get("REMCARD_LOCAL_OUTBOX_SYNC", "0") == "1"
        self._outbox_replay_interval_sec = max(1.0, float(os.environ.get("REMCARD_LOCAL_OUTBOX_REPLAY_SEC", str(OUTBOX_REPLAY_INTERVAL_SEC))))
        self._outbox: Optional[DurableSqlOutbox] = None
        self._outbox_stop_evt = threading.Event()
        self._outbox_wakeup_evt = threading.Event()
        self._outbox_thread: Optional[threading.Thread] = None
        try:
            self._client_id = get_client_id()
        except Exception as exc:
            self._client_id = f"legacy-{socket.gethostname().lower()}"
            logger.warning("Stable client identity is unavailable; using host fallback: %s", exc)
        self._node_id = f"{self._client_id}:rem_card"
        self._local_replica_path = build_local_replica_path(
            cache_dir=LOCAL_CACHE_DIR,
            central_db_path=self.db_path,
            client_id=self._client_id,
            role=self._runtime_role,
        )
        self._local_replica_health_path = build_local_replica_health_path(
            self._local_replica_path
        )
        self._network_write_worker: NetworkWriteWorkerClient | None = None
        self._local_replica_visibility_lock = threading.Lock()
        self._required_local_replica_cursor = 0
        self._local_replica_cycle_seen = ""
        self._prefer_central_reads_until = 0.0
        self._outbox_health_log_interval_sec = OUTBOX_HEALTH_LOG_INTERVAL_SEC
        self._outbox_health_warn_pending = OUTBOX_HEALTH_WARN_PENDING
        self._last_outbox_health_log_ts = 0.0
        self._last_seen_change_cursor = 0
        self._last_locked_read_log_ts = 0.0
        self._changelog_live_trim_enabled = CHANGELOG_LIVE_TRIM_ENABLED
        self._changelog_live_cap_rows = CHANGELOG_LIVE_CAP_ROWS
        self._changelog_live_trim_batch = CHANGELOG_LIVE_TRIM_BATCH
        self._changelog_live_trim_interval_sec = CHANGELOG_LIVE_TRIM_INTERVAL_SEC
        self._last_changelog_live_trim_ts = 0.0
        self._changelog_live_trim_grace_until = time.time() + CHANGELOG_LIVE_TRIM_STARTUP_GRACE_SEC
        self._last_local_cache_cleanup_ts = 0.0
        self._thread_state = threading.local()
        self._central_io_lock = threading.RLock()
        self._closed = False
        self._quarantined_write_conn = None
        self._quarantined_write_closed = False
        self.startup_metrics: dict[str, float] = {}
        self._startup_pre_connect_fingerprint: Optional[dict[str, Any]] = self._startup_db_fingerprint()
        self._startup_quickcheck_ok_ts: Optional[int] = None
        self._startup_quickcheck_skipped_ts: Optional[int] = None
        self._write_activity_lock = threading.Lock()
        self._active_write_count = 0
        self._last_write_activity_ts = 0.0
        self._write_queue_idle_probe: Optional[Callable[[], bool]] = None
        self._rotation_quiesce_begin: Optional[Callable[[], dict[str, Any]]] = None
        self._rotation_quiesce_end: Optional[Callable[[dict[str, Any]], None]] = None
        self._close_state_lock = threading.Lock()
        self._closing = False
        self._startup_quickcheck_next_allowed_ts = 0.0
        self._last_heavy_maintenance_ts = 0.0
        self._last_heavy_maintenance_source = ""
        self._maintenance_deferred_since: dict[str, float] = {}
        self._daily_backup_scheduler: DailyBackupScheduler | None = None
        self._daily_backup_probe_state: dict[str, Any] = {
            "enabled": False,
            "running": False,
            "status": "not_started",
        }

        owner_id = f"{socket.gethostname()}:{os.getpid()}:rem_card"
        self.write_controller = SQLiteWriteController(
            db_path=self.db_path,
            lock_path=self.medical_db_lock_path,
            owner_id=owner_id,
            logger=logger,
            on_connection_quarantined=self._on_write_connection_quarantined,
        )

        self._journal_conn: Optional[sqlite3.Connection] = None
        self._remcard_conn: Optional[sqlite3.Connection] = None
        self._central_read_conns: dict[threading.Thread, sqlite3.Connection] = {}

        self._measure_startup_phase("connection_profile_ms", self._init_connections)
        try:
            self._verify_quick_integrity_or_restore()
            self._measure_startup_phase("schema_init_ms", self._init_unified_schema)
        except BaseException as exc:
            # Bootstrap has no container to close this connection yet.
            if self._remcard_conn is not None:
                try:
                    connection_diagnostics.close_connection(self._remcard_conn)
                except Exception:
                    exc.cleanup_failed = True
                    logger.exception("Could not close the database after startup failed")
                else:
                    self._remcard_conn = self._journal_conn = None
            raise
        self._ensure_cycle_meta_initialized()
        self._measure_startup_phase("cache_cleanup_ms", lambda: self._cleanup_local_cache_artifacts(force=True))
        self._start_outbox_replay()
        self._start_local_replica_sync()
        self._start_integrity_monitor()
        self._start_startup_quickcheck_updater()
        self._start_daily_backup_scheduler()
        if CHANGELOG_LIVE_TRIM_ON_STARTUP:
            self._maybe_trim_change_log_live(force=True)

    @staticmethod
    def _resolve_runtime_context(
        journal_db_path,
        remcard_db_path=None,
        runtime_context: DbRuntimeContext | None = None,
    ) -> DbRuntimeContext:
        if runtime_context is not None:
            return runtime_context
        context = build_network_runtime_context()
        requested_db_path = remcard_db_path or journal_db_path or context.medical_db_path
        requested_db_path = os.path.abspath(os.path.normpath(str(requested_db_path)))
        if os.path.normcase(requested_db_path) == os.path.normcase(context.medical_db_path):
            return context
        return replace(context, medical_db_path=requested_db_path)

    def _record_startup_metric(self, name: str, value_ms: float):
        try:
            self.startup_metrics[name] = round(float(value_ms), 3)
        except Exception:
            pass

    def _measure_startup_phase(self, name: str, func: Callable[[], Any]):
        started = time.perf_counter()
        try:
            return func()
        finally:
            self._record_startup_metric(name, (time.perf_counter() - started) * 1000.0)

    def set_write_queue_idle_probe(self, probe: Optional[Callable[[], bool]]):
        self._write_queue_idle_probe = probe

    def set_rotation_quiesce_hooks(
        self,
        begin: Optional[Callable[[], dict[str, Any]]],
        end: Optional[Callable[[dict[str, Any]], None]],
    ) -> None:
        self._rotation_quiesce_begin = begin
        self._rotation_quiesce_end = end

    def _begin_rotation_quiesce(self) -> dict[str, Any]:
        begin = getattr(self, "_rotation_quiesce_begin", None)
        if not callable(begin):
            return {"ok": True}
        try:
            result = dict(begin() or {})
        except Exception as exc:
            logger.error("Failed to quiesce DataService for database rotation: %s", exc, exc_info=True)
            return {
                "ok": False,
                "reason": "quiesce_hook_failed",
                "error": str(exc),
            }
        if not result.get("ok"):
            logger.warning("Database rotation quiesce rejected: %s", result)
        return result

    def _end_rotation_quiesce(self, token: dict[str, Any]) -> None:
        end = getattr(self, "_rotation_quiesce_end", None)
        if not callable(end):
            return
        try:
            end(dict(token or {}))
        except Exception as exc:
            logger.error("Failed to resume DataService after database rotation: %s", exc, exc_info=True)

    @contextmanager
    def _mark_write_activity(self):
        lock = getattr(self, "_write_activity_lock", None)
        if lock is None:
            yield
            return
        with lock:
            self._active_write_count = int(getattr(self, "_active_write_count", 0) or 0) + 1
            self._last_write_activity_ts = time.time()
        try:
            yield
        finally:
            with lock:
                self._active_write_count = max(0, int(getattr(self, "_active_write_count", 0) or 0) - 1)
                self._last_write_activity_ts = time.time()

    def _is_startup_quickcheck_idle(self) -> bool:
        if getattr(self, "_closed", False):
            return False
        stop_evt = getattr(self, "_startup_quickcheck_stop_evt", None)
        if stop_evt is not None and stop_evt.is_set():
            return False
        now_ts = time.time()
        next_allowed = float(getattr(self, "_startup_quickcheck_next_allowed_ts", 0.0) or 0.0)
        if next_allowed > now_ts:
            remaining_sec = max(0.0, next_allowed - now_ts)
            record_metric(
                "startup_quick_check_deferred_slow_backoff",
                1,
                remaining_sec=round(remaining_sec, 3),
            )
            return False
        cooldown_remaining = self._maintenance_io_cooldown_remaining("startup_quick_check")
        if cooldown_remaining > 0:
            record_metric(
                "startup_quick_check_deferred_maintenance_cooldown",
                1,
                remaining_sec=round(cooldown_remaining, 3),
                last_source=getattr(self, "_last_heavy_maintenance_source", ""),
            )
            return False
        lock = getattr(self, "_write_activity_lock", None)
        if lock is not None:
            with lock:
                if int(getattr(self, "_active_write_count", 0) or 0) > 0:
                    return False
                last_write_ts = float(getattr(self, "_last_write_activity_ts", 0.0) or 0.0)
            if last_write_ts and (time.time() - last_write_ts) < STARTUP_QUICKCHECK_IDLE_GRACE_SEC:
                return False
        probe = getattr(self, "_write_queue_idle_probe", None)
        if probe is not None:
            try:
                if not bool(probe()):
                    return False
            except Exception as exc:
                logger.debug("Startup quick_check idle probe failed: %s", exc)
                return False
        should_defer, reason, age_sec = should_defer_background_io(
            idle_window_sec=max(STARTUP_QUICKCHECK_IDLE_GRACE_SEC, PERIODIC_BACKUP_FOREGROUND_IDLE_SEC),
            names=None,
        )
        if should_defer:
            logger.info(
                "Background startup quick_check deferred: foreground read is active/recent (reason=%s age_sec=%s idle_window_sec=%.1f)",
                reason,
                None if age_sec is None else round(age_sec, 3),
                max(STARTUP_QUICKCHECK_IDLE_GRACE_SEC, PERIODIC_BACKUP_FOREGROUND_IDLE_SEC),
            )
            self._record_maintenance_deferred(
                "startup_quick_check",
                f"foreground_activity:{reason}",
                source="startup_quick_check",
                age_sec=None if age_sec is None else round(age_sec, 3),
                idle_window_sec=max(STARTUP_QUICKCHECK_IDLE_GRACE_SEC, PERIODIC_BACKUP_FOREGROUND_IDLE_SEC),
            )
            record_metric(
                "startup_quick_check_deferred_foreground_read",
                1,
                reason=reason,
                age_sec=None if age_sec is None else round(age_sec, 3),
                idle_window_sec=max(STARTUP_QUICKCHECK_IDLE_GRACE_SEC, PERIODIC_BACKUP_FOREGROUND_IDLE_SEC),
            )
            return False
        return True

    def _maintenance_io_cooldown_remaining(self, source: str) -> float:
        cooldown_sec = float(BACKGROUND_MAINTENANCE_IO_COOLDOWN_SEC or 0.0)
        if cooldown_sec <= 0:
            return 0.0
        last_ts = float(getattr(self, "_last_heavy_maintenance_ts", 0.0) or 0.0)
        if last_ts <= 0:
            return 0.0
        last_source = str(getattr(self, "_last_heavy_maintenance_source", "") or "")
        if last_source == str(source or ""):
            return 0.0
        elapsed = max(0.0, time.time() - last_ts)
        return max(0.0, cooldown_sec - elapsed)

    def _mark_heavy_maintenance_io(self, source: str) -> None:
        self._last_heavy_maintenance_ts = time.time()
        self._last_heavy_maintenance_source = str(source or "maintenance")

    def local_writer_pending(self) -> bool:
        return self._write_activity_defer_reason(idle_grace_sec=0.0) is not None

    def _write_activity_defer_reason(self, *, idle_grace_sec: float = LOCAL_READ_AFTER_WRITE_GRACE_SEC) -> str | None:
        lock = getattr(self, "_write_activity_lock", None)
        if lock is not None:
            with lock:
                if int(getattr(self, "_active_write_count", 0) or 0) > 0:
                    return "active_write"
                last_write_ts = float(getattr(self, "_last_write_activity_ts", 0.0) or 0.0)
            if last_write_ts and (time.time() - last_write_ts) < max(0.0, float(idle_grace_sec or 0.0)):
                return "recent_write"

        probe = getattr(self, "_write_queue_idle_probe", None)
        if probe is not None:
            try:
                if not bool(probe()):
                    return "write_queue_busy"
            except Exception as exc:
                logger.debug("Maintenance write queue idle probe failed: %s", exc)
                return "write_queue_probe_error"
        return None

    def _write_queue_depth_hint(self) -> int:
        depth = 0
        lock = getattr(self, "_write_activity_lock", None)
        if lock is not None:
            try:
                with lock:
                    depth = max(depth, int(getattr(self, "_active_write_count", 0) or 0))
            except Exception:
                depth = max(depth, 1)
        probe = getattr(self, "_write_queue_idle_probe", None)
        if probe is not None:
            try:
                if not bool(probe()):
                    depth = max(depth, 1)
            except Exception:
                depth = max(depth, 1)
        return depth

    def _maintenance_defer_reason(
        self,
        task_type: str,
        *,
        source: str,
        idle_window_sec: float,
        startup_grace: bool = False,
        check_writes: bool = True,
        cooldown_source: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        if getattr(self, "_closed", False):
            return "closed", {}
        if stop_event is not None and stop_event.is_set():
            return "stopping", {}

        now_ts = time.time()
        if startup_grace:
            started_ts = float(getattr(self, "_startup_ts", now_ts) or now_ts)
            elapsed_sec = max(0.0, now_ts - started_ts)
            if elapsed_sec < HEAVY_MAINTENANCE_STARTUP_GRACE_SEC:
                return "startup_grace", {
                    "remaining_sec": round(HEAVY_MAINTENANCE_STARTUP_GRACE_SEC - elapsed_sec, 3),
                    "startup_grace_sec": round(HEAVY_MAINTENANCE_STARTUP_GRACE_SEC, 3),
                }

        cooldown_remaining = self._maintenance_io_cooldown_remaining(cooldown_source or task_type)
        if cooldown_remaining > 0:
            return "maintenance_cooldown", {
                "remaining_sec": round(cooldown_remaining, 3),
                "last_source": getattr(self, "_last_heavy_maintenance_source", ""),
            }

        if check_writes:
            write_reason = self._write_activity_defer_reason()
            if write_reason:
                return "write_queue_not_idle", {
                    "write_queue_reason": write_reason,
                    "write_queue_depth": self._write_queue_depth_hint(),
                }

        should_defer, reason, age_sec = should_defer_background_io(
            idle_window_sec=idle_window_sec,
            names=None,
        )
        if should_defer:
            return f"foreground_activity:{reason}", {
                "age_sec": None if age_sec is None else round(age_sec, 3),
                "idle_window_sec": round(max(0.0, float(idle_window_sec or 0.0)), 3),
            }
        return None, {}

    def _record_maintenance_deferred(
        self,
        task_type: str,
        reason: str,
        *,
        source: str,
        retry_sec: float | None = None,
        **fields: Any,
    ) -> None:
        task = str(task_type or "maintenance")
        now_ts = time.time()
        deferred_since = getattr(self, "_maintenance_deferred_since", None)
        if deferred_since is None:
            deferred_since = {}
            self._maintenance_deferred_since = deferred_since
        first_ts = float(deferred_since.setdefault(task, now_ts) or now_ts)
        deferred_for_sec = max(0.0, now_ts - first_ts)
        payload = {
            "task_type": task,
            "source": str(source or "background"),
            "reason": str(reason or "unknown"),
            "deferred_for_sec": round(deferred_for_sec, 3),
        }
        try:
            foreground_snapshot = foreground_activity_snapshot(limit=4)
            foreground_names = [
                str(item.get("name") or "")
                for item in (foreground_snapshot.get("active") or []) + (foreground_snapshot.get("recent") or [])
                if isinstance(item, dict) and str(item.get("name") or "")
            ]
            if foreground_names:
                payload["foreground_activity"] = ",".join(dict.fromkeys(foreground_names))
        except Exception:
            pass
        payload.update(fields)
        if retry_sec is not None:
            payload["retry_sec"] = round(max(0.0, float(retry_sec or 0.0)), 3)
        record_metric("maintenance_task_deferred", 1, **payload)
        if deferred_for_sec >= MAINTENANCE_DEFER_WARN_SEC:
            logger.warning(
                "Background maintenance still deferred task=%s source=%s reason=%s deferred_for_sec=%.1f",
                task,
                source,
                reason,
                deferred_for_sec,
            )
            record_metric("maintenance_task_defer_warn", 1, **payload)
            record_metric(
                "maintenance_deferral_max_age",
                round(deferred_for_sec, 3),
                **payload,
            )
            deferred_since[task] = now_ts

    def _clear_maintenance_deferred(self, task_type: str) -> None:
        deferred_since = getattr(self, "_maintenance_deferred_since", None)
        if isinstance(deferred_since, dict):
            deferred_since.pop(str(task_type or "maintenance"), None)

    @contextmanager
    def _central_io_lock_scope(
        self, operation: str, *, source: str = "db", deadline: float | None = None, blocking: bool = True,
    ):
        with observe(operation, resource=getattr(self, "db_path", ""), mutex=self._central_io_lock,
                     stage="central_io_wait") as diagnostic:
            started = time.perf_counter()
            lock = self._central_io_lock
            metadata = getattr(getattr(self, "_thread_state", None), "write_metadata", None) or {}
            if deadline is None:
                deadline = metadata.get("write_deadline_monotonic")
            if blocking:
                acquired = (
                    lock.acquire(timeout=max(0.0, deadline - time.perf_counter()))
                    if isinstance(deadline, (int, float)) else lock.acquire()
                )
                if not acquired:
                    raise QueuedWriteDeadlineExceeded.before_transaction("Write budget exhausted waiting for central IO")
            elif not lock.acquire(blocking=False):
                raise SQLiteBackupDeferred("central_io_busy")
            diagnostic.stage("central_io_held")
            wait_ms = (time.perf_counter() - started) * 1000.0
            if wait_ms >= CENTRAL_IO_LOCK_WAIT_WARN_MS:
                snapshot = active_maintenance_snapshot(limit=4)
                active_tasks = ",".join(
                    str(item.get("task_type") or "")
                    for item in (snapshot.get("active") or [])
                    if isinstance(item, dict)
                )
                logger.warning(
                    "[DBReadWait] central_io_lock_wait_ms=%.1f operation=%s source=%s active_maintenance=%s",
                    wait_ms,
                    operation,
                    source,
                    active_tasks,
                )
                record_metric(
                    "central_io_lock_wait_ms",
                    round(wait_ms, 3),
                    operation=str(operation or ""),
                    source=str(source or ""),
                    active_maintenance_count=int(snapshot.get("active_count") or 0),
                    active_maintenance=active_tasks,
                )
            try:
                yield
            finally:
                lock.release()

    def _rotation_blocking_role_lock_paths(self) -> dict[str, str]:
        session_locks_dir = os.path.join(str(getattr(self, "baza_dir", BAZA_DIR)), "session_locks")
        return {
            # Doctor workstations keep a hot readonly polling handle.  On
            # Windows that handle prevents the atomic rename used by rotation;
            # on POSIX it would keep polling the retired inode afterwards.
            "doctor": os.path.join(session_locks_dir, "doctor.lock"),
            "nurse": os.path.join(session_locks_dir, "nurse.lock"),
            "nurse_emergency": os.path.join(session_locks_dir, "nurse_emergency.lock"),
            "operblock": os.path.join(session_locks_dir, "operblock.lock"),
            "operblock_emergency": os.path.join(session_locks_dir, "operblock_emergency.lock"),
            "operblock_planned": os.path.join(session_locks_dir, "operblock_planned.lock"),
        }

    def _rotation_blocking_emergency_roots(self) -> list[str]:
        roots: list[str] = []
        try:
            from rem_card.app.emergency_paths import resolve_emergency_root

            roots.append(resolve_emergency_root())
        except Exception:
            pass
        network_candidate = os.path.join(str(getattr(self, "baza_dir", BAZA_DIR)), "emergency_db")
        roots.append(network_candidate)

        result: list[str] = []
        seen: set[str] = set()
        for root in roots:
            key = os.path.normcase(os.path.abspath(root))
            if key in seen:
                continue
            seen.add(key)
            result.append(os.path.abspath(root))
        return result

    @staticmethod
    def _rotation_ignored_lock_nonces(rotation_owner_context: Optional[dict[str, str]]) -> dict[str, str]:
        if not isinstance(rotation_owner_context, dict):
            return {}
        path = str(rotation_owner_context.get("path") or "").strip()
        nonce = str(rotation_owner_context.get("nonce") or "").strip()
        role = str(rotation_owner_context.get("role") or "").strip().lower()
        if not path or not nonce or role != "doctor":
            return {}
        return {os.path.abspath(path): nonce}

    def active_rotation_role_locks(self, rotation_owner_context: Optional[dict[str, str]] = None) -> list[dict[str, str]]:
        return find_active_rotation_role_locks(
            self._rotation_blocking_role_lock_paths(),
            ignored_lock_nonces=self._rotation_ignored_lock_nonces(rotation_owner_context),
            logger=logger,
        )

    def active_rotation_emergency_sessions(self) -> list[dict[str, str]]:
        return find_active_emergency_nurse_sessions(
            self._rotation_blocking_emergency_roots(),
            logger=logger,
        )

    def _maybe_rotate_db_lifecycle(self, *, source: str = "auto_rotation") -> dict:
        result: dict[str, Any] = {}
        retry_delays = tuple(AUTO_ROTATION_DB_LOCK_RETRY_DELAYS_SEC)
        for attempt in range(len(retry_delays) + 1):
            result = maybe_rotate_database_if_due(
                db_path=self.db_path,
                archive_dir=os.path.dirname(self.db_path),
                rotation_lock_path=getattr(self, "medical_db_rotation_lock_path", DB_ROTATION_LOCK_PATH),
                db_lock_path=getattr(self, "medical_db_lock_path", DB_LOCK_PATH),
                logger=logger,
                max_age_days=180,
                backup_dir=getattr(self, "medical_backups_valid_dir", BACKUPS_VALID_DIR),
                invalid_dir=getattr(self, "medical_invalid_backups_dir", INVALID_BACKUPS_DIR),
                runtime_mode=getattr(self.runtime_context, "mode", "network"),
                source=source,
                blocked_role_lock_paths=self._rotation_blocking_role_lock_paths(),
                blocked_emergency_roots=self._rotation_blocking_emergency_roots(),
            )
            if result.get("status") != "db_lock_busy":
                break
            result = {**result, "attempts": attempt + 1}
            if attempt >= len(retry_delays):
                break
            owner = dict(result.get("lock_owner") or {})
            delay_sec = float(retry_delays[attempt])
            logger.warning(
                "Automatic DB rotation will retry after db_lock_busy: "
                "attempt=%s delay_sec=%.1f holder=%s:%s source=%s",
                attempt + 1,
                delay_sec,
                owner.get("holder_host") or "unknown",
                owner.get("holder_pid") or "unknown",
                owner.get("holder_source") or "unknown",
            )
            time.sleep(delay_sec)
        status = result.get("status")
        if status in (
            "rotated",
            "deferred_active_beds",
            "deferred_active_role_lock",
            "deferred_active_emergency_session",
        ):
            logger.warning("DB lifecycle status: %s | %s", status, result)
        elif status not in ("missing", "not_due", "rotation_lock_busy", "rotation_forbidden_runtime"):
            logger.info("DB lifecycle status: %s | %s", status, result)
        if status not in (
            "not_due",
            "rotation_lock_busy",
            "deferred_active_beds",
            "deferred_active_role_lock",
            "deferred_active_emergency_session",
            "rotation_forbidden_runtime",
        ):
            self._startup_pre_connect_fingerprint = None
        return result

    def maybe_rotate_database_after_doctor_exit(self) -> dict:
        return self._maybe_rotate_db_lifecycle(source="doctor_exit_auto_rotation")

    def manual_rotation_undo_status(self) -> dict:
        return manual_rotation_undo_status(
            db_path=self.db_path,
            archive_dir=os.path.dirname(self.db_path),
        )

    def rotate_database_manually(self, rotation_owner_context: Optional[dict[str, str]] = None) -> dict:
        if getattr(self.runtime_context, "mode", "network") != "network":
            return {
                "status": "rotation_forbidden_runtime",
                "runtime_mode": getattr(self.runtime_context, "mode", ""),
            }

        active_role_locks = self.active_rotation_role_locks(rotation_owner_context)
        if active_role_locks:
            return {
                "status": "deferred_active_role_lock",
                "blocked_roles": active_role_locks,
            }

        active_emergency_sessions = self.active_rotation_emergency_sessions()
        if active_emergency_sessions:
            return {
                "status": "deferred_active_emergency_session",
                "blocked_emergency_sessions": active_emergency_sessions,
            }

        quiesce_token = self._begin_rotation_quiesce()
        if not quiesce_token.get("ok"):
            return {
                "status": "rotation_quiesce_failed",
                **quiesce_token,
            }

        restart_local_replica = False
        try:
            if self._local_replica is not None:
                if not self._stop_local_replica_sync():
                    return {"status": "rotation_quiesce_failed", "reason": "local_replica_stop_failed"}
                restart_local_replica = True
            with self._central_io_lock:
                self._close_central_read_connection()
                if self._remcard_conn:
                    with self.write_controller.connection_guard(self._remcard_conn):
                        connection_diagnostics.close_connection(self._remcard_conn)
                self._remcard_conn = None
                self._journal_conn = None

                result = rotate_database_now(
                    db_path=self.db_path,
                    archive_dir=os.path.dirname(self.db_path),
                    rotation_lock_path=getattr(self, "medical_db_rotation_lock_path", DB_ROTATION_LOCK_PATH),
                    db_lock_path=getattr(self, "medical_db_lock_path", DB_LOCK_PATH),
                    logger=logger,
                    backup_dir=getattr(self, "medical_backups_valid_dir", BACKUPS_VALID_DIR),
                    invalid_dir=getattr(self, "medical_invalid_backups_dir", INVALID_BACKUPS_DIR),
                    runtime_mode=getattr(self.runtime_context, "mode", "network"),
                    source="manual_rotation",
                    blocked_role_lock_paths=self._rotation_blocking_role_lock_paths(),
                    blocked_emergency_roots=self._rotation_blocking_emergency_roots(),
                    ignored_lock_nonces=self._rotation_ignored_lock_nonces(rotation_owner_context),
                )
                self._startup_pre_connect_fingerprint = None
                status = result.get("status")
                db_available = os.path.isfile(self.db_path)
                if (status == "new_db_failed" and not result.get("current_preserved")) or (
                    status == "rotate_failed" and not db_available
                ):
                    logger.critical("Manual DB rotation left current DB unavailable: %s", result)
                else:
                    self._init_connections()
            return result
        finally:
            if restart_local_replica and not self._closed:
                self._start_local_replica_sync()
            self._end_rotation_quiesce(quiesce_token)

    def cancel_manual_rotation(self, rotation_owner_context: Optional[dict[str, str]] = None) -> dict:
        active_role_locks = self.active_rotation_role_locks(rotation_owner_context)
        if active_role_locks:
            return {"status": "deferred_active_role_lock", "blocked_roles": active_role_locks}
        active_emergency_sessions = self.active_rotation_emergency_sessions()
        if active_emergency_sessions:
            return {
                "status": "deferred_active_emergency_session",
                "blocked_emergency_sessions": active_emergency_sessions,
            }
        quiesce_token = self._begin_rotation_quiesce()
        if not quiesce_token.get("ok"):
            return {
                "status": "rotation_quiesce_failed",
                **quiesce_token,
            }
        restart_local_replica = False
        try:
            if self._local_replica is not None:
                if not self._stop_local_replica_sync():
                    return {"status": "rotation_quiesce_failed", "reason": "local_replica_stop_failed"}
                restart_local_replica = True
            with self._central_io_lock:
                self._close_central_read_connection()
                if self._remcard_conn:
                    with self.write_controller.connection_guard(self._remcard_conn):
                        connection_diagnostics.close_connection(self._remcard_conn)
                self._remcard_conn = None
                self._journal_conn = None
                result = cancel_manual_rotation(
                    db_path=self.db_path,
                    archive_dir=os.path.dirname(self.db_path),
                    rotation_lock_path=getattr(self, "medical_db_rotation_lock_path", DB_ROTATION_LOCK_PATH),
                    db_lock_path=getattr(self, "medical_db_lock_path", DB_LOCK_PATH),
                    logger=logger,
                    blocked_role_lock_paths=self._rotation_blocking_role_lock_paths(),
                    blocked_emergency_roots=self._rotation_blocking_emergency_roots(),
                    ignored_lock_nonces=self._rotation_ignored_lock_nonces(rotation_owner_context),
                )
                if result.get("status") == "undo_rotated":
                    self._startup_pre_connect_fingerprint = None
                    self._init_connections()
                return result
        finally:
            if restart_local_replica and not self._closed:
                self._start_local_replica_sync()
            self._end_rotation_quiesce(quiesce_token)

    def _init_connections(self):
        logger.info("Initializing unified DB connection at %s", self.db_path)
        existing_only = is_selected_dev_database_file(
            self.db_path,
            "archiv",
            "rao_journal.db",
        )
        if existing_only:
            if not os.path.isfile(self.db_path):
                raise FileNotFoundError(
                    f"Сохранённая dev-база больше недоступна: {self.db_path}"
                )
        else:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        profile_lock = FileWriteLock(
            getattr(self, "medical_db_lock_path", DB_LOCK_PATH),
            stale_timeout_sec=10 * 60,
            logger=logger,
        )
        owner_id = f"{socket.gethostname()}:{os.getpid()}:remcard_init"
        self._acquire_connection_profile_lock(profile_lock, owner_id)
        conn = None
        try:
            if self._startup_pre_connect_fingerprint is None:
                self._startup_pre_connect_fingerprint = self._startup_db_fingerprint()
            connect_started = time.perf_counter()
            connect_target = (
                get_existing_sqlite_rw_uri(self.db_path)
                if existing_only
                else self.db_path
            )
            conn = sqlite3.connect(
                connect_target,
                uri=existing_only,
                check_same_thread=False,
                isolation_level=None,
                timeout=5.0,
            )
            connection_diagnostics.register_connection(conn, self.db_path, source="central_write", readonly=False, scope="manager", new=True)
            configure_connection(conn, profile="network")
            self._record_startup_metric("sqlite_connect_ms", (time.perf_counter() - connect_started) * 1000.0)
        except BaseException as exc:
            if conn is not None:
                try:
                    conn.close()
                    connection_diagnostics.connection_closed(conn)
                except Exception as close_exc:
                    connection_diagnostics.cleanup_failed(conn, phase="close", error_class=type(close_exc).__name__)
            if is_database_unavailable_error(exc):
                raise notify_database_unavailable(exc, context="remcard_init", logger=logger, database_path=getattr(self, "db_path", ""), runtime_mode=getattr(getattr(self, "runtime_context", None), "mode", "")) from exc
            raise
        finally:
            profile_lock.release()
        self._remcard_conn = conn
        self._journal_conn = conn
        self._closed = False

    def _acquire_connection_profile_lock(self, profile_lock: FileWriteLock, owner_id: str):
        lock_started = time.perf_counter()
        deadline = lock_started + CONNECTION_PROFILE_LOCK_TIMEOUT_SEC
        network = getattr(getattr(self, "runtime_context", None), "is_network", False)
        attempts = 0
        while True:
            attempts += 1
            if profile_lock.acquire(owner_id=owner_id, source="connection_profile"):
                self._record_startup_metric(
                    "connection_lock_wait_ms",
                    (time.perf_counter() - lock_started) * 1000.0,
                )
                if attempts > 1:
                    logger.info(
                        "Acquired connection_profile lock after waiting %.3fs attempts=%s",
                        time.perf_counter() - lock_started,
                        attempts,
                    )
                return

            remaining = deadline - time.perf_counter()
            if (network and (attempts == 1 or remaining <= 0)
                    and wait_for_schema_migration(getattr(profile_lock, "lock_path", None))):
                self._startup_pre_connect_fingerprint = None
                continue
            if remaining <= 0:
                self._record_startup_metric(
                    "connection_lock_wait_ms",
                    (time.perf_counter() - lock_started) * 1000.0,
                )
                holder = self._describe_file_lock_holder(profile_lock)
                raise sqlite3.OperationalError(
                    "Could not acquire db lock for connection profile "
                    f"after {CONNECTION_PROFILE_LOCK_TIMEOUT_SEC:.1f}s; {holder}"
                )

            delay = min(
                remaining,
                random.uniform(CONNECTION_PROFILE_LOCK_RETRY_MIN_SEC, CONNECTION_PROFILE_LOCK_RETRY_MAX_SEC),
            )
            (startup_access_waiter() or time.sleep)(delay)

    @staticmethod
    def _describe_file_lock_holder(lock: FileWriteLock) -> str:
        try:
            payload = lock._try_read_payload()
        except Exception as exc:
            return f"lock holder unavailable: {exc}"
        if not payload:
            return "lock holder unavailable"
        if not isinstance(payload, dict):
            return "lock holder unreadable"
        age_sec = None
        try:
            age_sec = max(0.0, time.time() - float(payload.get("timestamp")))
        except Exception:
            pass
        parts = [
            f"host={payload.get('host', 'unknown')}",
            f"pid={payload.get('pid', 'unknown')}",
            f"source={payload.get('source', 'unknown')}",
        ]
        if age_sec is not None:
            parts.append(f"age_sec={age_sec:.1f}")
        return "lock holder: " + ", ".join(parts)

    def _reconnect(self):
        with self._central_io_lock:
            self._close_central_read_connection()
            if self._remcard_conn:
                with self.write_controller.connection_guard(self._remcard_conn):
                    connection_diagnostics.close_connection(self._remcard_conn)
            self._init_connections()
        if self._local_replica:
            self._local_replica.trigger_fast_sync()

    def _on_write_connection_quarantined(self, conn, closed: bool) -> None:
        if conn is self._remcard_conn:
            self._quarantined_write_conn = conn
            self._quarantined_write_closed = bool(closed)

    def _ensure_connection_after_quarantine(self, *, deadline=None) -> None:
        """Replace a poisoned handle only for a later independent operation."""
        if getattr(self, "_quarantined_write_conn", None) is None:
            return
        if deadline is None:
            deadline = self._current_thread_write_metadata().get("write_deadline_monotonic")
        with self._central_io_lock_scope("quarantine_recovery", deadline=deadline):
            poisoned = self._quarantined_write_conn
            if poisoned is None:
                return
            if self._closed or getattr(self, "_closing", False):
                raise DatabaseClosedError("Database connection is closed during quarantine recovery")
            if not self._quarantined_write_closed:
                self._quarantined_write_closed = self.write_controller.close_quarantined_connection(poisoned)
                if not self._quarantined_write_closed:
                    raise SQLiteTransactionCleanupError("SQLite connection cleanup remains incomplete")
            self._replace_quarantined_write_connection(deadline)

    def _replace_quarantined_write_connection(self, deadline) -> None:
        timeout = 5.0
        if isinstance(deadline, (int, float)):
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise QueuedWriteDeadlineExceeded("Write budget exhausted before connection recovery")
            timeout = min(timeout, remaining)
        # mode=rw cannot create a missing database. The live network profile was
        # already initialized; recovery must not repeat journal/schema changes.
        conn = sqlite3.connect(get_existing_sqlite_rw_uri(self.db_path), uri=True,
                               check_same_thread=False, isolation_level=None, timeout=timeout)
        connection_diagnostics.register_connection(conn, self.db_path, source="central_write_recovery", readonly=False, scope="manager", new=True)
        try:
            configure_connection(conn, profile="network", preserve_journal_mode=True)
            if isinstance(deadline, (int, float)) and time.perf_counter() >= deadline:
                raise QueuedWriteDeadlineExceeded("Write budget exhausted during connection recovery")
            if self._closed or getattr(self, "_closing", False):
                raise DatabaseClosedError("Database closed during connection recovery")
        except BaseException:
            try:
                conn.close()
                connection_diagnostics.connection_closed(conn)
            except Exception as exc:
                connection_diagnostics.cleanup_failed(conn, phase="close", error_class=type(exc).__name__)
            raise
        self._remcard_conn = self._journal_conn = conn
        self._quarantined_write_conn = None
        self._quarantined_write_closed = False

    @staticmethod
    def _is_managed_local_cache_file(name: str) -> bool:
        lower_name = str(name or "").lower()
        if lower_name.startswith("rao_journal_local_replica_"):
            return True
        if lower_name.startswith("remcard_outbox_"):
            return True
        if lower_name.startswith("journal_outbox_"):
            return True
        if ".sync_tmp." in lower_name:
            return True
        return False

    @staticmethod
    def _remove_file_with_sidecars(path: str) -> int:
        removed = 0
        for candidate in (path, f"{path}-wal", f"{path}-shm", f"{path}-journal"):
            try:
                if os.path.isfile(candidate):
                    os.remove(candidate)
                    removed += 1
            except Exception:
                continue
        return removed

    def _cleanup_local_cache_artifacts(self, force: bool = False):
        now = time.time()
        if not force and (now - self._last_local_cache_cleanup_ts) < LOCAL_CACHE_CLEANUP_MIN_INTERVAL_SEC:
            return
        self._last_local_cache_cleanup_ts = now

        if not os.path.isdir(LOCAL_CACHE_DIR):
            return

        keep_paths = {
            os.path.abspath(self._local_replica_path),
            os.path.abspath(self._local_replica_health_path),
            os.path.abspath(LOCAL_REMCARD_OUTBOX_PATH),
        }
        for base_path in list(keep_paths):
            keep_paths.add(f"{base_path}-wal")
            keep_paths.add(f"{base_path}-shm")
            keep_paths.add(f"{base_path}-journal")

        managed_files: list[str] = []
        for current_dir, _dir_names, file_names in os.walk(LOCAL_CACHE_DIR):
            for name in file_names:
                full_path = os.path.join(current_dir, name)
                if not self._is_managed_local_cache_file(name):
                    continue
                abs_path = os.path.abspath(full_path)
                if abs_path in keep_paths:
                    continue
                managed_files.append(abs_path)

        if not managed_files:
            return

        retention_sec = float(LOCAL_CACHE_RETENTION_DAYS) * 86400.0
        removed_total = 0

        for path in managed_files:
            try:
                age_sec = max(0.0, now - os.path.getmtime(path))
            except Exception:
                age_sec = 0.0
            if age_sec < retention_sec:
                continue
            removed_total += self._remove_file_with_sidecars(path)

        remaining: list[str] = []
        for path in managed_files:
            if os.path.isfile(path):
                remaining.append(path)
        remaining.sort(key=os.path.getmtime, reverse=True)

        for old_path in remaining[LOCAL_CACHE_MAX_FILES:]:
            removed_total += self._remove_file_with_sidecars(old_path)

        if removed_total > 0:
            logger.info(
                "Local cache cleanup removed %s stale file(s) (retention=%s days, keep<=%s files).",
                removed_total,
                LOCAL_CACHE_RETENTION_DAYS,
                LOCAL_CACHE_MAX_FILES,
            )

    def _meta_table_exists(self) -> bool:
        if not self._remcard_conn:
            return False
        try:
            row = self._remcard_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            return bool(row)
        except Exception:
            return False

    def _read_startup_quickcheck_ts(self) -> Optional[int]:
        if not self._remcard_conn or not self._meta_table_exists():
            return None
        try:
            row = self._remcard_conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (STARTUP_QUICKCHECK_META_KEY,),
            ).fetchone()
        except Exception:
            return None
        if not row or row[0] is None:
            return None
        try:
            return int(row[0])
        except Exception:
            return None

    def _write_startup_quickcheck_ts(self, ts: Optional[int] = None):
        value = int(time.time()) if ts is None else int(ts)
        self._startup_quickcheck_ok_ts = value
        self._startup_quickcheck_skipped_ts = None
        self._write_startup_quickcheck_state(value, result="ok")

    def _normalized_startup_db_path(self) -> str:
        return os.path.normcase(os.path.abspath(str(self.db_path)))

    def _startup_db_fingerprint(self) -> Optional[dict[str, Any]]:
        try:
            stat_result = os.stat(self.db_path)
        except Exception as exc:
            logger.debug("Failed to stat startup quick_check DB: %s", exc)
            return None
        return {
            "db_path_norm": self._normalized_startup_db_path(),
            "size_bytes": int(stat_result.st_size),
            "mtime_ns": int(getattr(stat_result, "st_mtime_ns", int(stat_result.st_mtime * 1_000_000_000))),
            "db_profile": NETWORK_SAFE_DB_PROFILE,
            "state_version": STARTUP_QUICKCHECK_STATE_VERSION,
        }

    def _startup_schema_migration_state(self) -> Optional[dict[str, Any]]:
        conn = None
        try:
            with self._central_io_lock:
                conn = sqlite3.connect(
                    self._readonly_db_uri(),
                    uri=True,
                    check_same_thread=True,
                    isolation_level=None,
                    timeout=5.0,
                )
                configure_connection(conn, readonly=True, profile="network")
                schema_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                ).fetchone()
                if schema_table:
                    migration_row = conn.execute(MEDICAL_MIGRATION_SQL).fetchone()
                    max_migration_version = int(migration_row[0] or 0) if migration_row else 0
                else:
                    max_migration_version = 0

                fastpath_value = None
                meta_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                if meta_table:
                    fastpath_row = conn.execute(
                        "SELECT value FROM meta WHERE key = ?",
                        (SCHEMA_FASTPATH_META_KEY,),
                    ).fetchone()
                    if fastpath_row and fastpath_row[0] is not None:
                        try:
                            fastpath_value = int(fastpath_row[0])
                        except Exception:
                            fastpath_value = str(fastpath_row[0])
                conn.close()
                conn = None

            return {
                "required_min_migration_version": int(SCHEMA_MIN_MIGRATION_VERSION),
                "required_fastpath_rev": int(SCHEMA_FASTPATH_REV),
                "max_migration_version": int(max_migration_version),
                "fastpath_meta_value": fastpath_value,
            }
        except Exception as exc:
            logger.debug("Failed to read startup schema migration state: %s", exc)
            return None
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass

    def _startup_quickcheck_fingerprint(self, *, prefer_pre_connect: bool = False) -> Optional[dict[str, Any]]:
        base = None
        if prefer_pre_connect:
            base = getattr(self, "_startup_pre_connect_fingerprint", None)
        fingerprint = dict(base or self._startup_db_fingerprint() or {})
        if not fingerprint:
            return None
        schema_state = self._startup_schema_migration_state()
        if schema_state is None:
            return None
        fingerprint["schema_migration_state"] = schema_state
        return fingerprint

    @staticmethod
    def _latest_mtime_ns_under(path: str) -> int:
        if not path or not os.path.exists(path):
            return 0
        latest = 0
        for root, dirs, files in os.walk(path):
            for name in list(dirs) + list(files):
                candidate = os.path.join(root, name)
                try:
                    stat_result = os.stat(candidate)
                except OSError:
                    continue
                latest = max(
                    latest,
                    int(getattr(stat_result, "st_mtime_ns", int(stat_result.st_mtime * 1_000_000_000))),
                )
        return latest

    def _startup_failure_marker_mtime_ns(self) -> int:
        return max(
            self._latest_mtime_ns_under(getattr(self, "medical_invalid_backups_dir", INVALID_BACKUPS_DIR)),
            self._latest_mtime_ns_under(getattr(self, "medical_quarantine_dir", QUARANTINE_DIR)),
        )

    def _read_startup_quickcheck_state(self) -> Optional[dict[str, Any]]:
        state_path = getattr(self, "medical_startup_quickcheck_state_path", STARTUP_QUICKCHECK_STATE_PATH)
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.debug("Failed to read startup quick_check state: %s", exc)
            return None
        return payload if isinstance(payload, dict) else None

    def _write_startup_quickcheck_state(self, checked_at_epoch: int, *, result: str):
        fingerprint = self._startup_quickcheck_fingerprint(prefer_pre_connect=False)
        if not fingerprint:
            return
        state_path = getattr(self, "medical_startup_quickcheck_state_path", STARTUP_QUICKCHECK_STATE_PATH)
        payload = {
            **fingerprint,
            "checked_at_epoch": int(checked_at_epoch),
            "result": str(result or ""),
            "app_version": APP_VERSION,
            "failure_marker_mtime_ns": self._startup_failure_marker_mtime_ns(),
        }
        try:
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            temp_path = (
                f"{state_path}.tmp_"
                f"{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}"
            )
            with open(temp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(temp_path, state_path)
        except Exception as exc:
            logger.debug("Failed to write startup quick_check state: %s", exc)

    def _startup_quickcheck_state_matches(self, state: dict[str, Any], fingerprint: dict[str, Any]) -> bool:
        if int(state.get("state_version") or 0) != STARTUP_QUICKCHECK_STATE_VERSION:
            return False
        if str(state.get("result") or "") != "ok":
            return False
        for key in ("db_path_norm", "size_bytes", "mtime_ns", "db_profile", "schema_migration_state"):
            if state.get(key) != fingerprint.get(key):
                return False
        try:
            stored_marker = int(state.get("failure_marker_mtime_ns") or 0)
        except Exception:
            return False
        return self._startup_failure_marker_mtime_ns() <= stored_marker

    def _startup_guard_quickcheck_matches(self, fingerprint: dict[str, Any]) -> tuple[bool, Optional[float]]:
        raw = os.environ.get(STARTUP_GUARD_QUICKCHECK_ENV)
        if not raw:
            return False, None
        try:
            state = json.loads(raw)
        except Exception:
            return False, None
        if not isinstance(state, dict):
            return False, None
        if str(state.get("result") or "") != "ok":
            return False, None
        try:
            if int(state.get("pid") or -1) != os.getpid():
                return False, None
        except Exception:
            return False, None
        for key in ("db_path_norm", "size_bytes", "mtime_ns", "db_profile"):
            if state.get(key) != fingerprint.get(key):
                return False, None
        try:
            checked_at = float(state.get("checked_at_epoch"))
        except Exception:
            return False, None
        age_sec = max(0.0, time.time() - checked_at)
        if age_sec > STARTUP_GUARD_QUICKCHECK_MAX_AGE_SEC:
            return False, age_sec
        if "full_checked_at_epoch" in state:
            from rem_card.app.role_admission import ADMISSION_TTL_SEC
            try:
                full_age = time.time() - float(state["full_checked_at_epoch"])
                if not 0 <= full_age < ADMISSION_TTL_SEC:
                    return False, full_age
            except (TypeError, ValueError):
                return False, None
        if state.get("check_mode") in {"recent", "snapshot", "admission"}:
            from rem_card.app.role_admission import recent_admission, admission_still_valid
            receipt, _ = recent_admission(str(fingerprint.get("db_path_norm") or ""))
            if (not receipt or not admission_still_valid(receipt)
                    or state.get("full_checked_at_epoch") != receipt["checked_at_epoch"]):
                return False, None
            checked_at = receipt["checked_at_epoch"]
            age_sec = max(0.0, time.time() - checked_at)
        self._startup_quickcheck_skipped_ts = int(checked_at)
        return True, age_sec

    def _should_run_startup_quickcheck(
        self,
        *,
        allow_startup_guard: bool = True,
        prefer_pre_connect: bool = True,
    ) -> tuple[bool, Optional[float]]:
        if STARTUP_QUICKCHECK_TTL_SEC <= 0:
            return True, None

        fingerprint = self._startup_quickcheck_fingerprint(prefer_pre_connect=prefer_pre_connect)
        if allow_startup_guard and fingerprint:
            guard_matches, guard_age_sec = self._startup_guard_quickcheck_matches(fingerprint)
            if guard_matches:
                return False, guard_age_sec

        state = self._read_startup_quickcheck_state()
        if not state:
            return True, None
        if not fingerprint or not self._startup_quickcheck_state_matches(state, fingerprint):
            return True, None
        try:
            checked_at = float(state.get("checked_at_epoch"))
        except Exception:
            return True, None
        age_sec = max(0.0, time.time() - checked_at)
        should_run = age_sec >= STARTUP_QUICKCHECK_TTL_SEC
        if not should_run:
            self._startup_quickcheck_skipped_ts = int(checked_at)
        return should_run, age_sec

    def _verify_quick_integrity_or_restore(self):
        decision_started = time.perf_counter()
        should_run, age_sec = self._should_run_startup_quickcheck()
        self._record_startup_metric("quick_check_decision_ms", (time.perf_counter() - decision_started) * 1000.0)
        if not should_run:
            self._record_startup_metric("quick_check_ms", 0.0)
            logger.info(
                "Skipping startup quick_check for %s (last=%.1fs ago, ttl=%.1fs)",
                self.db_path,
                float(age_sec or 0.0),
                STARTUP_QUICKCHECK_TTL_SEC,
            )
            return

        maintenance_lock = None
        runtime_context = getattr(self, "runtime_context", None)
        is_network_runtime = getattr(runtime_context, "mode", "") == "network"
        if is_network_runtime:
            session_locks_dir = str(getattr(runtime_context, "session_locks_dir", "") or "")
            active_sessions = find_active_network_sessions(session_locks_dir)
            if active_sessions:
                self._record_startup_metric("quick_check_ms", 0.0)
                logger.info(
                    "Skipping startup quick_check while other network clients are active: %s",
                    ",".join(sorted({item.role for item in active_sessions})),
                )
                return
            maintenance_lock = network_maintenance_lock(session_locks_dir)
            if not maintenance_lock.acquire(self._node_id, "startup_quickcheck_snapshot"):
                self._record_startup_metric("quick_check_ms", 0.0)
                logger.info("Skipping startup quick_check because network maintenance lease is busy")
                return

        try:
            quick_started = time.perf_counter()
            if is_network_runtime:
                ok, result = self._run_local_snapshot_integrity_check("quick")
            else:
                ok, result = run_quick_check(self._remcard_conn)
            self._record_startup_metric("quick_check_ms", (time.perf_counter() - quick_started) * 1000.0)
        except Exception as exc:
            self._record_startup_metric("quick_check_ms", (time.perf_counter() - quick_started) * 1000.0 if "quick_started" in locals() else 0.0)
            result = str(exc)
            if is_database_unavailable_error(exc) or is_retryable_db_availability_reason(result):
                raise RuntimeError(f"Database quick_check could not run because DB is unavailable: {result}") from exc
            if not is_confirmed_db_corruption_reason(result):
                raise
            ok = False
        finally:
            if maintenance_lock is not None:
                maintenance_lock.release()

        if ok:
            logger.info("SQLite quick_check passed for %s", self.db_path)
            self._write_startup_quickcheck_ts()
            return

        if not is_confirmed_db_corruption_reason(result):
            raise RuntimeError(f"Database quick_check failed without confirmed corruption: {result}")

        logger.error("SQLite quick_check failed for %s: %s", self.db_path, result)
        self._close_connections_for_restore()
        recovery_result = recover_shared_db_with_locks(
            baza_dir=getattr(self, "baza_dir", BAZA_DIR),
            db_path=self.db_path,
            role=None,
            failure_reason=f"startup quick_check failed: {result}",
        )
        if not recovery_result.ok:
            raise RuntimeError(
                f"Database quick_check failed and safe recovery was not completed: {recovery_result.technical_reason or result}"
            )
        logger.warning("Auto-recovery selected source: %s", recovery_result.restored_from)
        if recovery_result.quarantine_path:
            logger.warning("Corrupted primary DB moved to quarantine: %s", recovery_result.quarantine_path)

        self._init_connections()

        if getattr(getattr(self, "runtime_context", None), "mode", "") == "network":
            ok, result = self._run_local_snapshot_integrity_check("integrity")
        else:
            ok, result = run_integrity_check(self._remcard_conn)
        if not ok:
            raise RuntimeError(f"Database restore failed integrity_check: {result}")

    def _run_local_snapshot_integrity_check(self, check: str) -> tuple[bool, str]:
        os.makedirs(LOCAL_CACHE_DIR, exist_ok=True)
        snapshot_path = os.path.join(
            LOCAL_CACHE_DIR,
            f"startup_check_{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}.db",
        )
        local_conn = None
        try:
            backup_connection(
                self._remcard_conn,
                snapshot_path,
                validate=False,
                source=f"startup_{check}_local_snapshot",
            )
            local_conn = sqlite3.connect(
                build_sqlite_file_uri(snapshot_path, mode="ro"),
                uri=True,
                check_same_thread=True,
                isolation_level=None,
                timeout=5.0,
            )
            configure_connection(local_conn, readonly=True, profile="local_replica")
            if str(check).strip().lower() == "integrity":
                return run_integrity_check(local_conn)
            return run_quick_check(local_conn)
        finally:
            if local_conn is not None:
                try:
                    local_conn.close()
                except Exception:
                    pass
            try:
                os.remove(snapshot_path)
            except FileNotFoundError:
                pass
            except Exception as exc:
                logger.warning("Failed to remove startup integrity snapshot %s: %s", snapshot_path, exc)

    def _close_connections_for_restore(self):
        self._close_central_read_connection()
        if self._remcard_conn:
            try:
                connection_diagnostics.close_connection(self._remcard_conn)
            except Exception:
                pass
        self._remcard_conn = None
        self._journal_conn = None

    def _init_unified_schema(self):
        ensure_unified_schema_with_migration_backup(
            self._remcard_conn,
            db_path=self.db_path,
            backup_dir=getattr(self, "medical_backups_valid_dir", BACKUPS_VALID_DIR),
            invalid_dir=getattr(self, "medical_invalid_backups_dir", INVALID_BACKUPS_DIR),
            policy_path=getattr(self, "medical_client_policy_path", CLIENT_POLICY_PATH),
            role=None,
            baza_dir=getattr(self, "baza_dir", BAZA_DIR),
            logger=logger,
            controller=self.write_controller,
            source="schema_init",
            runtime_context=getattr(self, "runtime_context", None),
        )

    def _ensure_cycle_meta_initialized(self):
        try:
            row = self._remcard_conn.execute(
                "SELECT 1 FROM meta WHERE key = ? LIMIT 1",
                (DB_CYCLE_META_KEY,),
            ).fetchone()
            if row:
                return
            with self.remcard_transaction(source="db_cycle_meta_init") as cursor:
                cursor.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    (DB_CYCLE_META_KEY, int(time.time())),
                )
        except Exception as exc:
            logger.warning("Failed to initialize %s in meta: %s", DB_CYCLE_META_KEY, exc)

    def _start_integrity_monitor(self):
        if not BACKGROUND_INTEGRITY_ENABLED:
            logger.info(
                "Background integrity monitor is disabled; set REMCARD_BACKGROUND_INTEGRITY_ENABLED=1 "
                "only on a designated maintenance host."
            )
            return
        if self._integrity_thread and self._integrity_thread.is_alive():
            return
        self._integrity_stop_evt.clear()
        self._integrity_thread = threading.Thread(
            target=self._integrity_monitor_worker,
            name="RemCardIntegrityMonitor",
            daemon=True,
        )
        self._integrity_thread.start()

    def _start_local_replica_sync(self):
        if self._local_replica is not None:
            logger.warning("Local replica owner is retained; refusing to replace it")
            return
        if not self._local_first_enabled:
            logger.info(
                "Local-first sync is disabled (runtime=%s env=%s)",
                str(getattr(self.runtime_context, "mode", "") or ""),
                os.environ.get("REMCARD_LOCAL_FIRST_SYNC", "1"),
            )
            return
        if not _is_local_cache_path_writable(self._local_replica_path):
            self._local_first_enabled = False
            logger.warning(
                "Local-first sync disabled: local replica path is not writable (%s)",
                self._local_replica_path,
            )
            return
        try:
            role_entry_health = None
            if self._runtime_role != "default":
                role_entry_health = LocalReplicaRoleHealth(
                    state_path=self._local_replica_health_path,
                    role=self._runtime_role,
                    database_path=self.db_path,
                    client_id=self._client_id,
                    logger=logger,
                )
                # Delivery uses a serialized daemon and the explicit database
                # root, so role construction and the GUI never wait on SMB.
                role_entry_health.request_pending_delivery()
            self._local_replica = LocalReplicaSync(
                central_db_path=self.db_path,
                local_db_path=self._local_replica_path,
                rotation_lock_path=self.medical_db_rotation_lock_path,
                logger=logger,
                sync_interval_sec=self._local_sync_interval_sec,
                sync_timeout_sec=LOCAL_REPLICA_SYNC_TIMEOUT_SEC,
                role_entry_health=role_entry_health,
                local_writer_pending=lambda: self._write_activity_defer_reason(idle_grace_sec=0.0) is not None,
            )
            self._local_replica.set_failure_callback(
                self._local_replica_failure_callback
            )
            self._seed_local_replica_from_startup()
            self._local_replica.start()
            logger.info(
                "Local-first sync enabled (interval=%ss timeout=%ss local=%s)",
                self._local_sync_interval_sec,
                LOCAL_REPLICA_SYNC_TIMEOUT_SEC,
                self._local_replica_path,
            )
        except Exception as exc:
            self._local_replica = None
            logger.warning("Failed to enable local-first sync replica: %s", exc)

    def _seed_local_replica_from_startup(self):
        """Reuse checked bytes, but let the replica worker confirm freshness."""
        from rem_card.app.role_admission import recent_admission
        from rem_card.app.startup_snapshot import copy_for_replica
        candidate = None
        try:
            receipt, _ = recent_admission(self.db_path)
            if not receipt:
                return
            candidate = copy_for_replica(receipt, self._local_replica_path)
            if candidate:
                self._local_replica.install_startup_snapshot(candidate)
                if not os.path.exists(candidate):
                    from rem_card.app.replica_provenance import remember_source
                    remember_source(self._local_replica_path, receipt["state"]["identity"],
                                    source_stamp=receipt.get("snapshot", {}).get("source_stamp"),
                                    state=receipt.get("snapshot", {}).get("state"))
                self._record_startup_metric("local_replica_startup_seed", 1)
        except Exception as exc:
            # Seeding is an optimization. Normal async synchronization can use
            # the previous generation and must remain enabled on local failure.
            logger.warning("Startup replica seed unavailable; normal sync will continue: %s", exc)
        finally:
            if candidate:
                try:
                    os.remove(candidate)
                except FileNotFoundError:
                    pass

    def _stop_local_replica_sync(self, timeout_sec: float = 2.0) -> bool:
        replica = self._local_replica
        if replica is None:
            return True
        try:
            # The replica owns cancellation/publication synchronization. Do not
            # set its private event outside that protocol or discard its owner
            # until both thread and isolated processes are confirmed stopped.
            if replica.stop(timeout_sec=max(0.0, float(timeout_sec))) is False:
                logger.warning("Local replica resources did not stop before shutdown timeout")
                return False
        except Exception as exc:
            logger.warning("Failed to stop local replica sync: %s", exc)
            return False
        self._local_replica = None
        return True

    def set_local_replica_failure_callback(
        self,
        callback: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        self._local_replica_failure_callback = callback
        if self._local_replica:
            self._local_replica.set_failure_callback(callback)

    def _start_startup_quickcheck_updater(self):
        if not STARTUP_QUICKCHECK_BACKGROUND_ENABLED:
            logger.info(
                "Background startup quick_check updater is disabled by default; "
                "set REMCARD_STARTUP_QUICKCHECK_BACKGROUND_ENABLED=1 to enable it."
            )
            return
        if self._startup_quickcheck_thread and self._startup_quickcheck_thread.is_alive():
            return
        self._startup_quickcheck_stop_evt.clear()
        self._startup_quickcheck_thread = threading.Thread(
            target=self._startup_quickcheck_updater_worker,
            name="RemCardStartupQuickCheckUpdater",
            daemon=True,
        )
        self._startup_quickcheck_thread.start()

    def _startup_quickcheck_updater_worker(self):
        if self._startup_quickcheck_stop_evt.wait(STARTUP_QUICKCHECK_BACKGROUND_DELAY_SEC):
            return

        while not self._startup_quickcheck_stop_evt.is_set():
            try:
                self._run_startup_quickcheck_background_once()
            except Exception as exc:
                logger.debug("Background startup quick_check updater failed: %s", exc, exc_info=True)
            if self._startup_quickcheck_stop_evt.wait(STARTUP_QUICKCHECK_BACKGROUND_INTERVAL_SEC):
                return

    def _run_startup_quickcheck_background_once(self) -> bool:
        if not self._is_startup_quickcheck_idle():
            return False

        should_run, _age_sec = self._should_run_startup_quickcheck(
            allow_startup_guard=False,
            prefer_pre_connect=False,
        )
        if not should_run:
            return False
        if not self._is_startup_quickcheck_idle():
            return False

        conn = None
        cancelled = False

        def cancel_if_not_idle():
            nonlocal cancelled
            if self._is_startup_quickcheck_idle():
                return 0
            cancelled = True
            return 1

        try:
            with maintenance_task("startup_quick_check", source="startup_quick_check", db_path=self.db_path):
                with self._central_io_lock_scope("startup_quick_check", source="startup_quick_check"):
                    if not self._is_startup_quickcheck_idle():
                        return False
                    conn = sqlite3.connect(
                        self._readonly_db_uri(),
                        uri=True,
                        check_same_thread=True,
                        isolation_level=None,
                        timeout=5.0,
                    )
                    configure_connection(conn, readonly=True, profile="network")
                    try:
                        conn.set_progress_handler(cancel_if_not_idle, 1000)
                        quick_started = time.perf_counter()
                        ok, result = run_quick_check(conn)
                    finally:
                        try:
                            conn.set_progress_handler(None, 0)
                            conn.close()
                        finally:
                            conn = None
            elapsed_ms = (time.perf_counter() - quick_started) * 1000.0
            if elapsed_ms >= STARTUP_QUICKCHECK_SLOW_MS:
                self._startup_quickcheck_next_allowed_ts = time.time() + STARTUP_QUICKCHECK_SLOW_BACKOFF_SEC
                record_metric(
                    "startup_quick_check_slow_backoff",
                    round(elapsed_ms, 3),
                    backoff_sec=round(STARTUP_QUICKCHECK_SLOW_BACKOFF_SEC, 3),
                )
            if elapsed_ms >= STARTUP_QUICKCHECK_SLOW_MS or ok:
                self._mark_heavy_maintenance_io("startup_quick_check")
            if ok:
                self._write_startup_quickcheck_state(int(time.time()), result="ok")
                logger.info("Background startup quick_check state updated for %s", self.db_path)
                return True
            if cancelled:
                logger.info("Background startup quick_check cancelled because writes became active")
                return False
            logger.warning("Background startup quick_check failed for %s: %s", self.db_path, result)
            from rem_card.app.role_admission import invalidate_role_admission
            invalidate_role_admission()
            return False
        except sqlite3.OperationalError as exc:
            if cancelled or "interrupted" in str(exc).lower():
                logger.info("Background startup quick_check cancelled because writes became active")
                return False
            logger.warning("Background startup quick_check could not run: %s", exc)
            from rem_card.app.role_admission import invalidate_role_admission
            invalidate_role_admission()
            return False
        except Exception as exc:
            logger.warning("Background startup quick_check could not run: %s", exc)
            from rem_card.app.role_admission import invalidate_role_admission
            invalidate_role_admission()
            return False
        finally:
            if conn is not None:
                try:
                    conn.set_progress_handler(None, 0)
                    conn.close()
                except Exception:
                    pass

    def _start_outbox_replay(self):
        if not self._outbox_enabled:
            logger.info("Local outbox sync is disabled by env REMCARD_LOCAL_OUTBOX_SYNC=0")
            return
        if not _is_local_cache_path_writable(LOCAL_REMCARD_OUTBOX_PATH):
            self._outbox_enabled = False
            logger.warning(
                "Durable outbox disabled: outbox path is not writable (%s)",
                LOCAL_REMCARD_OUTBOX_PATH,
            )
            return
        try:
            self._outbox = DurableSqlOutbox(LOCAL_REMCARD_OUTBOX_PATH, logger=logger)
        except Exception as exc:
            self._outbox = None
            logger.warning("Failed to initialize durable outbox: %s", exc)
            return

        if self._outbox_thread and self._outbox_thread.is_alive():
            return

        self._outbox_stop_evt.clear()
        self._outbox_thread = threading.Thread(
            target=self._outbox_replay_worker,
            name="RemCardOutboxReplay",
            daemon=True,
        )
        self._outbox_thread.start()
        logger.info("Durable outbox replay enabled (interval=%ss, path=%s)", self._outbox_replay_interval_sec, LOCAL_REMCARD_OUTBOX_PATH)

    def _stop_outbox_replay(self, timeout_sec: float = 2.0) -> bool:
        self._outbox_stop_evt.set()
        self._outbox_wakeup_evt.set()
        thread = self._outbox_thread
        if thread and thread.is_alive():
            if thread is threading.current_thread():
                logger.warning("Outbox replay cannot join its own worker thread")
                return False
            thread.join(timeout=max(0.0, float(timeout_sec)))
            if thread.is_alive():
                logger.warning("Outbox replay did not stop before shutdown timeout")
                return False
        self._outbox_thread = None
        self._outbox = None
        return True

    def _outbox_replay_worker(self):
        while not self._outbox_stop_evt.is_set():
            self._drain_outbox_once()
            if self._outbox_stop_evt.is_set():
                return
            if self._outbox_wakeup_evt.wait(self._outbox_replay_interval_sec):
                self._outbox_wakeup_evt.clear()

    def _drain_outbox_once(self, limit: int = 20):
        if not self._outbox:
            return
        try:
            operations = self._outbox.fetch_ready(limit=limit)
        except Exception as exc:
            logger.warning("Failed to fetch outbox operations: %s", exc)
            return

        applied_row_ids: list[int] = []
        retry_rows: list[tuple[int, int, str, float]] = []
        failed_rows: list[tuple[int, str]] = []

        for operation in operations:
            if self._outbox_stop_evt.is_set():
                return
            try:
                applied = self._apply_outbox_operation(operation)
                if applied:
                    applied_row_ids.append(operation.row_id)
                else:
                    attempts = operation.attempts + 1
                    if attempts >= OUTBOX_MAX_ATTEMPTS:
                        failed_rows.append((operation.row_id, "Exceeded max retry attempts"))
                    else:
                        delay = min(OUTBOX_MAX_RETRY_DELAY_SEC, 1.5 * (2 ** min(attempts, 8)))
                        retry_rows.append((operation.row_id, attempts, "Central DB unavailable", delay))
            except Exception as exc:
                attempts = operation.attempts + 1
                if is_retryable_write_error(exc):
                    try:
                        self._reconnect()
                    except Exception:
                        pass
                if attempts >= OUTBOX_MAX_ATTEMPTS or not is_retryable_write_error(exc):
                    failed_rows.append((operation.row_id, str(exc)))
                    logger.error("Outbox operation marked failed (%s): %s", operation.op_id, exc)
                else:
                    delay = min(OUTBOX_MAX_RETRY_DELAY_SEC, 1.5 * (2 ** min(attempts, 8)))
                    retry_rows.append((operation.row_id, attempts, str(exc), delay))

        try:
            self._outbox.apply_replay_outcomes(
                applied_row_ids=applied_row_ids,
                retry_rows=retry_rows,
                failed_rows=failed_rows,
            )
        except Exception as exc:
            logger.warning("Failed to apply batched outbox replay outcomes: %s", exc)

        try:
            self._outbox.prune_applied(keep_last=3000)
        except Exception:
            pass
        self._maybe_log_outbox_health()

    def _apply_outbox_operation(self, operation) -> bool:
        if not self._remcard_conn:
            self._init_connections()

        with self._mark_write_activity():
            with self._central_io_lock:
                self._ensure_connection_after_quarantine()
                with self.write_controller.transaction(self._remcard_conn, source=f"outbox_replay:{operation.source}") as cursor:
                    cursor.execute(
                        """
                        INSERT OR IGNORE INTO sync_applied_ops (op_id, source, node_id)
                        VALUES (?, ?, ?)
                        """,
                        (operation.op_id, operation.source, self._node_id),
                    )
                    if cursor.rowcount == 0:
                        return True

                    for statement in operation.statements:
                        cursor.execute(statement.sql, tuple(statement.params))

                self._request_periodic_backup(source=f"outbox_replay:{operation.source}")
                self._after_write_committed()
        return True

    def _enqueue_outbox_fallback(self, statements: list[tuple[str, tuple]], source: str, exc: Exception) -> Optional[str]:
        if isinstance(exc, QueuedWriteDeadlineExceeded):
            return None
        if not self._outbox:
            return None
        if is_corruption_write_error(exc):
            logger.critical(
                "Central SQLite DB corruption detected; write will not be queued to outbox (source=%s): %s",
                source,
                exc,
            )
            return None
        if not is_retryable_write_error(exc):
            return None
        op_id = self._outbox.enqueue(statements, source=source)
        if not op_id:
            return None
        self._outbox_wakeup_evt.set()
        logger.warning(
            "Central DB unavailable. Write operation queued to durable outbox (source=%s, op_id=%s, statements=%s)",
            source,
            op_id,
            len(statements),
        )
        self._maybe_log_outbox_health(force=True)
        return op_id

    def _maybe_log_outbox_health(self, force: bool = False):
        if not self._outbox:
            return
        now = time.time()
        if not force and (now - self._last_outbox_health_log_ts) < self._outbox_health_log_interval_sec:
            return
        self._last_outbox_health_log_ts = now

        try:
            snapshot = self._outbox.get_health_snapshot()
        except Exception as exc:
            logger.debug("Failed to read outbox health snapshot: %s", exc)
            return

        pending = int(snapshot.get("pending", 0) or 0)
        failed = int(snapshot.get("failed", 0) or 0)
        if failed > 0 or pending >= self._outbox_health_warn_pending:
            logger.warning(
                "Outbox health: pending=%s retry_pending=%s failed=%s oldest_pending=%.1fs next_retry_in=%.1fs",
                pending,
                int(snapshot.get("pending_retry", 0) or 0),
                failed,
                float(snapshot.get("oldest_pending_age_sec", 0.0) or 0.0),
                float(snapshot.get("next_retry_in_sec", 0.0) or 0.0),
            )
            return

        if pending > 0:
            logger.info(
                "Outbox health: pending=%s retry_pending=%s oldest_pending=%.1fs",
                pending,
                int(snapshot.get("pending_retry", 0) or 0),
                float(snapshot.get("oldest_pending_age_sec", 0.0) or 0.0),
            )

    def get_sync_health_snapshot(self) -> dict[str, Any]:
        outbox_snapshot = {}
        if self._outbox:
            try:
                outbox_snapshot = self._outbox.get_health_snapshot()
            except Exception as exc:
                outbox_snapshot = {"error": str(exc)}

        replica_snapshot = (
            self._local_replica.health_snapshot()
            if self._local_replica
            else {
                "enabled": False,
                "ready": False,
                "last_sync_ok_ts": 0.0,
                "last_sync_age_sec": None,
                "last_sync_error": "",
                "last_sync_error_class": "",
                "consecutive_failures": 0,
                "local_db_path": self._local_replica_path,
            }
        )
        replica_snapshot["sync_interval_sec"] = float(self._local_sync_interval_sec)
        replica_snapshot["max_stale_sec"] = float(LOCAL_REPLICA_MAX_STALE_SEC)
        return {
            "replica": replica_snapshot,
            "outbox": outbox_snapshot,
            "local_reads_preferred_after_ts": float(self._prefer_central_reads_until),
        }

    def prefer_fresh_clinical_reads(self) -> None:
        # A conflicting writer may be another workstation. Leave enough time
        # for the caller's asynchronous refresh to start against the centre.
        self._prefer_central_reads_until = max(self._prefer_central_reads_until, time.time() + 15.0)

    def _after_write_committed(self):
        self._prefer_central_reads_until = max(self._prefer_central_reads_until, time.time() + LOCAL_READ_AFTER_WRITE_GRACE_SEC)
        self._capture_local_replica_required_cursor()
        if time.time() >= self._changelog_live_trim_grace_until:
            self._maybe_trim_change_log_live()
        self._cleanup_local_cache_artifacts(force=False)
        if self._local_replica and (time.time() - self._local_replica.last_sync_ok_ts) >= self._local_sync_interval_sec:
            self._local_replica.trigger_fast_sync()

    def _maybe_trim_change_log_live(self, force: bool = False):
        if not self._changelog_live_trim_enabled:
            return
        if not self._remcard_conn:
            return

        now = time.time()
        if not force and (now - self._last_changelog_live_trim_ts) < self._changelog_live_trim_interval_sec:
            return
        self._last_changelog_live_trim_ts = now

        try:
            row = self._fetch_one_central_with_retry(
                "SELECT id FROM change_log ORDER BY id DESC LIMIT 1 OFFSET ?",
                (self._changelog_live_cap_rows,),
            )
        except sqlite3.OperationalError as exc:
            if self._is_retryable_read_error(exc):
                self._log_locked_read_throttled("Live change_log trim skipped due to lock", exc)
                return
            logger.warning("Live change_log trim check failed: %s", exc)
            return
        except Exception as exc:
            logger.warning("Live change_log trim check failed: %s", exc)
            return

        if not row or row[0] is None:
            return

        cutoff_id = int(row[0])
        if cutoff_id <= 0:
            return

        deleted_total = 0
        for _ in range(8):
            try:
                with self._central_io_lock:
                    self._ensure_connection_after_quarantine()
                    cursor = self.write_controller.execute(
                        self._remcard_conn,
                        """
                        DELETE FROM change_log
                        WHERE id IN (
                            SELECT id
                            FROM change_log
                            WHERE id <= ?
                            ORDER BY id ASC
                            LIMIT ?
                        )
                        """,
                        (cutoff_id, self._changelog_live_trim_batch),
                        source="changelog_live_trim",
                    )
            except sqlite3.OperationalError as exc:
                if is_retryable_write_error(exc):
                    logger.debug("Live change_log trim write skipped due to lock: %s", exc)
                    break
                logger.warning("Live change_log trim write failed: %s", exc)
                break
            except Exception as exc:
                logger.warning("Live change_log trim write failed: %s", exc)
                break

            changed = int(cursor.rowcount or 0)
            if changed <= 0:
                break
            deleted_total += changed
            if changed < self._changelog_live_trim_batch:
                break

        if deleted_total > 0:
            logger.info(
                "Live change_log trim deleted %s row(s) (cap=%s, cutoff_id=%s)",
                deleted_total,
                self._changelog_live_cap_rows,
                cutoff_id,
            )

    def _should_read_from_local(self) -> bool:
        scoped_source = str(
            getattr(self._thread_state, "snapshot_read_source", "") or ""
        )
        if scoped_source == "local_replica":
            return True
        if scoped_source:
            return False
        if bool(getattr(self._thread_state, "force_central_reads", False)):
            return False
        if not self._local_replica:
            return False
        if time.time() < self._prefer_central_reads_until:
            return False
        if not self._local_replica.is_ready(
            max_stale_sec=LOCAL_REPLICA_MAX_STALE_SEC,
        ):
            return False
        snapshot = self._local_replica.health_snapshot()
        state = dict(snapshot.get("state") or {})
        replica_cycle = str(state.get("db_cycle") or "")
        replica_cursor = int(state.get("change_cursor") or 0)
        with self._local_replica_visibility_lock:
            if (
                self._local_replica_cycle_seen
                and replica_cycle
                and replica_cycle != self._local_replica_cycle_seen
            ):
                self._required_local_replica_cursor = 0
                self._last_seen_change_cursor = replica_cursor
            if replica_cycle:
                self._local_replica_cycle_seen = replica_cycle
            required_cursor = int(self._required_local_replica_cursor)
        return replica_cursor >= required_cursor

    def _mark_local_replica_required_cursor(
        self,
        cursor: int | None,
    ) -> None:
        if not self._local_replica:
            return
        try:
            value = max(0, int(cursor or 0))
        except (TypeError, ValueError):
            return
        if value <= 0:
            return
        with self._local_replica_visibility_lock:
            self._required_local_replica_cursor = max(
                self._required_local_replica_cursor,
                value,
            )

    def _capture_local_replica_required_cursor(self) -> None:
        if not self._local_replica or not self._remcard_conn:
            return
        try:
            row = self._remcard_conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM change_log"
            ).fetchone()
            self._mark_local_replica_required_cursor(
                int(row[0] or 0) if row else 0
            )
        except Exception as exc:
            logger.debug(
                "Could not capture local replica visibility cursor: %s",
                exc,
            )

    def _current_thread_remcard_tx_depth(self) -> int:
        try:
            return int(getattr(self._thread_state, "remcard_tx_depth", 0) or 0)
        except Exception:
            return 0

    def _in_current_thread_remcard_transaction(self) -> bool:
        return self._current_thread_remcard_tx_depth() > 0

    def has_active_clinical_transaction(self) -> bool:
        return self._in_current_thread_remcard_transaction() and bool(
            self._current_thread_write_metadata().get("clinical_transaction")
        )

    @contextmanager
    def _mark_current_thread_remcard_transaction(self):
        depth = self._current_thread_remcard_tx_depth()
        self._thread_state.remcard_tx_depth = depth + 1
        try:
            yield
        finally:
            if depth <= 0:
                try:
                    delattr(self._thread_state, "remcard_tx_depth")
                except AttributeError:
                    pass
            else:
                self._thread_state.remcard_tx_depth = depth

    @contextmanager
    def write_metadata_context(self, metadata: dict[str, Any] | None):
        previous = getattr(self._thread_state, "write_metadata", None)
        previous_counter = getattr(self._thread_state, "isolated_write_counter", None)
        if metadata:
            self._thread_state.write_metadata = dict(metadata)
            self._thread_state.isolated_write_counter = 0
        try:
            yield
        finally:
            if previous is None:
                try:
                    delattr(self._thread_state, "write_metadata")
                except AttributeError:
                    pass
            else:
                self._thread_state.write_metadata = previous
            if previous_counter is None:
                try:
                    delattr(self._thread_state, "isolated_write_counter")
                except AttributeError:
                    pass
            else:
                self._thread_state.isolated_write_counter = previous_counter

    def _current_thread_write_metadata(self) -> dict[str, Any]:
        metadata = getattr(self._thread_state, "write_metadata", None)
        return dict(metadata or {}) if isinstance(metadata, dict) else {}

    @contextmanager
    def initial_status_operation_scope(self):
        """Share one attempt deadline across the no-op probe and optional write."""
        options = self._write_options_with_deadline(self._current_thread_write_metadata())
        with self.write_metadata_context(options):
            yield self._fetch_initial_status_preflight

    @observed_call("initial_status_preflight")
    def _fetch_initial_status_preflight(self, query, params):
        """Retry only a native BUSY on the coverage SELECT, never BEGIN or a write."""
        deadline = self._current_thread_write_metadata().get("write_deadline_monotonic")
        diagnostic = ReadOperationDiagnostics(getattr(self, "db_path", ""), "initial_status_preflight")
        try:
            return self._initial_status_select(query, params, deadline, diagnostic, reserve_retry=True)
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                    or diagnostic.phase not in ("execute", "fetch_one")
                    or not isinstance(deadline, (float, int)) or deadline - time.perf_counter() < 0.015):
                raise
        # Both mutexes and the cursor have been released. Keep the original deadline.
        record_metric("initial_status_preflight_retry", 1, reason="SQLITE_BUSY")
        time.sleep(0.005)
        return self._initial_status_select(query, params, deadline, diagnostic, reserve_retry=False)

    def _initial_status_select(self, query, params, deadline, diagnostic, *, reserve_retry):
        diagnostic.phase = "acquire"
        try:
            with self._central_io_lock_scope("initial_status_preflight", deadline=deadline):
                conn = self._get_central_write_connection_for_read("initial_status_preflight")
                with self.write_controller.connection_guard(conn, deadline=deadline):
                    diagnostic.bind(conn, scope="write_connection")
                    cursor = None
                    original_busy_timeout = None
                    try:
                        if isinstance(deadline, (int, float)):
                            remaining_ms = max(0, int((deadline - time.perf_counter()) * 1000.0))
                            if remaining_ms <= 0:
                                raise QueuedWriteDeadlineExceeded("Write budget exhausted before initial status preflight")
                            original_busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                            remaining_ms = max(0, int((deadline - time.perf_counter()) * 1000.0))
                            if remaining_ms <= 0:
                                raise QueuedWriteDeadlineExceeded("Write budget exhausted before initial status preflight")
                            if reserve_retry and remaining_ms >= 150:
                                remaining_ms -= min(100, remaining_ms // 3)
                            conn.execute(f"PRAGMA busy_timeout={min(original_busy_timeout, remaining_ms)}")
                        cursor = conn.cursor()
                        diagnostic.phase = "execute"
                        cursor.execute(query, params)
                        diagnostic.phase = "fetch_one"
                        row = cursor.fetchone()
                        diagnostic.phase = "complete"
                        if isinstance(deadline, (int, float)) and time.perf_counter() >= deadline:
                            raise QueuedWriteDeadlineExceeded("Write budget exhausted during initial status preflight")
                        return self._confirmed_central_read_result(row)
                    finally:
                        if cursor is not None:
                            with suppress(Exception):
                                cursor.close()
                        if original_busy_timeout is not None:
                            with suppress(Exception):
                                conn.execute(f"PRAGMA busy_timeout={original_busy_timeout}")
        except Exception as exc:
            diagnostic.report(exc)
            if is_database_unavailable_error(exc):
                raise notify_database_unavailable(
                    exc, context="initial_status_preflight", logger=logger, failure_phase=diagnostic.phase,
                    database_path=getattr(self, "db_path", ""),
                    runtime_mode=getattr(getattr(self, "runtime_context", None), "mode", ""),
                ) from exc
            raise

    def _isolated_operation_id(self, metadata: dict[str, Any]) -> str:
        root_id = str(metadata.get("operation_id") or "").strip()
        if not root_id:
            return ""
        counter = int(getattr(self._thread_state, "isolated_write_counter", 0) or 0) + 1
        self._thread_state.isolated_write_counter = counter
        return root_id if counter == 1 else f"{root_id}:{counter}"

    def _should_use_network_write_worker(self, metadata: dict[str, Any]) -> bool:
        if not NETWORK_WRITE_WORKER_ENABLED or metadata.get("clinical_transaction"):
            return False
        if not bool(metadata.get("isolated_worker")):
            return False
        if str(getattr(self.runtime_context, "mode", "") or "") != "network":
            return False
        return bool(str(metadata.get("operation_id") or "").strip())

    def _network_write_worker_client(self) -> NetworkWriteWorkerClient:
        client = self._network_write_worker
        if client is None:
            client = NetworkWriteWorkerClient(
                db_path=self.db_path,
                lock_path=self.medical_db_lock_path,
                node_id=self._node_id,
                timeout_sec=NETWORK_WRITE_WORKER_TIMEOUT_SEC,
            )
            self._network_write_worker = client
        return client

    def _after_isolated_write_committed(self) -> None:
        self._prefer_central_reads_until = time.time() + LOCAL_READ_AFTER_WRITE_GRACE_SEC
        if self._local_replica:
            self._local_replica.trigger_fast_sync()

    def _run_isolated_network_write(
        self,
        operation: Callable[[Any], Any],
        *,
        source: str,
        metadata: dict[str, Any],
    ) -> Any:
        operation_id = self._isolated_operation_id(metadata)
        timeout_ms = metadata.get("timeout_ms")
        try:
            timeout_sec = float(timeout_ms) / 1000.0 if timeout_ms is not None else NETWORK_WRITE_WORKER_TIMEOUT_SEC
        except (TypeError, ValueError):
            timeout_sec = NETWORK_WRITE_WORKER_TIMEOUT_SEC
        timeout_sec = max(5.0, min(NETWORK_WRITE_WORKER_TIMEOUT_SEC, timeout_sec))
        started = time.perf_counter()
        local_lock_acquired = self._central_io_lock.acquire(
            timeout=min(NETWORK_WRITE_LOCAL_COORDINATION_TIMEOUT_SEC, timeout_sec),
        )
        if not local_lock_acquired:
            record_metric(
                "network_write_worker_timeout",
                1,
                operation_id=operation_id,
                request_id=str(metadata.get("request_id") or ""),
                operation_name=str(source or ""),
                source=str(source or ""),
                phase="local_coordination",
                outcome_unknown=False,
                timeout_sec=timeout_sec,
            )
            raise NetworkWriteWorkerTimeout(
                operation_id=operation_id,
                source=source,
                timeout_sec=timeout_sec,
                phase="local_coordination",
                outcome_unknown=False,
            )
        self._central_io_lock.release()
        try:
            worker_client = self._network_write_worker_client()
            result = worker_client.execute(
                operation,
                operation_id=operation_id,
                source=source,
                metadata=metadata,
                timeout_sec=timeout_sec,
            )
            self._mark_local_replica_required_cursor(
                getattr(worker_client, "last_affected_change_id", 0)
            )
        except NetworkWriteWorkerTimeout as exc:
            record_metric(
                "network_write_worker_timeout",
                1,
                force_flush=True,
                operation_id=operation_id,
                request_id=str(metadata.get("request_id") or ""),
                operation_name=str(source or ""),
                source=str(source or ""),
                phase=exc.phase,
                outcome_unknown=bool(exc.outcome_unknown),
                timeout_sec=timeout_sec,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
            raise
        self._after_isolated_write_committed()
        record_metric(
            "network_write_worker_duration_ms",
            round((time.perf_counter() - started) * 1000.0, 3),
            operation_id=operation_id,
            request_id=str(metadata.get("request_id") or ""),
            operation_name=str(source or ""),
            source=str(source or ""),
            result="committed",
        )
        return result

    def _readonly_db_uri(self) -> str:
        return build_sqlite_file_uri(self.db_path, mode="ro")

    def _central_read_priority_scope(self, *, cancel_check=None, defer_to_writer=None, existing_connection=None):
        state = getattr(self, "_thread_state", None)
        if defer_to_writer is None:
            defer_to_writer = getattr(state, "central_read_defer_to_writer", False)
        if existing_connection is None:
            existing_connection = getattr(state, "central_read_scope_conn", None)
        already_active = bool(getattr(existing_connection, "in_transaction", False))
        if not defer_to_writer and not already_active:
            return nullcontext()
        guard = getattr(getattr(self, "write_controller", None), "read_guard", None)
        if not callable(guard):
            return nullcontext()
        if cancel_check is None:
            cancel_check = getattr(state, "central_read_cancel_check", None)
        return guard(cancel_check=cancel_check, already_active=already_active)

    @contextmanager
    def central_read_cancel_scope(self, cancel_check, *, defer_to_writer=False):
        state = self._thread_state
        had_check = hasattr(state, "central_read_cancel_check")
        previous = getattr(state, "central_read_cancel_check", None)
        had_priority = hasattr(state, "central_read_defer_to_writer")
        previous_priority = getattr(state, "central_read_defer_to_writer", False)
        state.central_read_cancel_check = cancel_check
        state.central_read_defer_to_writer = bool(defer_to_writer)
        try:
            yield
        finally:
            if had_check:
                state.central_read_cancel_check = previous
            else:
                delattr(state, "central_read_cancel_check")
            if had_priority:
                state.central_read_defer_to_writer = previous_priority
            else:
                delattr(state, "central_read_defer_to_writer")

    @observed_call("read_connection_open")
    def _open_readonly_central_connection(self) -> sqlite3.Connection:
        with DatabaseManager._central_read_priority_scope(self):
            with connection_observation(self.db_path):
                with connection_phase("connection_precondition"):
                    if self._closed or self._remcard_conn is None:
                        raise DatabaseClosedError("RemCard database connection is closed for readonly connection")
                with connection_phase("connection_uri"):
                    uri = self._readonly_db_uri()
                with connection_phase("sqlite_connect"):
                    conn = sqlite3.connect(
                        uri,
                        uri=True,
                        check_same_thread=True,
                        isolation_level=None,
                        timeout=5.0,
                    )
                    connection_diagnostics.register_connection(conn, self.db_path, source="central_read", readonly=True, scope="owner_thread", new=True)
                try:
                    with connection_phase("connection_configure"):
                        configure_connection(conn, readonly=True, profile="network")
                except BaseException:
                    # Initialization's public error is the configure failure.
                    # The close helper still records a failed cleanup, but it
                    # must not replace that original exception or its codes.
                    with suppress(BaseException):
                        DatabaseManager._close_central_read_handle(conn)
                    raise
                return conn

    def _get_central_write_connection_for_read(self, context: str) -> sqlite3.Connection:
        DatabaseManager._ensure_connection_after_quarantine(self)
        if self._closed or self._remcard_conn is None:
            raise DatabaseClosedError(f"RemCard database connection is closed for {context}")
        return self._remcard_conn

    def _get_central_read_connection(self, context: str) -> sqlite3.Connection:
        if self._closed or self._remcard_conn is None:
            raise DatabaseClosedError(f"RemCard database connection is closed for {context}")
        self._close_finished_thread_read_connections_locked()
        current_thread = threading.current_thread()
        conn = self._central_read_conns.get(current_thread)
        if conn is None:
            conn = self._open_readonly_central_connection()
            self._central_read_conns[current_thread] = conn
        return conn

    def _close_central_read_connection(self) -> bool:
        all_closed = True
        for owner_thread, conn in list(self._central_read_conns.items()):
            if conn is None:
                self._central_read_conns.pop(owner_thread, None)
                continue
            try:
                with self.write_controller.connection_guard(conn):
                    connection_diagnostics.close_connection(conn)
                if self._central_read_conns.get(owner_thread) is conn:
                    self._central_read_conns.pop(owner_thread, None)
            except Exception as exc:
                all_closed = False
                # A check_same_thread connection cannot be closed from the new
                # lifecycle worker.  Retain it so shutdown stays incomplete and
                # the owning UI/worker cleanup can close it before a retry.
                logger.warning("Failed to close central read connection; shutdown remains incomplete: %s", exc)
        return all_closed and not self._central_read_conns

    def _close_finished_thread_read_connections_locked(self):
        current_thread = threading.current_thread()
        finished_threads = [
            thread
            for thread in self._central_read_conns
            if thread is not current_thread and not thread.is_alive()
        ]
        for thread in finished_threads:
            conn = self._central_read_conns.pop(thread, None)
            if conn is None:
                continue
            try:
                with self.write_controller.connection_guard(conn):
                    connection_diagnostics.close_connection(conn)
            except Exception as exc:
                logger.debug("Failed to close finished thread central read connection: %s", exc)

    @contextmanager
    @observed_scope("read_scope")
    def central_read_scope(self, source: str = "snapshot"):
        """Reuse one short-lived read-only central connection inside a snapshot build."""
        state = self._thread_state
        depth = int(getattr(state, "central_read_scope_depth", 0) or 0)
        if depth > 0:
            state.central_read_scope_depth = depth + 1
            try:
                yield self
            finally:
                state.central_read_scope_depth = depth
            return

        conn = None
        state.central_read_scope_depth = 1
        try:
            if not self._in_current_thread_remcard_transaction() and not self._should_read_from_local():
                conn = self._open_readonly_central_connection()
                state.central_read_scope_conn = conn
            yield self
        finally:
            state.central_read_scope_depth = 0
            if hasattr(state, "central_read_scope_conn"):
                try:
                    delattr(state, "central_read_scope_conn")
                except Exception:
                    pass
            if conn is not None:
                with self.write_controller.connection_guard(conn):
                    DatabaseManager._close_central_read_handle(conn)

    @contextmanager
    def snapshot_read_scope(
        self,
        source: str = "snapshot",
        *,
        force_central: bool = False,
    ):
        """Pin one read source and a conservative cursor for a UI snapshot.

        The cursor is captured before payload rows are read.  Central reads
        deliberately stay in autocommit mode so a long full-card build cannot
        hold a shared SQLite read transaction and delay a clinical COMMIT.
        If central data changes during the build, the older captured cursor
        makes the result conservatively stale and the normal monitor/cache
        validation refreshes it.  Local reads additionally hold the replica
        generation lock so an atomic replica swap cannot split one snapshot.
        """
        state = self._thread_state
        depth = int(getattr(state, "snapshot_read_scope_depth", 0) or 0)
        if depth > 0:
            state.snapshot_read_scope_depth = depth + 1
            try:
                yield self
            finally:
                state.snapshot_read_scope_depth = depth
            return

        state.snapshot_read_scope_depth = 1
        selected_source = "central"
        cursor_value = 0
        try:
            if self._in_current_thread_remcard_transaction():
                selected_source = "central_transaction"
                state.snapshot_read_source = selected_source
                row = self._fetch_one_central(
                    "SELECT COALESCE(MAX(id), 0) FROM change_log",
                    use_write_connection=True,
                )
                cursor_value = int(row[0] or 0) if row else 0
                state.snapshot_read_cursor = cursor_value
                yield self
                return

            if not force_central and self._should_read_from_local():
                selected_source = "local_replica"
                state.snapshot_read_source = selected_source
                with self._local_replica.read_snapshot_scope():
                    row = self._local_replica.fetch_one(
                        "SELECT COALESCE(MAX(id), 0) FROM change_log"
                    )
                    cursor_value = int(row[0] or 0) if row else 0
                    state.snapshot_read_cursor = cursor_value
                    yield self
                return

            state.snapshot_read_source = selected_source
            with self.central_read_scope(source):
                row = self._fetch_one_central(
                    "SELECT COALESCE(MAX(id), 0) FROM change_log"
                )
                cursor_value = int(row[0] or 0) if row else 0
                state.snapshot_read_cursor = cursor_value
                yield self
        finally:
            state.snapshot_read_scope_depth = 0
            for attribute in ("snapshot_read_source", "snapshot_read_cursor"):
                if hasattr(state, attribute):
                    delattr(state, attribute)

    def current_snapshot_read_source(self) -> str:
        return str(
            getattr(self._thread_state, "snapshot_read_source", "") or ""
        )

    @contextmanager
    @observed_scope("read_snapshot_open")
    def central_read_snapshot_scope(self, source: str = "snapshot"):
        """Route related reads through one SQLite read transaction.

        ``central_read_scope`` intentionally only reuses a connection.  In
        autocommit mode each SELECT can still observe a newer database state,
        which is unsuitable for pairs such as archive ``COUNT(*)`` + page
        rows.  This scope additionally opens a deferred read transaction and
        therefore pins one SQLite snapshot until the scope exits.

        A surrounding write transaction already provides the required view.
        Otherwise this scope deliberately reads from the central database,
        not from the independently refreshed local replica.
        """
        if self._in_current_thread_remcard_transaction():
            yield self
            return

        with DatabaseManager._central_read_priority_scope(
            self, existing_connection=getattr(self._thread_state, "central_read_scope_conn", None)
        ):
            state = self._thread_state
            previous_depth = int(getattr(state, "central_read_scope_depth", 0) or 0)
            had_connection = hasattr(state, "central_read_scope_conn")
            previous_connection = getattr(state, "central_read_scope_conn", None)
            had_force_central = hasattr(state, "force_central_reads")
            previous_force_central = bool(getattr(state, "force_central_reads", False))

            conn = previous_connection
            owns_connection = conn is None
            owns_transaction = False
            try:
                if owns_connection:
                    conn = self._open_readonly_central_connection()

                state.central_read_scope_depth = previous_depth + 1
                state.central_read_scope_conn = conn
                state.force_central_reads = True

                bind_connection(conn)
                if not bool(getattr(conn, "in_transaction", False)):
                    conn.execute("BEGIN")
                    connection_diagnostics.transaction_started(conn, "read", source=source)
                    owns_transaction = True
                mark_stage("read_snapshot_active")
                yield self
            finally:
                try:
                    if owns_transaction and conn is not None:
                        mark_stage("read_snapshot_rollback")
                        DatabaseManager._finish_central_read_snapshot(conn)
                        mark_stage("read_snapshot_closed")
                finally:
                    state.central_read_scope_depth = previous_depth
                    if had_connection:
                        state.central_read_scope_conn = previous_connection
                    elif hasattr(state, "central_read_scope_conn"):
                        delattr(state, "central_read_scope_conn")
                    if had_force_central:
                        state.force_central_reads = previous_force_central
                    elif hasattr(state, "force_central_reads"):
                        delattr(state, "force_central_reads")

                    if owns_connection and conn is not None:
                        with self.write_controller.connection_guard(conn):
                            DatabaseManager._close_central_read_handle(conn)

    @staticmethod
    def _finish_central_read_snapshot(conn) -> None:
        try:
            conn.execute("ROLLBACK")
        except BaseException as exc:
            connection_diagnostics.cleanup_failed(conn, phase="rollback", error_class=type(exc).__name__)
            connection_diagnostics.quarantine_connection(conn)
            # A borrowed handle must not silently retain this scope's snapshot.
            # Closing it also makes every later use fail rather than reuse it.
            DatabaseManager._close_central_read_handle(conn)
            raise
        connection_diagnostics.transaction_finished(conn, "rolled_back")

    @staticmethod
    def _close_central_read_handle(conn) -> None:
        try:
            conn.close()
        except BaseException as exc:
            connection_diagnostics.cleanup_failed(conn, phase="close", error_class=type(exc).__name__)
            raise
        connection_diagnostics.connection_closed(conn)

    @staticmethod
    @contextmanager
    def _central_read_cursor(conn, source):
        cursor = conn.cursor()
        connection_diagnostics.cursor_opened(conn, cursor, source=source)
        try:
            yield cursor
        finally:
            try:
                cursor.close()
            except BaseException as exc:
                connection_diagnostics.cleanup_failed(conn, phase="cursor_close", error_class=type(exc).__name__)
                raise
            connection_diagnostics.cursor_closed(conn, cursor)

    @staticmethod
    def _fetch_one_from_connection(conn, query, params, diagnostic):
        with DatabaseManager._central_read_cursor(conn, "fetch_one") as cursor:
            statement = connection_diagnostics.statement_started(conn, source="fetch_one")
            try:
                diagnostic.phase = "execute"
                cursor.execute(query, params)
                diagnostic.phase = "fetch_one"
                row = cursor.fetchone()
                diagnostic.phase = "complete"
                return row
            finally:
                connection_diagnostics.statement_finished(conn, statement)

    def open_persistent_readonly_connection(self, *, source: str = "persistent_reader", cancel_check=None, defer_to_writer=False) -> sqlite3.Connection:
        """Open a readonly connection that must be closed by the calling thread.

        This is intentionally separate from ``_central_read_conns``: long-lived
        owners such as ``DataUpdateMonitor`` create, use and close the connection
        in the same thread, avoiding cross-thread sqlite close hazards on Windows.
        """
        with DatabaseManager._central_read_priority_scope(self, cancel_check=cancel_check, defer_to_writer=defer_to_writer):
            return self._open_readonly_central_connection()

    @contextmanager
    def monitor_read_result(self, conn):
        """Track the result of a poll even when a locked read returns a cached cursor."""
        state = self._thread_state
        previous = getattr(state, "monitor_result", None)
        result = {"connection": conn, "outcome": None}
        state.monitor_result = result
        try:
            yield result
        finally:
            state.monitor_result = previous

    def _observe_monitor_read(self, error=None):
        state = self._thread_state
        result = getattr(state, "monitor_result", None)
        if result is None or result["connection"] is not getattr(state, "central_read_scope_conn", None):
            return
        if error is not None:
            code = getattr(error, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                result["outcome"] = "busy"
            elif result["outcome"] != "busy":
                result["outcome"] = "deferred"
        elif result["outcome"] is None:
            result["outcome"] = "central"

    @contextmanager
    def existing_central_read_scope(
        self,
        conn: sqlite3.Connection,
        *,
        force_central: bool = True,
        cancel_check=None,
        defer_to_writer=None,
    ):
        """Route reads in the current thread through an existing connection."""
        if conn is None:
            raise ValueError("Existing central read connection is required")
        state = self._thread_state
        previous_depth = int(getattr(state, "central_read_scope_depth", 0) or 0)
        had_connection = hasattr(state, "central_read_scope_conn")
        previous_connection = getattr(state, "central_read_scope_conn", None)
        had_force_central = hasattr(state, "force_central_reads")
        previous_force_central = bool(getattr(state, "force_central_reads", False))
        had_cancel_check = hasattr(state, "central_read_cancel_check")
        previous_cancel_check = getattr(state, "central_read_cancel_check", None)
        had_priority = hasattr(state, "central_read_defer_to_writer")
        previous_priority = getattr(state, "central_read_defer_to_writer", False)
        state.central_read_scope_depth = previous_depth + 1
        state.central_read_scope_conn = conn
        state.central_read_cancel_check = cancel_check
        if defer_to_writer is not None:
            state.central_read_defer_to_writer = bool(defer_to_writer)
        if force_central:
            state.force_central_reads = True
        try:
            # An adopted native read transaction may already own SHARED. It
            # must finish rather than wait for the writer that needs its lock.
            adopted = DatabaseManager._central_read_priority_scope(self, existing_connection=conn) if bool(getattr(conn, "in_transaction", False)) else nullcontext()
            with adopted:
                yield self
        finally:
            if had_cancel_check:
                state.central_read_cancel_check = previous_cancel_check
            else:
                delattr(state, "central_read_cancel_check")
            if had_priority:
                state.central_read_defer_to_writer = previous_priority
            elif hasattr(state, "central_read_defer_to_writer"):
                delattr(state, "central_read_defer_to_writer")
            state.central_read_scope_depth = previous_depth
            if had_connection:
                state.central_read_scope_conn = previous_connection
            elif hasattr(state, "central_read_scope_conn"):
                delattr(state, "central_read_scope_conn")
            if had_force_central:
                state.force_central_reads = previous_force_central
            elif hasattr(state, "force_central_reads"):
                delattr(state, "force_central_reads")

    def _scoped_central_read_connection(self) -> Optional[sqlite3.Connection]:
        return getattr(self._thread_state, "central_read_scope_conn", None)

    @staticmethod
    def _read_cancel_requested(cancel_check, cancel_state: dict[str, Any]) -> bool:
        if cancel_check is None:
            return False
        if bool(cancel_state.get("cancelled")):
            return True
        try:
            requested = bool(cancel_check())
        except Exception as exc:
            cancel_state["cancelled"] = True
            cancel_state["exception"] = exc
            return True
        if requested:
            cancel_state["cancelled"] = True
        return requested

    @staticmethod
    def _cancelled_read_exception(cancel_state: dict[str, Any]) -> Exception:
        exc = cancel_state.get("exception")
        if isinstance(exc, Exception):
            return exc
        return RuntimeError("SQLite read cancelled")

    def _fetch_all_with_cancel(self, conn, query, params=(), *, cancel_check=None, read_diagnostic=None):
        cancel_state: dict[str, Any] = {"cancelled": False, "exception": None}
        done_event = threading.Event()
        watchdog_thread = None

        def should_cancel() -> bool:
            return self._read_cancel_requested(cancel_check, cancel_state)

        def progress_handler() -> int:
            return 1 if should_cancel() else 0

        def cancel_watchdog() -> None:
            while not done_event.wait(0.10):
                if not should_cancel():
                    continue
                try:
                    conn.interrupt()
                except Exception:
                    pass
                return

        if cancel_check is not None:
            try:
                conn.set_progress_handler(progress_handler, 1000)
            except Exception:
                logger.debug("Failed to install SQLite read progress handler", exc_info=True)
            watchdog_thread = threading.Thread(
                target=cancel_watchdog,
                name="SQLiteReadCancelWatchdog",
                daemon=True,
            )
            watchdog_thread.start()

        try:
            if should_cancel():
                raise self._cancelled_read_exception(cancel_state)
            with DatabaseManager._central_read_cursor(conn, "fetch_all") as cursor:
                statement = connection_diagnostics.statement_started(conn, source="fetch_all")
                try:
                    if read_diagnostic is not None:
                        read_diagnostic.phase = "execute"
                    cursor.execute(query, params)
                    if read_diagnostic is not None:
                        read_diagnostic.phase = "fetch_all"
                    rows = cursor.fetchall()
                    if read_diagnostic is not None:
                        read_diagnostic.phase = "complete"
                finally:
                    connection_diagnostics.statement_finished(conn, statement)
            if should_cancel():
                raise self._cancelled_read_exception(cancel_state)
            return rows
        except sqlite3.OperationalError as exc:
            if bool(cancel_state.get("cancelled")) and "interrupted" in str(exc).lower():
                if read_diagnostic is not None:
                    read_diagnostic.phase = "cancelled"
                raise self._cancelled_read_exception(cancel_state) from exc
            raise
        finally:
            done_event.set()
            if cancel_check is not None:
                try:
                    conn.set_progress_handler(None, 0)
                except Exception:
                    pass
            if watchdog_thread is not None and watchdog_thread.is_alive():
                watchdog_thread.join(timeout=0.2)

    def _confirmed_central_read_result(self, result):
        if getattr(getattr(self, "runtime_context", None), "mode", "") == "network":
            from rem_card.app.db_availability import notify_direct_central_success

            notify_direct_central_success()
        return result

    def _run_central_read(self, diagnostic, fetch, *, cancel_check=None):
        def read_once():
            with DatabaseManager._central_read_priority_scope(self, cancel_check=cancel_check):
                scoped = self._scoped_central_read_connection()
                if scoped is not None:
                    bind_connection(scoped)
                    diagnostic.bind(scoped, scope="scoped")
                    return fetch(scoped)
                conn = self._open_readonly_central_connection()
                try:
                    bind_connection(conn)
                    diagnostic.bind(conn, scope="short_lived", known_readonly=True)
                    return fetch(conn)
                finally:
                    DatabaseManager._close_central_read_handle(conn)

        try:
            result = read_once()
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK
                    or not DatabaseManager._recover_read_journal(self, diagnostic, cancel_check)):
                raise
            # One retry, using the original scope. Never replace a snapshot or replay a write.
            result = read_once()
        return self._confirmed_central_read_result(result)

    def _recover_read_journal(self, diagnostic, cancel_check):
        runtime = getattr(self, "runtime_context", None)
        role = getattr(self, "_runtime_role", "")
        if (getattr(runtime, "mode", "") != "network" or role not in {"doctor", "nurse"}
                or self._closed or self.db_path != runtime.medical_db_path
                or self.baza_dir != runtime.baza_dir):
            return False
        scoped = self._scoped_central_read_connection()
        if scoped is not None and getattr(scoped, "in_transaction", True):
            return False
        cancel = cancel_check or getattr(self._thread_state, "central_read_cancel_check", None)
        state = {}
        if DatabaseManager._read_cancel_requested(cancel, state):
            raise DatabaseManager._cancelled_read_exception(state)
        started = time.perf_counter()
        recovered = False
        failure = ""
        try:
            recovered = recover_runtime_read_journal(
                baza_dir=self.baza_dir, db_path=self.db_path, role=role, owner_id=uuid4().hex,
            )
        except Exception as error:
            failure = type(error).__name__
        with suppress(Exception):
            record_metric("central_read_journal_recovery_ms", round((time.perf_counter() - started) * 1000, 3),
                          role=role, source=diagnostic.source, phase=diagnostic.phase, sqlite_errorcode=776,
                          status="verified" if recovered else "failed", error_class=failure)
        if DatabaseManager._read_cancel_requested(cancel, state):
            raise DatabaseManager._cancelled_read_exception(state)
        return recovered and not self._closed

    @observed_call("central_read_execute")
    def _fetch_all_central(self, query, params=(), *, use_write_connection: bool = False, cancel_check=None):
        # Чтения внутри текущей транзакции должны видеть незакоммиченные строки.
        # Обычные фоновые чтения открывают короткоживущее read-only connection
        # на конкретный запрос. Worker-потоки здесь короткие, поэтому кэшировать
        # sqlite3.Connection по Thread рискованно: соединение переживает поток и
        # позже закрывается/переиспользуется уже из другого потока, что на Windows
        # может завершиться native access violation без Python-исключения.
        read_diagnostic = ReadOperationDiagnostics(getattr(self, "db_path", ""), "fetch_all")
        try:
            if use_write_connection or self._in_current_thread_remcard_transaction():
                with self._central_io_lock_scope("remcard_read_all_write_conn", source="fetch_all"):
                    conn = self._get_central_write_connection_for_read("remcard_read_all")
                    read_diagnostic.bind(conn, scope="write_connection")
                    with self.write_controller.connection_guard(conn):
                        return self._confirmed_central_read_result(self._fetch_all_with_cancel(conn, query, params, cancel_check=cancel_check, read_diagnostic=read_diagnostic))
            return DatabaseManager._run_central_read(
                self, read_diagnostic,
                lambda conn: self._fetch_all_with_cancel(
                    conn, query, params, cancel_check=cancel_check, read_diagnostic=read_diagnostic,
                ), cancel_check=cancel_check,
            )
        except Exception as exc:
            read_diagnostic.report(exc)
            if is_database_unavailable_error(exc):
                raise notify_database_unavailable(
                    exc, context="remcard_read_all", logger=logger, failure_phase=read_diagnostic.phase,
                    database_path=getattr(self, "db_path", ""),
                    runtime_mode=getattr(getattr(self, "runtime_context", None), "mode", ""),
                ) from exc
            raise

    @observed_call("central_read_execute")
    def _fetch_one_central(self, query, params=(), *, use_write_connection: bool = False):
        read_diagnostic = ReadOperationDiagnostics(getattr(self, "db_path", ""), "fetch_one")
        try:
            if use_write_connection or self._in_current_thread_remcard_transaction():
                with self._central_io_lock_scope("remcard_read_one_write_conn", source="fetch_one"):
                    conn = self._get_central_write_connection_for_read("remcard_read_one")
                    read_diagnostic.bind(conn, scope="write_connection")
                    with self.write_controller.connection_guard(conn):
                        row = DatabaseManager._fetch_one_from_connection(conn, query, params, read_diagnostic)
                        return self._confirmed_central_read_result(row)
            return DatabaseManager._run_central_read(
                self, read_diagnostic,
                lambda conn: DatabaseManager._fetch_one_from_connection(conn, query, params, read_diagnostic),
            )
        except Exception as exc:
            read_diagnostic.report(exc)
            if is_database_unavailable_error(exc):
                raise notify_database_unavailable(
                    exc, context="remcard_read_one", logger=logger, failure_phase=read_diagnostic.phase,
                    database_path=getattr(self, "db_path", ""),
                    runtime_mode=getattr(getattr(self, "runtime_context", None), "mode", ""),
                ) from exc
            raise

    @staticmethod
    def _is_retryable_read_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return "database is locked" in message or "database table is locked" in message

    def _fetch_one_central_with_retry(self, query, params=()):
        last_exc = None
        for attempt in range(1, READ_LOCK_RETRIES + 1):
            try:
                return self._fetch_one_central(query, params)
            except sqlite3.OperationalError as exc:
                if not self._is_retryable_read_error(exc):
                    raise
                last_exc = exc
                if attempt < READ_LOCK_RETRIES:
                    time.sleep(READ_LOCK_RETRY_DELAY_SEC * attempt)
                    continue
                raise
        if last_exc:
            raise last_exc
        return None

    def _fetch_all_central_with_retry(self, query, params=()):
        last_exc = None
        for attempt in range(1, READ_LOCK_RETRIES + 1):
            try:
                return self._fetch_all_central(query, params)
            except sqlite3.OperationalError as exc:
                if not self._is_retryable_read_error(exc):
                    raise
                last_exc = exc
                if attempt < READ_LOCK_RETRIES:
                    time.sleep(READ_LOCK_RETRY_DELAY_SEC * attempt)
                    continue
                raise
        if last_exc:
            raise last_exc
        return []

    def _log_locked_read_throttled(self, context: str, exc: Exception):
        now = time.time()
        if (now - self._last_locked_read_log_ts) < LOCKED_READ_LOG_INTERVAL_SEC:
            return
        self._last_locked_read_log_ts = now
        logger.warning("%s: %s", context, exc)

    def _integrity_monitor_worker(self):
        if self._integrity_stop_evt.wait(INTEGRITY_START_DELAY_SEC):
            return

        while not self._integrity_stop_evt.is_set():
            ran = self._run_integrity_check_background_once()
            wait_sec = INTEGRITY_CHECK_INTERVAL_SEC if ran else INTEGRITY_DEFER_RETRY_SEC
            if self._integrity_stop_evt.wait(wait_sec):
                return

    def _run_integrity_check_background_once(self) -> bool:
        reason, fields = self._maintenance_defer_reason(
            "integrity_check",
            source="integrity_monitor",
            idle_window_sec=HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC,
            startup_grace=True,
            check_writes=True,
            cooldown_source="integrity_check",
            stop_event=getattr(self, "_integrity_stop_evt", None),
        )
        if reason:
            self._record_maintenance_deferred(
                "integrity_check",
                reason,
                source="integrity_monitor",
                retry_sec=INTEGRITY_DEFER_RETRY_SEC,
                **fields,
            )
            logger.info(
                "Background integrity_check deferred for %s: reason=%s retry_sec=%.1f",
                self.db_path,
                reason,
                INTEGRITY_DEFER_RETRY_SEC,
            )
            return False

        conn = None
        snapshot_conn = None
        snapshot_path = ""
        maintenance_lock = None
        try:
            runtime_context = getattr(self, "runtime_context", None)
            if getattr(runtime_context, "mode", "") == "network":
                session_locks_dir = str(getattr(runtime_context, "session_locks_dir", "") or "")
                active_sessions = find_active_network_sessions(session_locks_dir)
                if active_sessions:
                    roles = ",".join(sorted({item.role for item in active_sessions}))
                    self._record_maintenance_deferred(
                        "integrity_check",
                        "active_network_sessions",
                        source="integrity_monitor",
                        retry_sec=INTEGRITY_DEFER_RETRY_SEC,
                        roles=roles,
                    )
                    return False
                maintenance_lock = network_maintenance_lock(session_locks_dir)
                if not maintenance_lock.acquire(self._node_id, "integrity_snapshot"):
                    self._record_maintenance_deferred(
                        "integrity_check",
                        "network_maintenance_busy",
                        source="integrity_monitor",
                        retry_sec=INTEGRITY_DEFER_RETRY_SEC,
                    )
                    return False
                if find_active_network_sessions(session_locks_dir):
                    return False

            os.makedirs(LOCAL_CACHE_DIR, exist_ok=True)
            snapshot_path = os.path.join(
                LOCAL_CACHE_DIR,
                f"integrity_snapshot_{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}.db",
            )
            with maintenance_task("integrity_snapshot", source="integrity_monitor", db_path=self.db_path):
                conn = sqlite3.connect(
                    self._readonly_db_uri(),
                    uri=True,
                    check_same_thread=True,
                    isolation_level=None,
                    timeout=5.0,
                )
                configure_connection(conn, readonly=True, profile="network")
                backup_connection(
                    conn,
                    snapshot_path,
                    validate=False,
                    source="integrity_local_snapshot",
                )
                conn.close()
                conn = None

            with maintenance_task("integrity_check", source="integrity_monitor_local", db_path=snapshot_path):
                snapshot_conn = sqlite3.connect(
                    build_sqlite_file_uri(snapshot_path, mode="ro"),
                    uri=True,
                    check_same_thread=True,
                    isolation_level=None,
                    timeout=5.0,
                )
                configure_connection(snapshot_conn, readonly=True, profile="local_replica")
                ok, result = run_integrity_check(snapshot_conn)
                snapshot_conn.close()
                snapshot_conn = None
            if ok:
                self._clear_maintenance_deferred("integrity_check")
                self._mark_heavy_maintenance_io("integrity_check")
                logger.info("Background integrity_check passed on local snapshot of %s", self.db_path)
                return True

            self._clear_maintenance_deferred("integrity_check")
            self._mark_heavy_maintenance_io("integrity_check")
            latest_backup = find_latest_backup(getattr(self, "medical_backups_root_dir", BACKUPS_RC_DIR))
            logger.critical(
                "Background integrity_check failed for %s: %s. Latest backup: %s",
                self.db_path,
                result,
                latest_backup or "not found",
            )
            return True
        except Exception as exc:
            logger.error("Background integrity_check failed to run: %s", exc, exc_info=True)
            return True
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            try:
                if snapshot_conn:
                    snapshot_conn.close()
            except Exception:
                pass
            if snapshot_path:
                try:
                    os.remove(snapshot_path)
                except FileNotFoundError:
                    pass
                except Exception as exc:
                    logger.warning("Failed to remove local integrity snapshot %s: %s", snapshot_path, exc)
            if maintenance_lock is not None:
                maintenance_lock.release()

    def _create_named_backup(self, prefix: str, source: str):
        if not self._remcard_conn:
            return None

        backup_dir = getattr(self, "medical_backups_valid_dir", BACKUPS_VALID_DIR)
        invalid_dir = getattr(self, "medical_invalid_backups_dir", INVALID_BACKUPS_DIR)
        lock_path = getattr(self, "medical_db_lock_path", DB_LOCK_PATH)
        periodic = prefix == "periodic"
        operation = f"{prefix}_backup"
        db_name = os.path.splitext(os.path.basename(self.db_path))[0]
        backup_name = f"{prefix}_{db_name}_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:16]}.db"
        backup_path = os.path.join(backup_dir, backup_name)

        def check_cancelled():
            if periodic and self._closed:
                raise SQLiteBackupDeferred("closed")

        try:
            task_source = str(source or "backup")
            with maintenance_task(operation, source=task_source, db_path=self.db_path):
                backup_new_database_snapshot(
                    self._named_backup_connection(operation, task_source, blocking=not periodic),
                    backup_path,
                    invalid_dir=invalid_dir,
                    logger=logger,
                    lock_path=lock_path,
                    source=operation,
                    check_cancelled=check_cancelled,
                )
            self._last_backup_ts = time.time()
            try:
                self._rotate_backups()
            except OSError as exc:
                logger.warning("Failed to rotate runtime backups: %s", exc)
            self._mark_heavy_maintenance_io(operation)
            self._clear_maintenance_deferred(operation)
            logger.info("%s backup created (%s): %s", prefix.capitalize(), source, backup_path)
            return backup_path
        except SQLiteBackupDeferred:
            return None
        except Exception as exc:
            logger.warning("Failed to create %s backup (%s): %s", prefix, source, exc)
            return None

    @contextmanager
    def _named_backup_connection(self, operation: str, source: str, *, blocking: bool):
        with self._central_io_lock_scope(operation, source=source, blocking=blocking):
            self._ensure_connection_after_quarantine()
            conn = self._remcard_conn
            with self.write_controller.connection_guard(conn):
                yield conn

    def create_validated_backup(self, prefix: str, source: str):
        return self._create_named_backup(prefix=prefix, source=source)

    def _create_shutdown_backup(self):
        if not RUNTIME_AUTO_BACKUPS_ENABLED:
            logger.info("Skipping shutdown backup: runtime automatic backups are disabled.")
            return
        if SHUTDOWN_BACKUP_MIN_INTERVAL_SEC > 0:
            latest_shutdown_backup = self._find_latest_runtime_backup_by_prefix("shutdown_")
            if latest_shutdown_backup:
                age_sec = max(0.0, time.time() - os.path.getmtime(latest_shutdown_backup))
                if age_sec < SHUTDOWN_BACKUP_MIN_INTERVAL_SEC:
                    logger.info(
                        "Skipping shutdown backup: latest shutdown backup is recent (%ss < %ss): %s",
                        round(age_sec, 1),
                        round(SHUTDOWN_BACKUP_MIN_INTERVAL_SEC, 1),
                        latest_shutdown_backup,
                    )
                    return
        self._create_named_backup(prefix="shutdown", source="close")

    def _request_periodic_backup(self, source: str = "write") -> None:
        if not RUNTIME_AUTO_BACKUPS_ENABLED or self._closed:
            return
        if time.time() - self._last_backup_ts < self._periodic_backup_interval_sec:
            return
        # Запись только планирует обслуживание: её active_write и очередь
        # должны освободиться до проверки возможности резервного копирования.
        with self._periodic_backup_lock:
            if not self._closed and self._periodic_backup_timer is None:
                self._schedule_periodic_backup_locked(source)

    def _schedule_periodic_backup_locked(self, source: str) -> None:
        timer = threading.Timer(PERIODIC_BACKUP_RETRY_SEC, self._run_pending_periodic_backup, args=(source,))
        timer.daemon = True
        timer.name = "RemCardPeriodicBackup"
        self._periodic_backup_timer = timer
        try:
            timer.start()
        except RuntimeError:
            self._periodic_backup_timer = None
            logger.exception("Failed to schedule periodic backup (%s)", source)

    def _run_pending_periodic_backup(self, source: str) -> None:
        finished = False
        try:
            if self._closed:
                finished = True
            elif self._central_io_lock.acquire(blocking=False):
                # This is only an idle probe. The snapshot reacquires the lock
                # without waiting and releases it before validation.
                self._central_io_lock.release()
                finished = self._maybe_create_periodic_backup(source)
        except Exception:
            logger.exception("Periodic backup attempt failed (%s)", source)
        finally:
            with self._periodic_backup_lock:
                self._periodic_backup_timer = None
                if not finished and not self._closed and RUNTIME_AUTO_BACKUPS_ENABLED:
                    self._schedule_periodic_backup_locked(source)

    def _cancel_periodic_backup(self) -> None:
        with self._periodic_backup_lock:
            if self._periodic_backup_timer is not None:
                self._periodic_backup_timer.cancel()
                self._periodic_backup_timer = None

    def _maybe_create_periodic_backup(self, source: str = "write") -> bool:
        if not RUNTIME_AUTO_BACKUPS_ENABLED:
            return True
        now = time.time()
        if now - self._last_backup_ts < self._periodic_backup_interval_sec:
            return True
        reason, fields = self._maintenance_defer_reason(
            "periodic_backup",
            source=str(source or "write"),
            idle_window_sec=HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC,
            startup_grace=False,
            check_writes=True,
            cooldown_source="periodic_backup",
        )
        if reason:
            self._record_maintenance_deferred(
                "periodic_backup",
                reason,
                source=str(source or "write"),
                **fields,
            )
            if reason == "maintenance_cooldown":
                record_metric(
                    "periodic_backup_deferred_maintenance_cooldown",
                    1,
                    source=str(source or "write"),
                    remaining_sec=fields.get("remaining_sec"),
                    last_source=fields.get("last_source", ""),
                )
            elif reason.startswith("foreground_activity:"):
                foreground_reason = reason.split(":", 1)[1]
                logger.info(
                    "Skipping periodic backup: foreground activity is active/recent (source=%s reason=%s age_sec=%s idle_window_sec=%.1f)",
                    source,
                    foreground_reason,
                    fields.get("age_sec"),
                    HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC,
                )
                record_metric(
                    "periodic_backup_deferred_foreground_read",
                    1,
                    source=str(source or "write"),
                    reason=foreground_reason,
                    age_sec=fields.get("age_sec"),
                    idle_window_sec=HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC,
                )
            else:
                record_metric(
                    "periodic_backup_deferred",
                    1,
                    source=str(source or "write"),
                    reason=reason,
                )
            return False
        return bool(self._create_named_backup(prefix="periodic", source=source))

    def _rotate_backups(self):
        files = self._list_runtime_backups()
        if not files:
            return

        files.sort(key=os.path.getmtime, reverse=True)

        now_ts = time.time()
        retention_sec = float(RUNTIME_BACKUP_RETENTION_DAYS) * 86400.0
        for old_file in list(files):
            try:
                age_sec = max(0.0, now_ts - os.path.getmtime(old_file))
            except Exception:
                age_sec = 0.0
            if age_sec < retention_sec:
                continue
            try:
                self._remove_backup_with_meta(old_file)
                files.remove(old_file)
            except Exception as exc:
                logger.warning("Failed to remove old backup %s: %s", old_file, exc)

        for old_file in files[MAX_RUNTIME_BACKUPS:]:
            try:
                self._remove_backup_with_meta(old_file)
            except Exception as exc:
                logger.warning("Failed to remove old backup %s: %s", old_file, exc)

        files = self._list_runtime_backups()
        files.sort(key=os.path.getmtime, reverse=True)

        total_size = sum(os.path.getsize(path) for path in files)
        if total_size <= RUNTIME_BACKUP_MAX_TOTAL_BYTES:
            return

        for old_file in reversed(files):
            if total_size <= RUNTIME_BACKUP_MAX_TOTAL_BYTES:
                break
            try:
                size = os.path.getsize(old_file)
                self._remove_backup_with_meta(old_file)
                total_size -= size
            except Exception as exc:
                logger.warning("Failed to remove old backup %s: %s", old_file, exc)

    def _find_latest_runtime_backup_by_prefix(self, prefix: str) -> Optional[str]:
        candidates = list_backup_candidates(getattr(self, "medical_backups_root_dir", BACKUPS_RC_DIR), prefix=prefix)
        if not candidates:
            return None
        candidates.sort(key=os.path.getmtime, reverse=True)
        return candidates[0]

    def _list_runtime_backups(self) -> list[str]:
        return [
            path
            for path in list_backup_candidates(getattr(self, "medical_backups_root_dir", BACKUPS_RC_DIR))
            if os.path.basename(path).startswith(RUNTIME_BACKUP_PREFIXES)
        ]

    @staticmethod
    def _remove_backup_with_meta(db_path: str):
        os.remove(db_path)
        meta_path = backup_meta_path(db_path)
        if os.path.exists(meta_path):
            os.remove(meta_path)

    @contextmanager
    def _clinical_nested_transaction(self, cursor):
        name = f"clinical_child_{self._current_thread_remcard_tx_depth()}"
        cursor.execute(f"SAVEPOINT {name}")
        try:
            yield cursor
            cursor.execute(f"RELEASE {name}")
        except BaseException:
            try:
                cursor.execute(f"ROLLBACK TO {name}")
                cursor.execute(f"RELEASE {name}")
            except sqlite3.Error as exc:
                self._thread_state.clinical_savepoint_failed = True
                raise SQLiteTransactionCleanupError("Failed to roll back nested clinical write") from exc
            raise

    def _after_clinical_commit(self, source: str) -> None:
        # Maintenance runs after the mutation and its receipt are committed.
        try:
            self._request_periodic_backup(source=source)
        except Exception:
            logger.exception("Clinical write committed; backup scheduling failed")
        try:
            self._after_write_committed()
        except Exception:
            logger.exception("Clinical write committed; local cache or synchronization maintenance failed")

    @contextmanager
    @observed_scope("central_io_wait_or_transaction")
    def remcard_transaction(self, source: str = "remcard_tx", write_options: Optional[dict[str, Any]] = None):
        statement_sink: list[tuple[str, tuple]] = []
        outer_transaction = not self._in_current_thread_remcard_transaction()
        effective_write_options = dict(write_options or self._current_thread_write_metadata())
        effective_write_options = self._write_options_with_deadline(effective_write_options)
        try:
            with self._mark_write_activity():
                with self._central_io_lock_scope(source, source=source, deadline=effective_write_options.get("write_deadline_monotonic")):
                    self._ensure_connection_after_quarantine(deadline=effective_write_options.get("write_deadline_monotonic"))
                    if self._closed or self._remcard_conn is None:
                        raise DatabaseClosedError(f"RemCard database connection is closed for {source}")
                    conn = self._remcard_conn
                    with self.write_controller.transaction(conn, source=source, write_options=effective_write_options) as cursor:
                        with self._mark_current_thread_remcard_transaction():
                            clinical = effective_write_options.get("clinical_transaction")
                            if clinical and not outer_transaction:
                                with self._clinical_nested_transaction(cursor) as nested_cursor:
                                    yield nested_cursor
                            elif clinical:
                                self._thread_state.clinical_savepoint_failed = False
                                try:
                                    with self.write_metadata_context(effective_write_options):
                                        yield cursor
                                    if self._thread_state.clinical_savepoint_failed:
                                        raise SQLiteTransactionCleanupError("A nested clinical write could not be rolled back")
                                finally:
                                    del self._thread_state.clinical_savepoint_failed
                            else:
                                wrapped_cursor = RecordingCursor(cursor, statement_sink) if outer_transaction else cursor
                                yield wrapped_cursor
                    if conn and not self._closed and outer_transaction:
                        if clinical:
                            self._after_clinical_commit(source)
                        else:
                            self._request_periodic_backup(source=source)
                            self._after_write_committed()
        except (sqlite3.OperationalError, sqlite3.ProgrammingError, sqlite3.DatabaseError, OSError) as exc:
            if isinstance(exc, (QueuedWriteDeadlineExceeded, SQLiteTransactionCleanupError, SQLiteBeginBusyError)) or effective_write_options.get("write_budget_ms") is not None:
                # The owning queue controls retries and the absolute deadline.
                # Durable replay cannot carry this session-bound write budget.
                raise
            if is_database_unavailable_error(exc):
                raise notify_database_unavailable(exc, context=f"remcard_transaction:{source}", logger=logger, database_path=getattr(self, "db_path", ""), runtime_mode=getattr(getattr(self, "runtime_context", None), "mode", "")) from exc
            op_id = None
            if is_corruption_write_error(exc):
                logger.critical("Central SQLite DB corruption detected during transaction (source=%s): %s", source, exc)
            if DEFERRED_WRITE_FALLBACK_ENABLED and outer_transaction and statement_sink:
                op_id = self._enqueue_outbox_fallback(statement_sink, source=source, exc=exc)
            if op_id:
                return
            raise

    @staticmethod
    def _write_options_with_deadline(options: dict[str, Any]) -> dict[str, Any]:
        """Start the attempt budget before waiting for the outer I/O mutex."""
        effective = dict(options)
        if effective.get("write_budget_ms") is not None:
            budget_ms = max(1, min(30000, int(effective["write_budget_ms"])))
            deadline = time.perf_counter() + budget_ms / 1000.0
            queue_deadline = effective.get("write_deadline_monotonic")
            if isinstance(queue_deadline, (int, float)):
                deadline = min(deadline, queue_deadline)
            effective["write_deadline_monotonic"] = deadline
        return effective

    def run_write_operation(
        self,
        operation: Callable[[sqlite3.Cursor], Any],
        source: str = "write_operation",
        write_options: Optional[dict[str, Any]] = None,
    ):
        effective_metadata = dict(write_options or self._current_thread_write_metadata())
        if self._should_use_network_write_worker(effective_metadata):
            return self._run_isolated_network_write(
                operation,
                source=source,
                metadata=effective_metadata,
            )
        with self.remcard_transaction(source=source, write_options=write_options) as cursor:
            return operation(cursor)

    def run_read_operation(
        self,
        operation: Callable[[sqlite3.Cursor], Any],
        source: str = "read_operation",
    ):
        """Run related SELECT statements on one read-only SQLite snapshot."""
        started = time.perf_counter()
        status = "error"
        try:
            if self._in_current_thread_remcard_transaction():
                with self._central_io_lock_scope("remcard_read_operation_write_conn", source=source):
                    conn = self._get_central_write_connection_for_read(source)
                    with self.write_controller.connection_guard(conn):
                        cursor = conn.cursor()
                        try:
                            result = operation(cursor)
                        finally:
                            cursor.close()
            else:
                with self.central_read_snapshot_scope(source):
                    conn = self._scoped_central_read_connection()
                    if conn is None:
                        raise DatabaseClosedError(f"Read-only connection is unavailable for {source}")
                    cursor = conn.cursor()
                    try:
                        result = operation(cursor)
                    finally:
                        cursor.close()
            status = "ok"
            return result
        finally:
            record_metric(
                "read_duration_ms",
                round((time.perf_counter() - started) * 1000.0, 3),
                operation="read_operation",
                source="central_snapshot",
                operation_source=str(source or "read_operation"),
                status=status,
            )

    def execute_remcard(self, query, params=(), source: str = "execute_remcard"):
        logger.debug("SQL RemCard Exec: %s | Params: %s", query, params)
        write_options = self._write_options_with_deadline(self._current_thread_write_metadata())
        try:
            with self._mark_write_activity():
                with self._central_io_lock_scope(source, source=source, deadline=write_options.get("write_deadline_monotonic")):
                    self._ensure_connection_after_quarantine(deadline=write_options.get("write_deadline_monotonic"))
                    if self._closed or self._remcard_conn is None:
                        raise DatabaseClosedError(f"RemCard database connection is closed for {source}")
                    conn = self._remcard_conn
                    cursor = self.write_controller.execute(conn, query, params, source=source, **({"write_options": write_options} if write_options else {}))
                    if conn and not self._closed and not self._in_current_thread_remcard_transaction():
                        self._request_periodic_backup(source=source)
                        self._after_write_committed()
            return cursor
        except (sqlite3.OperationalError, sqlite3.ProgrammingError, sqlite3.DatabaseError, OSError) as exc:
            if isinstance(exc, (QueuedWriteDeadlineExceeded, SQLiteTransactionCleanupError, SQLiteBeginBusyError)) or write_options.get("write_budget_ms") is not None:
                # Never hide a bounded failure behind an unbounded reconnect or
                # replay; LocalWriteQueue retries retain the original deadline.
                raise
            if is_database_unavailable_error(exc):
                raise notify_database_unavailable(exc, context=f"remcard_write:{source}", logger=logger, database_path=getattr(self, "db_path", ""), runtime_mode=getattr(getattr(self, "runtime_context", None), "mode", "")) from exc
            if is_corruption_write_error(exc):
                logger.critical("Central SQLite DB corruption detected during write (source=%s): %s", source, exc)
            if is_retryable_write_error(exc):
                try:
                    self._reconnect()
                    with self._mark_write_activity():
                        with self._central_io_lock:
                            cursor = self.write_controller.execute(self._remcard_conn, query, params, source=f"{source}:reconnect")
                            if self._remcard_conn and not self._in_current_thread_remcard_transaction():
                                self._request_periodic_backup(source=f"{source}:reconnect")
                                self._after_write_committed()
                    return cursor
                except Exception:
                    pass
            op_id = None
            if DEFERRED_WRITE_FALLBACK_ENABLED:
                op_id = self._enqueue_outbox_fallback([(query, tuple(params or ()))], source=source, exc=exc)
            if op_id:
                return DeferredWriteCursor(op_id=op_id)
            raise

    def fetch_all_remcard(self, query, params=(), *, cancel_check=None):
        logger.debug("SQL RemCard FetchAll: %s | Params: %s", query, params)
        started = time.perf_counter()
        source = "central"
        status = "error"
        fallback_used = False
        try:
            if self._in_current_thread_remcard_transaction():
                rows = self._fetch_all_central(query, params, use_write_connection=True, cancel_check=cancel_check)
                status = "ok"
                return rows
            if self._should_read_from_local():
                try:
                    if cancel_check is not None:
                        cancel_state: dict[str, Any] = {"cancelled": False, "exception": None}
                        if self._read_cancel_requested(cancel_check, cancel_state):
                            raise self._cancelled_read_exception(cancel_state)
                    rows = self._local_replica.fetch_all(query, params)
                    if cancel_check is not None:
                        cancel_state = {"cancelled": False, "exception": None}
                        if self._read_cancel_requested(cancel_check, cancel_state):
                            raise self._cancelled_read_exception(cancel_state)
                    source = "local_replica"
                    status = "ok"
                    return rows
                except Exception as exc:
                    exc_name = exc.__class__.__name__.lower()
                    if cancel_check is not None and ("cancel" in exc_name or "cancelled" in str(exc).lower()):
                        raise
                    fallback_used = True
                    logger.debug("Local replica fetch_all failed, fallback to central: %s", exc)
            rows = self._fetch_all_central(query, params, cancel_check=cancel_check)
            status = "ok"
            return rows
        except Exception as exc:
            exc_name = exc.__class__.__name__.lower()
            if cancel_check is not None and ("cancel" in exc_name or "cancelled" in str(exc).lower()):
                status = "cancelled"
            raise
        finally:
            record_metric(
                "read_duration_ms",
                round((time.perf_counter() - started) * 1000.0, 3),
                operation="fetch_all",
                source=source,
                status=status,
                fallback_used=fallback_used,
            )

    def fetch_one_remcard(self, query, params=()):
        logger.debug("SQL RemCard FetchOne: %s | Params: %s", query, params)
        started = time.perf_counter()
        source = "central"
        status = "error"
        fallback_used = False
        try:
            if self._in_current_thread_remcard_transaction():
                row = self._fetch_one_central(query, params, use_write_connection=True)
                status = "ok"
                return row
            if self._should_read_from_local():
                try:
                    row = self._local_replica.fetch_one(query, params)
                    source = "local_replica"
                    status = "ok"
                    return row
                except Exception as exc:
                    fallback_used = True
                    logger.debug("Local replica fetch_one failed, fallback to central: %s", exc)
            row = self._fetch_one_central(query, params)
            status = "ok"
            return row
        finally:
            record_metric(
                "read_duration_ms",
                round((time.perf_counter() - started) * 1000.0, 3),
                operation="fetch_one",
                source=source,
                status=status,
                fallback_used=fallback_used,
            )

    def get_data_version(self) -> int:
        return self.get_latest_change_id()

    def get_latest_change_id(
        self, admission_id: Optional[int] = None, include_global: bool = True, *, require_central: bool = False,
    ) -> int:
        scoped_cursor = getattr(self._thread_state, "snapshot_read_cursor", None)
        if scoped_cursor is not None:
            if require_central and self.current_snapshot_read_source() == "local_replica":
                raise sqlite3.OperationalError("Replica snapshot cannot confirm the central change cursor")
            current = max(0, int(scoped_cursor or 0))
            record_metric(
                "latest_change_id",
                current,
                admission_id=admission_id,
                include_global=include_global,
                source=f"{self.current_snapshot_read_source() or 'central'}_snapshot",
            )
            return current

        query = "SELECT COALESCE(MAX(id), 0) FROM change_log"
        params = []
        if admission_id is not None:
            if include_global:
                # Вариант с OR по двум индексам заметно медленнее на больших change_log.
                # Считаем два MAX по покрывающим индексам и берем большее значение.
                placeholders = ",".join("?" for _ in GLOBAL_CHANGELOG_ENTITIES)
                query = f"""
                    WITH
                        by_admission AS (
                            SELECT COALESCE(MAX(id), 0) AS max_id
                            FROM change_log
                            WHERE admission_id = ?
                        ),
                        by_global AS (
                            SELECT COALESCE(MAX(id), 0) AS max_id
                            FROM change_log
                            WHERE entity_name IN ({placeholders})
                        )
                    SELECT
                        CASE
                            WHEN by_admission.max_id > by_global.max_id THEN by_admission.max_id
                            ELSE by_global.max_id
                        END
                    FROM by_admission, by_global
                """
                params = [admission_id, *GLOBAL_CHANGELOG_ENTITIES]
            else:
                query += " WHERE admission_id = ?"
                params = [admission_id]
        params_tuple = tuple(params)
        row = None
        used_central = False

        try:
            row = self._fetch_one_central_with_retry(query, params_tuple)
            self._observe_monitor_read()
            used_central = True
        except sqlite3.OperationalError as exc:
            if not self._is_retryable_read_error(exc):
                raise
            self._observe_monitor_read(exc)
            if require_central:
                raise
            self._log_locked_read_throttled("get_latest_change_id: central DB locked, using cached cursor", exc)
            if self._local_replica:
                try:
                    row = self._local_replica.fetch_one(query, params_tuple)
                except Exception as local_exc:
                    logger.debug("Local fallback get_latest_change_id failed after central lock: %s", local_exc)

        current = int(row[0]) if row and row[0] is not None else 0
        if current < self._last_seen_change_cursor:
            current = self._last_seen_change_cursor
        if self._local_replica and current > self._last_seen_change_cursor:
            self._last_seen_change_cursor = current
            self._mark_local_replica_required_cursor(current)
            if used_central:
                self._prefer_central_reads_until = time.time() + LOCAL_READ_AFTER_WRITE_GRACE_SEC
            if (time.time() - self._local_replica.last_sync_ok_ts) >= self._local_sync_interval_sec:
                self._local_replica.trigger_fast_sync()
        record_metric(
            "latest_change_id",
            current,
            admission_id=admission_id,
            include_global=include_global,
            source="central" if used_central else "fallback",
        )
        return current

    def get_orders_change_window(
        self, last_change_id: int, *, admission_id: int, required_version: int, max_events: int = 512,
    ) -> dict[str, Any]:
        """Read a bounded, gap-checked log window in one SQLite statement.

        Count global IDs, but return only this admission and unscoped events.
        Missing IDs (including prefix pruning) fail closed. No local fallback
        or long read transaction may turn incomplete history into a no-op.
        """
        base = max(0, int(last_change_id))
        limit = min(4096, max(1, int(max_events)))
        query = """
            WITH bounds AS (
                SELECT (SELECT COALESCE(MIN(id), 0) FROM change_log) AS retained_min,
                       (SELECT COALESCE(MAX(id), 0) FROM change_log) AS source_max,
                       MAX(?, (SELECT COALESCE(MAX(id), 0) FROM change_log WHERE admission_id = ?)) AS watermark
            ), window_ids AS (
                SELECT id FROM change_log
                WHERE id > ? AND id <= (SELECT watermark FROM bounds)
                ORDER BY id LIMIT ?
            ), proof AS (
                SELECT retained_min, source_max, watermark,
                       (SELECT COUNT(*) FROM window_ids) AS event_count FROM bounds
            )
            SELECT NULL AS id, NULL AS entity_name, NULL AS entity_id,
                   NULL AS admission_id, NULL AS action, NULL AS changed_at,
                   NULL AS changed_by, NULL AS version,
                   retained_min, source_max, watermark, event_count
            FROM proof
            UNION ALL
            SELECT c.id, c.entity_name, c.entity_id, c.admission_id, c.action,
                   c.changed_at, c.changed_by, c.version,
                   p.retained_min, p.source_max, p.watermark, p.event_count
            FROM proof p CROSS JOIN change_log c
            WHERE p.event_count <= ? AND c.id > ? AND c.id <= p.watermark
              AND (c.admission_id = ? OR c.admission_id IS NULL)
            ORDER BY id
        """
        result = self._fetch_all_central(
            query, (int(required_version), int(admission_id), base, limit + 1, limit, base, int(admission_id)),
        )
        proof = dict(result[0])
        watermark, count = int(proof["watermark"]), int(proof["event_count"])
        complete = (
            base > 0 and watermark >= max(base, int(required_version))
            and int(proof["source_max"]) >= watermark
            and int(proof["retained_min"]) <= base + 1
            and count <= limit and count == watermark - base
        )
        return {
            "complete": complete, "base_version": base, "admission_id": int(admission_id),
            "watermark": watermark, "retained_min": int(proof["retained_min"]),
            "source_max": int(proof["source_max"]),
            "event_count": count,
            "rows": [dict(row) for row in result[1:]],
        }

    def fetch_changes_since(self, last_change_id: int, admission_id: Optional[int] = None, include_global: bool = True):
        query = "SELECT * FROM change_log WHERE id > ?"
        params = [last_change_id]
        if admission_id is not None:
            if include_global:
                placeholders = ",".join("?" for _ in GLOBAL_CHANGELOG_ENTITIES)
                query += f" AND (admission_id = ? OR entity_name IN ({placeholders}))"
                params.extend([admission_id, *GLOBAL_CHANGELOG_ENTITIES])
            else:
                query += " AND admission_id = ?"
                params.append(admission_id)
        query += " ORDER BY id ASC"
        params_tuple = tuple(params)
        try:
            rows = self._fetch_all_central_with_retry(query, params_tuple)
            self._observe_monitor_read()
            return rows
        except sqlite3.OperationalError as exc:
            if not self._is_retryable_read_error(exc):
                raise
            self._observe_monitor_read(exc)
            self._log_locked_read_throttled("fetch_changes_since: central DB locked, trying local replica", exc)
            if self._local_replica:
                try:
                    cursor_row = self._local_replica.fetch_one("SELECT COALESCE(MAX(id), 0) FROM change_log")
                    local_cursor = int(cursor_row[0]) if cursor_row and cursor_row[0] is not None else 0
                    replica_age_sec = max(0.0, time.time() - float(self._local_replica.last_sync_ok_ts or 0.0))
                    if local_cursor <= int(last_change_id):
                        logger.warning(
                            "fetch_changes_since: local replica is stale after central lock (last_change_id=%s local_cursor=%s replica_age=%.1fs error=%s)",
                            last_change_id,
                            local_cursor,
                            replica_age_sec,
                            self._local_replica.last_sync_error,
                        )
                        raise sqlite3.OperationalError("local change_log replica is stale")
                    rows = self._local_replica.fetch_all(query, params_tuple)
                    logger.warning(
                        "fetch_changes_since: served change_log from local replica after central lock (last_change_id=%s local_cursor=%s rows=%s replica_age=%.1fs)",
                        last_change_id,
                        local_cursor,
                        len(rows),
                        replica_age_sec,
                    )
                    return rows
                except Exception as local_exc:
                    logger.debug("Local fallback fetch_changes_since failed after central lock: %s", local_exc)
            raise sqlite3.OperationalError("fetch_changes_since unavailable after central lock and local fallback") from exc

    def get_changed_entities_since(
        self,
        last_change_id: int,
        admission_id: Optional[int] = None,
        include_global: bool = True,
    ) -> set[str]:
        query = "SELECT DISTINCT entity_name FROM change_log WHERE id > ?"
        params = [last_change_id]
        if admission_id is not None:
            if include_global:
                placeholders = ",".join("?" for _ in GLOBAL_CHANGELOG_ENTITIES)
                query += f" AND (admission_id = ? OR entity_name IN ({placeholders}))"
                params.extend([admission_id, *GLOBAL_CHANGELOG_ENTITIES])
            else:
                query += " AND admission_id = ?"
                params.append(admission_id)

        params_tuple = tuple(params)
        rows = []
        try:
            rows = self._fetch_all_central_with_retry(query, params_tuple)
        except sqlite3.OperationalError as exc:
            if not self._is_retryable_read_error(exc):
                raise
            self._log_locked_read_throttled("get_changed_entities_since: central DB locked, trying local replica", exc)
            if self._local_replica:
                try:
                    rows = self._local_replica.fetch_all(query, params_tuple)
                except Exception as local_exc:
                    logger.debug("Local fallback get_changed_entities_since failed after central lock: %s", local_exc)
        return {
            str(row[0])
            for row in rows
            if row and row[0] is not None
        }

    def checkpoint_wal(self):
        logger.info("WAL checkpoint skipped because WAL mode is disabled")

    def _stop_shutdown_thread(
        self,
        thread_attr: str,
        stop_event_attr: str,
        label: str,
        *,
        timeout_sec: float,
    ) -> bool:
        stop_event = getattr(self, stop_event_attr, None)
        if stop_event is not None:
            stop_event.set()
        thread = getattr(self, thread_attr, None)
        if thread is None:
            return True
        try:
            if thread.is_alive():
                if thread is threading.current_thread():
                    logger.warning("%s cannot join its own worker thread", label)
                    return False
                thread.join(timeout=max(0.0, float(timeout_sec)))
            if thread.is_alive():
                logger.warning("%s did not stop before database shutdown timeout", label)
                return False
        except Exception as exc:
            logger.warning("Failed while waiting for %s: %s", label, exc)
            return False
        setattr(self, thread_attr, None)
        return True

    def _stop_network_write_worker(self, timeout_sec: float = 0.5) -> bool:
        worker = self._network_write_worker
        if worker is None:
            return True
        mutex = getattr(worker, "_mutex", None)
        acquired = False
        if mutex is not None:
            try:
                acquired = mutex.acquire(timeout=max(0.0, float(timeout_sec)))
            except Exception as exc:
                logger.warning("Failed to inspect network write worker ownership: %s", exc)
                return False
            if not acquired:
                # NetworkWriteWorkerClient.close() force-terminates when its
                # request mutex is busy.  An accepted write may be in COMMIT or
                # confirmation, so retain the worker and retry instead.
                logger.warning("Network write worker is still handling an accepted operation")
                return False
            mutex.release()
        try:
            result = worker.close(timeout_sec=max(0.0, float(timeout_sec)))
            process = getattr(worker, "_process", None)
            if result is False or (process is not None and process.is_alive()):
                logger.warning("Network write worker did not stop before shutdown timeout")
                return False
        except Exception as exc:
            logger.warning("Failed to stop network write worker: %s", exc)
            return False
        self._network_write_worker = None
        return True

    def _daily_backup_idle_probe(self) -> tuple[bool, str]:
        if user_idle_seconds() < 600.0:
            return False, "foreground_activity:recent:user_input"
        reason, _fields = self._maintenance_defer_reason(
            "daily_central_backup",
            source="daily_central_backup",
            idle_window_sec=HEAVY_MAINTENANCE_FOREGROUND_IDLE_SEC,
            startup_grace=True,
            check_writes=True,
            cooldown_source="daily_central_backup",
        )
        return reason is None, str(reason or "idle")

    def _start_daily_backup_scheduler(self) -> bool:
        role = normalize_backup_role(getattr(self, "_runtime_role", ""))
        runtime_context = getattr(self, "runtime_context", None)
        is_network = bool(
            getattr(runtime_context, "is_network", False)
            and str(getattr(runtime_context, "mode", "") or "") == "network"
        )
        if not daily_backup_enabled_from_environment():
            self._daily_backup_probe_state = {
                "enabled": False,
                "running": False,
                "status": "disabled_by_environment",
                "role": role,
            }
            logger.info("Daily central backup scheduler is explicitly disabled by environment")
            return False
        if not is_network or role not in {"doctor", "nurse"}:
            self._daily_backup_probe_state = {
                "enabled": False,
                "running": False,
                "status": "disabled_runtime_scope",
                "role": role,
                "runtime_mode": str(getattr(runtime_context, "mode", "") or ""),
            }
            return False
        scheduler = DailyBackupScheduler(
            database_path=self.db_path,
            backup_dir=self.medical_backups_valid_dir,
            health_dir=self.medical_backup_health_dir,
            invalid_dir=self.medical_invalid_backups_dir,
            database_lock_path=self.medical_db_lock_path,
            role=role,
            idle_probe=self._daily_backup_idle_probe,
            target_hour=int(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_HOUR", "3")),
            window_hours=float(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_WINDOW_HOURS", "4")),
            startup_delay_sec=float(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_START_DELAY_SEC", "20")),
            check_interval_sec=float(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_CHECK_SEC", "60")),
            deferred_retry_sec=float(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_DEFER_SEC", "300")),
            failure_retry_sec=float(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_FAILURE_RETRY_SEC", "1800")),
            worker_timeout_sec=float(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_TIMEOUT_SEC", "15")),
            retention_days=int(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_RETENTION_DAYS", "35")),
            max_count=int(os.environ.get("REMCARD_DAILY_CENTRAL_BACKUP_MAX_COUNT", "35")),
        )
        self._daily_backup_scheduler = scheduler
        started = scheduler.start()
        self._daily_backup_probe_state = scheduler.get_probe()
        return started

    def _stop_daily_backup_scheduler(self, timeout_sec: float = 2.0) -> bool:
        scheduler = getattr(self, "_daily_backup_scheduler", None)
        if scheduler is None:
            return True
        stopped = scheduler.stop(timeout_sec=timeout_sec)
        self._daily_backup_probe_state = scheduler.get_probe()
        if stopped:
            self._daily_backup_scheduler = None
        return stopped

    def get_daily_backup_probe(self) -> dict[str, Any]:
        scheduler = getattr(self, "_daily_backup_scheduler", None)
        if scheduler is not None:
            return scheduler.get_probe()
        return dict(getattr(self, "_daily_backup_probe_state", {}) or {})

    def _shutdown_resources_stopped(self) -> bool:
        for thread_attr in ("_startup_quickcheck_thread", "_integrity_thread", "_outbox_thread"):
            thread = getattr(self, thread_attr, None)
            # A finished-but-retained reference still needs one cleanup pass
            # so the successful result reflects normalized ownership.
            if thread is not None:
                return False
        return bool(
            getattr(self, "_daily_backup_scheduler", None) is None
            and getattr(self, "_local_replica", None) is None
            and getattr(self, "_outbox", None) is None
            and getattr(self, "_network_write_worker", None) is None
            and not getattr(self, "_central_read_conns", {})
            and getattr(self, "_remcard_conn", None) is None
            and getattr(self, "_journal_conn", None) is None
        )

    def close(self, timeout_sec: Optional[float] = None) -> bool:
        started = time.perf_counter()
        with self._close_state_lock:
            if self._closing:
                logger.warning("Database close skipped because close is already in progress")
                return False
            if self._closed and self._shutdown_resources_stopped():
                logger.info("Database close skipped because every resource is already closed")
                return True
            self._closing = True
            self._closed = True

        io_lock_acquired = False
        ok = False
        io_timeout_sec = SHUTDOWN_CENTRAL_IO_LOCK_TIMEOUT_SEC if timeout_sec is None else max(0.1, float(timeout_sec))
        worker_timeout_sec = min(2.0, io_timeout_sec)
        logger.info("Database shutdown started")
        try:
            self._cancel_periodic_backup()
            background_ok = self._stop_daily_backup_scheduler(worker_timeout_sec)
            background_ok = bool(self._stop_shutdown_thread(
                "_startup_quickcheck_thread",
                "_startup_quickcheck_stop_evt",
                "Startup quick_check thread",
                timeout_sec=worker_timeout_sec,
            ) and background_ok)
            background_ok = bool(
                self._stop_shutdown_thread(
                    "_integrity_thread",
                    "_integrity_stop_evt",
                    "Integrity monitor thread",
                    timeout_sec=worker_timeout_sec,
                )
                and background_ok
            )
            background_ok = bool(self._stop_outbox_replay(worker_timeout_sec) and background_ok)
            background_ok = bool(self._stop_local_replica_sync(worker_timeout_sec) and background_ok)
            background_ok = bool(self._stop_network_write_worker(worker_timeout_sec) and background_ok)
            if not background_ok:
                logger.warning("Database shutdown retained unfinished background resources for retry")
                return False

            logger.info("Database shutdown acquiring central IO lock timeout_sec=%.1f", io_timeout_sec)
            io_lock_acquired = self._central_io_lock.acquire(timeout=io_timeout_sec)
            if not io_lock_acquired:
                logger.warning(
                    "Database shutdown skipped SQLite connection close: central IO lock was busy for %.1fs",
                    io_timeout_sec,
                )
                return False

            logger.info("Database shutdown central IO lock acquired")
            poisoned = getattr(self, "_quarantined_write_conn", None)
            if poisoned is not None:
                if not self._quarantined_write_closed and not self.write_controller.close_quarantined_connection(poisoned):
                    return False
                self._remcard_conn = self._journal_conn = None
                self._quarantined_write_conn = None
            if not self._close_central_read_connection():
                logger.warning("Database shutdown retained central read connections for retry")
                return False
            if self._remcard_conn:
                conn = self._remcard_conn
                if conn is not None:
                    with self.write_controller.connection_guard(conn):
                        logger.info("Database shutdown backup step started")
                        self._create_shutdown_backup()
                        logger.info("Database shutdown closing SQLite connection")
                        connection_diagnostics.close_connection(conn)
                    self._remcard_conn = None
                    self._journal_conn = None
            else:
                self._journal_conn = None
            ok = True
            return True
        finally:
            if io_lock_acquired:
                self._central_io_lock.release()
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            record_metric("database_shutdown_duration_ms", round(elapsed_ms, 3), result="ok" if ok else "incomplete")
            logger.info("Database shutdown finished result=%s elapsed_ms=%.1f", "ok" if ok else "incomplete", elapsed_ms)
            with self._close_state_lock:
                self._closing = False
