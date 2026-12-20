import json
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Callable, Optional

from rem_card.app.startup_diagnostics import measured, event, startup_span
from rem_card.app.incident_diagnostics import tick_ns
from rem_card.app.db_access_classifier import classify_database_access_error
from rem_card.app.jsonl_audit_log import write_audit_event
from rem_card.app.runtime_paths import (
    DataPathConfigurationError,
    get_journal_db_path,
    get_required_baza_paths,
    is_compiled,
    mark_startup_baza_paths_validated,
    resolve_baza_dir,
)
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.app.version import APP_VERSION
from rem_card.app.unified_db_schema import SCHEMA_REQUIRED_CLIENT_VERSION
from rem_card.app.startup_check_worker import (
    StartupCheckAborted, check_startup_cancelled, startup_access_waiter, wait_for_schema_migration,
)
from rem_card.app import role_admission
from rem_card.app.sqlite_shared import (
    NETWORK_SAFE_DB_PROFILE,
    FileWriteLock,
    configure_connection,
    db_writer_busy,
    describe_sqlite_lock_holder,
    is_persistent_db_lock,
    run_quick_check,
    validate_sqlite_file,
)


REQUIRED_CLIENT_POLICY_VERSION = APP_VERSION
RECOVERY_LOCK_STALE_SEC = 10 * 60
RECOVERY_LOCK_WAIT_SEC = 10 * 60
DB_LOCK_WAIT_SEC = 60
LOCK_HEARTBEAT_SEC = 5
CLIENT_POLICY_LOCK_WAIT_SEC = 5.0
CLIENT_POLICY_LOCK_RETRY_SEC = 0.05
_POLICY_RETRY_DELAYS = (0.035, 0.055, 0.1, 0.2, 0.4, 0.4)
STARTUP_GUARD_QUICKCHECK_ENV = "REMCARD_STARTUP_GUARD_QUICKCHECK_OK"


class StartupPolicyError(RuntimeError):
    pass


class _RecheckAfterMigration(Exception):
    """Restart admission from policy validation with no pre-migration snapshot."""


@dataclass
class StartupGuardResult:
    ok: bool
    recovered: bool = False
    user_message: str = ""
    technical_reason: str = ""
    restored_from: str = ""
    quarantine_path: str = ""
    baza_dir: str = ""


StartupDbGuardResult = StartupGuardResult


STARTUP_UNAVAILABLE_CATEGORIES = {
    "network_unavailable",
    "network_unavailable_or_missing",
    "missing_db",
    "path_inaccessible",
}


class _LockHeartbeat:
    def __init__(self, lock: FileWriteLock, *, role: Optional[str], source: str):
        self.lock = lock
        self.lock_path = lock.lock_path
        self.role = role
        self.source = source
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"{source}Heartbeat", daemon=True)

    def start(self):
        self._write()
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _write(self):
        self.lock.refresh(metadata={"role": self.role, "source": self.source})

    def _run(self):
        while not self._stop.wait(LOCK_HEARTBEAT_SEC):
            self._write()


def _now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _same_path(left: str, right: str) -> bool:
    try:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))
    except Exception:
        return False


def _version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    public_version = str(value or "").split("+", 1)[0].split("-", 1)[0]
    for part in public_version.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts or [0])


def _is_semver(value: str) -> bool:
    return bool(re.match(r"^\d+\.\d+\.\d+(?:[+-][0-9A-Za-z.-]+)?$", str(value or "").strip()))


def _is_legacy_date_version(value: str) -> bool:
    return bool(re.match(r"^20\d{2}\.\d{1,2}\.\d{1,2}(?:\.\d+)?$", str(value or "").strip()))


def _compare_client_versions(current: str, minimum: str) -> int:
    current_text = str(current or "").strip()
    minimum_text = str(minimum or "").strip()
    current_is_legacy = _is_legacy_date_version(current_text)
    minimum_is_legacy = _is_legacy_date_version(minimum_text)
    current_is_semver = _is_semver(current_text) and not current_is_legacy
    minimum_is_semver = _is_semver(minimum_text) and not minimum_is_legacy

    if current_is_semver and minimum_is_legacy:
        return 1
    if current_is_legacy and minimum_is_semver:
        return -1

    current_tuple = _version_tuple(current_text)
    minimum_tuple = _version_tuple(minimum_text)
    size = max(len(current_tuple), len(minimum_tuple))
    current_tuple = current_tuple + (0,) * (size - len(current_tuple))
    minimum_tuple = minimum_tuple + (0,) * (size - len(minimum_tuple))

    if current_tuple < minimum_tuple:
        return -1
    if current_tuple > minimum_tuple:
        return 1
    return 0


def _is_confirmed_corruption(reason: str) -> bool:
    text = str(reason or "").lower()
    corruption_markers = (
        "database disk image is malformed",
        "file is not a database",
        "database corruption",
        "sqlite_master",
        "malformed",
        "not a database",
        "quick_check failed",
        "integrity_check failed",
    )
    return any(marker in text for marker in corruption_markers)


def _is_retryable_availability_error(reason: str) -> bool:
    text = str(reason or "").lower()
    retryable_markers = (
        "database is locked",
        "database table is locked",
        "database schema is locked",
        "busy",
        "locked",
    )
    return any(marker in text for marker in retryable_markers)


def is_confirmed_db_corruption_reason(reason: str) -> bool:
    return _is_confirmed_corruption(reason)


def is_retryable_db_availability_reason(reason: str) -> bool:
    return _is_retryable_availability_error(reason)


def _availability_user_message(reason: str) -> str:
    text = str(reason or "").lower()
    if "locked" in text or "busy" in text:
        return "База сейчас занята другим процессом. Повторите запуск через несколько минут."
    if "permission" in text or "access is denied" in text or "readonly" in text or "read-only" in text:
        return "Нет прав на запись или чтение в сетевой папке базы. Работа временно недоступна."
    if "does not exist" in text or "unable to open database file" in text or "network" in text:
        return "База временно недоступна. Проверьте доступ к сетевой папке и повторите запуск."
    if "disk i/o error" in text or "disk io error" in text:
        return "База временно недоступна из-за ошибки диска или сети. Повторите запуск позже."
    return "Не удалось проверить базу данных. Работа временно недоступна. Сообщите ответственному."


def _lock_timeout_user_message(reason: str) -> str:
    text = str(reason or "").lower()
    if "recovery lock" in text:
        return "База сейчас восстанавливается другим клиентом. Повторите запуск через несколько минут."
    return "База сейчас занята другим процессом. Повторите запуск через несколько минут."


def _is_missing_db_file(reason: str) -> bool:
    text = str(reason or "").lower()
    return "database file does not exist" in text


def _startup_access_category(reason: str, *, confirmed_corruption: bool = False) -> str:
    if _is_missing_db_file(reason):
        return "missing_db"
    if _is_retryable_availability_error(reason):
        return "locked_busy"
    if confirmed_corruption or _is_confirmed_corruption(reason):
        return "corruption"
    category = classify_database_access_error(RuntimeError(str(reason or "")))
    if category == "network_unavailable":
        return "network_unavailable"
    if category == "locked_busy":
        return "locked_busy"
    if category in {"policy_block", "schema_incompatible"}:
        return str(category)
    return "unknown"


def _is_startup_unavailable_category(category: str) -> bool:
    return str(category or "") in STARTUP_UNAVAILABLE_CATEGORIES


