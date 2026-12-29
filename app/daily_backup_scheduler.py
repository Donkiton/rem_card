"""Bounded once-per-day backup of the central SQLite database.

The scheduler itself never opens the clinical database or touches the network
backup directories.  Those operations run in a spawned child process so a
blocked SMB/SQLite call can be terminated after a period without progress.
"""

from __future__ import annotations

import hashlib
import json
import math
import multiprocessing
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from multiprocessing.sharedctypes import RawValue
from typing import Any, Callable

from rem_card.app.local_metrics import record_metric
from rem_card.app.incident_diagnostics import clock_seconds
from rem_card.app.logger import logger
from rem_card.app import sqlite_connection_diagnostics as connection_lifetimes
from rem_card.app.db_wait_diagnostics import observe, bind_connection, mark_stage


DAILY_BACKUP_ENV = "REMCARD_DAILY_CENTRAL_BACKUP_ENABLED"
DAILY_BACKUP_SOURCE = "daily_central_backup_reservation"
DAILY_DATABASE_LOCK_SOURCE = "daily_central_backup_copy"
DAILY_SNAPSHOT_LEASE_SOURCE = "daily_central_backup_snapshot"
DAILY_BACKUP_KIND = "daily_central"
_DAILY_NAME_RE = re.compile(r"^daily_.+_(\d{4}-\d{2}-\d{2})\.db$")
_PROGRESS_FIELDS = (
    "copy_max_gap_ms", "copy_interval_pages_per_sec", "copy_budget_left_ms", "copy_restarts",
    "upload_max_gap_ms", "upload_bytes_per_sec", "upload_bytes_copied", "snapshot_bytes",
    "flush_ms", "fsync_ms", "fsync_errno", "verify_ms", "hash_ms", "upload_hash_ms",
)
_FAILURE_DIAGNOSTIC_FIELDS = (
    "failure_stage", "failure_stage_state", "failure_stage_wait_ms", "failure_reported_elapsed_ms",
    "failure_copy_pages_remaining", "failure_copy_pages_total", "failure_copy_pages_per_sec",
    "failure_copy_progress_age_ms",
    "failure_error_class", "cleanup_failure_stage", "cleanup_error_class",
)


class DailyBackupDeferred(RuntimeError):
    """Expected coordination refusal; keep the short retry cadence."""


class DailyBackupCopyBudgetExceeded(DailyBackupDeferred):
    """No new pages arrived within the configured stall timeout."""


def _check_activity(cancelled) -> None:
    if cancelled is not None and cancelled.value:
        raise DailyBackupDeferred("foreground_activity:resumed")


class _CopyCancellation:
    """Wait briefly for cooperative cleanup before stopping a blocked reader."""

    def __init__(self, config):
        self.user_input = config["cancelled"]
        self.writer = config["writer_waiting"]
        self.cancel_at = None

    def expired_reason(self, stage):
        if stage != "copy":
            return None
        if self.writer is not None and self.writer.value:
            reason = "clinical_writer_waiting"
        elif self.user_input is not None and self.user_input.value:
            reason = "foreground_activity:resumed"
        else:
            return None
        now = time.monotonic()
        if self.cancel_at is None:
            self.cancel_at = now + 0.5
        return reason if now >= self.cancel_at else None


def _advanced(message, high_water):
    """A repeated event or a SQLite restart cannot keep a stuck worker alive."""
    stage = message.get("stage")
    if stage == "copy":
        if "pages_remaining" not in message:
            return False
        count = (message.get("pages_total") or 0) - (message.get("pages_remaining") or 0)
    elif stage == "verify_local" and "validation_steps" in message:
        stage = "sqlite_validation"
        count = message["validation_steps"]
    elif stage == "upload":
        count = message.get("upload_bytes_copied") or 0
    else:
        count = message.get("hash_bytes") or 0
    if count <= high_water.get(stage, 0):
        return False
    high_water[stage] = count
    return True


def _diagnostic_token(value: Any) -> str:
    """Only bounded machine labels, never exception messages or paths."""
    text = str(value or "")
    return text if re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", text) else ""


def _diagnostic_number(value: Any) -> int | float | None:
    try:
        return value if isinstance(value, (int, float)) and math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_backup_log(level: str, message: str, *args: Any) -> None:
    try:
        getattr(logger, level)(message, *args)
    except Exception:
        pass


def _backup_diagnostic(event: str, **fields: Any) -> None:
    payload = {"diagnostic_version": 1, "event": event, **fields}
    accepted = False
    try:
        accepted = record_metric("daily_backup_diagnostic", 1, **payload)
    except Exception:
        pass
    # Short-lived children can exit before the metrics queue drains. Preserve
    # their full text evidence, along with failures and unknown event types.
    if (accepted and fields.get("attempt_id") and not fields.get("error_class")
            and not fields.get("stop_errors") and fields.get("attempt_status") != "failure"
            and (event in {"attempt_started", "cleanup_started", "stop_begin", "stop_action"}
                 or (event in {"stop_end", "stop_action_finished"} and fields.get("child_state") == "stopped")
                 or (event == "cleanup_result" and fields.get("completed"))
                 or (event == "attempt_result" and fields.get("final_status") == "success")
                 or (event == "attempt_outcome" and fields.get("attempt_status") == "success"))):
        try:
            reference = f"daily_backup_diagnostic event={event} attempt_id={fields['attempt_id']}"
            for key in ("action", "child_state", "cleanup_pid", "attempt_status"):
                if fields.get(key):
                    reference += f" {key}={fields[key]}"
            logger.info("Daily backup diagnostic: %s", payload, extra={"remcard_metric_reference": reference})
            return
        except Exception:
            pass
    _safe_backup_log("info", "Daily backup diagnostic: %s", payload)


def _process_exitcode(process: Any) -> int | None:
    try:
        return process.exitcode
    except Exception:
        return None


def _process_state(process: Any) -> str:
    """A failed liveness probe is not evidence that an owned child stopped."""
    try:
        return "alive" if process.is_alive() else "stopped"
    except Exception:
        return "unknown"


