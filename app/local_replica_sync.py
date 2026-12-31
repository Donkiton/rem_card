from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Optional

from rem_card.app.local_metrics import record_metric
from rem_card.app.local_replica_worker import (
    DEFAULT_REPLICA_SYNC_TIMEOUT_SEC,
    MAX_REPLICA_SYNC_TIMEOUT_SEC,
    LocalReplicaCleanupPending,
    LocalReplicaRotationBusy,
    LocalReplicaSnapshotBusy,
    LocalReplicaSourceBusy,
    LocalReplicaWriterBusy,
    LocalReplicaWorkerCancelled,
    LocalReplicaWorkerClient,
    _read_database_state,
)
from rem_card.app.sqlite_shared import configure_connection
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.app.write_operation_diagnostics import write_error_fields
from rem_card.services.local_replica_health import (
    LocalReplicaRoleHealth,
    report_background_sync_failure,
    request_replica_crash_delivery,
)


class _LocalReplicaStopping(RuntimeError):
    pass


def _replica_failure_fields(exc: Exception) -> dict[str, Any]:
    fields = write_error_fields(exc)
    fields.setdefault("sqlite_errorcode", None)
    fields.setdefault("sqlite_errorname", "")
    worker_exitcode = getattr(exc, "worker_exitcode", None)
    if type(worker_exitcode) is int:
        fields["worker_exitcode"] = worker_exitcode
    return fields


def build_local_replica_path(
    *,
    cache_dir: str,
    central_db_path: str,
    client_id: str,
    role: str | None,
) -> str:
    normalized_path = os.path.normcase(
        os.path.abspath(os.path.normpath(str(central_db_path or "")))
    )
    database_key = hashlib.sha256(
        normalized_path.encode("utf-8", errors="surrogatepass")
    ).hexdigest()[:16]
    safe_client_id = re.sub(
        r"[^a-zA-Z0-9_-]+",
        "_",
        str(client_id or "unknown-client"),
    ).strip("_") or "unknown-client"
    safe_role = re.sub(
        r"[^a-zA-Z0-9_-]+",
        "_",
        str(role or "default").lower(),
    ).strip("_") or "default"
    return os.path.join(
        os.path.abspath(cache_dir),
        "replicas",
        safe_client_id,
        f"rao_journal_local_replica_{safe_role}_{database_key}.db",
    )