def startup_auto_recovery_allowed(db_path: str, failure_reason: str, *, confirmed_corruption: bool | None = None) -> bool:
    if not db_path or not os.path.isfile(db_path):
        return False
    reason = str(failure_reason or "")
    if confirmed_corruption is None:
        confirmed_corruption = _is_confirmed_corruption(reason)
    if _is_missing_db_file(reason) or _is_retryable_availability_error(reason):
        return False
    if classify_database_access_error(RuntimeError(reason)) in {"network_unavailable", "locked_busy"}:
        return False
    return bool(confirmed_corruption)


def _startup_unavailable_result(
    *,
    role: Optional[str],
    baza_dir: str,
    reason: str,
    category: str,
) -> StartupGuardResult:
    write_audit_event(
        "shared_db_startup_unavailable",
        baza_dir=baza_dir,
        role=role,
        details={"reason": reason, "category": category, "recovery_allowed": False},
    )
    return StartupGuardResult(
        ok=False,
        user_message=_availability_user_message(reason),
        technical_reason=reason,
        baza_dir=baza_dir,
    )


def _ensure_guard_dirs(baza_dir: str):
    extra_dirs = (
        os.path.join(baza_dir, "config"),
        os.path.join(baza_dir, "locks"),
        os.path.join(baza_dir, "quarantine"),
        os.path.join(baza_dir, "quarantine", "shared_db"),
        os.path.join(baza_dir, "quarantine", "snapshots"),
        os.path.join(baza_dir, "logs"),
        os.path.join(baza_dir, "backups"),
        os.path.join(baza_dir, "backups", "valid"),
        os.path.join(baza_dir, "snapshots"),
        os.path.join(baza_dir, "backup_health"),
        os.path.join(baza_dir, "backup_health", "invalid_backups"),
    )
    required_dirs = list(dict.fromkeys([*get_required_baza_paths(baza_dir), *extra_dirs]))
    if is_compiled():
        for path in required_dirs:
            if not os.path.isdir(path):
                raise FileNotFoundError(f"Required shared directory is unavailable: {path}")
    else:
        for path in required_dirs:
            os.makedirs(path, exist_ok=True)
    mark_startup_baza_paths_validated(baza_dir, [baza_dir, *required_dirs])


def _default_client_policy() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "min_client_version": REQUIRED_CLIENT_POLICY_VERSION,
        "required_db_profile": NETWORK_SAFE_DB_PROFILE,
        "wal_allowed_on_shared_db": False,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def _policy_io(operation, action):
    # Windows reports an open destination as ACCESS_DENIED and a held
    # source as SHARING_VIOLATION. Never fall back to writing in place.
    for attempt in range(len(_POLICY_RETRY_DELAYS) + 1):
        try:
            return action()
        except OSError as exc:
            code = getattr(exc, "winerror", None)
            if code not in (5, 32, 33) or attempt == len(_POLICY_RETRY_DELAYS):
                raise
            event("client_policy_retry", operation=operation, winerror=code, attempt=attempt + 1)
            (startup_access_waiter() or time.sleep)(_POLICY_RETRY_DELAYS[attempt])