def _stop_process_bounded(
    process: Any, *, timeout_sec: float = 2.0,
    diagnostic: Callable[..., None] | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Recheck death after termination errors, including Windows exit races."""
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    errors: list[str] = []
    state = _process_state(process)

    def report(event: str, **fields: Any) -> None:
        if diagnostic is not None:
            try:
                diagnostic(event, child_state=state, child_exitcode=_process_exitcode(process), **fields)
            except Exception:
                pass
    report("stop_begin")
    if state == "stopped":
        report("stop_end", stop_errors=())
        return state, ()
    for index, action in enumerate(("terminate", "kill")):
        action_started = time.monotonic()
        report("stop_action", action=action)
        try:
            method = getattr(process, action, None)
            if method is not None:
                method()
        except Exception as exc:
            errors.append(f"{action}:{type(exc).__name__}")
        try:
            remaining = max(0.0, deadline - time.monotonic())
            process.join(timeout=remaining / (2 - index))
        except Exception as exc:
            errors.append(f"join:{type(exc).__name__}")
        state = _process_state(process)
        report("stop_action_finished", action=action,
               action_elapsed_ms=round((time.monotonic() - action_started) * 1000, 3),
               stop_errors=tuple(errors))
        if state == "stopped" or time.monotonic() >= deadline:
            break
    report("stop_end", stop_errors=tuple(errors))
    return state, tuple(errors)


def daily_backup_enabled_from_environment() -> bool:
    """Default on; only an explicit false-like value disables the backup."""
    value = os.environ.get(DAILY_BACKUP_ENV)
    if value is None or not value.strip():
        return True
    return value.strip().lower() not in {"0", "false", "no", "off", "disabled"}


def normalize_backup_role(role: str | None) -> str:
    normalized = str(role or "").strip().lower()
    if normalized in {"doctor", "врач"} or "doctor" in normalized or "врач" in normalized:
        return "doctor"
    if normalized in {"nurse", "медсестра"} or "nurse" in normalized or "мед" in normalized:
        return "nurse"
    return normalized


def _atomic_json(path: str, payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = os.path.join(
        os.path.dirname(path),
        f".{os.path.basename(path)}.{socket.gethostname()}_{os.getpid()}_{uuid.uuid4().hex}.tmp",
    )
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temporary, path)
    finally:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _sha256(path: str, *, config=None, progress_callback=None, stage="verify_upload") -> str:
    digest = hashlib.sha256()
    copied = 0
    last_progress = time.monotonic()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            if config:
                _check_activity(config.get("cancelled"))
                copied += len(chunk)
                now = time.monotonic()
                if now - last_progress >= 0.5:
                    _emit_progress(progress_callback, stage, "progress", attempt_id=config["job_token"],
                                   backup_date=config["backup_date"], hash_bytes=copied)
                    last_progress = now
    return digest.hexdigest()


def _daily_paths(config: dict[str, Any]) -> dict[str, str]:
    db_stem = os.path.splitext(os.path.basename(str(config["database_path"])))[0]
    safe_stem = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in db_stem) or "database"
    backup_date = str(config["backup_date"])
    backup_name = f"daily_{safe_stem}_{backup_date}.db"
    backup_path = os.path.join(str(config["backup_dir"]), backup_name)
    health_dir = str(config["health_dir"])
    local_staging_dir = str(
        config.get("local_staging_dir")
        or os.path.join(tempfile.gettempdir(), "remcard_daily_backup")
    )
    source_key = hashlib.sha256(
        os.path.normcase(os.path.abspath(str(config["database_path"]))).encode("utf-8")
    ).hexdigest()[:16]
    local_staging = os.path.join(
        local_staging_dir,
        f"daily_{source_key}_{backup_date}_{config['job_token']}.db",
    )
    publication_staging = os.path.join(
        str(config["backup_dir"]),
        f".{backup_name}.{config['job_token']}.publishing",
    )
    snapshot_lease = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(str(config["database_path"])))),
        "locks",
        "replica_snapshots",
        f"daily_{config['job_token']}.lock",
    )
    return {
        "backup": backup_path,
        "done": os.path.join(health_dir, f"daily_central_backup_{backup_date}.done.json"),
        "schedule": os.path.join(health_dir, f"daily_central_backup_{backup_date}.schedule.json"),
        "reservation": os.path.join(health_dir, f"daily_central_backup_{backup_date}.lock"),
        # Keep the legacy key for cleanup callers while making its local-disk
        # ownership explicit. Publication staging always lives beside backup.
        "staging": local_staging,
        "local_staging": local_staging,
        "publication_staging": publication_staging,
        "snapshot_lease": snapshot_lease,
    }


def _emit_progress(
    progress_callback: Callable[[dict[str, Any]], None] | None,
    stage: str,
    state: str,
    attempt_id: str = "",
    backup_date: str = "",
    **fields: Any,
) -> None:
    """Report bounded, non-clinical stage telemetry without affecting backup."""
    payload = {"stage": stage, "state": state, "attempt_id": attempt_id,
               "backup_date": backup_date, **fields}
    try:
        record_metric("daily_backup_stage", 1, **payload)
    except Exception:
        pass
    if progress_callback is not None:
        try:
            progress_callback(payload)
        except Exception:
            pass


def _validated_daily_backup(path: str, *, backup_date: str, source_path: str) -> tuple[bool, str, dict[str, Any]]:
    from rem_card.app.sqlite_shared import backup_meta_path, validate_sqlite_file

    if not os.path.isfile(path):
        return False, "missing", {}
    meta_path = backup_meta_path(path)
    try:
        with open(meta_path, "r", encoding="utf-8") as handle:
            metadata = json.load(handle)
    except FileNotFoundError:
        return False, "metadata_missing", {}
    except Exception as exc:
        return False, f"metadata_unreadable:{type(exc).__name__}", {}
    if not isinstance(metadata, dict):
        return False, "metadata_not_object", {}
    if metadata.get("backup_kind") != DAILY_BACKUP_KIND:
        return False, "metadata_kind", metadata
    if str(metadata.get("backup_date") or "") != backup_date:
        return False, "metadata_date", metadata
    if os.path.normcase(os.path.abspath(str(metadata.get("source_db_path") or ""))) != os.path.normcase(
        os.path.abspath(source_path)
    ):
        return False, "metadata_source", metadata
    try:
        if int(metadata.get("size_bytes") or -1) != os.path.getsize(path):
            return False, "metadata_size", metadata
    except (OSError, TypeError, ValueError):
        return False, "metadata_size", metadata
    expected_sha = str(metadata.get("sha256") or "")
    if len(expected_sha) != 64 or _sha256(path) != expected_sha:
        return False, "metadata_sha256", metadata
    ok, reason = validate_sqlite_file(path)
    if not ok:
        return False, f"sqlite_validation:{reason}", metadata
    return True, "ok", metadata


def _write_daily_metadata(path: str, *, config: dict[str, Any], sha256: str) -> dict[str, Any]:
    from rem_card.app.sqlite_shared import NETWORK_SAFE_DB_PROFILE, backup_meta_path

    metadata = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "backup_path": path,
        "size_bytes": os.path.getsize(path),
        "sha256": sha256,
        "quick_check": "ok",
        "integrity_check": "ok",
        "db_profile": NETWORK_SAFE_DB_PROFILE,
        "backup_kind": DAILY_BACKUP_KIND,
        "backup_date": str(config["backup_date"]),
        "source_db_path": os.path.abspath(str(config["database_path"])),
        "role": str(config.get("role") or ""),
        "job_token": str(config["job_token"]),
    }
    meta_path = backup_meta_path(path)
    _atomic_json(meta_path, metadata)
    return metadata


def _bounded_sqlite_copy(
    config: dict[str, Any],
    staging_path: str,
    *,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    with observe("daily_backup", resource=config.get("database_path", ""), stage="backup_open"):
        _bounded_sqlite_copy_observed(config, staging_path, progress_callback=progress_callback)


def _yield_to_clinical_writer(lock_path):
    from rem_card.app.sqlite_shared import clinical_writer_waiting

    if clinical_writer_waiting(lock_path):
        raise DailyBackupDeferred("clinical_writer_waiting")


@contextmanager
def _watch_slow_read(config):
    """Only the disposable child probes SMB, including during a blocked SQLite step."""
    path = config["database_lock_path"]
    signal = config.get("writer_waiting")
    if signal is None:
        yield lambda: _yield_to_clinical_writer(path)
        return
    stopped = threading.Event()
    probe_lock = threading.Lock()
    last_step = time.monotonic()

    def watch():
        while not stopped.wait(0.5):
            if time.monotonic() - last_step < 0.5:
                continue
            with probe_lock:
                if stopped.is_set():
                    return
                try:
                    _yield_to_clinical_writer(path)
                except DailyBackupDeferred:
                    signal.value = 1
                    return
                except OSError:
                    # The normal copy watchdog still bounds an unreachable share.
                    return

    def check():
        nonlocal last_step
        last_step = time.monotonic()
        with probe_lock:
            if signal.value:
                raise DailyBackupDeferred("clinical_writer_waiting")
            _yield_to_clinical_writer(path)

    observer = threading.Thread(target=watch, name="BackupWriterProbe", daemon=True)
    observer.start()
    try:
        yield check
    finally:
        stopped.set()
        observer.join(timeout=0.1)


def _bounded_sqlite_copy_observed(config, staging_path, *, progress_callback=None):
    """Copy to local disk under the shared DB lock, then release it promptly."""
    from rem_card.app.sqlite_shared import FileWriteLock, configure_connection
    from rem_card.app.sqlite_uri import build_sqlite_file_uri

    database_path = str(config["database_path"])
    owner_id = f"daily-backup-job:{config['job_token']}"
    uri = build_sqlite_file_uri(database_path, mode="ro")
    source = None
    target = None
    database_lock = FileWriteLock(
        str(config["database_lock_path"]),
        stale_timeout_sec=10 * 60,
        logger=logger,
    )
    acquired = False
    progress_identity = {"attempt_id": str(config.get("job_token") or ""),
                         "backup_date": str(config.get("backup_date") or "")}
    read_started = time.monotonic()
    cancelled = config.get("cancelled")
    _check_activity(cancelled)
    _emit_progress(progress_callback, "read_wait", "started", **progress_identity)
    try:
        _yield_to_clinical_writer(config["database_lock_path"])
        source = sqlite3.connect(
            uri,
            uri=True,
            check_same_thread=False,
            isolation_level=None,
            timeout=max(0.1, float(config.get("sqlite_timeout_sec", 1.0))),
        )
        connection_lifetimes.register_connection(source, database_path, source="daily_backup", readonly=True, scope="worker", new=True)
        bind_connection(source)
        mark_stage("backup_configure")
        configure_connection(source, readonly=True)
        mark_stage("backup_file_lock_wait")
        lock_deadline = time.monotonic() + max(0.1, float(config.get("database_lock_wait_sec", 1.5)))
        while True:
            _check_activity(cancelled)
            _yield_to_clinical_writer(config["database_lock_path"])
            if database_lock.acquire(owner_id, DAILY_DATABASE_LOCK_SOURCE):
                break
            if time.monotonic() >= lock_deadline:
                _emit_progress(
                    progress_callback,
                    "read_wait",
                    "deferred",
                    **progress_identity,
                    elapsed_ms=round((time.monotonic() - read_started) * 1000, 3),
                )
                raise DailyBackupDeferred("central_database_lock_busy")
            time.sleep(0.05)
        acquired = True
        _yield_to_clinical_writer(config["database_lock_path"])
        _emit_progress(
            progress_callback,
            "read_wait",
            "completed",
            **progress_identity,
            elapsed_ms=round((time.monotonic() - read_started) * 1000, 3),
        )
        os.makedirs(os.path.dirname(staging_path), exist_ok=True)
        try:
            os.remove(staging_path)
        except FileNotFoundError:
            pass
        target = sqlite3.connect(staging_path, check_same_thread=False, isolation_level=None, timeout=1.0)
        stall_timeout = max(0.25, float(config.get("copy_budget_sec", 15.0)))
        copy_started = time.monotonic()
        copy_deadline = copy_started + stall_timeout
        high_water = 0
        speed_started = clock_seconds()
        last_progress = copy_started
        last_callback = last_sample = speed_started
        last_pages = restarts = 0
        max_gap = 0.0

        def _progress(_status: int, remaining: int, total: int) -> None:
            nonlocal last_progress, last_callback, max_gap, last_pages, last_sample, restarts
            nonlocal copy_deadline, high_water
            _check_activity(cancelled)
            if _status != sqlite3.SQLITE_DONE:
                check_writer()
            now = time.monotonic()
            tick = clock_seconds()
            max_gap = max(max_gap, tick - last_callback)
            last_callback = tick
            expired = now >= copy_deadline
            pages = max(0, total - remaining)
            if not expired and pages > high_water:
                high_water = pages
                copy_deadline = now + stall_timeout
            if expired or now - last_progress >= 0.5 or _status == sqlite3.SQLITE_DONE:
                if not expired:
                    database_lock.assert_owned()
                last_progress = now
                elapsed = tick - speed_started
                restarts += int(pages < last_pages)
                speed = max(0, pages - last_pages) / max(1e-9, tick-last_sample)
                last_pages, last_sample = pages, tick
                _emit_progress(
                    progress_callback,
                    "copy",
                    "budget_exhausted" if expired else "progress",
                    **progress_identity,
                    elapsed_ms=round(elapsed * 1000, 3),
                    copy_max_gap_ms=round(max_gap * 1000, 3), copy_restarts=restarts,
                    copy_interval_pages_per_sec=round(speed, 2),
                    copy_budget_left_ms=round(max(0, copy_deadline-now)*1000, 3),
                    pages_remaining=max(0, int(remaining)),
                    pages_total=max(0, int(total)),
                    pages_per_sec=round(max(0, total - remaining) / elapsed, 2)
                    if elapsed > 0 and total > 0 else None,
                )
            if expired:
                raise DailyBackupCopyBudgetExceeded("copy_budget_exhausted")

        with _watch_slow_read(config) as check_writer, \
                observe("daily_backup", database=database_path, connection=source, stage="backup_copy"), \
                connection_lifetimes.statement_scope(source, source="daily_backup"):
            _emit_progress(progress_callback, "copy", "started", **progress_identity)
            check_writer()
            source.backup(
                target,
                pages=max(16, int(config.get("copy_pages", 128))),
                progress=_progress,
                sleep=0.01,
            )
        _emit_progress(
            progress_callback,
            "copy",
            "completed",
            **progress_identity,
            elapsed_ms=round((clock_seconds() - speed_started) * 1000, 3),
            size_bytes=os.path.getsize(staging_path),
        )
    finally:
        if target is not None:
            try:
                target.close()
            except Exception:
                pass
        if acquired:
            database_lock.release()
        if source is not None:
            connection_lifetimes.close_connection(source)


def _upload_local_staging(
    local_path: str,
    publication_path: str,
    *,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    attempt_id: str = "",
    backup_date: str = "",
    cancelled=None,
) -> None:
    """Upload a completed local snapshot to a same-volume publication file."""
    os.makedirs(os.path.dirname(publication_path), exist_ok=True)
    try:
        os.remove(publication_path)
    except FileNotFoundError:
        pass
    started = time.monotonic()
    last_progress = started
    copied = last_bytes = 0
    upload_started = last_chunk = last_sample = clock_seconds()
    max_gap = 0.0
    total = os.path.getsize(local_path)
    progress_identity = {"attempt_id": attempt_id, "backup_date": backup_date}
    _emit_progress(progress_callback, "upload", "started", size_bytes=total, **progress_identity)
    try:
        with open(local_path, "rb") as source, open(publication_path, "xb") as target:
            while True:
                _check_activity(cancelled)
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
                copied += len(chunk)
                tick = clock_seconds()
                max_gap = max(max_gap, tick-last_chunk)
                last_chunk = tick
                now = time.monotonic()
                if now - last_progress >= 0.5 or copied == total:
                    last_progress = now
                    _emit_progress(
                        progress_callback,
                        "upload",
                        "progress",
                        **progress_identity,
                        elapsed_ms=round((now - started) * 1000, 3),
                        upload_bytes_per_sec=round((copied-last_bytes)/max(1e-9, tick-last_sample), 2),
                        upload_max_gap_ms=round(max_gap*1000, 3),
                        upload_bytes_copied=copied, bytes_copied=copied,
                        size_bytes=total,
                    )
                    last_bytes, last_sample = copied, tick
            _emit_progress(progress_callback, "upload", "flush", **progress_identity)
            flush_started = clock_seconds()
            target.flush()
            flush_ms = round((clock_seconds()-flush_started)*1000, 3)
            _emit_progress(progress_callback, "upload", "fsync", flush_ms=flush_ms, **progress_identity)
            fsync_started = clock_seconds()
            fsync_errno = None
            try:
                os.fsync(target.fileno())
            except OSError as exc:
                fsync_errno = exc.errno
            fsync_ms = round((clock_seconds()-fsync_started)*1000, 3)
    except Exception:
        try:
            os.remove(publication_path)
        except OSError:
            pass
        raise
    _emit_progress(
        progress_callback,
        "upload",
        "completed",
        **progress_identity,
        elapsed_ms=round((time.monotonic() - started) * 1000, 3),
        size_bytes=copied, flush_ms=flush_ms, fsync_ms=fsync_ms, fsync_errno=fsync_errno,
        upload_bytes_per_sec=round(copied/max(1e-9, clock_seconds()-upload_started), 2),
    )


def _quarantine_failed_staging(staging_path: str, invalid_dir: str, reason: str) -> str:
    if not os.path.exists(staging_path):
        return ""
    os.makedirs(invalid_dir, exist_ok=True)
    reason_token = "".join(ch if ch.isalnum() else "_" for ch in reason)[:40] or "invalid"
    target = os.path.join(
        invalid_dir,
        f"daily_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{reason_token}.db",
    )
    try:
        os.replace(staging_path, target)
        return target
    except OSError:
        return ""


def _lightweight_daily_metadata(path: str, *, backup_date: str, source_path: str, strict_io=False) -> tuple[bool, dict[str, Any]]:
    from rem_card.app.sqlite_shared import backup_meta_path

    try:
        with open(backup_meta_path(path), "r", encoding="utf-8") as handle:
            metadata = json.load(handle)
        if not isinstance(metadata, dict):
            return False, {}
        if metadata.get("backup_kind") != DAILY_BACKUP_KIND:
            return False, metadata
        if str(metadata.get("backup_date") or "") != backup_date:
            return False, metadata
        if os.path.normcase(os.path.abspath(str(metadata.get("source_db_path") or ""))) != os.path.normcase(
            os.path.abspath(source_path)
        ):
            return False, metadata
        if int(metadata.get("size_bytes") or -1) != os.path.getsize(path):
            return False, metadata
        if len(str(metadata.get("sha256") or "")) != 64:
            return False, metadata
        if metadata.get("quick_check") != "ok" or metadata.get("integrity_check") != "ok":
            return False, metadata
        return True, metadata
    except (FileNotFoundError, TypeError, ValueError, OverflowError):
        return False, {}
    except OSError:
        if strict_io:
            raise
        return False, {}


def _daily_digest_matches(path: str, *, backup_date: str, source_path: str,
                          config=None, progress_callback=None) -> tuple[bool, dict[str, Any]]:
    """Verify today's immutable validated metadata and SHA without another integrity scan."""
    valid, metadata = _lightweight_daily_metadata(
        path,
        backup_date=backup_date,
        source_path=source_path, strict_io=True,
    )
    if not valid:
        return False, metadata
    stage = "prune" if config and config.get("prune_only") else "verify_existing"
    digest = _sha256(path, config=config, progress_callback=progress_callback, stage=stage)
    return digest == str(metadata.get("sha256") or ""), metadata


def _prune_validated_daily_backups(config: dict[str, Any], protected_path: str) -> dict[str, int]:
    """Bounded pruning using already validated metadata; never rescan every DB."""
    backup_dir = str(config["backup_dir"])
    retention_days = max(1, int(config.get("retention_days", 35)))
    max_count = max(2, int(config.get("max_count", 35)))
    cutoff = datetime.now() - timedelta(days=retention_days)
    validated: list[tuple[float, str]] = []
    names = os.listdir(backup_dir)

    for name in names:
        _check_activity(config.get("cancelled"))
        match = _DAILY_NAME_RE.match(name)
        if not match:
            continue
        path = os.path.join(backup_dir, name)
        ok, metadata = _lightweight_daily_metadata(
            path,
            backup_date=match.group(1),
            source_path=str(config["database_path"]), strict_io=True,
        )
        if not ok or metadata.get("backup_kind") != DAILY_BACKUP_KIND:
            continue
        try:
            validated.append((os.path.getmtime(path), path))
        except FileNotFoundError:
            continue

    validated.sort(reverse=True)
    if not validated:
        return {"deleted": 0, "validated": 0}
    # The just-created protected copy has already passed full SHA, quick_check,
    # and integrity_check.  Older copies are trusted only for pruning eligibility
    # when their immutable validation metadata and current size still agree.
    keep = {os.path.abspath(protected_path), os.path.abspath(validated[0][1])}
    deleted = 0
    for index, (mtime, path) in enumerate(validated):
        _check_activity(config.get("cancelled"))
        if os.path.abspath(path) in keep:
            continue
        too_many = index >= max_count
        too_old = datetime.fromtimestamp(mtime) < cutoff
        if not (too_many or too_old):
            continue
        from rem_card.app.sqlite_shared import backup_meta_path

        try:
            os.remove(path)
            try:
                os.remove(backup_meta_path(path))
            except FileNotFoundError:
                pass
            deleted += 1
        except FileNotFoundError:
            continue
        if deleted >= 2:
            break
    return {"deleted": deleted, "validated": len(validated)}


@contextmanager
def _daily_reservation(path, owner_id):
    """Keep the legacy exclusive name. On Windows the server retires it on last close."""
    from rem_card.app.sqlite_shared import FileWriteLock

    if os.name != "nt":
        lock = FileWriteLock(path, logger=logger)
        if not lock.acquire(owner_id, DAILY_BACKUP_SOURCE):
            raise DailyBackupDeferred("reservation_busy")
        try:
            yield lock.assert_owned, time.time()
        finally:
            lock.release()
        return

    # O_TEMPORARY requests DELETE_ON_CLOSE, including process death and lost
    # SMB sessions. Never unlink a reservation based on a remote PID or age.
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY)
    except FileExistsError:
        # A legacy worker may have left a JSON marker. The existing recovery
        # protocol only retires a proven dead local owner.
        if _read_lock_payload(path):
            FileWriteLock(path, logger=logger).cleanup_abandoned(source=DAILY_BACKUP_SOURCE)
        raise DailyBackupDeferred("reservation_busy") from None
    try:
        def verify():
            # Fail closed if the server revoked this handle before publication.
            os.fstat(fd)
            os.fsync(fd)

        # Use the share's timestamp. NTFS tunnelling can preserve the
        # previous reservation's creation time when a name is reused.
        yield verify, os.fstat(fd).st_mtime
    finally:
        os.close(fd)