class LocalReplicaSync:
    """Неблокирующая локальная read-only реплика сетевой SQLite."""

    FAILURE_BACKOFF_SEC = (60.0, 60.0, 60.0, 300.0)
    SNAPSHOT_BLOCKED_WARNING_SEC = 60.0
    SNAPSHOT_BLOCKED_REPEAT_SEC = 300.0

    def __init__(
        self,
        *,
        central_db_path: str,
        local_db_path: str,
        rotation_lock_path: str | None = None,
        logger: Optional[logging.Logger] = None,
        sync_interval_sec: float = 2.0,
        sync_timeout_sec: float = DEFAULT_REPLICA_SYNC_TIMEOUT_SEC,
        worker_client: LocalReplicaWorkerClient | None = None,
        local_writer_pending: Callable[[], bool] | None = None,
        role_entry_health: LocalReplicaRoleHealth | None = None,
    ):
        self.central_db_path = os.path.abspath(central_db_path)
        self.local_db_path = os.path.abspath(local_db_path)
        self.rotation_lock_path = (
            os.path.abspath(rotation_lock_path)
            if rotation_lock_path
            else ""
        )
        self.sync_interval_sec = max(1.0, float(sync_interval_sec))
        self.sync_timeout_sec = max(
            0.2,
            min(MAX_REPLICA_SYNC_TIMEOUT_SEC, float(sync_timeout_sec)),
        )
        self.logger = logger or logging.getLogger(__name__)

        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._fast_sync_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._local_conn: Optional[sqlite3.Connection] = None
        self._snapshot_blocked_since = None
        self._snapshot_blocked_reported_at = None
        self._snapshot_blocked_reason = ""
        self._snapshot_blocked_owner = ("", None)
        self._snapshot_blocked_attempts = 0
        self._worker_client = worker_client or LocalReplicaWorkerClient(
            central_db_path=self.central_db_path,
            local_db_path=self.local_db_path,
            rotation_lock_path=self.rotation_lock_path,
            timeout_sec=self.sync_timeout_sec,
        )
        self._local_writer_pending = local_writer_pending
        if local_writer_pending is not None:
            self._worker_client.local_writer_pending = local_writer_pending
        self._role_entry_health = role_entry_health
        self._role_entry_attempt_pending = role_entry_health is not None

        self.last_sync_ok_ts: float = 0.0
        self.last_sync_error: Optional[str] = None
        self.last_sync_error_class: str = ""
        self.consecutive_failures: int = 0
        self._failure_started: float | None = None
        self.last_state: dict[str, Any] = {}
        self._failure_callback: Callable[[dict[str, Any]], None] | None = None
        self._next_retry_not_before: float = 0.0
        self._current_backoff_sec: float = 0.0
        self._last_attempt_finished = 0.0
        self._last_attempt_duration = 0.0
        # Stable per-workstation phase prevents readers from repeatedly
        # competing for the same shared snapshot lease at the same instant.
        phase_key = f"{socket.gethostname()}:{self.local_db_path}"
        phase = int(hashlib.sha256(phase_key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
        self._poll_phase_sec = phase * min(0.25, self.sync_interval_sec * 0.1)
        self._writer_cooldown_sec = 3.0 + phase * 2.0
        self._writer_resume_at = 0.0

    def start(self) -> None:
        os.makedirs(os.path.dirname(self.local_db_path), exist_ok=True)
        try:
            self._ensure_local_conn()
        except Exception as exc:
            self.logger.warning(
                "Existing local replica is unavailable and will be replaced: %s",
                exc,
            )
            self._close_local_conn()
        self._start_worker()
        self.trigger_fast_sync()

    def install_startup_snapshot(self, temp_path: str) -> None:
        """Publish a validated startup snapshot before this replica starts.

        A first normal worker sync still confirms the source state and records
        freshness.  This hook only makes the already validated local snapshot
        readable without treating it as a completed replica synchronization.
        """
        snapshot_path = os.path.abspath(str(temp_path or ""))
        if not snapshot_path or not os.path.isfile(snapshot_path):
            raise FileNotFoundError(
                f"Startup local replica snapshot is missing: {snapshot_path}"
            )
        if not self._sync_lock.acquire(blocking=False):
            raise RuntimeError("Local replica synchronization is already running")
        try:
            with self._lock:
                if self._stop_evt.is_set():
                    raise RuntimeError("Local replica has been stopped")
                if self._thread is not None:
                    raise RuntimeError(
                        "Startup local replica snapshot must be installed before start()"
                    )
            # The old generation must be opened before promotion so the normal
            # swap path retains a rollback copy on Windows/AV reopen failures.
            try:
                self._ensure_local_conn()
            except Exception:
                self._close_local_conn()
            if self._local_conn is not None:
                with self._lock:
                    existing_state = self._read_local_state()
                    probe = self._open_validated_local(snapshot_path)
                    try:
                        seed_state = _read_database_state(probe)
                    finally:
                        probe.close()
                    if (existing_state.get("db_cycle") == seed_state.get("db_cycle")
                            and existing_state.get("schema_revision") == seed_state.get("schema_revision")
                            and existing_state.get("change_cursor") is not None
                            and seed_state.get("change_cursor") is not None
                            and existing_state["change_cursor"] >= seed_state["change_cursor"]):
                        return
            self._swap_local_replica(snapshot_path)
        finally:
            self._sync_lock.release()

    def stop(self, *, timeout_sec: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        # Publication and cancellation share one linearization point. If a
        # local promotion is already committing, it completes before stop is
        # accepted; a timed-out caller retains the owner and can retry.
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            self._stop_evt.set()
            self._failure_callback = None
        finally:
            self._lock.release()
        self._fast_sync_evt.set()
        worker_stopped = self._close_worker_client(
            timeout_sec=min(0.5, max(0.0, deadline - time.monotonic()))
        )
        thread = self._thread
        if thread and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        thread_stopped = thread is None or not thread.is_alive()
        if thread_stopped and not worker_stopped:
            worker_stopped = self._close_worker_client(
                timeout_sec=max(0.0, deadline - time.monotonic())
            )
        if not (thread_stopped and worker_stopped):
            return False
        # A manually-triggered sync_once() may not be represented by _thread.
        # Preserve its connection and lifecycle references until that attempt
        # releases the same synchronization lock.
        if not self._sync_lock.acquire(blocking=False):
            return False
        try:
            if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return False
            try:
                self._thread = None
                self._close_local_conn_locked()
                self._reset_snapshot_blocked(outcome="stopped")
            finally:
                self._lock.release()
        finally:
            self._sync_lock.release()
        return True

    def _close_worker_client(self, *, timeout_sec: float) -> bool:
        try:
            result = self._worker_client.close(timeout_sec=timeout_sec)
        except TypeError:
            # Test doubles and older injected clients may not yet expose the
            # bounded-close argument.  Their close remains synchronous.
            result = self._worker_client.close()
        return result is not False

    def trigger_fast_sync(self) -> None:
        self._fast_sync_evt.set()

    def set_failure_callback(
        self,
        callback: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        with self._lock:
            self._failure_callback = callback

    def is_ready(self, *, max_stale_sec: float) -> bool:
        with self._lock:
            if self._local_conn is None or self.last_sync_ok_ts <= 0:
                return False
            age_sec = max(0.0, time.time() - self.last_sync_ok_ts)
            return age_sec <= max(1.0, float(max_stale_sec))

    def health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            age_sec = (
                max(0.0, time.time() - self.last_sync_ok_ts)
                if self.last_sync_ok_ts > 0
                else None
            )
            snapshot = {
                "enabled": True,
                "ready": self._local_conn is not None and self.last_sync_ok_ts > 0,
                "degraded": bool(self.last_sync_error),
                "last_sync_ok_ts": float(self.last_sync_ok_ts),
                "last_sync_age_sec": age_sec,
                "last_sync_error": str(self.last_sync_error or ""),
                "last_sync_error_class": str(self.last_sync_error_class or ""),
                "consecutive_failures": int(self.consecutive_failures),
                "retry_backoff_sec": float(self._current_backoff_sec),
                "retry_after_sec": max(
                    0.0,
                    self._next_retry_not_before - time.monotonic(),
                ),
                "state": dict(self.last_state),
                "local_db_path": self.local_db_path,
            }
        if self._role_entry_health is not None:
            snapshot["persistent_health"] = self._role_entry_health.snapshot()
        return snapshot

    def fetch_all(self, query: str, params=()):
        with self._lock:
            if not self._local_conn:
                raise RuntimeError("Local replica connection is not initialized")
            cursor = self._local_conn.execute(query, params)
            try:
                return cursor.fetchall()
            finally:
                cursor.close()

    def fetch_one(self, query: str, params=()):
        with self._lock:
            if not self._local_conn:
                raise RuntimeError("Local replica connection is not initialized")
            cursor = self._local_conn.execute(query, params)
            try:
                return cursor.fetchone()
            finally:
                cursor.close()

    @contextmanager
    def read_snapshot_scope(self):
        """Keep one immutable replica generation selected for related reads.

        Replica replacement closes the current readonly connection before the
        atomic file swap.  Holding the same lock across a snapshot build keeps
        every SELECT on one generation instead of allowing a mid-build swap.
        ``RLock`` keeps the existing ``fetch_*`` helpers usable inside the
        scope without exposing the sqlite connection to callers.
        """
        with self._lock:
            if not self._local_conn:
                raise RuntimeError("Local replica connection is not initialized")
            yield self

    def sync_once(self) -> bool:
        if self._stop_evt.is_set():
            return False
        if not self._sync_lock.acquire(blocking=False):
            return False
        with self._lock:
            is_role_entry_attempt = self._role_entry_attempt_pending
            self._role_entry_attempt_pending = False
        started = time.perf_counter()
        temp_path = self._build_temp_path()
        try:
            if self._local_writer_pending and self._local_writer_pending():
                raise LocalReplicaWriterBusy()
            local_state = self._read_local_state()
            worker_started = time.perf_counter()
            response = self._worker_client.sync(
                local_state=local_state,
                temp_db_path=temp_path,
                timeout_sec=self.sync_timeout_sec,
            )
            worker_finished = time.perf_counter()
            status = str(response.get("status") or "")
            state = dict(response.get("state") or {})
            with self._lock:
                if self._stop_evt.is_set():
                    raise _LocalReplicaStopping()
                if status == "snapshot_ready":
                    self._swap_local_replica(str(response.get("temp_db_path") or temp_path))
                elif status != "unchanged":
                    raise RuntimeError(f"Unexpected local replica worker status: {status}")
                if self._local_conn is None:
                    raise RuntimeError(
                        "Local replica worker confirmed state without a valid local copy"
                    )
                from rem_card.app.replica_provenance import remember_source
                try:
                    remember_source(self.local_db_path, dict(response.get("source_identity") or {}),
                                    source_stamp=response.get("source_stamp"), state=state)
                except OSError:
                    self.logger.warning("Replica source receipt could not be saved; next sync will use a full snapshot")
                recovered_after = int(self.consecutive_failures)
                failure_started, self._failure_started = self._failure_started, None
                self.last_sync_ok_ts = time.time()
                self.last_sync_error = None
                self.last_sync_error_class = ""
                self.consecutive_failures = 0
                self._current_backoff_sec = 0.0
                self._next_retry_not_before = 0.0
                self.last_state = state
            published = time.perf_counter()
            self._record_health_after_success(status, recovered_after)
            record_metric(
                "local_replica_sync_duration_ms",
                round((time.perf_counter() - started) * 1000.0, 3),
                result=status,
                prepare_ms=round((worker_started - started) * 1000, 3),
                worker_ms=round((worker_finished - worker_started) * 1000, 3),
                publish_ms=round((published - worker_finished) * 1000, 3),
                change_cursor=state.get("change_cursor"),
                db_cycle=str(state.get("db_cycle") or ""),
                sync_mode=str(response.get("sync_mode") or ""),
                full_reason=str(response.get("full_reason") or ""),
                delta_metrics=dict(response.get("delta_metrics") or {}), sync_id=response.get("sync_id"),
            )
            if recovered_after:
                record_metric(
                    "local_replica_sync_recovered",
                    1,
                    failures=recovered_after,
                    recovery_ms=round((published - failure_started) * 1000, 3)
                    if failure_started is not None else None,
                    result=status,
                )
                self.logger.info(
                    "Local replica sync recovered after %s failed attempts.",
                    recovered_after,
                )
            self._reset_snapshot_blocked(outcome=status)
            return True
        except (_LocalReplicaStopping, LocalReplicaWorkerCancelled):
            self._reset_snapshot_blocked(outcome="stopped")
            return False
        except (
            LocalReplicaCleanupPending,
            LocalReplicaRotationBusy,
            LocalReplicaSnapshotBusy,
            LocalReplicaWriterBusy,
        ) as exc:
            if isinstance(exc, LocalReplicaSnapshotBusy):
                self._record_snapshot_blocked(exc)
            else:
                self._reset_snapshot_blocked()
            reason = {
                LocalReplicaCleanupPending: "lock_cleanup",
                LocalReplicaRotationBusy: "rotation_busy",
                LocalReplicaSnapshotBusy: "snapshot_busy",
                LocalReplicaWriterBusy: "writer_busy",
                LocalReplicaSourceBusy: "writer_busy",
            }[type(exc)]
            self._defer_sync(reason, type(exc).__name__)
            record_metric(
                "local_replica_sync_deferred",
                1,
                reason=reason,
                duration_ms=round(
                    (time.perf_counter() - started) * 1000.0,
                    3,
                ),
            )
            if is_role_entry_attempt and self._role_entry_health is not None:
                with self._lock:
                    local_copy_valid = self._local_conn is not None
                try:
                    self._role_entry_health.record_role_entry_failure(
                        outcome="deferred",
                        local_copy_valid=local_copy_valid,
                        error_class=type(exc).__name__,
                        error=str(exc),
                    )
                except Exception as health_exc:
                    self.logger.warning(
                        "Local replica deferred health recording failed: %s",
                        health_exc,
                    )
            return False
        except Exception as exc:
            self._reset_snapshot_blocked()
            with self._lock:
                self.last_sync_error = str(exc)
                self.last_sync_error_class = str(
                    getattr(exc, "remote_error_class", "")
                    or type(exc).__name__
                )
                if self._failure_started is None:
                    self._failure_started = started
                self.consecutive_failures += 1
                failure_count = self.consecutive_failures
                backoff_index = min(
                    failure_count - 1,
                    len(self.FAILURE_BACKOFF_SEC) - 1,
                )
                self._current_backoff_sec = self.FAILURE_BACKOFF_SEC[backoff_index]
                self._next_retry_not_before = (
                    time.monotonic() + self._current_backoff_sec
                )
                failure_callback = self._failure_callback
            should_report = self._should_report_failure(failure_count)
            if should_report:
                record_metric(
                    "local_replica_sync_failed",
                    1,
                    force_flush=failure_count >= 2,
                    failure_stage=str(getattr(exc, "stage", "") or ""),
                    consecutive_failures=failure_count,
                    retry_backoff_sec=self._current_backoff_sec,
                    duration_ms=round(
                        (time.perf_counter() - started) * 1000.0,
                        3,
                    ),
                    **_replica_failure_fields(exc),
                )
                self.logger.warning(
                    "Local replica sync failed (%s -> %s), attempt=%s "
                    "retry_in=%.0fs: %s",
                    self.central_db_path,
                    self.local_db_path,
                    failure_count,
                    self._current_backoff_sec,
                    exc,
                )
            self._notify_background_sync_failure(failure_count, failure_callback)
            if is_role_entry_attempt and self._role_entry_health is not None:
                with self._lock:
                    local_copy_valid = self._local_conn is not None
                try:
                    self._role_entry_health.record_role_entry_failure(
                        outcome="failed",
                        local_copy_valid=local_copy_valid,
                        error_class=str(
                            getattr(exc, "remote_error_class", "")
                            or type(exc).__name__
                        ),
                        error=str(exc),
                    )
                except Exception as health_exc:
                    self.logger.warning(
                        "Local replica failed health recording failed: %s",
                        health_exc,
                    )
            return False
        finally:
            try:
                if self._can_cleanup_temp_path(temp_path):
                    self._remove_replica_with_sidecars(temp_path)
                if self._stop_evt.is_set():
                    self._reset_snapshot_blocked(outcome="stopped")
            finally:
                self._sync_lock.release()

    def _record_health_after_success(self, status: str, recovered_after: int) -> None:
        if self._role_entry_health is not None:
            try:
                self._role_entry_health.record_success(status)
            except Exception as exc:
                self.logger.warning("Local replica health success recording failed: %s", exc)
        if recovered_after >= 3:
            try:
                request_replica_crash_delivery(self.central_db_path)
            except Exception as exc:
                self.logger.warning("Local replica report delivery could not be scheduled: %s", exc)

    def _notify_background_sync_failure(self, failure_count: int, failure_callback) -> None:
        if failure_count != 3:
            return
        if failure_callback is not None:
            try:
                failure_callback(self.health_snapshot())
            except Exception as exc:
                self.logger.warning("Local replica failure callback failed: %s", exc)
        try:
            report_background_sync_failure(
                self.central_db_path,
                self.last_sync_error_class,
                role=self._role_entry_health.role if self._role_entry_health is not None else None,
            )
        except Exception as exc:
            self.logger.warning("Local replica failure reporting failed: %s", exc)

    def _defer_sync(self, reason: str, error_class: str) -> None:
        # A deferral must neither degrade a healthy replica nor erase a
        # preceding real failure before a successful sync recovers it.
        with self._lock:
            now = time.monotonic()
            if reason == "writer_busy":
                self._writer_resume_at = now + self._writer_cooldown_sec
            if self.consecutive_failures <= 0:
                self.last_sync_error = None
                self.last_sync_error_class = error_class
                self._current_backoff_sec = self.sync_interval_sec
            if reason == "lock_cleanup":
                # Preserve any unspent backoff without charging it twice.
                self._next_retry_not_before = max(self._next_retry_not_before, now + self.sync_interval_sec)
            else:
                self._next_retry_not_before = now + self._current_backoff_sec

    def _reset_snapshot_blocked(self, *, outcome: str = "interrupted") -> None:
        if self._snapshot_blocked_since is not None:
            record_metric(
                "local_replica_snapshot_wait_finished", 1, outcome=outcome,
                blocked_sec=round(max(0.0, time.monotonic() - self._snapshot_blocked_since), 1),
                attempts=self._snapshot_blocked_attempts,
                reason=self._snapshot_blocked_reason,
                holder_host=self._snapshot_blocked_owner[0],
                holder_pid=self._snapshot_blocked_owner[1],
            )
        self._snapshot_blocked_since = None
        self._snapshot_blocked_reported_at = None
        self._snapshot_blocked_reason = ""
        self._snapshot_blocked_owner = ("", None)
        self._snapshot_blocked_attempts = 0

    def _record_snapshot_blocked(self, exc: LocalReplicaSnapshotBusy) -> None:
        """Report sustained contention without changing lock ownership or outage state."""
        now = time.monotonic()
        details = exc.gate_diagnostics
        reason = str(details.get("reason") or "unknown")
        owner = (details.get("holder_host", ""), details.get("holder_pid"))
        if (self._snapshot_blocked_since is None or reason != self._snapshot_blocked_reason
                or owner != self._snapshot_blocked_owner):
            self._reset_snapshot_blocked(outcome="owner_or_reason_changed")
            self._snapshot_blocked_since = now
            self._snapshot_blocked_reported_at = None
            self._snapshot_blocked_reason = reason
            self._snapshot_blocked_owner = owner
            record_metric("local_replica_snapshot_wait_started", 1, reason=reason,
                          holder_host=owner[0], holder_pid=owner[1])
        self._snapshot_blocked_attempts += 1
        elapsed = now - self._snapshot_blocked_since
        if elapsed < self.SNAPSHOT_BLOCKED_WARNING_SEC:
            return
        if self._snapshot_blocked_reported_at is not None and now - self._snapshot_blocked_reported_at < self.SNAPSHOT_BLOCKED_REPEAT_SEC:
            return
        self._snapshot_blocked_reported_at = now
        record_metric(
            "local_replica_snapshot_blocked", 1, blocked_sec=round(elapsed, 1),
            reason=reason, holder_host=details.get("holder_host", ""),
            holder_pid=details.get("holder_pid"),
        )
        self.logger.warning(
            "Локальная копия не обновляется %.0f с: общая блокировка снимка; "
            "reason=%s holder=%s/%s. Ожидание снимка не переключает приложение в автономный режим. "
            "Для нечитаемой или оставшейся блокировки требуется проверка администратором "
            "после остановки всех клиентов; автоматически блокировка не удаляется.",
            elapsed, reason, details.get("holder_host", ""), details.get("holder_pid"),
        )

    def _worker(self) -> None:
        while not self._stop_evt.is_set():
            with self._lock:
                delay_sec = (
                    self.sync_interval_sec + self._poll_phase_sec
                    if self.consecutive_failures <= 0
                    else max(
                        0.0,
                        self._next_retry_not_before - time.monotonic(),
                    )
                )
                last_error_class = self.last_sync_error_class
            triggered = self._wait_for_retry(delay_sec, last_error_class)
            if self._stop_evt.is_set():
                return
            if triggered:
                # Coalesce wakeups produced while the previous full backup
                # was running. Required-cursor reads still use central DB.
                cooldown = self._fast_sync_cooldown()
                if self._stop_evt.wait(cooldown):
                    return
                self._fast_sync_evt.clear()
            # A fast refresh cannot override the post-writer quiet period.
            if self._stop_evt.wait(max(0.0, self._writer_resume_at - time.monotonic())):
                return
            started = time.monotonic()
            self.sync_once()
            self._last_attempt_finished = time.monotonic()
            self._last_attempt_duration = self._last_attempt_finished - started
            if isinstance(self._worker_client, LocalReplicaWorkerClient):
                self._worker_client.settle_pending_cleanup()

    def _fast_sync_cooldown(self):
        minimum_gap = min(self.sync_interval_sec, self._last_attempt_duration * 0.5)
        return max(0.0, minimum_gap - (time.monotonic() - self._last_attempt_finished))

    def _wait_for_retry(self, delay_sec: float, last_error_class: str) -> bool:
        if last_error_class and self.consecutive_failures > 0:
            # UI reads may request a fresh copy repeatedly. Real failures keep
            # their backoff; only stop may interrupt this wait. Coalesce all
            # accumulated requests without probing a network path here.
            self._stop_evt.wait(max(0.0, float(delay_sec)))
            self._fast_sync_evt.clear()
            return False
        triggered = self._fast_sync_evt.wait(max(0.0, float(delay_sec)))
        if triggered:
            self._fast_sync_evt.clear()
        return triggered

    @staticmethod
    def _should_report_failure(failure_count: int) -> bool:
        count = max(1, int(failure_count))
        return count in {1, 2, 3, 5, 10} or count % 20 == 0

    def _start_worker(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._worker,
            name=f"LocalReplicaSync:{os.path.basename(self.local_db_path)}",
            daemon=True,
        )
        self._thread.start()

    def _ensure_local_conn(self) -> None:
        with self._lock:
            if self._local_conn is not None:
                return
            primary_error: Exception | None = None
            if (
                os.path.isfile(self.local_db_path)
                and os.path.getsize(self.local_db_path) > 0
            ):
                try:
                    self._local_conn = self._open_validated_local(
                        self.local_db_path
                    )
                except Exception as exc:
                    primary_error = exc
            if self._local_conn is None:
                self._restore_rollback_after_restart_locked()
            if self._local_conn is not None:
                self._discard_rollback_artifacts_locked()
                return
            if primary_error is not None:
                raise primary_error

    def _restore_rollback_after_restart_locked(self) -> None:
        candidates = self._rollback_artifact_paths()
        for rollback_path in candidates:
            try:
                probe = self._open_validated_local(rollback_path)
                probe.close()
            except Exception:
                continue
            try:
                os.replace(rollback_path, self.local_db_path)
                self._remove_replica_sidecars(self.local_db_path)
                self._local_conn = self._open_validated_local(
                    self.local_db_path
                )
                return
            except Exception:
                # If replace succeeded but reopen was transiently blocked, the
                # validated file now lives at the stable path and the next
                # startup can retry it.
                self._local_conn = None
                return

    def _rollback_artifact_paths(self) -> list[str]:
        directory = os.path.dirname(self.local_db_path)
        prefix = f"{os.path.basename(self.local_db_path)}.rollback."
        try:
            names = [name for name in os.listdir(directory) if name.startswith(prefix)]
        except OSError:
            return []
        paths = [os.path.join(directory, name) for name in names]
        def modified_at(path: str) -> float:
            try:
                return os.path.getmtime(path) if os.path.isfile(path) else 0.0
            except OSError:
                return 0.0
        return sorted(
            paths,
            key=modified_at,
            reverse=True,
        )

    def _discard_rollback_artifacts_locked(self) -> None:
        for rollback_path in self._rollback_artifact_paths():
            self._remove_replica_with_sidecars(rollback_path)

    @staticmethod
    def _open_local_readonly(db_path: str) -> sqlite3.Connection:
        conn = sqlite3.connect(
            build_sqlite_file_uri(db_path, mode="ro"),
            uri=True,
            check_same_thread=False,
            isolation_level=None,
            timeout=1.0,
        )
        try:
            configure_connection(conn, readonly=True, profile="local_replica")
            return conn
        except Exception:
            conn.close()
            raise

    def _read_local_state(self) -> dict[str, Any]:
        with self._lock:
            if self._local_conn is None:
                return {}
            try:
                cycle_row = self._local_conn.execute(
                    "SELECT value FROM meta WHERE key = 'db_cycle_started_at'"
                ).fetchone()
                cursor_row = self._local_conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM change_log"
                ).fetchone()
                schema_row = self._local_conn.execute(
                    "SELECT value FROM meta "
                    "WHERE key = 'unified_schema_fastpath_rev'"
                ).fetchone()
                return {
                    "db_cycle": str(
                        cycle_row[0]
                        if cycle_row and cycle_row[0] is not None
                        else ""
                    ),
                    "change_cursor": int(cursor_row[0] or 0)
                    if cursor_row
                    else 0,
                    "schema_revision": str(
                        schema_row[0]
                        if schema_row and schema_row[0] is not None
                        else ""
                    ),
                }
            except Exception:
                return {}

    def _build_temp_path(self) -> str:
        return (
            f"{self.local_db_path}.sync_tmp."
            f"{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}"
        )

    def _swap_local_replica(self, temp_path: str) -> None:
        if not temp_path or not os.path.isfile(temp_path):
            raise FileNotFoundError(f"Local replica snapshot is missing: {temp_path}")
        with self._lock:
            if self._stop_evt.is_set():
                raise _LocalReplicaStopping()
            had_previous = bool(
                self._local_conn is not None
                and os.path.isfile(self.local_db_path)
                and os.path.getsize(self.local_db_path) > 0
            )
            self._close_local_conn_locked()
            self._remove_replica_sidecars(self.local_db_path)
            rollback_path = (
                f"{self.local_db_path}.rollback.{uuid.uuid4().hex}"
                if had_previous
                else ""
            )
            promoted = False
            try:
                if rollback_path:
                    self._create_rollback_copy(self.local_db_path, rollback_path)
                if self._stop_evt.is_set():
                    raise _LocalReplicaStopping()
                os.replace(temp_path, self.local_db_path)
                promoted = True
                self._remove_replica_sidecars(temp_path)
                new_conn = self._open_validated_local(self.local_db_path)
                if self._stop_evt.is_set():
                    new_conn.close()
                    raise _LocalReplicaStopping()
                self._local_conn = new_conn
            except Exception:
                self._local_conn = None
                if promoted:
                    self._remove_replica_with_sidecars(self.local_db_path)
                if promoted and rollback_path and os.path.isfile(rollback_path):
                    try:
                        os.replace(rollback_path, self.local_db_path)
                        self._local_conn = self._open_validated_local(
                            self.local_db_path
                        )
                    except Exception:
                        # Keep the rollback artifact if restoration itself
                        # fails; deleting the last validated generation would
                        # turn a recoverable promotion error into data loss.
                        self.logger.exception(
                            "Failed to restore previous local replica generation: %s",
                            rollback_path,
                        )
                elif had_previous and os.path.isfile(self.local_db_path):
                    try:
                        self._local_conn = self._open_validated_local(
                            self.local_db_path
                        )
                    except Exception:
                        self.logger.exception(
                            "Failed to reopen previous local replica after promotion error"
                        )
                raise
            finally:
                if rollback_path and self._local_conn is not None:
                    self._remove_replica_with_sidecars(rollback_path)

    @staticmethod
    def _create_rollback_copy(source_path: str, rollback_path: str) -> None:
        try:
            os.link(source_path, rollback_path)
        except OSError:
            shutil.copy2(source_path, rollback_path)

    @classmethod
    def _open_validated_local(cls, db_path: str) -> sqlite3.Connection:
        conn = cls._open_local_readonly(db_path)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            if not row or str(row[0] or "").lower() != "ok":
                raise sqlite3.DatabaseError(
                    f"local replica quick_check failed: {row[0] if row else 'empty'}"
                )
            return conn
        except Exception:
            conn.close()
            raise

    def _close_local_conn(self) -> None:
        with self._lock:
            self._close_local_conn_locked()

    def _close_local_conn_locked(self) -> None:
        if self._local_conn:
            try:
                self._local_conn.close()
            except Exception:
                pass
            self._local_conn = None

    @staticmethod
    def _remove_replica_sidecars(db_path: str) -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                sidecar_path = f"{db_path}{suffix}"
                if os.path.isfile(sidecar_path):
                    os.remove(sidecar_path)
            except OSError:
                pass

    @classmethod
    def _remove_replica_with_sidecars(cls, db_path: str) -> None:
        try:
            if os.path.isfile(db_path):
                os.remove(db_path)
        except OSError:
            pass
        cls._remove_replica_sidecars(db_path)

    def _can_cleanup_temp_path(self, temp_path: str) -> bool:
        probe = getattr(self._worker_client, "can_cleanup_temp_path", None)
        if not callable(probe):
            return True
        try:
            return bool(probe(temp_path))
        except Exception:
            return False