def _write_client_policy_atomically(policy_path: str, policy: dict[str, Any]) -> None:
    """Keep the last complete access policy if writing/replacing its successor fails."""
    parent = os.path.dirname(os.path.abspath(policy_path))
    os.makedirs(parent, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=parent,
            prefix=".client_policy_", suffix=".tmp", delete=False,
        ) as fh:
            temporary_path = fh.name
            json.dump(policy, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        _policy_io("replace", partial(os.replace, temporary_path, policy_path))
    except BaseException:
        if temporary_path is not None:
            try:
                _policy_io("cleanup", partial(os.remove, temporary_path))
            except FileNotFoundError:
                pass
            except (OSError, StartupCheckAborted) as cleanup:
                event("client_policy_cleanup_failed", winerror=getattr(cleanup, "winerror", None))
        raise


@contextmanager
def _client_policy_write_lock(policy_path: str):
    """Serialize policy RMW only; never acquire a DB lock inside this scope.

    Migrations may already own db.lock. Startup repair releases this separate
    lock before any DB access, so there is no reverse lock order. FileWriteLock
    recovers only independently proven dead local owners, never by lock age.
    """
    lock = FileWriteLock(os.path.abspath(policy_path) + ".lock")
    owner = f"{socket.gethostname()}:{os.getpid()}:client_policy"
    deadline = time.monotonic() + CLIENT_POLICY_LOCK_WAIT_SEC
    while not lock.acquire(owner_id=owner, source="client_policy_update"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StartupPolicyError("Политика доступа к базе занята. Повторите запуск программы.")
        (startup_access_waiter() or time.sleep)(min(CLIENT_POLICY_LOCK_RETRY_SEC, remaining))
    try:
        yield
    finally:
        if not lock.release():
            raise StartupPolicyError("Не удалось освободить блокировку политики доступа к базе.")


def _read_client_policy(policy_path: str) -> tuple[dict[str, Any], bool]:
    def read():
        with open(policy_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    try:
        policy = _policy_io("read", read)
    except FileNotFoundError:
        return _default_client_policy(), True
    if not isinstance(policy, dict):
        raise StartupPolicyError("Политика доступа к базе повреждена. Работа заблокирована.")
    return policy, False


def _complete_client_policy(policy: dict[str, Any]) -> bool:
    changed = False
    for key, default in (
        ("schema_version", 1),
        ("required_db_profile", NETWORK_SAFE_DB_PROFILE),
        ("min_client_version", REQUIRED_CLIENT_POLICY_VERSION),
    ):
        if not policy.get(key):
            policy[key] = default
            changed = True
    if "wal_allowed_on_shared_db" not in policy:
        policy["wal_allowed_on_shared_db"] = False
        changed = True
    return changed


def initialize_client_policy_for_new_database(policy_path: str) -> None:
    from rem_card.app.client_build_profile import database_upgrades_disabled

    with _client_policy_write_lock(policy_path):
        policy, missing = _read_client_policy(policy_path)
        if not missing:
            raise StartupPolicyError("В выбранной папке уже есть политика доступа к базе.")
        if database_upgrades_disabled() or _compare_client_versions(
            policy["min_client_version"], SCHEMA_REQUIRED_CLIENT_VERSION
        ) < 0:
            policy["min_client_version"] = SCHEMA_REQUIRED_CLIENT_VERSION
        _write_client_policy_atomically(policy_path, policy)


def _load_or_create_client_policy(baza_dir: str, role: Optional[str]) -> dict[str, Any]:
    from rem_card.app.client_build_profile import database_upgrades_disabled
    no_upgrades = database_upgrades_disabled()
    config_dir = os.path.join(baza_dir, "config")
    if not no_upgrades:
        os.makedirs(config_dir, exist_ok=True)
    policy_path = os.path.join(config_dir, "client_policy.json")

    # Complete policies remain an atomic-read fast path with no lock-file IO.
    policy, created = _read_client_policy(policy_path)
    changed = _complete_client_policy(policy)
    if (created or changed) and not no_upgrades:
        with _client_policy_write_lock(policy_path):
            # Another client may have raised the floor after the initial read.
            # Never repair or create from that stale snapshot.
            policy, created = _read_client_policy(policy_path)
            changed = _complete_client_policy(policy)
            if created or changed:
                _write_client_policy_atomically(policy_path, policy)
    if created and not no_upgrades:
        write_audit_event(
            "client_policy_created",
            baza_dir=baza_dir,
            role=role,
            details={"policy_path": policy_path, "required_db_profile": NETWORK_SAFE_DB_PROFILE},
        )

    min_version = _validate_client_policy(policy)
    write_audit_event(
        "client_policy_loaded",
        baza_dir=baza_dir,
        role=role,
        details={"policy_path": policy_path, "min_client_version": min_version},
    )
    return policy


def _validate_client_policy(policy: dict[str, Any]) -> str:
    min_version = str(policy.get("min_client_version") or REQUIRED_CLIENT_POLICY_VERSION)
    if _compare_client_versions(APP_VERSION, min_version) < 0:
        raise StartupPolicyError("Версия программы устарела. Работа с базой заблокирована. Обновите программу.")

    if str(policy.get("required_db_profile") or "").strip() != NETWORK_SAFE_DB_PROFILE:
        raise StartupPolicyError("Профиль доступа к базе не соответствует требованиям. Обновите программу.")

    if bool(policy.get("wal_allowed_on_shared_db")):
        raise StartupPolicyError("Работа заблокирована: WAL для сетевой базы запрещён.")

    return min_version


def update_client_policy_min_version(
    policy_path: str,
    min_client_version: str,
    *,
    role: Optional[str] = None,
    baza_dir: Optional[str] = None,
    reason: str = "schema_migration",
) -> bool:
    from rem_card.app.client_build_profile import database_upgrades_disabled
    if database_upgrades_disabled():
        return False
    with _client_policy_write_lock(policy_path):
        policy, created = _read_client_policy(policy_path)
        changed = _complete_client_policy(policy) or created
        _validate_client_policy(policy)
        target = str(min_client_version or REQUIRED_CLIENT_POLICY_VERSION)
        if _compare_client_versions(target, SCHEMA_REQUIRED_CLIENT_VERSION) < 0:
            target = SCHEMA_REQUIRED_CLIENT_VERSION
        current = str(policy.get("min_client_version") or "")
        if not current or _compare_client_versions(current, target) < 0:
            policy["min_client_version"] = target
            policy["min_client_version_updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            policy["min_client_version_reason"] = reason
            changed = True
        if changed:
            _write_client_policy_atomically(policy_path, policy)
    if changed:
        write_audit_event(
            "client_policy_min_version_updated",
            baza_dir=baza_dir,
            role=role,
            details={
                "policy_path": policy_path,
                "min_client_version": policy.get("min_client_version"),
                "reason": reason,
            },
        )
    return changed


@measured("startup_lock_acquire")
def _acquire_lock_with_wait(
    lock_path: str,
    *,
    stale_timeout_sec: float,
    wait_sec: float,
    owner_id: str,
    source: str,
    role: Optional[str],
    baza_dir: str,
    wait_retry: Callable[[float], None] | None = None,
) -> tuple[FileWriteLock, _LockHeartbeat]:
    wait_retry = wait_retry or startup_access_waiter()
    lock = FileWriteLock(lock_path, stale_timeout_sec=stale_timeout_sec)
    deadline = time.monotonic() + max(1.0, wait_sec)
    last_log = 0.0
    while time.monotonic() < deadline:
        _remove_stale_startup_lock_if_needed(
            lock_path,
            stale_timeout_sec=stale_timeout_sec,
            source=source,
            role=role,
            baza_dir=baza_dir,
        )
        if lock.acquire(owner_id=owner_id, source=source):
            heartbeat = _LockHeartbeat(lock, role=role, source=source)
            try:
                heartbeat.start()
                write_audit_event(
                    f"{source}_lock_acquired",
                    baza_dir=baza_dir,
                    role=role,
                    details={"lock_path": lock_path},
                )
            except BaseException:
                _release_lock(lock, heartbeat)
                raise
            return lock, heartbeat
        if (source == "db_profile" and role in {"doctor", "nurse"}
                and wait_for_schema_migration(lock_path, timeout=deadline - time.monotonic())):
            raise _RecheckAfterMigration()
        now = time.time()
        if now - last_log >= 10:
            last_log = now
            write_audit_event(
                f"{source}_lock_wait",
                baza_dir=baza_dir,
                role=role,
                details={"lock_path": lock_path},
            )
        (wait_retry or time.sleep)(min(2.0, max(0.0, deadline - time.monotonic())))
    raise TimeoutError(f"Could not acquire {source} lock: {lock_path}")


def _remove_stale_startup_lock_if_needed(
    lock_path: str,
    *,
    stale_timeout_sec: float,
    source: str,
    role: Optional[str],
    baza_dir: str,
):
    # Persistent db.lock is never removed. Other startup locks still use
    # owner-checked cleanup of abandoned marker files.
    if is_persistent_db_lock(lock_path):
        return
    lock = FileWriteLock(
        lock_path, stale_timeout_sec=stale_timeout_sec,
        allow_expired_lease_cleanup=False, allow_legacy_replica_cleanup=False,
    )
    if lock.cleanup_abandoned(source=f"startup:{source}"):
        write_audit_event(
            f"abandoned_{source}_lock_recovered", baza_dir=baza_dir, role=role,
            details={"lock_path": lock_path, "policy": "verified_dead_local_owner"},
        )


def _release_lock(lock: Optional[FileWriteLock], heartbeat: Optional[_LockHeartbeat]):
    try:
        if heartbeat:
            heartbeat.stop()
    finally:
        if lock:
            lock.release()


@measured("startup_database_check")
def _check_quick(db_path: str) -> tuple[bool, str, bool]:
    from rem_card.app.startup_check_worker import current_startup_check_runner
    from rem_card.app.startup_diagnostics import startup_span
    with startup_span("startup_database_check", target="central_medical"):
        runner = current_startup_check_runner()
        return runner(db_path) if runner else _check_quick_direct(db_path)


def _check_quick_direct(
    db_path: str, *, capture_admission=False, writer_lock_path: str | None = None,
) -> tuple[bool, str, bool]:
    from rem_card.app.startup_diagnostics import startup_span
    if not os.path.exists(db_path):
        return False, "database file does not exist", False
    conn = None
    writer_detected = False
    probe_error = None
    try:
        uri = build_sqlite_file_uri(db_path, mode="ro")
        with startup_span("startup_database_open", target="central_medical"):
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None, timeout=5.0)
        with startup_span("startup_connection_configure", target="central_medical"):
            configure_connection(conn, readonly=True, profile="network")
        try:
            event("startup_database_metadata", size_bytes=os.path.getsize(db_path))
        except OSError:
            pass
        admission_state = None
        if capture_admission:
            conn.execute("BEGIN")
            try:
                admission_state = role_admission.read_admission_state(conn, db_path)
            except Exception:
                # Unsupported identity/metadata disables reuse, not the full scan.
                pass
        if writer_lock_path is not None:
            from rem_card.app.local_replica_worker import WRITER_LOCK_PROBE_INTERVAL_SEC

            next_writer_probe = float("-inf")

            def yield_to_writer() -> int:
                nonlocal next_writer_probe, writer_detected, probe_error
                if time.monotonic() >= next_writer_probe:
                    try:
                        writer_detected = db_writer_busy(writer_lock_path)
                    except OSError as exc:
                        # SQLite translates exceptions in progress callbacks to
                        # SQLITE_INTERRUPT. Keep the actual access failure.
                        probe_error = exc
                        return 1
                    next_writer_probe = time.monotonic() + WRITER_LOCK_PROBE_INTERVAL_SEC
                return int(writer_detected)

            conn.set_progress_handler(yield_to_writer, 1000)
        with startup_span("sqlite_quick_check", target="central_medical"):
            ok, result = run_quick_check(conn)
        if ok and admission_state:
            try:
                if role_admission.file_identity(db_path) == admission_state["identity"]:
                    return True, json.dumps(admission_state), False
            except Exception:
                pass
        return ok, result, not ok
    except Exception as exc:
        if probe_error is not None:
            return False, f"writer lock unavailable: {probe_error}", False
        if (writer_detected and isinstance(exc, sqlite3.Error)
                and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT):
            from rem_card.app.startup_snapshot import _WRITER_BUSY

            return _WRITER_BUSY
        reason = str(exc)
        return False, reason, _is_confirmed_corruption(reason)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _check_quick_with_retries(
    db_path: str,
    *,
    baza_dir: str,
    role: Optional[str],
    attempts: int = 3,
    under_writer_lock: bool = False,
) -> tuple[bool, str, bool]:
    from rem_card.app.startup_check_worker import current_startup_check_runner

    runner = current_startup_check_runner()
    # A worker making a snapshot would yield to the lock held by its own
    # parent. Recovery needs a direct read of the source under that lock.
    check = getattr(runner, "recheck_under_writer", _check_quick) if under_writer_lock else _check_quick
    attempt = 0
    while True:
        attempt += 1
        ok, result, confirmed_corruption = check(db_path)
        if ok or confirmed_corruption or not _is_retryable_availability_error(result):
            return ok, result, confirmed_corruption
        if (not under_writer_lock and role in {"doctor", "nurse"}
                and wait_for_schema_migration(os.path.join(os.path.dirname(db_path), "db.lock"))):
            raise _RecheckAfterMigration()
        if attempt >= attempts:
            return ok, result, confirmed_corruption
        write_audit_event(
            "db_guard_retry",
            baza_dir=baza_dir,
            role=role,
            details={"db_path": db_path, "attempt": attempt, "reason": result},
        )
        (startup_access_waiter() or time.sleep)(2.0)


def _publish_startup_quickcheck_result(db_path: str, *, check_mode="full", full_checked_at_epoch=None) -> None:
    try:
        stat_result = os.stat(db_path)
        checked_at_epoch = time.time()
        if full_checked_at_epoch is None and check_mode == "full":
            full_checked_at_epoch = checked_at_epoch
        os.environ[STARTUP_GUARD_QUICKCHECK_ENV] = json.dumps(
            {
                "result": "ok",
                "pid": os.getpid(),
                "checked_at_epoch": checked_at_epoch,
                "check_mode": check_mode,
                "full_checked_at_epoch": full_checked_at_epoch,
                "db_path_norm": os.path.normcase(os.path.abspath(db_path)),
                "size_bytes": int(stat_result.st_size),
                "mtime_ns": int(
                    getattr(
                        stat_result,
                        "st_mtime_ns",
                        int(stat_result.st_mtime * 1_000_000_000),
                    )
                ),
                "db_profile": NETWORK_SAFE_DB_PROFILE,
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )
    except Exception:
        os.environ.pop(STARTUP_GUARD_QUICKCHECK_ENV, None)


def _startup_full_check_times(runner, db_path, *, baza_dir, role):
    """An expired cached receipt requests a real full scan, not a login error."""
    original = getattr(runner, "full_checked_at_epoch", None)
    if original is None:
        return None, time.monotonic(), time.time()
    try:
        checked_epoch = float(original)
        return None, role_admission.monotonic_full_check_time(checked_epoch), checked_epoch
    except (ValueError, TypeError):
        return _retry_full_startup_check(runner, db_path, baza_dir=baza_dir, role=role)


def _retry_full_startup_check(runner, db_path, *, baza_dir, role):
    previous = getattr(runner, "force_full_scan", False)
    if runner is not None:
        runner.force_full_scan = True
    try:
        outcome = _check_quick_with_retries(db_path, baza_dir=baza_dir, role=role)
    finally:
        if runner is not None:
            runner.force_full_scan = previous
    after = getattr(runner, "full_checked_at_epoch", None)
    if outcome[0] and after is not None:
        try:
            return outcome, role_admission.monotonic_full_check_time(float(after)), float(after)
        except (ValueError, TypeError):
            outcome = (False, "expired startup receipt after full-check retry", False)
    return outcome, time.monotonic(), time.time()


def _startup_scan_expired(checked_monotonic, checked_epoch):
    return (not 0 <= time.monotonic() - checked_monotonic < role_admission.ADMISSION_TTL_SEC
            or not 0 <= time.time() - checked_epoch < role_admission.ADMISSION_TTL_SEC)


def _confirm_startup_state(db_path, admission_probe, state, generation):
    current = admission_probe(db_path)
    if generation != role_admission.admission_generation():
        return False
    if current == state:
        return True
    # A fast migration can finish between releasing db_profile and the
    # confirmation probe. Never carry the old snapshot across this boundary.
    if current and current["identity"] == state["identity"] and any(
            current.get(key) != state.get(key) for key in ("migration", "revision")):
        raise _RecheckAfterMigration()
    if current is None and wait_for_schema_migration(os.path.join(os.path.dirname(db_path), "db.lock")):
        raise _RecheckAfterMigration()
    return False


def _remember_startup_admission(runner, db_path, admission_probe, *, generation,
                                checked_monotonic, checked_at_epoch):
    state = getattr(runner, "admission_receipt", None)
    if not state:
        return
    snapshot = getattr(runner, "startup_snapshot", None)
    requires_confirmation = snapshot or getattr(runner, "requires_confirmation", False)
    try:
        identity_matches = role_admission.file_identity(db_path) == state["identity"]
        if requires_confirmation and (not identity_matches or not _confirm_startup_state(
                db_path, admission_probe, state, generation)):
            raise RuntimeError("Состояние базы изменилось во время подготовки. Повторите вход.")
        if not identity_matches:
            return
        role_admission.remember_full_scan(
            state, generation=generation, checked_monotonic=checked_monotonic,
            checked_at_epoch=checked_at_epoch, snapshot=snapshot)
        registered, _ = role_admission.recent_admission(db_path)
        if snapshot and registered and registered.get("snapshot") is snapshot:
            runner.startup_snapshot = None
    except OSError:
        if requires_confirmation:
            raise


def _admission_handoff_mode(runner, receipt, reused):
    if reused:
        return "recent"
    if getattr(runner, "requires_confirmation", False):
        return "snapshot" if receipt and receipt.get("snapshot") else "admission"
    return "full"


def _apply_network_safe_profile(db_path: str) -> dict[str, Any]:
    conn = None
    try:
        uri = build_sqlite_file_uri(db_path, mode="rw")
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None, timeout=10.0)
        configure_connection(conn, profile="network")
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
        mmap_size = conn.execute("PRAGMA mmap_size").fetchone()[0]
        return {
            "db_profile": NETWORK_SAFE_DB_PROFILE,
            "journal_mode": str(journal_mode).upper(),
            "synchronous": synchronous,
            "mmap_size": mmap_size,
        }
    finally:
        if conn:
            conn.close()


def _apply_network_safe_profile_with_lock(
    *,
    baza_dir: str,
    db_path: str,
    role: Optional[str],
    owner_id: str,
) -> dict[str, Any]:
    db_lock = None
    db_heartbeat = None
    try:
        with startup_span("db_guard_profile_lock"):
            db_lock, db_heartbeat = _acquire_lock_with_wait(
                os.path.join(baza_dir, "archiv", "db.lock"),
                stale_timeout_sec=120,
                wait_sec=DB_LOCK_WAIT_SEC,
                owner_id=owner_id,
                source="db_profile",
                role=role,
                baza_dir=baza_dir,
            )
        with startup_span("db_guard_apply_profile"):
            db_lock.assert_owned()
            profile = _apply_network_safe_profile(db_path)
        write_audit_event(
            "sqlite_pragmas_applied",
            baza_dir=baza_dir,
            role=role,
            details={"db_path": db_path, **profile},
        )
        return profile
    finally:
        _release_lock(db_lock, db_heartbeat)


def _recover_sqlite_rollback_journal(*, baza_dir, db_path, role, owner_id, runtime_deadline=None):
    """Let SQLite roll back a hot journal after proving the failure on the source."""
    from rem_card.app.startup_check_worker import current_startup_check_runner

    wait_retry = getattr(current_startup_check_runner(), "wait_recovery_lock", time.sleep)

    def timeout(default):
        if runtime_deadline is None:
            return default
        remaining = runtime_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("SQLite journal recovery deadline")
        return min(default, remaining)

    def wait(seconds):
        wait_retry(timeout(seconds if runtime_deadline is None else min(0.05, seconds)))

    recovery_lock = recovery_heartbeat = db_lock = db_heartbeat = None
    try:
        check_startup_cancelled()
        recovery_lock, recovery_heartbeat = _acquire_lock_with_wait(
            os.path.join(baza_dir, "locks", "recovery.lock"),
            stale_timeout_sec=RECOVERY_LOCK_STALE_SEC,
            wait_sec=timeout(DB_LOCK_WAIT_SEC),
            owner_id=owner_id, source="sqlite_journal_recovery", role=role, baza_dir=baza_dir,
            wait_retry=wait,
        )
        check_startup_cancelled()
        db_lock, db_heartbeat = _acquire_lock_with_wait(
            os.path.join(os.path.dirname(db_path), "db.lock"),
            stale_timeout_sec=120, wait_sec=timeout(DB_LOCK_WAIT_SEC),
            owner_id=owner_id, source="sqlite_journal_db_write", role=role, baza_dir=baza_dir,
            wait_retry=wait,
        )
        check_startup_cancelled()
        # A snapshot error can come from its local destination. Verify the exact
        # SQLite result on the current central DB while holding the writer lock.
        uri = build_sqlite_file_uri(db_path, mode="ro")
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=timeout(5.0))) as conn:
                conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            return True  # another SQLite connection already recovered it
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                return False
        check_startup_cancelled()
        db_lock.assert_owned()
        uri = build_sqlite_file_uri(db_path, mode="rw")
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout(5.0))) as conn:
            conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        write_audit_event("sqlite_rollback_journal_recovered", baza_dir=baza_dir, role=role,
                          details={"db_path": db_path})
        return True
    finally:
        try:
            _release_lock(db_lock, db_heartbeat)
        finally:
            _release_lock(recovery_lock, recovery_heartbeat)