def _claim_daily_attempt(config, paths, now):
    # Publish before touching the source, so a killed worker also backs off.
    interval = float(config.get("deferred_retry_sec", 300.0))
    try:
        with open(paths["schedule"], encoding="utf-8") as handle:
            schedule = json.load(handle)
        due = float(schedule["retry_at"])
        count = int(schedule["attempt"])
    except (FileNotFoundError, ValueError, KeyError, TypeError, OverflowError):
        due, count = 0, 0
    if math.isfinite(due) and 0 < due - now <= 24 * 3600:
        return min(due - now, 3 * interval)
    attempt = min(3, max(0, count) + 1)
    _atomic_json(paths["schedule"], {"attempt": attempt, "retry_at": now + interval * attempt})
    return 0


def _run_daily_prune(config, paths, progress_callback, identity, verify):
    started = time.monotonic()
    _emit_progress(progress_callback, "prune", "started", **identity)
    valid, metadata = _daily_digest_matches(
        paths["backup"], backup_date=config["backup_date"], source_path=config["database_path"],
        config=config, progress_callback=progress_callback,
    )
    if not valid:
        return {"status": "failure", "reason": "prune_unverified_backup"}
    marker = _ensure_done_marker(paths, config, metadata)
    deleted = 0
    if not marker.get("pruned_at"):
        verify()
        deleted = _prune_validated_daily_backups(config, paths["backup"])["deleted"]
        _atomic_json(paths["done"], dict(marker, pruned_at=datetime.now().astimezone().isoformat(timespec="seconds")))
    _emit_progress(progress_callback, "prune", "completed", **identity,
                   elapsed_ms=round((time.monotonic() - started) * 1000, 3))
    return {"status": "success", "reason": "pruned", "pruned": deleted,
            "prune_status": "completed"}