def recover_runtime_read_journal(*, baza_dir, db_path, role, owner_id):
    """Only SQLite may roll back the existing central file. Never restore a backup here."""
    if role not in {"doctor", "nurse"} or not _same_path(db_path, get_journal_db_path(baza_dir)):
        return False
    # A peer may already have completed recovery. Avoid waiting for its
    # writer lock when a new read-only handle can confirm access directly.
    deadline = time.monotonic() + 1.0
    uri = build_sqlite_file_uri(db_path, mode="ro")
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as conn:
            conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        return True
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
            return False
    recovered = _recover_sqlite_rollback_journal(
        baza_dir=baza_dir, db_path=db_path, role=role, owner_id=owner_id,
        runtime_deadline=deadline,
    )
    if recovered:
        role_admission.invalidate_role_admission()
    return recovered


def _iter_recovery_candidates(baza_dir: str, db_path: str) -> list[str]:
    dirs = [
        os.path.join(baza_dir, "backups", "valid"),
        os.path.join(baza_dir, "backups"),
        os.path.join(baza_dir, "snapshots"),
    ]
    candidates: list[str] = []
    seen: set[str] = set()
    for directory in dirs:
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            if not name.lower().endswith(".db"):
                continue
            full_path = os.path.join(directory, name)
            if not os.path.isfile(full_path) or _same_path(full_path, db_path):
                continue
            key = os.path.normcase(os.path.abspath(full_path))
            if key in seen:
                continue
            seen.add(key)
            candidates.append(full_path)
    candidates.sort(key=os.path.getmtime, reverse=True)
    return candidates


def _quarantine_invalid_candidate(candidate: str, baza_dir: str, reason: str, role: Optional[str]):
    if not os.path.exists(candidate):
        return
    if os.path.normcase(os.path.abspath(candidate)).find(os.path.normcase(os.path.join(baza_dir, "snapshots"))) >= 0:
        target_dir = os.path.join(baza_dir, "quarantine", "snapshots")
    else:
        target_dir = os.path.join(baza_dir, "backup_health", "invalid_backups")
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, f"invalid_{_now_stamp()}_{os.path.basename(candidate)}")
    counter = 1
    while os.path.exists(target):
        target = os.path.join(target_dir, f"invalid_{_now_stamp()}_{counter}_{os.path.basename(candidate)}")
        counter += 1
    try:
        os.replace(candidate, target)
        candidate_meta = f"{candidate}.meta.json"
        if os.path.exists(candidate_meta):
            os.replace(candidate_meta, f"{target}.meta.json")
        with open(f"{target}.reason.txt", "w", encoding="utf-8") as fh:
            fh.write(f"time={datetime.now().isoformat()}\n")
            fh.write(f"source={candidate}\n")
            fh.write(f"reason={reason}\n")
        write_audit_event(
            "recovery_snapshot_rejected",
            baza_dir=baza_dir,
            role=role,
            details={"candidate": candidate, "quarantine_path": target, "reason": reason},
        )
    except Exception as exc:
        write_audit_event(
            "recovery_snapshot_rejected",
            baza_dir=baza_dir,
            role=role,
            details={"candidate": candidate, "reason": reason, "quarantine_error": str(exc)},
        )


def _select_latest_valid_source(baza_dir: str, db_path: str, role: Optional[str]) -> tuple[Optional[str], str]:
    for candidate in _iter_recovery_candidates(baza_dir, db_path):
        ok, reason = validate_sqlite_file(candidate)
        if ok:
            write_audit_event(
                "recovery_snapshot_selected",
                baza_dir=baza_dir,
                role=role,
                details={"source_path": candidate},
            )
            return candidate, "ok"
        _quarantine_invalid_candidate(candidate, baza_dir, reason, role)
    return None, "no valid backup or snapshot found"


def _quarantine_current_db(db_path: str, baza_dir: str, role: Optional[str], context: dict[str, Any]) -> str:
    quarantine_root = os.path.join(baza_dir, "quarantine", "shared_db", f"corrupted_{_now_stamp()}")
    os.makedirs(quarantine_root, exist_ok=True)

    moved: list[dict[str, str]] = []
    for suffix in ("", "-journal", "-wal", "-shm"):
        source = f"{db_path}{suffix}"
        if not os.path.exists(source):
            continue
        target = os.path.join(quarantine_root, os.path.basename(source))
        os.replace(source, target)
        moved.append({"source": source, "target": target})

    context = dict(context)
    context.update(
        {
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "db_path": db_path,
            "moved_files": moved,
        }
    )
    with open(os.path.join(quarantine_root, "recovery_context.json"), "w", encoding="utf-8") as fh:
        json.dump(context, fh, ensure_ascii=False, indent=2)

    write_audit_event(
        "quarantine_created",
        baza_dir=baza_dir,
        role=role,
        details={"quarantine_path": quarantine_root, "moved_files": moved},
    )
    return quarantine_root


def _quarantine_existing_db_sidecars(db_path: str, baza_dir: str, role: Optional[str], context: dict[str, Any]) -> str:
    existing_paths = [f"{db_path}{suffix}" for suffix in ("", "-journal", "-wal", "-shm") if os.path.exists(f"{db_path}{suffix}")]
    if not existing_paths:
        return ""
    return _quarantine_current_db(db_path, baza_dir, role, context)


def _read_lock_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        return payload if isinstance(payload, dict) else {}
    except FileNotFoundError:
        return None
    except Exception:
        return {"unreadable": True}