def _ensure_done_marker(paths, config, metadata):
    fields = {
        "status": "success", "backup_date": str(config["backup_date"]),
        "backup_path": paths["backup"], "sha256": metadata["sha256"],
        "size_bytes": metadata["size_bytes"],
    }
    try:
        with open(paths["done"], encoding="utf-8") as handle:
            marker = json.load(handle)
        if isinstance(marker, dict) and all(marker.get(k) == v for k, v in fields.items()):
            return marker
    except (FileNotFoundError, ValueError):
        pass
    marker = {
        **fields, "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": socket.gethostname(), "pid": os.getpid(),
    }
    _atomic_json(paths["done"], marker)
    return marker


def _perform_daily_backup(
    config: dict[str, Any],
    *,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    failure_callback: Callable[[BaseException], None] | None = None,
) -> dict[str, Any]:
    paths = _daily_paths(config)
    progress_identity = {"attempt_id": str(config.get("job_token") or ""),
                         "backup_date": str(config.get("backup_date") or "")}
    backup_path = paths["backup"]
    os.makedirs(str(config["backup_dir"]), exist_ok=True)
    os.makedirs(str(config["health_dir"]), exist_ok=True)

    owner_id = f"daily-backup-job:{config['job_token']}"
    with _daily_reservation(paths["reservation"], owner_id) as (verify, now):
        if config.get("prune_only"):
            return _run_daily_prune(config, paths, progress_callback, progress_identity, verify)
        valid, _metadata = _daily_digest_matches(
            backup_path, backup_date=str(config["backup_date"]), source_path=str(config["database_path"]),
            config=config, progress_callback=progress_callback,
        )
        if valid:
            marker = _ensure_done_marker(paths, config, _metadata)
            return {"status": "success", "reason": "already_done", "backup_path": backup_path,
                    "prune_status": "completed" if marker.get("pruned_at") else "pending"}
        _check_activity(config.get("cancelled"))
        wait = _claim_daily_attempt(config, paths, now)
        if wait:
            return {"status": "deferred", "reason": "shared_backoff", "retry_after_sec": wait}
        return _create_daily_backup(config, paths, owner_id, verify, progress_identity,
                                    progress_callback, failure_callback)


def _validate_local_snapshot(config, path, progress_callback, identity):
    from rem_card.app.sqlite_shared import validate_sqlite_file

    cancelled = config.get("cancelled")
    last_signal = time.monotonic()
    steps = 0

    def progress():
        nonlocal steps, last_signal
        if cancelled is not None and cancelled.value:
            return 1
        steps += 1
        now = time.monotonic()
        if now - last_signal >= 0.5:
            _emit_progress(progress_callback, "verify_local", "progress", **identity, validation_steps=steps)
            last_signal = now
        return 0

    result = validate_sqlite_file(path, progress_handler=progress)
    # An interrupted PRAGMA is not a corrupt database.
    _check_activity(cancelled)
    return result


def _create_daily_backup(config, paths, owner_id, verify, progress_identity, progress_callback, failure_callback):
    from rem_card.app.sqlite_shared import FileWriteLock

    backup_path = paths["backup"]
    try:
        database_path = str(config["database_path"])
        if not os.path.isfile(database_path):
            return {"status": "failure", "reason": "source_missing", "backup_path": backup_path}
        local_staging_path = paths["local_staging"]
        publication_staging_path = paths["publication_staging"]
        snapshot_lease = FileWriteLock(
            paths["snapshot_lease"],
            stale_timeout_sec=60.0,
            logger=logger,
        )
        snapshot_lease_acquired = False
        try:
            os.makedirs(os.path.dirname(paths["snapshot_lease"]), exist_ok=True)
            if not snapshot_lease.acquire(owner_id, DAILY_SNAPSHOT_LEASE_SOURCE):
                raise DailyBackupDeferred("snapshot_lease_busy")
            snapshot_lease_acquired = True
            _bounded_sqlite_copy(
                config,
                local_staging_path,
                progress_callback=progress_callback,
            )
        finally:
            if snapshot_lease_acquired:
                snapshot_lease.release()

        _check_activity(config.get("cancelled"))
        verify_started = time.monotonic()
        _emit_progress(progress_callback, "verify_local", "started", **progress_identity)
        validation = clock_seconds()
        valid, reason = _validate_local_snapshot(config, local_staging_path, progress_callback, progress_identity)
        verify_ms = round((clock_seconds()-validation)*1000, 3)
        if not valid:
            invalid_path = _quarantine_failed_staging(
                local_staging_path,
                str(config["invalid_dir"]),
                reason,
            )
            return {
                "status": "failure",
                "reason": "staging_validation_failed",
                "detail": reason,
                "invalid_path": invalid_path,
                "backup_path": backup_path,
            }
        _emit_progress(progress_callback, "verify_local", "hash", verify_ms=verify_ms, **progress_identity)
        hashing = clock_seconds()
        sha256 = _sha256(local_staging_path, config=config, progress_callback=progress_callback, stage="verify_local")
        hash_ms = round((clock_seconds()-hashing)*1000, 3)
        _emit_progress(
            progress_callback,
            "verify_local",
            "completed",
            **progress_identity,
            elapsed_ms=round((time.monotonic() - verify_started) * 1000, 3),
            size_bytes=os.path.getsize(local_staging_path), verify_ms=verify_ms, hash_ms=hash_ms,
        )

        _upload_local_staging(
            local_staging_path,
            publication_staging_path,
            progress_callback=progress_callback,
            cancelled=config.get("cancelled"),
            **progress_identity,
        )
        verify_upload_started = time.monotonic()
        _emit_progress(progress_callback, "verify_upload", "started", **progress_identity)
        hashing = clock_seconds()
        uploaded_sha256 = _sha256(publication_staging_path, config=config, progress_callback=progress_callback)
        upload_hash_ms = round((clock_seconds()-hashing)*1000, 3)
        if uploaded_sha256 != sha256:
            raise OSError("daily backup upload digest mismatch")
        _emit_progress(
            progress_callback,
            "verify_upload",
            "completed",
            **progress_identity,
            elapsed_ms=round((time.monotonic() - verify_upload_started) * 1000, 3),
            size_bytes=os.path.getsize(publication_staging_path), upload_hash_ms=upload_hash_ms,
        )
        # Once publication begins, finish the file/metadata pair and done marker.
        _check_activity(config.get("cancelled"))
        _emit_progress(progress_callback, "publish", "started", **progress_identity)
        verify()
        os.replace(publication_staging_path, backup_path)
        metadata = _write_daily_metadata(backup_path, config=config, sha256=sha256)
        valid, metadata = _lightweight_daily_metadata(
            backup_path,
            backup_date=str(config["backup_date"]),
            source_path=database_path,
        )
        if not valid:
            return {
                "status": "failure",
                "reason": "published_validation_failed",
                "detail": "published metadata or size mismatch",
                "backup_path": backup_path,
            }
        _emit_progress(
            progress_callback,
            "publish",
            "completed",
            **progress_identity,
            size_bytes=int(metadata.get("size_bytes") or 0),
        )
        marker_started = time.monotonic()
        _emit_progress(progress_callback, "done_marker", "started", **progress_identity)
        _ensure_done_marker(paths, config, metadata)
        _emit_progress(progress_callback, "done_marker", "completed", **progress_identity,
                       elapsed_ms=round((time.monotonic() - marker_started) * 1000, 3))
        try:
            os.remove(paths["schedule"])
        except OSError:
            # Publication is complete and takes precedence over an old retry.
            pass
        return {"status": "success", "reason": "created", "backup_path": backup_path}
    except BaseException as exc:
        # Capture the failing work phase before finally reports its own phase.
        # The callback is diagnostic only and cannot replace the original error.
        if failure_callback is not None:
            try:
                failure_callback(exc)
            except Exception:
                pass
        raise
    finally:
        finalize_started = time.monotonic()
        _emit_progress(progress_callback, "worker_finalize", "started", **progress_identity)
        for owned_staging in (
            paths.get("local_staging", ""),
            paths.get("publication_staging", ""),
        ):
            if not owned_staging:
                continue
            try:
                os.remove(owned_staging)
            except OSError:
                pass
        _emit_progress(progress_callback, "worker_finalize", "completed", **progress_identity,
                       elapsed_ms=round((time.monotonic() - finalize_started) * 1000, 3))