def _lock_owner_text(holder: dict[str, Any] | None) -> str:
    data = dict(holder or {})
    if not data.get("readable"):
        return "владелец не определён"
    host = str(data.get("holder_host") or "").strip()
    pid = data.get("holder_pid")
    source = str(data.get("holder_source") or "").strip()
    user_id = str(data.get("holder_user_id") or "").strip()
    parts = []
    if host:
        parts.append(f"компьютер {host}")
    if pid not in (None, ""):
        parts.append(f"PID {pid}")
    if source:
        parts.append(f"операция {source}")
    if user_id and user_id not in {host, str(pid or "")}:
        parts.append(f"владелец {user_id}")
    return ", ".join(parts) or "владелец не определён"


def _host_aliases() -> set[str]:
    aliases: set[str] = set()
    for value in (socket.gethostname(), socket.getfqdn(), os.environ.get("COMPUTERNAME"), os.environ.get("HOSTNAME")):
        if not value:
            continue
        host = str(value).strip().lower()
        if not host:
            continue
        aliases.add(host)
        aliases.add(host.split(".")[0])
    return aliases


def _is_local_host_value(host_value: Any) -> bool:
    if not host_value:
        return False
    host = str(host_value).strip().lower()
    if not host:
        return False
    aliases = _host_aliases()
    return host in aliases or host.split(".")[0] in aliases


def _is_pid_alive_local(pid_value: Any) -> bool:
    try:
        pid = int(pid_value)
    except Exception:
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False
    return True


def _is_current_process_lock(payload: dict[str, Any]) -> bool:
    try:
        pid = int(payload.get("pid") or -1)
    except Exception:
        return False
    return _is_local_host_value(payload.get("host")) and pid == os.getpid()


def _role_lock_is_stale(path: str, payload: dict[str, Any], stale_timeout_sec: float) -> bool:
    if payload.get("unreadable"):
        return False
    if _is_local_host_value(payload.get("host")) and not _is_pid_alive_local(payload.get("pid")):
        return True
    ts = payload.get("timestamp")
    if isinstance(ts, (int, float)) and (time.time() - float(ts)) > stale_timeout_sec:
        return True
    try:
        return (time.time() - os.path.getmtime(path)) > stale_timeout_sec
    except Exception:
        return False


def _active_other_role_locks(baza_dir: str, *, stale_timeout_sec: float = 75.0) -> list[dict[str, Any]]:
    lock_dir = os.path.join(baza_dir, "session_locks")
    if not os.path.isdir(lock_dir):
        return []

    active: list[dict[str, Any]] = []
    for name in os.listdir(lock_dir):
        if not name.lower().endswith(".lock"):
            continue
        path = os.path.join(lock_dir, name)
        payload = _read_lock_json(path)
        if not payload:
            continue
        if _is_current_process_lock(payload):
            continue
        if _role_lock_is_stale(path, payload, stale_timeout_sec):
            continue
        active.append(
            {
                "path": path,
                "role": payload.get("role") or os.path.splitext(name)[0],
                "host": payload.get("host"),
                "pid": payload.get("pid"),
                "unreadable": bool(payload.get("unreadable")),
            }
        )
    return active


def _restore_from_source(source_path: str, db_path: str, db_lock: FileWriteLock) -> str:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    temp_path = f"{db_path}.restore_tmp_{os.getpid()}_{_now_stamp()}"
    shutil.copy2(source_path, temp_path)
    ok, reason = validate_sqlite_file(temp_path)
    if not ok:
        try:
            os.remove(temp_path)
        except Exception:
            pass
        raise RuntimeError(f"selected recovery source failed temp validation: {reason}")
    db_lock.assert_owned()
    os.replace(temp_path, db_path)
    ok, reason = validate_sqlite_file(db_path)
    if not ok:
        raise RuntimeError(f"restored database failed validation: {reason}")
    return db_path


def _recover_shared_db(
    *,
    baza_dir: str,
    db_path: str,
    role: Optional[str],
    failure_reason: str,
) -> StartupGuardResult:
    if not startup_auto_recovery_allowed(db_path, failure_reason):
        category = _startup_access_category(failure_reason)
        write_audit_event(
            "shared_db_auto_recovery_blocked",
            baza_dir=baza_dir,
            role=role,
            details={
                "reason": failure_reason,
                "category": category,
                "recovery_allowed": False,
                "db_exists": os.path.isfile(db_path),
            },
        )
        return StartupGuardResult(
            ok=False,
            user_message=_availability_user_message(failure_reason),
            technical_reason=failure_reason,
            baza_dir=baza_dir,
        )

    owner_id = f"{socket.gethostname()}:{os.getpid()}:startup_db_guard"
    db_lock_path = os.path.join(baza_dir, "archiv", "db.lock")
    db_lock = None
    db_heartbeat = None
    try:
        db_lock, db_heartbeat = _acquire_lock_with_wait(
            db_lock_path,
            stale_timeout_sec=120,
            wait_sec=DB_LOCK_WAIT_SEC,
            owner_id=owner_id,
            source="db_write",
            role=role,
            baza_dir=baza_dir,
        )
        ok_after_lock, check_after_lock, confirmed_after_lock = _check_quick_with_retries(
            db_path,
            baza_dir=baza_dir,
            role=role,
            attempts=2,
            under_writer_lock=True,
        )
        if ok_after_lock:
            db_lock.assert_owned()
            profile = _apply_network_safe_profile(db_path)
            write_audit_event(
                "db_guard_ok",
                baza_dir=baza_dir,
                role=role,
                details={
                    "db_path": db_path,
                    "quick_check": "ok",
                    "after_db_lock_recheck": True,
                    **profile,
                },
            )
            return StartupGuardResult(ok=True, baza_dir=baza_dir)

        failure_reason = check_after_lock or failure_reason
        if not startup_auto_recovery_allowed(db_path, failure_reason, confirmed_corruption=confirmed_after_lock):
            write_audit_event(
                "shared_db_auto_recovery_skipped",
                baza_dir=baza_dir,
                role=role,
                details={
                    "reason": failure_reason,
                    "classification": _startup_access_category(
                        failure_reason,
                        confirmed_corruption=confirmed_after_lock,
                    ),
                },
            )
            return StartupGuardResult(
                ok=False,
                user_message=_availability_user_message(failure_reason),
                technical_reason=failure_reason,
                baza_dir=baza_dir,
            )

        active_clients = _active_other_role_locks(baza_dir)
        if active_clients:
            write_audit_event(
                "shared_db_auto_recovery_blocked",
                baza_dir=baza_dir,
                role=role,
                details={
                    "reason": "active_client",
                    "active_clients": active_clients[:5],
                    "initial_failure": failure_reason,
                },
            )
            return StartupGuardResult(
                ok=False,
                user_message="Автовосстановление базы заблокировано: другое рабочее место активно. Закройте второй клиент или выполните ручное восстановление ответственным.",
                technical_reason="active client lock present",
                baza_dir=baza_dir,
            )

        source_path, select_reason = _select_latest_valid_source(baza_dir, db_path, role)
        if not source_path:
            write_audit_event(
                "shared_db_auto_recovery_failed",
                baza_dir=baza_dir,
                role=role,
                details={"reason": select_reason, "initial_failure": failure_reason},
            )
            return StartupGuardResult(
                ok=False,
                user_message="Не найдена рабочая копия базы. Работа временно недоступна. Сообщите ответственному.",
                technical_reason=select_reason,
                baza_dir=baza_dir,
            )

        db_lock.assert_owned()
        quarantine_path = _quarantine_existing_db_sidecars(
            db_path,
            baza_dir,
            role,
            {
                "event": "shared_db_auto_recovery_start",
                "failure_reason": failure_reason,
                "selected_source": source_path,
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "role": role,
                "app_version": APP_VERSION,
            },
        )
        _restore_from_source(source_path, db_path, db_lock)
        db_lock.assert_owned()
        profile = _apply_network_safe_profile(db_path)
        write_audit_event(
            "sqlite_pragmas_applied",
            baza_dir=baza_dir,
            role=role,
            details={"db_path": db_path, **profile},
        )
        write_audit_event(
            "shared_db_auto_recovery_success",
            baza_dir=baza_dir,
            role=role,
            details={
                "restored_from": source_path,
                "quarantine_path": quarantine_path,
                "quick_check_after": "ok",
                **profile,
            },
        )
        return StartupGuardResult(
            ok=True,
            recovered=True,
            user_message="База восстановлена из последней рабочей копии. Работа продолжена.",
            restored_from=source_path,
            quarantine_path=quarantine_path,
            baza_dir=baza_dir,
        )
    except StartupCheckAborted:
        raise
    except Exception as exc:
        write_audit_event(
            "shared_db_auto_recovery_failed",
            baza_dir=baza_dir,
            role=role,
            details={"reason": str(exc), "initial_failure": failure_reason},
        )
        return StartupGuardResult(
            ok=False,
            user_message="Не удалось автоматически восстановить базу. Работа временно недоступна. Сообщите ответственному.",
            technical_reason=str(exc),
            baza_dir=baza_dir,
        )
    finally:
        _release_lock(db_lock, db_heartbeat)


def recover_shared_db_with_locks(
    *,
    baza_dir: str,
    db_path: str,
    role: Optional[str],
    failure_reason: str,
) -> StartupGuardResult:
    role_admission.invalidate_role_admission()
    if not startup_auto_recovery_allowed(db_path, failure_reason):
        category = _startup_access_category(failure_reason)
        write_audit_event(
            "shared_db_auto_recovery_blocked",
            baza_dir=baza_dir,
            role=role,
            details={
                "reason": failure_reason,
                "category": category,
                "recovery_allowed": False,
                "db_exists": os.path.isfile(db_path),
            },
        )
        return StartupGuardResult(
            ok=False,
            user_message=_availability_user_message(failure_reason),
            technical_reason=failure_reason,
            baza_dir=baza_dir,
        )

    recovery_lock = None
    recovery_heartbeat = None
    owner_id = f"{socket.gethostname()}:{os.getpid()}:startup_db_guard"
    recovery_lock_path = os.path.join(baza_dir, "locks", "recovery.lock")
    try:
        recovery_lock, recovery_heartbeat = _acquire_lock_with_wait(
            recovery_lock_path,
            stale_timeout_sec=RECOVERY_LOCK_STALE_SEC,
            wait_sec=RECOVERY_LOCK_WAIT_SEC,
            owner_id=owner_id,
            source="recovery",
            role=role,
            baza_dir=baza_dir,
        )
        return _recover_shared_db(
            baza_dir=baza_dir,
            db_path=db_path,
            role=role,
            failure_reason=failure_reason,
        )
    except TimeoutError as exc:
        write_audit_event(
            "shared_db_auto_recovery_blocked",
            baza_dir=baza_dir,
            role=role,
            details={"reason": "recovery_lock_busy", "lock_path": recovery_lock_path, "error": str(exc)},
        )
        return StartupGuardResult(
            ok=False,
            user_message=_lock_timeout_user_message(str(exc)),
            technical_reason=str(exc),
            baza_dir=baza_dir,
        )
    finally:
        _release_lock(recovery_lock, recovery_heartbeat)


def run_startup_db_guard(role: Optional[str] = None) -> StartupGuardResult:
    for _ in range(2):
        try:
            return _startup_guard_attempt(role)
        except _RecheckAfterMigration:
            check_startup_cancelled()
    raise StartupCheckAborted("migration_timeout")


def _startup_guard_attempt(role: Optional[str]) -> StartupGuardResult:
    generation = role_admission.admission_generation()
    try:
        result = _run_startup_db_guard(role, generation=generation)
        if not result.ok or result.recovered:
            role_admission.invalidate_role_admission()
        return result
    except BaseException:
        role_admission.invalidate_role_admission()
        raise
    finally:
        from rem_card.app.startup_check_worker import current_startup_check_runner
        discard = getattr(current_startup_check_runner(), "discard_snapshot", None)
        if discard:
            discard()