def _daily_backup_worker(config: dict[str, Any], result_connection: Any) -> None:
    identity = {"attempt_id": str(config.get("job_token") or ""),
                "backup_date": str(config.get("backup_date") or "")}
    latest_progress: dict[str, Any] = {}
    copy_progress: dict[str, Any] = {}
    before_finalize: dict[str, Any] = {}
    failure_fields: dict[str, Any] = {}
    stage_started = time.monotonic()
    copy_progress_at: float | None = None
    work_exception: BaseException | None = None

    def phase_snapshot() -> dict[str, Any]:
        now = time.monotonic()
        return {
            "failure_stage": _diagnostic_token(latest_progress.get("stage")),
            "failure_stage_state": _diagnostic_token(latest_progress.get("state")),
            "failure_stage_wait_ms": round(max(0.0, now - stage_started) * 1000, 3),
            "failure_reported_elapsed_ms": _diagnostic_number(latest_progress.get("elapsed_ms")),
            "failure_copy_pages_remaining": _diagnostic_number(copy_progress.get("pages_remaining")),
            "failure_copy_pages_total": _diagnostic_number(copy_progress.get("pages_total")),
            "failure_copy_pages_per_sec": _diagnostic_number(copy_progress.get("pages_per_sec")),
            "failure_copy_progress_age_ms": round(max(0.0, now - copy_progress_at) * 1000, 3)
            if copy_progress_at is not None else None,
        }

    def report_progress(payload: dict[str, Any]) -> None:
        nonlocal stage_started, copy_progress_at
        try:
            if payload.get("stage") != latest_progress.get("stage"):
                if payload.get("stage") == "worker_finalize":
                    before_finalize.update(phase_snapshot())
                stage_started = time.monotonic()
            latest_progress.clear()
            latest_progress.update(payload)
            if payload.get("stage") == "copy" and "pages_remaining" in payload:
                copy_progress.update(payload)
                copy_progress_at = time.monotonic()
        except Exception:
            pass
        if config.get("emit_progress"):
            result_connection.send({"message_type": "progress", **payload, **failure_fields})

    def report_failure(exc: BaseException) -> None:
        nonlocal work_exception
        try:
            if not failure_fields:
                failure_fields.update(phase_snapshot())
                failure_fields["failure_error_class"] = _diagnostic_token(type(exc).__name__)
                work_exception = exc
            elif exc is not work_exception:
                failure_fields.update(cleanup_failure_stage=_diagnostic_token(latest_progress.get("stage")),
                                      cleanup_error_class=_diagnostic_token(type(exc).__name__))
            _backup_diagnostic("worker_failure", **identity, **failure_fields)
        except Exception:
            pass

    _backup_diagnostic("worker_started", **identity)
    try:
        result = _perform_daily_backup(config, progress_callback=report_progress, failure_callback=report_failure)
    except DailyBackupDeferred as exc:
        if exc is not work_exception:
            report_failure(exc)
        result = {"status": "deferred", "reason": str(exc)}
    except BaseException as exc:
        if exc is not work_exception:
            report_failure(exc)
        result = {
            "status": "failure",
            "reason": "worker_exception",
            "error_class": type(exc).__name__,
            "error": str(exc)[:500],
        }
    if failure_fields:
        result.update(failure_fields)
    elif result.get("status") == "failure":
        result.update(before_finalize)
    _backup_diagnostic(
        "worker_outcome", **identity,
        attempt_status=_diagnostic_token(result.get("status")),
        attempt_reason=_diagnostic_token(result.get("reason")),
        error_class=_diagnostic_token(result.get("error_class")),
        **{key: result[key] for key in _FAILURE_DIAGNOSTIC_FIELDS if key in result},
    )
    try:
        result_connection.send(result)
    except Exception:
        pass
    finally:
        try:
            result_connection.close()
        except Exception:
            pass


def _read_lock_payload(path: str) -> tuple[bytes, dict[str, Any]] | None:
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        return raw, payload
    except Exception:
        return None


def cleanup_confirmed_dead_worker_reservation(
    lock_path: str,
    *,
    worker_pid: int,
    job_token: str,
    owner_source: str = DAILY_BACKUP_SOURCE,
    owner_user_id: str | None = None,
) -> bool:
    """Remove only this job's local dead-child lock; never clean by age."""
    from rem_card.app.sqlite_shared import is_local_pid_alive, is_persistent_db_lock

    if is_persistent_db_lock(lock_path) or worker_pid <= 0 or is_local_pid_alive(worker_pid) is not False:
        return False
    first = _read_lock_payload(lock_path)
    if first is None:
        return False
    raw, payload = first
    if str(payload.get("host") or "").casefold() != socket.gethostname().casefold():
        return False
    try:
        if int(payload.get("pid")) != int(worker_pid):
            return False
    except (TypeError, ValueError):
        return False
    if str(payload.get("source") or "") != owner_source:
        return False
    if str(payload.get("user_id") or "") != (owner_user_id or f"daily-backup-job:{job_token}"):
        return False
    if not str(payload.get("lock_token") or ""):
        return False
    second = _read_lock_payload(lock_path)
    if second is None or second[0] != raw:
        return False
    try:
        os.remove(lock_path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _cleanup_dead_worker_artifacts(
    *,
    reservation_path: str,
    database_lock_path: str,
    staging_path: str,
    worker_pid: int,
    job_token: str,
    publication_staging_path: str = "",
    snapshot_lease_path: str = "",
) -> dict[str, bool]:
    from rem_card.app.sqlite_shared import is_local_pid_alive

    results = {
        "reservation": False,
        "database_lock": False,
        "staging": False,
    }
    # Staging belongs to the same child job, but deleting it is still unsafe
    # while that process may be publishing or validating it.
    if worker_pid <= 0 or is_local_pid_alive(worker_pid) is not False:
        return results
    results.update(
        reservation=cleanup_confirmed_dead_worker_reservation(
            reservation_path,
            worker_pid=worker_pid,
            job_token=job_token,
            owner_source=DAILY_BACKUP_SOURCE,
        ),
        database_lock=cleanup_confirmed_dead_worker_reservation(
            database_lock_path,
            worker_pid=worker_pid,
            job_token=job_token,
            owner_source=DAILY_DATABASE_LOCK_SOURCE,
        ),
    )
    if snapshot_lease_path:
        cleanup_confirmed_dead_worker_reservation(
            snapshot_lease_path,
            worker_pid=worker_pid,
            job_token=job_token,
            owner_source=DAILY_SNAPSHOT_LEASE_SOURCE,
        )
    for owned_staging in (staging_path, publication_staging_path):
        if not owned_staging:
            continue
        try:
            os.remove(owned_staging)
            results["staging"] = True
        except FileNotFoundError:
            pass
        except OSError:
            pass
    # A cleanup process can itself hit a transient SMB failure. Keep the job
    # owned until its files are gone or demonstrably belong to another owner.
    results["completed"] = _dead_worker_artifacts_released(
        reservation_path=reservation_path,
        database_lock_path=database_lock_path,
        snapshot_lease_path=snapshot_lease_path,
        staging_paths=(staging_path, publication_staging_path),
        worker_pid=worker_pid,
        job_token=job_token,
    )
    return results


def _dead_worker_artifacts_released(
    *, reservation_path: str, database_lock_path: str, snapshot_lease_path: str,
    staging_paths: tuple[str, ...], worker_pid: int, job_token: str,
) -> bool:
    from rem_card.app.sqlite_shared import is_persistent_db_lock

    for path, source in (
        (reservation_path, DAILY_BACKUP_SOURCE),
        (database_lock_path, DAILY_DATABASE_LOCK_SOURCE),
        (snapshot_lease_path, DAILY_SNAPSHOT_LEASE_SOURCE),
    ):
        # A dead worker has no handle to release. Its diagnostic record can
        # remain, and a subsequent writer must acquire the OS lock itself.
        if not path or is_persistent_db_lock(path):
            continue
        if os.name == "nt" and source == DAILY_BACKUP_SOURCE:
            # A live peer's delete-on-close reservation cannot be opened
            # for JSON reads. A dead worker cannot own that handle.
            try:
                if os.stat(path).st_size == 0:
                    continue
            except FileNotFoundError:
                continue
        if not _owned_lock_released(
            path, worker_pid=worker_pid, owner_source=source,
            owner_user_id=f"daily-backup-job:{job_token}",
        ):
            return False
    for path in staging_paths:
        if not path:
            continue
        try:
            os.stat(path)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def _owned_lock_released(path: str, *, worker_pid: int, owner_source: str, owner_user_id: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return True
    except Exception:
        return False
    if not isinstance(payload, dict) or not all(
        payload.get(key) for key in ("host", "pid", "source", "user_id", "lock_token")
    ):
        return False
    return not (
        str(payload["host"]).casefold() == socket.gethostname().casefold()
        and str(payload["pid"]) == str(worker_pid)
        and str(payload["source"]) == owner_source
        and str(payload["user_id"]) == owner_user_id
    )


def _cleanup_dead_worker_entry(arguments: dict[str, Any], result_connection: Any) -> None:
    identity = {"attempt_id": str(arguments.get("job_token") or ""),
                "owned_worker_pid": arguments.get("worker_pid")}
    _backup_diagnostic("cleanup_child_started", **identity)
    try:
        result = _cleanup_dead_worker_artifacts(**arguments)
        _backup_diagnostic("cleanup_child_result", **identity, **result)
        result_connection.send(result)
    except Exception as exc:
        _backup_diagnostic("cleanup_child_error", **identity,
                           error_class=_diagnostic_token(type(exc).__name__))
    finally:
        try:
            result_connection.close()
        except Exception:
            pass


class DailyBackupScheduler:
    """Small coordinator around one bounded spawned worker at a time."""

    def __init__(
        self,
        *,
        database_path: str,
        backup_dir: str,
        health_dir: str,
        invalid_dir: str,
        database_lock_path: str,
        role: str,
        idle_probe: Callable[[], Any] | None = None,
        target_hour: int = 3,
        window_hours: float = 4.0,
        startup_delay_sec: float = 20.0,
        check_interval_sec: float = 60.0,
        deferred_retry_sec: float = 300.0,
        failure_retry_sec: float = 1800.0,
        worker_timeout_sec: float = 15.0,
        retention_days: int = 35,
        max_count: int = 35,
    ) -> None:
        self.database_path = os.path.abspath(str(database_path))
        self.backup_dir = os.path.abspath(str(backup_dir))
        self.health_dir = os.path.abspath(str(health_dir))
        self.invalid_dir = os.path.abspath(str(invalid_dir))
        self.database_lock_path = os.path.abspath(str(database_lock_path))
        self.role = normalize_backup_role(role)
        self.idle_probe = idle_probe
        self.target_hour = min(23, max(0, int(target_hour)))
        self.window_hours = max(0.25, float(window_hours))
        self.startup_delay_sec = max(0.0, float(startup_delay_sec))
        self.check_interval_sec = max(0.05, float(check_interval_sec))
        self.deferred_retry_sec = max(0.05, float(deferred_retry_sec))
        self.failure_retry_sec = max(0.05, float(failure_retry_sec))
        self.worker_timeout_sec = max(0.25, float(worker_timeout_sec))
        self.retention_days = max(1, int(retention_days))
        self.max_count = max(2, int(max_count))
        self._stop_event = threading.Event()
        self._wakeup = threading.Event()
        self._thread: threading.Thread | None = None
        self._process_lock = threading.Lock()
        self._process_stop_lock = threading.RLock()
        self._process: Any = None
        self._process_job: dict[str, Any] | None = None
        self._cleanup_process: Any = None
        self._cleanup_receiver: Any = None
        self._cleanup_result: dict[str, bool] = {}
        self._attempt_diagnostic: dict[str, Any] = {}
        self._reap_retry_sec = min(5.0, self.check_interval_sec, self.deferred_retry_sec, self.failure_retry_sec)
        self._state_lock = threading.Lock()
        self._probe: dict[str, Any] = {
            "enabled": True,
            "running": False,
            "status": "not_started",
            "role": self.role,
        }
        self._completed_date = ""
        self._pruned_date = ""

    def start(self) -> bool:
        if self.role not in {"doctor", "nurse"}:
            self._update_probe(status="disabled_role", running=False)
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        # A dead scheduler thread may still own a live/unknown child. The new
        # coordinator must reap that owner before it is allowed to create work.
        self._stop_event.clear()
        self._wakeup.clear()
        self._thread = threading.Thread(target=self._run, name="RemCardDailyBackupScheduler", daemon=True)
        self._thread.start()
        self._update_probe(status="scheduled", running=True)
        return True

    def stop(self, timeout_sec: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        self._stop_event.set()
        self._wakeup.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                self._signal_current_process_stop(timeout_sec=max(0.0, deadline - time.monotonic()))
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        thread_stopped = thread is None or not thread.is_alive()
        process_stopped = self._terminate_current_process(
            timeout_sec=max(0.0, deadline - time.monotonic()),
        ) if thread_stopped else False
        stopped = thread_stopped and process_stopped
        if stopped:
            self._thread = None
        self._update_probe(status="stopped" if stopped else "stop_timeout", running=not stopped)
        return stopped

    def get_probe(self) -> dict[str, Any]:
        with self._state_lock:
            probe = dict(self._probe)
        thread = self._thread
        probe["thread_alive"] = bool(thread and thread.is_alive())
        with self._process_lock:
            process = self._process
            state = _process_state(process) if process is not None else "stopped"
            probe["worker_alive"] = state == "alive"
            probe["worker_state"] = state
            probe["worker_pid"] = self._owned_process_pid(process)
            cleanup = self._cleanup_process
            cleanup_state = _process_state(cleanup) if cleanup is not None else "stopped"
            probe["cleanup_worker_state"] = cleanup_state
            probe["cleanup_worker_pid"] = self._owned_process_pid(cleanup)
            probe["cleanup_pending"] = self._process_job is not None
        return probe

    @staticmethod
    def _owned_process_pid(process: Any) -> int | None:
        try:
            return int(process.pid) if process is not None and process.pid else None
        except Exception:
            return None

    def _has_owned_resources(self) -> bool:
        with self._process_lock:
            return self._process is not None or self._cleanup_process is not None or self._process_job is not None

    def _update_probe(self, **values: Any) -> None:
        with self._state_lock:
            self._probe.update(values)
            self._probe["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")

    def _attempt_snapshot(self) -> dict[str, Any]:
        try:
            return self._build_attempt_snapshot()
        except Exception:
            return {}

    def _build_attempt_snapshot(self) -> dict[str, Any]:
        context = self._attempt_diagnostic
        if not context:
            return {}
        now = time.monotonic()
        snapshot = {key: context.get(key) for key in (
            "attempt_id", "backup_date", "child_pid", "stage", "stage_state",
            "stage_reported_elapsed_ms", "copy_pages_remaining", "copy_pages_total", "copy_pages_per_sec",
            "attempt_status", "attempt_reason", "outcome_origin", "publication_status", "prune_status",
        )}
        snapshot.update({key: context[key] for key in _FAILURE_DIAGNOSTIC_FIELDS if key in context})
        for key, source in (
            ("attempt_elapsed_ms", "_started"), ("stage_wait_ms", "_stage_started"),
            ("last_progress_age_ms", "_progress_received_at"),
            ("copy_progress_age_ms", "_copy_progress_received_at"),
        ):
            started = context.get(source)
            snapshot[key] = round(max(0.0, now - started) * 1000, 3) if started is not None else None
        snapshot["progress_received"] = context.get("_progress_received_at") is not None
        snapshot["stage_durations_ms"] = dict(context.get("stage_durations_ms", {}))
        snapshot.update({key: context[key] for key in _PROGRESS_FIELDS if key in context})
        if snapshot.get("attempt_elapsed_ms") is not None:
            deadline = context.get("_deadline", context["_started"] + self.worker_timeout_sec)
            snapshot["worker_budget_left_ms"] = round(max(0, deadline - now) * 1000, 3)
        return snapshot

    def _diagnose(self, event: str, *, attempt_id: str | None = None, **fields: Any) -> None:
        try:
            context = self._attempt_snapshot()
            if attempt_id is not None and context.get("attempt_id") != attempt_id:
                context = {"attempt_id": attempt_id}
            _backup_diagnostic(event, **{**context, "role": self.role, **fields})
        except Exception:
            pass

    def _observe_progress(self, message: dict[str, Any]) -> None:
        context = self._attempt_diagnostic
        now = time.monotonic()
        stage = _diagnostic_token(message.get("stage"))
        if stage != context.get("stage"):
            context["_stage_started"] = now
        context.update(stage=stage, stage_state=_diagnostic_token(message.get("state")),
                       stage_reported_elapsed_ms=_diagnostic_number(message.get("elapsed_ms")),
                       _progress_received_at=now)
        context.update({key: message[key] for key in _FAILURE_DIAGNOSTIC_FIELDS if key in message})
        if message.get("attempt_id") == context["attempt_id"]:
            if stage == "done_marker" and context["stage_state"] == "completed":
                context.update(publication_status="ready", prune_status="pending")
            elif stage == "prune":
                context["prune_status"] = context["stage_state"]
        if message.get("state") == "completed" and stage and len(context.get("stage_durations_ms", {})) < 16:
            context.setdefault("stage_durations_ms", {})[stage] = _diagnostic_number(message.get("elapsed_ms"))
        context.update({key: _diagnostic_number(message[key]) for key in _PROGRESS_FIELDS if key in message})
        if stage == "copy" and "size_bytes" in message:
            context["snapshot_bytes"] = _diagnostic_number(message["size_bytes"])
        if stage == "copy" and "pages_remaining" in message:
            context.update(copy_pages_remaining=_diagnostic_number(message.get("pages_remaining")),
                           copy_pages_total=_diagnostic_number(message.get("pages_total")),
                           copy_pages_per_sec=_diagnostic_number(message.get("pages_per_sec")),
                           _copy_progress_received_at=now)

    def _due(self, now: datetime) -> tuple[str, str]:
        target = now.replace(hour=self.target_hour, minute=0, second=0, microsecond=0)
        if now < target:
            return "", "before_night_window"
        window_end = target + timedelta(hours=self.window_hours)
        reason = "night_window" if now < window_end else "idle_catchup"
        return target.date().isoformat(), reason

    def _idle(self) -> tuple[bool, str]:
        if self.idle_probe is None:
            return True, "idle"
        try:
            result = self.idle_probe()
        except Exception as exc:
            return False, f"idle_probe_error:{type(exc).__name__}"
        if isinstance(result, tuple):
            return bool(result[0]), str(result[1] if len(result) > 1 else "")
        return bool(result), "idle" if result else "busy"

    def _run(self) -> None:
        wait_sec = self.startup_delay_sec
        try:
            while not self._stop_event.wait(wait_sec):
                backup_date, schedule_reason = self._due(datetime.now())
                if self._has_owned_resources() and not self._terminate_current_process():
                    self._record_result(
                        {"status": "deferred", "reason": "worker_cleanup_pending", "backup_date": backup_date},
                        schedule_reason=schedule_reason,
                    )
                    wait_sec = self._reap_retry_sec
                    continue
                if not backup_date or backup_date == self._pruned_date:
                    wait_sec = self.check_interval_sec
                    continue
                idle, idle_reason = self._idle()
                if not idle:
                    result = {"status": "deferred", "reason": idle_reason, "backup_date": backup_date}
                    self._record_result(result, schedule_reason=schedule_reason)
                    wait_sec = self.deferred_retry_sec
                    continue
                try:
                    if backup_date == self._completed_date:
                        schedule_reason = "maintenance"
                    result = self._run_worker(backup_date)
                except Exception as exc:
                    # Coordination/pipe/termination failures are job outcomes,
                    # not a reason to silently lose the scheduler thread.
                    _safe_backup_log("warning", "Daily backup coordinator failed: %s", type(exc).__name__)
                    result = {
                        "status": "failure", "reason": "coordinator_exception",
                        "error_class": type(exc).__name__, "backup_date": backup_date,
                    }
                self._record_result(result, schedule_reason=schedule_reason)
                if self._has_owned_resources():
                    wait_sec = self._reap_retry_sec
                elif result.get("status") == "success":
                    if result.get("prune_status") == "completed":
                        self._pruned_date = backup_date
                    self._completed_date = backup_date
                    wait_sec = self.check_interval_sec
                elif result.get("status") == "deferred":
                    wait_sec = max(0.05, float(result.get("retry_after_sec", self.deferred_retry_sec)))
                else:
                    if result.get("reason") == "prune_unverified_backup":
                        self._completed_date = ""
                    wait_sec = self.failure_retry_sec
        finally:
            stopped = self._terminate_current_process()
            self._update_probe(running=False, status="stopped" if stopped else "cleanup_pending")

    def _worker_config(self, backup_date: str, job_token: str) -> dict[str, Any]:
        return {
            "database_path": self.database_path,
            "backup_dir": self.backup_dir,
            "health_dir": self.health_dir,
            "invalid_dir": self.invalid_dir,
            "database_lock_path": self.database_lock_path,
            "backup_date": backup_date,
            "role": self.role,
            "job_token": job_token,
            "retention_days": self.retention_days,
            "max_count": self.max_count,
            "emit_progress": True,
            "prune_only": backup_date == self._completed_date,
            "deferred_retry_sec": self.deferred_retry_sec,
            "copy_budget_sec": self.worker_timeout_sec,
        }

    def _activity_signal(self):
        if self.idle_probe is not None:
            # One parent writer and one reader. A shared byte cannot strand a mutex
            # if a worker blocked in SMB needs to be terminated.
            return RawValue("b", 0)
        return None

    def _cancel_if_busy(self, cancelled, stage):
        if cancelled is None or cancelled.value or stage in {"publish", "done_marker", "worker_finalize"}:
            return
        if not self._idle()[0]:
            cancelled.value = 1

    def _progress_deadline(self, message, high_water, current_stage, deadline):
        try:
            self._observe_progress(message)
        except Exception:
            pass
        next_stage = message.get("stage")
        new_phase = next_stage != current_stage and next_stage in {
            "copy", "verify_local", "upload", "verify_upload", "publish",
        }
        if _advanced(message, high_water) or new_phase:
            deadline = time.monotonic() + self.worker_timeout_sec
            self._attempt_diagnostic["_deadline"] = deadline
        return deadline

    def _run_worker(self, backup_date: str) -> dict[str, Any]:
        if self._has_owned_resources() and not self._terminate_current_process():
            return {"status": "deferred", "reason": "worker_cleanup_pending", "backup_date": backup_date}
        job_token = uuid.uuid4().hex
        diagnostic_started = time.monotonic()
        self._attempt_diagnostic = {
            "attempt_id": job_token, "backup_date": backup_date,
            "stage": "worker_start", "stage_state": "started",
            "_started": diagnostic_started, "_stage_started": diagnostic_started,
        }
        config = self._worker_config(backup_date, job_token)
        cancelled = self._activity_signal()
        config["cancelled"] = cancelled
        config["writer_waiting"] = RawValue("b", 0) if os.name == "nt" and not config["prune_only"] else None
        paths = _daily_paths(config)
        reservation_path = paths["reservation"]
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(
            target=_daily_backup_worker,
            args=(config, sending),
            name="RemCardDailyBackupWorker",
            daemon=True,
        )
        try:
            process.start()
        except Exception as exc:
            receiving.close()
            sending.close()
            result = {
                "status": "failure",
                "reason": "worker_start_failed",
                "error_class": type(exc).__name__,
                "attempt_id": job_token,
            }
            self._diagnose("attempt_result", final_status="failure", final_reason="worker_start_failed",
                           error_class=_diagnostic_token(type(exc).__name__))
            return result
        sending.close()
        self._attempt_diagnostic["child_pid"] = self._owned_process_pid(process)
        self._diagnose("attempt_started", worker_timeout_ms=round(self.worker_timeout_sec * 1000, 3))
        with self._process_lock:
            self._process = process
            self._process_job = {
                "reservation_path": reservation_path,
                "database_lock_path": self.database_lock_path,
                "staging_path": paths["staging"],
                "publication_staging_path": paths["publication_staging"],
                "snapshot_lease_path": paths["snapshot_lease"],
                "worker_pid": int(process.pid or 0),
                "job_token": job_token,
            }
        self._update_probe(status="worker_running", backup_date=backup_date, worker_pid=process.pid)
        deadline = time.monotonic() + self.worker_timeout_sec
        result: dict[str, Any] | None = None
        current_stage = "worker_start"
        stage_state = "started"
        stage_elapsed_ms: Any = None
        outcome_origin = "no_result"
        high_water = {}
        cancellation = _CopyCancellation(config)
        try:
            while time.monotonic() < deadline and not self._stop_event.is_set():
                self._cancel_if_busy(cancelled, current_stage)
                reason = cancellation.expired_reason(current_stage)
                if reason:
                    result = {"status": "deferred", "reason": reason, "stage": current_stage}
                    outcome_origin = "cancel_stalled_copy"
                    break
                if receiving.poll(0.1):
                    try:
                        message = receiving.recv()
                    except EOFError:
                        result = None
                        break
                    if isinstance(message, dict) and message.get("message_type") == "progress":
                        deadline = self._progress_deadline(message, high_water, current_stage, deadline)
                        next_stage = str(message.get("stage") or current_stage)
                        current_stage = next_stage
                        stage_state = str(message.get("state") or stage_state)
                        stage_elapsed_ms = message.get("elapsed_ms")
                        self._update_probe(
                            status="worker_running",
                            backup_date=backup_date,
                            worker_pid=process.pid,
                            current_stage=current_stage,
                            stage_state=stage_state,
                            stage_elapsed_ms=stage_elapsed_ms,
                        )
                        continue
                    result = dict(message) if isinstance(message, dict) else None
                    if result is not None:
                        self._attempt_diagnostic.update({
                            key: result[key] for key in _FAILURE_DIAGNOSTIC_FIELDS if key in result
                        })
                    outcome_origin = "worker" if result is not None else "no_result"
                    break
                if not process.is_alive():
                    break
            if result is None and self._stop_event.is_set():
                outcome_origin = "stopping"
                result = {
                    "status": "deferred",
                    "reason": "stopping",
                    "stage": current_stage,
                    "stage_state": stage_state,
                }
            elif result is None and time.monotonic() >= deadline:
                outcome_origin = "deadline"
                result = {
                    "status": "failure",
                    "reason": "worker_timeout",
                    "stage": current_stage,
                    "stage_state": stage_state,
                    "stage_elapsed_ms": stage_elapsed_ms,
                }
            elif result is None:
                result = {
                    "status": "failure",
                    "reason": "worker_exited_without_result",
                    "exitcode": process.exitcode,
                }
        finally:
            publication_ready = self._attempt_diagnostic.get("publication_status") == "ready"
            if current_stage == "prune" and stage_state != "completed":
                failure_stage = (result or {}).get("failure_stage")
                self._attempt_diagnostic["prune_status"] = "failed" if failure_stage == "prune" else "interrupted"
            self._attempt_diagnostic.update(
                attempt_status=_diagnostic_token((result or {}).get("status")),
                attempt_reason=_diagnostic_token((result or {}).get("reason")),
                outcome_origin=outcome_origin,
            )
            # Preserve the attempt's outcome before cleanup can defer its result.
            outcome_snapshot = self._attempt_snapshot()
            self._diagnose("attempt_outcome", **outcome_snapshot)
            try:
                receiving.close()
            except (OSError, ValueError):
                pass
            if not self._terminate_current_process():
                result = {
                    "status": "deferred", "reason": "worker_cleanup_pending",
                    "stage": current_stage, "stage_state": stage_state,
                }
            elif publication_ready and result is not None and result.get("status") != "success":
                # The child already verified the copy and atomically wrote its
                # ready marker. A later maintenance failure cannot undo this.
                result.update(status="success", reason="created", backup_path=paths["backup"])
        result.update({key: value for key, value in outcome_snapshot.items() if key not in result})
        self._diagnose("attempt_result", final_status=_diagnostic_token(result.get("status")),
                       final_reason=_diagnostic_token(result.get("reason")))
        result["backup_date"] = backup_date
        return result

    def _terminate_current_process(self, timeout_sec: float = 4.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        if not self._process_stop_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            with self._process_lock:
                process = self._process
                job = self._process_job
            if process is not None:
                state, errors = _stop_process_bounded(
                    process, timeout_sec=min(2.0, max(0.0, deadline - time.monotonic())),
                    diagnostic=lambda event, **fields: self._diagnose(
                        event, process_kind="worker", **fields),
                )
                if errors:
                    _safe_backup_log("warning", "Daily backup worker stop: state=%s errors=%s", state, errors)
                if state != "stopped":
                    self._diagnose("cleanup_pending", child_state=state)
                    self._update_probe(status="worker_stop_pending", worker_state=state)
                    return False
            if job:
                if time.monotonic() >= deadline:
                    return False
                cleanup = self._bounded_dead_worker_cleanup(
                    job, timeout_sec=max(0.0, deadline - time.monotonic()),
                )
                if not cleanup.get("completed"):
                    self._diagnose("cleanup_pending", child_state="stopped")
                    self._update_probe(status="cleanup_pending")
                    return False
            elif self._cleanup_process is not None:
                # A retained cleanup child must also be reaped before another
                # job can own these paths.
                if not self._finish_cleanup_process(timeout_sec=max(0.0, deadline - time.monotonic())):
                    return False
            if process is not None:
                try:
                    process.close()
                except Exception:
                    pass
            with self._process_lock:
                if self._process is process:
                    self._process = None
                    self._process_job = None
            return True
        except Exception as exc:
            # Keep every owned handle/job available to the next reap pass even
            # when creating a cleanup pipe/process fails transiently.
            _safe_backup_log("warning", "Daily backup reap remains pending: %s", type(exc).__name__)
            self._diagnose("cleanup_error", error_class=_diagnostic_token(type(exc).__name__))
            self._update_probe(status="cleanup_pending")
            return False
        finally:
            self._process_stop_lock.release()

    def _signal_current_process_stop(self, timeout_sec: float = 1.0) -> bool:
        """Signal only; the scheduler retains exclusive cleanup ownership."""
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        if not self._process_stop_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            with self._process_lock:
                process = self._process
            if process is None:
                return True
            state, _errors = _stop_process_bounded(
                process, timeout_sec=max(0.0, deadline - time.monotonic()),
                diagnostic=lambda event, **fields: self._diagnose(
                    event, process_kind="worker", **fields),
            )
            return state == "stopped"
        finally:
            self._process_stop_lock.release()

    def _receive_cleanup_result(self) -> None:
        receiver = self._cleanup_receiver
        if receiver is None:
            return
        try:
            if receiver.poll(0):
                self._cleanup_result = dict(receiver.recv() or {})
        except (EOFError, OSError, ValueError):
            pass

    def _finish_cleanup_process(self, timeout_sec: float = 1.0) -> bool:
        cleanup = self._cleanup_process
        if cleanup is None:
            return True
        self._receive_cleanup_result()
        state, errors = _stop_process_bounded(
            cleanup, timeout_sec=timeout_sec,
            diagnostic=lambda event, **fields: self._diagnose(
                event, process_kind="cleanup", **fields),
        )
        if errors:
            _safe_backup_log("warning", "Daily backup cleanup stop: state=%s errors=%s", state, errors)
        self._receive_cleanup_result()
        if state != "stopped":
            return False
        if self._cleanup_receiver is not None:
            try:
                self._cleanup_receiver.close()
            except (OSError, ValueError):
                pass
        try:
            cleanup.close()
        except Exception:
            pass
        with self._process_lock:
            if self._cleanup_process is cleanup:
                self._cleanup_process = None
                self._cleanup_receiver = None
        return True

    def _bounded_dead_worker_cleanup(self, arguments: dict[str, Any], timeout_sec: float = 2.0) -> dict[str, bool]:
        """Keep a blocked cleanup child owned; never replace it with another."""
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        with self._process_stop_lock:
            if self._cleanup_process is not None:
                if not self._finish_cleanup_process(timeout_sec=max(0.0, deadline - time.monotonic())):
                    return {}
                previous = dict(self._cleanup_result)
                if previous.get("completed"):
                    self._cleanup_result = {}
                    self._diagnose("cleanup_result", attempt_id=str(arguments.get("job_token") or ""),
                                   completed=True, reused_cleanup=True)
                    return previous
            if time.monotonic() >= deadline:
                return {}
            context = multiprocessing.get_context("spawn")
            receiving, sending = context.Pipe(duplex=False)
            cleanup = context.Process(
                target=_cleanup_dead_worker_entry,
                args=(dict(arguments), sending),
                name="RemCardDailyBackupCleanup",
                daemon=True,
            )
            try:
                cleanup.start()
            except Exception as exc:
                receiving.close()
                sending.close()
                _safe_backup_log("warning", "Daily backup dead-worker cleanup could not start: %s", type(exc).__name__)
                self._diagnose("cleanup_start_failed", attempt_id=str(arguments.get("job_token") or ""),
                               error_class=_diagnostic_token(type(exc).__name__))
                return {}
            sending.close()
            self._diagnose("cleanup_started", attempt_id=str(arguments.get("job_token") or ""),
                           cleanup_pid=self._owned_process_pid(cleanup))
            with self._process_lock:
                self._cleanup_process = cleanup
                self._cleanup_receiver = receiving
                self._cleanup_result = {}
            try:
                if receiving.poll(max(0.0, deadline - time.monotonic())):
                    self._receive_cleanup_result()
            except (EOFError, OSError, ValueError):
                pass
            if not self._finish_cleanup_process(timeout_sec=max(0.0, deadline - time.monotonic())):
                return {}
            result = dict(self._cleanup_result)
            self._cleanup_result = {}
            self._diagnose("cleanup_result", attempt_id=str(arguments.get("job_token") or ""),
                           **{key: bool(result.get(key)) for key in (
                               "completed", "reservation", "database_lock", "staging",
                           )})
            if not result.get("completed"):
                _safe_backup_log("warning", "Daily backup dead-worker cleanup remains pending")
            return result

    def _record_result(self, result: dict[str, Any], *, schedule_reason: str) -> None:
        status = str(result.get("status") or "failure")
        reason = str(result.get("reason") or "unknown")
        fields = {
            "status": status,
            "reason": reason,
            "role": self.role,
            "backup_date": str(result.get("backup_date") or ""),
            "schedule_reason": schedule_reason,
            "backup_path": str(result.get("backup_path") or ""),
            "stage": str(result.get("stage") or ""),
            "stage_state": str(result.get("stage_state") or ""),
            "stage_elapsed_ms": result.get("stage_elapsed_ms"),
            "publication_status": result.get("publication_status"),
            "prune_status": result.get("prune_status"),
        }
        diagnostic = result
        if reason == "worker_cleanup_pending" and not result.get("attempt_id"):
            diagnostic = self._attempt_snapshot()
        for key in (
            "attempt_id", "attempt_status", "attempt_reason", "outcome_origin", "child_pid",
            "progress_received", "attempt_elapsed_ms", "stage_wait_ms", "last_progress_age_ms",
            "stage_reported_elapsed_ms", "copy_pages_remaining", "copy_pages_total", "copy_pages_per_sec",
            "copy_progress_age_ms",
            "publication_status", "prune_status",
            "stage_durations_ms", "worker_budget_left_ms",
        ) + _FAILURE_DIAGNOSTIC_FIELDS + _PROGRESS_FIELDS:
            if key in diagnostic:
                fields[key] = diagnostic[key]
        try:
            record_metric("daily_central_backup_result", 1, **fields)
        except Exception:
            pass
        self._update_probe(**fields)
        if status == "success":
            _safe_backup_log("info", "Daily central backup result: %s", fields)
        elif status == "deferred":
            _safe_backup_log("info", "Daily central backup deferred: %s", fields)
        else:
            _safe_backup_log("warning", "Daily central backup failed: %s", {**fields, "error": result.get("error", "")})