def _run_startup_db_guard(role: Optional[str], *, generation: int) -> StartupGuardResult:
    try:
        baza_dir = resolve_baza_dir()
    except DataPathConfigurationError as exc:
        return StartupGuardResult(ok=False, user_message=str(exc), technical_reason=str(exc))
    except Exception as exc:
        return StartupGuardResult(
            ok=False,
            user_message=(
                "Путь к папке базы недоступен. Откройте Центр управления в RemCard.exe "
                "и проверьте путь к базе."
            ),
            technical_reason=str(exc),
        )

    if not os.path.isdir(baza_dir):
        return StartupGuardResult(
            ok=False,
            user_message=f"Папка базы недоступна: {baza_dir}",
            technical_reason=f"baza dir does not exist: {baza_dir}",
            baza_dir=baza_dir,
        )

    try:
        _ensure_guard_dirs(baza_dir)
        write_audit_event("db_guard_start", baza_dir=baza_dir, role=role, details={"baza_dir": baza_dir})
        _load_or_create_client_policy(baza_dir, role)
    except StartupCheckAborted:
        raise
    except Exception as exc:
        write_audit_event(
            "db_guard_failed",
            baza_dir=baza_dir,
            role=role,
            details={"stage": "policy_or_dirs", "reason": str(exc)},
        )
        if isinstance(exc, StartupPolicyError):
            return StartupGuardResult(
                ok=False,
                user_message=str(exc),
                technical_reason=str(exc),
                baza_dir=baza_dir,
            )
        return StartupGuardResult(
            ok=False,
            user_message="Не удалось подготовить защитный контур базы. Проверьте доступ к сетевой папке.",
            technical_reason=str(exc),
            baza_dir=baza_dir,
        )

    owner_id = f"{socket.gethostname()}:{os.getpid()}:startup_db_guard"
    db_path = get_journal_db_path(baza_dir)
    rotation_lock_path = os.path.join(os.path.dirname(db_path), "db_rotation.lock")
    rotation_gate = FileWriteLock(
        rotation_lock_path,
        stale_timeout_sec=60.0,
        logger=None,
        allow_expired_lease_cleanup=True,
        allow_legacy_replica_cleanup=True,
        allow_malformed_cleanup=True,
        malformed_quarantine_dir=os.path.join(baza_dir, "quarantine", "locks"),
    )
    with startup_span("db_guard_rotation_probe"):
        rotation_acquired = rotation_gate.acquire(
            owner_id=owner_id,
            source="startup_db_guard_rotation_probe",
        )
    if not rotation_acquired:
        rotation_owner = describe_sqlite_lock_holder(rotation_lock_path)
        owner_text = _lock_owner_text(rotation_owner)
        technical_reason = (
            f"database rotation lock is active: {rotation_lock_path}; "
            f"owner={owner_text}; read_reason={rotation_owner.get('reason')}"
        )
        write_audit_event(
            "db_guard_blocked_rotation",
            baza_dir=baza_dir,
            role=role,
            details={
                "db_path": db_path,
                "rotation_lock_path": rotation_lock_path,
                "lock_owner": rotation_owner,
            },
        )
        return StartupGuardResult(
            ok=False,
            user_message=(
                "База данных сейчас обслуживается: выполняется ротация. "
                "Закройте этот запуск и повторите попытку после завершения.\n\n"
                f"Блокировка: {owner_text}."
            ),
            technical_reason=technical_reason,
            baza_dir=baza_dir,
        )
    if not rotation_gate.release():
        technical_reason = f"failed to release startup rotation probe: {rotation_lock_path}"
        write_audit_event(
            "db_guard_failed",
            baza_dir=baza_dir,
            role=role,
            details={
                "stage": "rotation_probe_release",
                "rotation_lock_path": rotation_lock_path,
            },
        )
        return StartupGuardResult(
            ok=False,
            user_message=(
                "Не удалось освободить защитную блокировку базы после проверки. "
                "Повторите запуск; если ошибка повторится, сообщите ответственному."
            ),
            technical_reason=technical_reason,
            baza_dir=baza_dir,
        )
    check_started = tick_ns()
    check_step = "admission"

    def failure_details(stage, error):
        return {"stage": stage, "reason": str(error), "step": check_step,
                "elapsed_ms": round((tick_ns() - check_started) / 1e6, 3),
                "error_class": type(error).__name__, "winerror": getattr(error, "winerror", None),
                "errno": getattr(error, "errno", None),
                "sqlite_errorcode": getattr(error, "sqlite_errorcode", None)}

    try:
        from rem_card.app.startup_check_worker import current_startup_check_runner
        from rem_card.app.startup_diagnostics import startup_event
        runner = current_startup_check_runner()
        admission_probe = getattr(runner, "admission_probe", None)
        receipt, decision = role_admission.recent_admission(db_path) if admission_probe else (None, "full_runner")
        reused = False
        if receipt:
            check_startup_cancelled()
            with startup_span("db_guard_recent_admission_probe"):
                state = admission_probe(db_path)
            check_startup_cancelled()
            reused = state == receipt["state"] and role_admission.admission_still_valid(receipt)
            if not reused:
                changed = [key for key in receipt["state"] if state and state.get(key) != receipt["state"][key]]
                decision = "changed_" + "_".join(changed) if changed else "probe_unavailable_or_admission_invalidated"
                role_admission.invalidate_role_admission()
                generation = role_admission.admission_generation()
        startup_event("startup_admission_decision", check_mode="recent" if reused else "full",
                      reason=decision, full_scan_age_sec=round(time.monotonic() - receipt["checked_monotonic"], 3) if receipt else None)
        if reused:
            ok, result, confirmed_corruption = True, "ok", False
        else:
            check_step = "quick_check"
            with startup_span("db_guard_full_admission_check"):
                ok, result, confirmed_corruption = _check_quick_with_retries(
                    db_path, baza_dir=baza_dir, role=role,
                )
        if reused:
            full_checked_monotonic = receipt["checked_monotonic"]
            full_checked_at_epoch = receipt["checked_at_epoch"]
        else:
            retry, full_checked_monotonic, full_checked_at_epoch = _startup_full_check_times(
                runner, db_path, baza_dir=baza_dir, role=role)
            if retry is not None:
                ok, result, confirmed_corruption = retry
        if (not ok and not confirmed_corruption and "readonly database" in result.casefold()
                and os.path.isfile(f"{db_path}-journal")):
            check_step = "journal_recovery"
            with startup_span("db_guard_sqlite_journal_recovery"):
                recover = partial(_recover_sqlite_rollback_journal, baza_dir=baza_dir,
                                  db_path=db_path, role=role, owner_id=owner_id)
                run_recovery = getattr(runner, "recover_rollback_journal", None)
                recovered_journal = run_recovery(recover) if run_recovery else recover()
                if recovered_journal:
                    role_admission.invalidate_role_admission()
                    generation = role_admission.admission_generation()
                    outcome, full_checked_monotonic, full_checked_at_epoch = _retry_full_startup_check(
                        runner, db_path, baza_dir=baza_dir, role=role)
                    ok, result, confirmed_corruption = outcome
        check_startup_cancelled()
        if ok:
            check_step = "network_profile"
            profile = _apply_network_safe_profile_with_lock(
                baza_dir=baza_dir,
                db_path=db_path,
                role=role,
                owner_id=owner_id,
            )
            # DatabaseManager validates the exact same fingerprint and skips a
            # second full quick_check in this process.
            check_startup_cancelled()
            if _startup_scan_expired(full_checked_monotonic, full_checked_at_epoch):
                check_step = "quick_check_retry"
                retry, full_checked_monotonic, full_checked_at_epoch = _retry_full_startup_check(
                    runner, db_path, baza_dir=baza_dir, role=role)
                ok, result, confirmed_corruption = retry
                reused = False
        if ok:
            check_step = "publish_admission"
            if not reused:
                _remember_startup_admission(runner, db_path, admission_probe, generation=generation,
                                            checked_monotonic=full_checked_monotonic,
                                            checked_at_epoch=full_checked_at_epoch)
            if generation == role_admission.admission_generation():
                current_receipt, _ = role_admission.recent_admission(db_path)
                mode = _admission_handoff_mode(runner, current_receipt, reused)
                _publish_startup_quickcheck_result(db_path, check_mode=mode,
                                                  full_checked_at_epoch=full_checked_at_epoch)
            write_audit_event(
                "db_guard_ok",
                baza_dir=baza_dir,
                role=role,
                details={"db_path": db_path, "quick_check": "recent_ok" if reused else "ok",
                         "full_checked_at_epoch": full_checked_at_epoch, **profile},
            )
            return StartupGuardResult(ok=True, baza_dir=baza_dir)

        category = _startup_access_category(result, confirmed_corruption=confirmed_corruption)
        if _is_startup_unavailable_category(category):
            write_audit_event(
                "shared_db_missing_detected" if category == "missing_db" else "shared_db_unavailable",
                baza_dir=baza_dir,
                role=role,
                details={"db_path": db_path, "reason": result, "category": category},
            )
            return _startup_unavailable_result(
                role=role,
                baza_dir=baza_dir,
                reason=result,
                category=category,
            )

        if not confirmed_corruption:
            write_audit_event(
                "shared_db_unavailable",
                baza_dir=baza_dir,
                role=role,
                details={"db_path": db_path, "reason": result},
            )
            return StartupGuardResult(
                ok=False,
                user_message=_availability_user_message(result),
                technical_reason=result,
                baza_dir=baza_dir,
            )

        write_audit_event(
            "shared_db_corrupt_detected",
            baza_dir=baza_dir,
            role=role,
            details={"db_path": db_path, "quick_check": result},
        )
        write_audit_event(
            "shared_db_auto_recovery_start",
            baza_dir=baza_dir,
            role=role,
            details={"db_path": db_path, "reason": result},
        )
        check_startup_cancelled()
        check_step = "corruption_recovery"
        return recover_shared_db_with_locks(baza_dir=baza_dir, db_path=db_path, role=role, failure_reason=result)
    except (StartupCheckAborted, _RecheckAfterMigration):
        # Cancellation/timeout is not corruption or an emergency-mode offer.
        raise
    except TimeoutError as exc:
        write_audit_event(
            "db_guard_failed",
            baza_dir=baza_dir,
            role=role,
            details=failure_details("lock", exc),
        )
        return StartupGuardResult(
            ok=False,
            user_message=_lock_timeout_user_message(str(exc)),
            technical_reason=str(exc),
            baza_dir=baza_dir,
        )
    except Exception as exc:
        write_audit_event(
            "db_guard_failed",
            baza_dir=baza_dir,
            role=role,
            details=failure_details("check_or_recovery", exc),
        )
        return StartupGuardResult(
            ok=False,
            user_message="Не удалось проверить базу данных. Работа временно недоступна. Сообщите ответственному.",
            technical_reason=str(exc),
            baza_dir=baza_dir,
        )
