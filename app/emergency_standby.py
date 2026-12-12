from __future__ import annotations

import os
import hashlib
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable

from rem_card.app.db_runtime_context import build_network_runtime_context
from rem_card.app.emergency_metadata import (
    EmergencyMetadataError,
    EmergencyStandbyMetadata,
    atomic_write_json,
    metadata_to_dict,
    read_json_file,
    standby_metadata_from_dict,
)
from rem_card.app.emergency_paths import (
    resolve_emergency_root,
    standby_dir,
    standby_generation_dir,
    standby_generation_medical_db_path,
    standby_generation_metadata_path,
    standby_generation_settings_db_path,
    standby_generations_dir,
    standby_medical_db_path,
    standby_metadata_path,
    standby_settings_db_path,
)
from rem_card.app.emergency_compatibility import emergency_metadata_compatibility_error, emergency_metadata_compatible
from rem_card.app.emergency_store import EmergencyLocalStore
from rem_card.app.emergency_validation import (
    SnapshotValidationResult,
    compute_file_hash,
    probe_medical_db_snapshot,
    probe_settings_db_snapshot,
    validate_medical_db_snapshot,
    validate_settings_db_snapshot,
)
from rem_card.app.local_metrics import record_metric
from rem_card.app.network_maintenance import find_active_network_sessions, network_maintenance_lock
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.app.sqlite_shared import SQLiteBackupDeferred, backup_connection, configure_connection, db_writer_busy
from rem_card.data.settings import settings_schema
from rem_card.app.version import APP_VERSION


DEFAULT_STANDBY_MAX_AGE_DAYS = max(1, int(float(os.environ.get("REMCARD_EMERGENCY_STANDBY_MAX_AGE_DAYS", "3"))))
DEFAULT_TEMP_MAX_AGE_HOURS = max(
    1,
    int(float(os.environ.get("REMCARD_EMERGENCY_TEMP_MAX_AGE_HOURS", "24"))),
)
MIN_EMERGENCY_STORAGE_QUOTA_BYTES = max(
    512 * 1024 * 1024,
    int(
        float(
            os.environ.get(
                "REMCARD_EMERGENCY_MIN_STORAGE_QUOTA_BYTES",
                str(5 * 1024 * 1024 * 1024),
            )
        )
    ),
)
EMERGENCY_STORAGE_PAIR_MULTIPLIER = max(
    3,
    int(float(os.environ.get("REMCARD_EMERGENCY_STORAGE_PAIR_MULTIPLIER", "6"))),
)
_SETTINGS_REUSE_PROOF_KEY = "settings_commit_proof_v1"
MEDICAL_STANDBY_BACKUP_PAGES = 128
MEDICAL_STANDBY_WRITER_PROBE_SEC = 0.1


def _source_file_identity(path: str, *, content: bool = True) -> dict:
    stat = os.stat(path)
    identity = {"path": os.path.normcase(os.path.abspath(path)),
                "device": int(stat.st_dev), "inode": int(stat.st_ino)}
    if not identity["inode"] or not identity["device"]:
        raise ValueError("source file identity is unavailable")
    if content:
        identity.update(size_bytes=int(stat.st_size), mtime_ns=int(stat.st_mtime_ns), ctime_ns=int(stat.st_ctime_ns))
    return identity


def _settings_header_proof(path: str) -> dict:
    with open(path, "rb") as handle:
        header = handle.read(100)
        stat = os.fstat(handle.fileno())
    if len(header) != 100 or header[:16] != b"SQLite format 3\0" or header[18:20] != b"\x01\x01":
        raise ValueError("source is not a rollback-mode SQLite database")
    counter = int.from_bytes(header[24:28], "big")
    valid_for = int.from_bytes(header[92:96], "big")
    page_size = int.from_bytes(header[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    page_count = int.from_bytes(header[28:32], "big")
    if (counter in (0, 0xFFFFFFFF) or counter != valid_for or page_size < 512
            or page_size > 65536 or page_size & (page_size - 1)
            or page_count * page_size != stat.st_size):
        raise ValueError("source SQLite header is not a stable committed revision")
    return {"change_counter": counter, "schema_cookie": int.from_bytes(header[40:44], "big"),
            "header_sha256": hashlib.sha256(header).hexdigest(),
            "device": int(stat.st_dev), "inode": int(stat.st_ino)}


class EmergencyStandbyError(RuntimeError):
    pass


@dataclass(frozen=True)
class EmergencyStandbyRefreshResult:
    ok: bool
    status: str
    reason: str
    metadata: EmergencyStandbyMetadata | None = None
    medical_validation: SnapshotValidationResult | None = None
    settings_validation: SnapshotValidationResult | None = None


@dataclass(frozen=True)
class StandbyAgeInfo:
    """Возраст standby-копии, пригодный и для решения, и для сообщения пользователю."""

    status: str
    updated_at: datetime | None
    age_seconds: float | None

    @property
    def is_valid(self) -> bool:
        return self.status == "valid"


def _parse_metadata_time(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def standby_metadata_age_info(
    metadata: EmergencyStandbyMetadata,
    *,
    now: datetime | None = None,
) -> StandbyAgeInfo:
    """Safely classify the standby update time without treating bad clocks as fresh data."""

    updated_text = str(metadata.updated_at or "").strip()
    created_text = str(metadata.created_at or "").strip()
    stamp = _parse_metadata_time(updated_text) if updated_text else _parse_metadata_time(created_text)
    if stamp is None:
        return StandbyAgeInfo("invalid_date", None, None)
    try:
        current = now
        if current is None:
            current = datetime.now(stamp.tzinfo) if stamp.tzinfo is not None else datetime.now()
        elif stamp.tzinfo is not None and current.tzinfo is None:
            current = current.replace(tzinfo=stamp.tzinfo)
        elif stamp.tzinfo is None and current.tzinfo is not None:
            current = current.replace(tzinfo=None)
        age_seconds = (current - stamp).total_seconds()
    except (OverflowError, TypeError, ValueError):
        return StandbyAgeInfo("invalid_date", None, None)
    if age_seconds < 0:
        return StandbyAgeInfo("future_date", stamp, None)
    return StandbyAgeInfo("valid", stamp, age_seconds)


def standby_metadata_age_seconds(metadata: EmergencyStandbyMetadata, *, now: datetime | None = None) -> float:
    age_info = standby_metadata_age_info(metadata, now=now)
    if not age_info.is_valid or age_info.age_seconds is None:
        return float("inf")
    return age_info.age_seconds


def standby_metadata_expired(
    metadata: EmergencyStandbyMetadata,
    *,
    max_age_days: int | float = DEFAULT_STANDBY_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> bool:
    age_info = standby_metadata_age_info(metadata, now=now)
    return bool(
        age_info.is_valid
        and age_info.age_seconds is not None
        and age_info.age_seconds > float(max_age_days) * 86400.0
    )


def standby_known_change_gap(
    metadata: EmergencyStandbyMetadata | None,
    *,
    last_observed_remote_change_id: int | None = None,
) -> int | None:
    """Return a known positive change-id gap, while ignoring incomplete observations."""

    if metadata is None or last_observed_remote_change_id is None:
        return None
    try:
        standby_change_id = int(metadata.remote_last_change_id)
        observed_change_id = int(last_observed_remote_change_id)
    except (TypeError, ValueError):
        return None
    gap = observed_change_id - standby_change_id
    return gap if gap > 0 else None


def _format_standby_age(age_seconds: float) -> str:
    total_minutes = max(0, int(age_seconds // 60))
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days:
        return f"{days} сут. {hours} ч."
    if hours:
        return f"{hours} ч. {minutes} мин."
    return f"{minutes} мин."


def standby_status_user_message(
    status: EmergencyStandbyRefreshResult,
    *,
    last_observed_remote_change_id: int | None = None,
    max_age_days: int | float = DEFAULT_STANDBY_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> str:
    """Build a shared Russian standby summary for startup and preflight dialogs."""

    metadata = status.metadata
    lines: list[str] = []
    age_info = None if metadata is None else standby_metadata_age_info(metadata, now=now)
    if age_info is None:
        lines.append("Аварийная копия: не найдена." if status.status == "missing"
                     else "Сведения об аварийной копии недоступны или повреждены.")
    elif age_info.status == "invalid_date":
        lines.append("Дата последнего обновления аварийной копии некорректна.")
    elif age_info.status == "future_date":
        stamp = age_info.updated_at.strftime("%d.%m.%Y %H:%M") if age_info.updated_at else "некорректна"
        lines.append(f"Дата последнего обновления аварийной копии: {stamp} (в будущем).")
    else:
        lines.append(
            "Последнее обновление аварийной копии: "
            f"{age_info.updated_at.strftime('%d.%m.%Y %H:%M')}."
        )
        lines.append(f"Возраст аварийной копии: {_format_standby_age(age_info.age_seconds or 0)}")
    lines.append(f"Допустимый возраст аварийной копии: {max_age_days:g} сут.")

    if status.status == "expired":
        lines.append("Состояние: срок актуальности аварийной копии истёк.")
    elif status.status == "missing":
        lines.append("Состояние: аварийная копия отсутствует.")
    elif status.ok:
        lines.append("Состояние: аварийная копия проверена.")
    else:
        lines.append("Состояние: аварийная копия не прошла проверку.")

    gap = standby_known_change_gap(
        metadata,
        last_observed_remote_change_id=last_observed_remote_change_id,
    )
    if gap is not None and metadata is not None:
        lines.append(
            "Известное расхождение: в копии отсутствует часть последних изменений основной базы."
        )
    return "\n".join(lines)


class EmergencyStandbyManager:
    def __init__(
        self,
        root: str | None = None,
        *,
        source_medical_db_path: str | None = None,
        source_settings_db_path: str | None = None,
        settings_required: bool = True,
        is_safe_to_refresh: Callable[[], bool] | None = None,
        medical_backup_defer_reason: Callable[[], str] | None = None,
        store: EmergencyLocalStore | None = None,
        session_locks_dir: str | None = None,
    ):
        network_context = build_network_runtime_context()
        self.root = resolve_emergency_root(root)
        self.source_medical_db_path = os.path.abspath(
            os.path.normpath(source_medical_db_path or network_context.medical_db_path)
        )
        self.source_settings_db_path = os.path.abspath(
            os.path.normpath(source_settings_db_path or network_context.settings_db_path)
        )
        self.settings_required = bool(settings_required)
        self.is_safe_to_refresh = is_safe_to_refresh or (lambda: True)
        self._medical_backup_defer_reason = medical_backup_defer_reason
        self._medical_writer_lock_path = (
            os.path.join(os.path.dirname(self.source_medical_db_path), "db.lock")
            if source_medical_db_path is not None else network_context.medical_db_lock_path
        )
        self.store = store or EmergencyLocalStore(root=self.root, settings_required=self.settings_required)
        explicit_source = source_medical_db_path is not None or source_settings_db_path is not None
        self.session_locks_dir = os.path.abspath(
            os.path.normpath(
                session_locks_dir
                or (
                    os.path.join(os.path.dirname(self.source_medical_db_path), ".maintenance_locks")
                    if explicit_source
                    else network_context.session_locks_dir
                )
            )
        )
        self._maintenance_lock = network_maintenance_lock(self.session_locks_dir)

    def probe_network_sources(self) -> EmergencyStandbyRefreshResult:
        medical_validation = probe_medical_db_snapshot(self.source_medical_db_path)
        if not medical_validation.ok:
            return EmergencyStandbyRefreshResult(
                ok=False,
                status="source_unavailable",
                reason=f"medical source is not ready: {medical_validation.reason}",
                medical_validation=medical_validation,
            )

        settings_validation = None
        if self.settings_required:
            settings_validation = probe_settings_db_snapshot(self.source_settings_db_path)
            if not settings_validation.ok:
                return EmergencyStandbyRefreshResult(
                    ok=False,
                    status="source_unavailable",
                    reason=f"settings source is not ready: {settings_validation.reason}",
                    medical_validation=medical_validation,
                    settings_validation=settings_validation,
                )

        return EmergencyStandbyRefreshResult(
            ok=True,
            status="ready",
            reason="ok",
            medical_validation=medical_validation,
            settings_validation=settings_validation,
        )

    def create_or_refresh_standby(self, *, forced: bool = False) -> EmergencyStandbyRefreshResult:
        self.store.ensure_root_dirs()
        if not self.is_safe_to_refresh():
            return EmergencyStandbyRefreshResult(ok=False, status="deferred", reason="refresh is not safe now")
        self.cleanup_expired_standby()
        storage = self.cleanup_storage()
        if storage["total_bytes"] >= storage["quota_bytes"]:
            record_metric(
                "emergency_storage_quota_blocked_refresh",
                1,
                total_bytes=storage["total_bytes"],
                quota_bytes=storage["quota_bytes"],
                protected_sessions=storage["protected_sessions"],
            )
            return EmergencyStandbyRefreshResult(
                ok=False,
                status="deferred",
                reason=(
                    "emergency_storage_quota_exceeded:"
                    f"{storage['total_bytes']}/{storage['quota_bytes']}"
                ),
            )

        source_status = self.probe_network_sources()
        if not source_status.ok:
            return source_status

        remote_last_change_id = int(source_status.medical_validation.last_change_id if source_status.medical_validation else 0)
        settings_fingerprint = (
            None
            if source_status.settings_validation is None
            else dict(source_status.settings_validation.fingerprint)
        )
        if not self.should_refresh_standby(
            remote_last_change_id,
            settings_fingerprint=settings_fingerprint,
            source_schema_version=source_status.medical_validation.schema_version if source_status.medical_validation else None,
            forced=forced,
        ):
            return EmergencyStandbyRefreshResult(
                ok=True,
                status="current",
                reason="standby is already current",
                metadata=self.store.get_latest_valid_standby(),
                medical_validation=source_status.medical_validation,
                settings_validation=source_status.settings_validation,
            )

        active_sessions = find_active_network_sessions(self.session_locks_dir)
        if active_sessions:
            roles = ",".join(sorted({item.role for item in active_sessions}))
            return EmergencyStandbyRefreshResult(
                ok=False,
                status="deferred",
                reason=f"active_network_sessions:{roles}",
            )

        lock_source = "emergency_standby_refresh"
        lock_owner = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
        if not self._maintenance_lock.acquire(lock_owner, lock_source):
            return EmergencyStandbyRefreshResult(ok=False, status="deferred", reason="network_maintenance_busy")
        try:
            active_sessions = find_active_network_sessions(self.session_locks_dir)
            if active_sessions:
                roles = ",".join(sorted({item.role for item in active_sessions}))
                return EmergencyStandbyRefreshResult(
                    ok=False,
                    status="deferred",
                    reason=f"active_network_sessions:{roles}",
                )
            # Состояние могло измениться между первым probe и получением общей lease.
            source_status = self.probe_network_sources()
            if not source_status.ok:
                return source_status
            remote_last_change_id = int(
                source_status.medical_validation.last_change_id if source_status.medical_validation else 0
            )
            settings_fingerprint = (
                None
                if source_status.settings_validation is None
                else dict(source_status.settings_validation.fingerprint)
            )
            if not self.should_refresh_standby(
                remote_last_change_id,
                settings_fingerprint=settings_fingerprint,
                source_schema_version=(
                    source_status.medical_validation.schema_version if source_status.medical_validation else None
                ),
                forced=forced,
            ):
                return EmergencyStandbyRefreshResult(
                    ok=True,
                    status="current",
                    reason="standby is already current",
                    metadata=self.store.get_latest_valid_standby(),
                    medical_validation=source_status.medical_validation,
                    settings_validation=source_status.settings_validation,
                )
            return self._refresh_pair(source_status)
        finally:
            self._maintenance_lock.release()

    def refresh_medical_standby(self) -> EmergencyStandbyRefreshResult:
        return self.create_or_refresh_standby(forced=True)

    def refresh_settings_standby(self) -> EmergencyStandbyRefreshResult:
        return self.create_or_refresh_standby(forced=True)

    def validate_standby(self) -> EmergencyStandbyRefreshResult:
        try:
            metadata = self.store.read_standby_metadata()
        except EmergencyMetadataError as exc:
            status = "missing" if "не найдена" in str(exc).lower() else "metadata_error"
            return EmergencyStandbyRefreshResult(ok=False, status=status, reason=str(exc))
        age_info = standby_metadata_age_info(metadata)
        if age_info.status == "invalid_date":
            return EmergencyStandbyRefreshResult(
                ok=False,
                status="invalid",
                reason="standby updated_at is invalid",
                metadata=metadata,
            )
        if age_info.status == "future_date":
            return EmergencyStandbyRefreshResult(
                ok=False,
                status="invalid",
                reason="standby updated_at is in the future",
                metadata=metadata,
            )
        if standby_metadata_expired(metadata):
            return EmergencyStandbyRefreshResult(
                ok=False,
                status="expired",
                reason=f"standby is older than {DEFAULT_STANDBY_MAX_AGE_DAYS} days",
                metadata=metadata,
            )

        generation_error = self._standby_generation_error(metadata)
        if generation_error:
            return EmergencyStandbyRefreshResult(ok=False, status="invalid", reason=generation_error, metadata=metadata)

        compatibility_error = emergency_metadata_compatibility_error(metadata)
        if compatibility_error:
            return EmergencyStandbyRefreshResult(ok=False, status="invalid", reason=compatibility_error, metadata=metadata)

        medical_validation = validate_medical_db_snapshot(metadata.medical_db_path)
        settings_validation = None
        if self.settings_required:
            if not metadata.settings_db_path:
                return EmergencyStandbyRefreshResult(
                    ok=False,
                    status="invalid",
                    reason="settings standby path is missing",
                    metadata=metadata,
                    medical_validation=medical_validation,
                )
            settings_validation = validate_settings_db_snapshot(metadata.settings_db_path)

        ok = medical_validation.ok and (settings_validation.ok if settings_validation else True)
        hash_error = self._standby_hash_error(metadata, medical_validation, settings_validation)
        if hash_error:
            ok = False
        if metadata.validation_status not in {"ok", "valid"}:
            ok = False
        return EmergencyStandbyRefreshResult(
            ok=ok,
            status="valid" if ok else "invalid",
            reason="ok" if ok else hash_error or metadata.validation_error or medical_validation.reason,
            metadata=metadata,
            medical_validation=medical_validation,
            settings_validation=settings_validation,
        )

    def get_standby_status(self) -> EmergencyStandbyRefreshResult:
        return self.validate_standby()

    def _standby_generation_error(self, metadata: EmergencyStandbyMetadata) -> str:
        generation_id = str(getattr(metadata, "generation_id", "") or "").strip()
        generation_dir_value = str(getattr(metadata, "generation_dir", "") or "").strip()
        if not generation_id and not generation_dir_value:
            return ""
        expected_dir = os.path.abspath(standby_generation_dir(self.root, generation_id)) if generation_id else ""
        actual_dir = os.path.abspath(os.path.normpath(generation_dir_value)) if generation_dir_value else expected_dir
        if not generation_id:
            return "standby generation_id is missing"
        if os.path.normcase(actual_dir) != os.path.normcase(expected_dir):
            return "standby generation_dir mismatch"
        paths = [str(metadata.medical_db_path or "")]
        if self.settings_required:
            paths.append(str(metadata.settings_db_path or ""))
        for path in paths:
            try:
                path_abs = os.path.normcase(os.path.abspath(os.path.normpath(path)))
                root_abs = os.path.normcase(expected_dir)
                if os.path.commonpath([path_abs, root_abs]) != root_abs:
                    return "standby file is outside metadata generation"
            except Exception:
                return "standby generation path is invalid"
        generation_metadata = standby_generation_metadata_path(self.root, generation_id)
        if not os.path.isfile(generation_metadata):
            return "standby generation metadata is missing"
        return ""

    @staticmethod
    def _standby_hash_error(
        metadata: EmergencyStandbyMetadata,
        medical_validation: SnapshotValidationResult,
        settings_validation: SnapshotValidationResult | None,
    ) -> str:
        if medical_validation.ok:
            if metadata.medical_db_hash and metadata.medical_db_hash != medical_validation.file_hash:
                return "medical standby hash mismatch"
            if int(metadata.medical_db_size or 0) != int(medical_validation.file_size or 0):
                return "medical standby size mismatch"
        if settings_validation and settings_validation.ok:
            if metadata.settings_db_hash and metadata.settings_db_hash != settings_validation.file_hash:
                return "settings standby hash mismatch"
            if metadata.settings_db_size is not None and int(metadata.settings_db_size or 0) != int(settings_validation.file_size or 0):
                return "settings standby size mismatch"
        return ""

    def should_refresh_standby(
        self,
        current_remote_last_change_id: int,
        *,
        settings_fingerprint: dict | None = None,
        source_schema_version: int | None = None,
        forced: bool = False,
    ) -> bool:
        if forced:
            return True
        if not self.is_safe_to_refresh():
            return False
        metadata = self.store.get_latest_valid_standby()
        if metadata is None:
            return True
        if not standby_metadata_age_info(metadata).is_valid:
            return True
        if standby_metadata_expired(metadata):
            return True
        if int(current_remote_last_change_id or 0) > int(metadata.remote_last_change_id or 0):
            return True
        if source_schema_version is not None and int(source_schema_version or 0) != int(metadata.schema_version or 0):
            return True
        if not emergency_metadata_compatible(metadata):
            return True
        old_settings_fingerprint = dict(metadata.source_settings_fingerprint or {})
        old_settings_fingerprint.pop(_SETTINGS_REUSE_PROOF_KEY, None)
        if settings_fingerprint is not None:
            current_settings_fingerprint = dict(settings_fingerprint)
            current_settings_fingerprint.pop(_SETTINGS_REUSE_PROOF_KEY, None)
            if current_settings_fingerprint != old_settings_fingerprint:
                return True
        return False

    def mark_standby_invalid(self, reason: str) -> EmergencyStandbyRefreshResult:
        try:
            metadata = self.store.read_standby_metadata()
        except EmergencyMetadataError as exc:
            return EmergencyStandbyRefreshResult(ok=False, status="metadata_error", reason=str(exc))
        invalid = replace(metadata, validation_status="invalid", validation_error=str(reason or "invalid"))
        self.store.write_standby_metadata(invalid)
        return EmergencyStandbyRefreshResult(ok=False, status="invalid", reason=str(reason or "invalid"), metadata=invalid)

    def cleanup_failed_temp_files(
        self,
        *,
        max_age_hours: int | float = DEFAULT_TEMP_MAX_AGE_HOURS,
        now_ts: float | None = None,
    ) -> int:
        cleanup_count = 0
        directory = standby_dir(self.root)
        if not os.path.isdir(directory):
            return 0
        cutoff = (time.time() if now_ts is None else float(now_ts)) - (
            max(1.0, float(max_age_hours)) * 3600.0
        )
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            try:
                if os.path.getmtime(path) > cutoff:
                    continue
                if name.startswith(".staging.") and os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                    cleanup_count += 1
                elif ".tmp." in name and name.endswith(".db"):
                    os.remove(path)
                    cleanup_count += 1
            except OSError:
                pass
        return cleanup_count

    @staticmethod
    def _directory_size(path: str) -> int:
        return EmergencyLocalStore._directory_size(path)

    def _read_generation_metadata(
        self,
        generation_path: str,
    ) -> EmergencyStandbyMetadata | None:
        metadata_path = os.path.join(
            generation_path,
            os.path.basename(standby_metadata_path(self.root)),
        )
        try:
            metadata = standby_metadata_from_dict(read_json_file(metadata_path))
        except Exception:
            return None
        if metadata.validation_status not in {"ok", "valid"}:
            return None
        if not os.path.isfile(metadata.medical_db_path):
            return None
        if (
            self.settings_required
            and (
                not metadata.settings_db_path
                or not os.path.isfile(metadata.settings_db_path)
            )
        ):
            return None
        return metadata

    def cleanup_standby_generations(
        self,
        *,
        preferred_previous_generation_id: str | None = None,
    ) -> dict[str, int]:
        generations_root = standby_generations_dir(self.root)
        result = {"removed_generations": 0, "removed_bytes": 0}
        if not os.path.isdir(generations_root):
            return result
        try:
            current = self.store.read_standby_metadata()
            current_generation_id = str(current.generation_id or "")
        except EmergencyMetadataError:
            current_generation_id = ""

        candidates = []
        for entry in os.scandir(generations_root):
            if (
                not entry.name.startswith("gen_")
                or not entry.is_dir(follow_symlinks=False)
            ):
                continue
            try:
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                mtime = 0.0
            candidates.append((entry.name, entry.path, mtime))

        protected = {current_generation_id} if current_generation_id else set()
        previous_id = str(preferred_previous_generation_id or "")
        by_id = {item[0]: item for item in candidates}
        if current_generation_id:
            if (
                previous_id
                and previous_id != current_generation_id
                and previous_id in by_id
                and self._read_generation_metadata(by_id[previous_id][1])
                is not None
            ):
                protected.add(previous_id)
            else:
                for generation_id, path, _mtime in sorted(
                    candidates,
                    key=lambda item: item[2],
                    reverse=True,
                ):
                    if generation_id == current_generation_id:
                        continue
                    if self._read_generation_metadata(path) is not None:
                        protected.add(generation_id)
                        break

        for generation_id, path, _mtime in candidates:
            if generation_id in protected:
                continue
            removed_bytes = self._directory_size(path)
            try:
                shutil.rmtree(path)
            except OSError:
                continue
            result["removed_generations"] += 1
            result["removed_bytes"] += removed_bytes
        return result

    def _storage_quota_bytes(self) -> int:
        metadata = self.store.get_latest_valid_standby()
        pair_size = 0
        if metadata is not None:
            pair_size = int(metadata.medical_db_size or 0) + int(
                metadata.settings_db_size or 0
            )
        return max(
            MIN_EMERGENCY_STORAGE_QUOTA_BYTES,
            pair_size * EMERGENCY_STORAGE_PAIR_MULTIPLIER,
        )

    def cleanup_storage(
        self,
        *,
        preferred_previous_generation_id: str | None = None,
    ) -> dict[str, int]:
        cleanup_errors = 0
        try:
            temp_removed = self.cleanup_failed_temp_files()
        except Exception:
            temp_removed = 0
            cleanup_errors += 1
        try:
            generations = self.cleanup_standby_generations(
                preferred_previous_generation_id=preferred_previous_generation_id,
            )
        except Exception:
            generations = {"removed_generations": 0, "removed_bytes": 0}
            cleanup_errors += 1
        try:
            sessions = self.store.cleanup_completed_archived_sessions()
        except Exception:
            sessions = {
                "removed_sessions": 0,
                "removed_bytes": 0,
                "protected_sessions": 0,
            }
            cleanup_errors += 1
        try:
            total_bytes = self._directory_size(self.root)
        except Exception:
            total_bytes = 0
            cleanup_errors += 1
        try:
            quota_bytes = self._storage_quota_bytes()
        except Exception:
            quota_bytes = MIN_EMERGENCY_STORAGE_QUOTA_BYTES
            cleanup_errors += 1
        result = {
            "temp_removed": temp_removed,
            "removed_generations": generations["removed_generations"],
            "removed_generation_bytes": generations["removed_bytes"],
            "removed_sessions": sessions["removed_sessions"],
            "removed_session_bytes": sessions["removed_bytes"],
            "protected_sessions": sessions["protected_sessions"],
            "total_bytes": total_bytes,
            "quota_bytes": quota_bytes,
            "cleanup_errors": cleanup_errors,
        }
        if (
            temp_removed
            or result["removed_generations"]
            or result["removed_sessions"]
            or cleanup_errors
            or total_bytes >= int(quota_bytes * 0.7)
        ):
            record_metric(
                "emergency_storage_cleanup",
                1,
                **result,
            )
        return result

    def cleanup_expired_standby(self) -> int:
        try:
            metadata = self.store.read_standby_metadata()
        except EmergencyMetadataError:
            return 0
        if not standby_metadata_expired(metadata):
            return 0
        return self.store.delete_standby_files(metadata)

    def _refresh_pair(self, source_status: EmergencyStandbyRefreshResult) -> EmergencyStandbyRefreshResult:
        previous_metadata = self.store.get_latest_valid_standby()
        previous_generation_id = (
            ""
            if previous_metadata is None
            else str(previous_metadata.generation_id or "")
        )
        generation_id = self._new_generation_id()
        staging_dir = self._new_staging_dir()
        final_generation_dir = standby_generation_dir(self.root, generation_id)
        staging_medical_path = os.path.join(staging_dir, os.path.basename(standby_medical_db_path(self.root)))
        staging_settings_path = (
            os.path.join(staging_dir, os.path.basename(standby_settings_db_path(self.root))) if self.settings_required else None
        )
        final_medical_path = standby_generation_medical_db_path(self.root, generation_id)
        final_settings_path = standby_generation_settings_db_path(self.root, generation_id) if self.settings_required else None
        committed = False
        generation_moved = False
        try:
            os.makedirs(staging_dir, exist_ok=False)
            self._backup_sqlite_to_temp(self.source_medical_db_path, staging_medical_path, source="emergency_medical_standby")
            medical_validation = validate_medical_db_snapshot(staging_medical_path)
            if not medical_validation.ok:
                return EmergencyStandbyRefreshResult(
                    ok=False,
                    status="validation_failed",
                    reason=f"medical temp validation failed: {medical_validation.reason}",
                    medical_validation=medical_validation,
                    settings_validation=source_status.settings_validation,
                )

            settings_validation = None
            settings_reused = False
            source_settings_validation = source_status.settings_validation
            if self.settings_required:
                record_metric(
                    "emergency_settings_snapshot_rebuild_started",
                    1,
                    reason="standby_refresh",
                    expected_schema_version=settings_schema.SCHEMA_VERSION,
                    source_settings_db_path=self.source_settings_db_path,
                    target_settings_db_path=str(staging_settings_path),
                    generation_id=generation_id,
                )
                settings_validation, proof, settings_reused = self._stage_settings_snapshot(
                    str(staging_settings_path), previous_metadata, source_status,
                )
                if proof is not None and source_settings_validation is not None:
                    source_settings_validation = replace(source_settings_validation, fingerprint={
                        "path": self.source_settings_db_path,
                        "size_bytes": proof["file_identity"]["size_bytes"],
                        "mtime_ns": proof["file_identity"]["mtime_ns"],
                        _SETTINGS_REUSE_PROOF_KEY: proof,
                    })
                if not settings_validation.ok:
                    record_metric(
                        "emergency_settings_snapshot_rebuild_failed",
                        1,
                        reason="standby_refresh_validation_failed",
                        expected_schema_version=settings_schema.SCHEMA_VERSION,
                        actual_schema_version=settings_validation.schema_version,
                        detail=settings_validation.reason,
                        generation_id=generation_id,
                    )
                    return EmergencyStandbyRefreshResult(
                        ok=False,
                        status="validation_failed",
                        reason=f"settings temp validation failed: {settings_validation.reason}",
                        medical_validation=medical_validation,
                        settings_validation=settings_validation,
                    )

            metadata = self._build_success_metadata(
                medical_validation=medical_validation,
                settings_validation=settings_validation,
                source_medical_validation=source_status.medical_validation,
                source_settings_validation=source_settings_validation,
                medical_db_path=final_medical_path,
                settings_db_path=final_settings_path,
                generation_id=generation_id,
                generation_dir=final_generation_dir,
            )
            atomic_write_json(os.path.join(staging_dir, os.path.basename(standby_generation_metadata_path(self.root, generation_id))), metadata_to_dict(metadata))
            os.makedirs(standby_generations_dir(self.root), exist_ok=True)
            os.replace(staging_dir, final_generation_dir)
            generation_moved = True

            final_medical_validation = medical_validation
            final_settings_validation = settings_validation
            final_error = self._moved_generation_error(metadata, final_medical_validation, final_settings_validation)
            if final_error:
                if self.settings_required:
                    record_metric(
                        "emergency_settings_snapshot_rebuild_failed",
                        1,
                        reason="standby_refresh_final_validation_failed",
                        expected_schema_version=settings_schema.SCHEMA_VERSION,
                        actual_schema_version=0 if final_settings_validation is None else final_settings_validation.schema_version,
                        detail=final_error,
                        generation_id=generation_id,
                    )
                return EmergencyStandbyRefreshResult(
                    ok=False,
                    status="validation_failed",
                    reason=final_error,
                    medical_validation=final_medical_validation,
                    settings_validation=final_settings_validation,
                )

            self.store.write_standby_metadata(metadata)
            committed = True
            self.cleanup_storage(
                preferred_previous_generation_id=previous_generation_id,
            )
            if self.settings_required and final_settings_validation is not None:
                record_metric(
                    "emergency_settings_snapshot_rebuild_finished",
                    1,
                    reason="standby_refresh",
                    expected_schema_version=settings_schema.SCHEMA_VERSION,
                    actual_schema_version=final_settings_validation.schema_version,
                    settings_db_hash=final_settings_validation.file_hash,
                    generation_id=generation_id,
                    copy_mode="local_reuse" if settings_reused else "source_backup",
                )
            return EmergencyStandbyRefreshResult(
                ok=True,
                status="valid",
                reason="ok",
                metadata=metadata,
                medical_validation=final_medical_validation,
                settings_validation=final_settings_validation,
            )
        except SQLiteBackupDeferred as exc:
            return EmergencyStandbyRefreshResult(ok=False, status="deferred", reason=str(exc), metadata=previous_metadata)
        except Exception as exc:
            if self.settings_required:
                record_metric(
                    "emergency_settings_snapshot_rebuild_failed",
                    1,
                    reason="standby_refresh_exception",
                    expected_schema_version=settings_schema.SCHEMA_VERSION,
                    detail=str(exc),
                    generation_id=generation_id,
                )
            return EmergencyStandbyRefreshResult(ok=False, status="error", reason=str(exc))
        finally:
            if os.path.isdir(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            if generation_moved and not committed and os.path.isdir(final_generation_dir):
                shutil.rmtree(final_generation_dir, ignore_errors=True)

    def _settings_source_proof(self) -> dict | None:
        """Read 100 header bytes under a real, short SQLite SHARED transaction.

        Rollback-mode SQLite increments this counter on committed changes. WAL,
        ambiguous file identity, sidecars and concurrent writers disable reuse.
        Raw in-place rewrites with forged headers are outside this protocol.
        """
        # Closing a raw file descriptor can drop another SQLite connection's
        # process-wide fcntl locks on POSIX. Windows byte locks are handle-owned.
        if os.name != "nt":
            return None
        path = self.source_settings_db_path
        fences = [path + suffix for suffix in ("-wal", "-shm", "-journal")]
        fences.append(os.path.join(os.path.dirname(path), "settings.db.lock"))
        conn = None
        try:
            if any(os.path.exists(fence) for fence in fences):
                return None
            before = _source_file_identity(path)
            medical_identity = _source_file_identity(self.source_medical_db_path, content=False)
            conn = sqlite3.connect(build_sqlite_file_uri(path, mode="ro"), uri=True,
                                   isolation_level=None, timeout=0.1)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()  # Obtain SHARED, not just deferred BEGIN.
            if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "delete":
                return None
            cookie = int(conn.execute("PRAGMA schema_version").fetchone()[0])
            version = settings_schema.get_schema_version(conn)
            header = _settings_header_proof(path)
            if (version != settings_schema.SCHEMA_VERSION or cookie != header["schema_cookie"]
                    or header["device"] != before["device"] or header["inode"] != before["inode"]
                    or before != _source_file_identity(path)
                    or medical_identity != _source_file_identity(self.source_medical_db_path, content=False)
                    or any(os.path.exists(fence) for fence in fences)):
                return None
            return {"version": 1, "file_identity": before, "medical_identity": medical_identity,
                    "settings_schema_version": version, **header}
        except (OSError, ValueError, sqlite3.Error):
            return None
        finally:
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                finally:
                    conn.close()

    def _trusted_settings_generation(self, previous, proof, source_status) -> bool:
        if (previous is None or proof is None or not previous.settings_db_hash
                or not re.fullmatch(r"[0-9a-f]{64}", previous.settings_db_hash)
                or not re.fullmatch(r"gen_[A-Za-z0-9_-]+", previous.generation_id or "")
                or not emergency_metadata_compatible(previous)
                or not standby_metadata_age_info(previous).is_valid or standby_metadata_expired(previous)
                or self._standby_generation_error(previous)):
            return False
        expected_settings = standby_generation_settings_db_path(self.root, previous.generation_id)
        medical_source = source_status.medical_validation
        if (os.path.normcase(previous.settings_db_path or "") != os.path.normcase(expected_settings)
                or os.path.normcase(previous.source_settings_db_path or "") != os.path.normcase(self.source_settings_db_path)
                or os.path.normcase(previous.source_remote_db_path) != os.path.normcase(self.source_medical_db_path)
                or medical_source is None or previous.schema_version != medical_source.schema_version
                or medical_source.last_change_id < previous.remote_last_change_id):
            return False
        manifest = standby_metadata_from_dict(read_json_file(standby_generation_metadata_path(self.root, previous.generation_id)))
        if metadata_to_dict(manifest) != metadata_to_dict(previous):
            return False
        return (previous.source_settings_fingerprint or {}).get(_SETTINGS_REUSE_PROOF_KEY) == proof

    def _stage_settings_snapshot(self, staging_path, previous, source_status):
        before = self._settings_source_proof()
        try:
            if self._trusted_settings_generation(previous, before, source_status):
                old = validate_settings_db_snapshot(previous.settings_db_path)
                if (old.ok and old.schema_version == settings_schema.SCHEMA_VERSION
                        and old.file_hash == previous.settings_db_hash and old.file_size == previous.settings_db_size):
                    shutil.copy2(previous.settings_db_path, staging_path)
                    copied = self._validate_identical_settings_copy(staging_path, old)
                    after = self._settings_source_proof()
                    if copied is not None and before == after:
                        record_metric("emergency_settings_snapshot_reused", 1, size_bytes=copied.file_size)
                        return copied, before, True
                    before = after
        except Exception:
            # A cache is optional; only a newly validated source backup may
            # replace it after missing/malformed manifests, corruption or a race.
            pass
        if os.path.exists(staging_path):
            os.remove(staging_path)
        self._backup_sqlite_to_temp(self.source_settings_db_path, staging_path, source="emergency_settings_standby")
        validation = validate_settings_db_snapshot(staging_path)
        proof = before if before is not None and before == self._settings_source_proof() else None
        return validation, proof, False

    @staticmethod
    def _validate_identical_settings_copy(path, validated):
        # Re-run full hashing on the new bytes. Identical bytes have the schema
        # and integrity already established by the complete old-file validation.
        before = _source_file_identity(path)
        digest = compute_file_hash(path)
        if (before != _source_file_identity(path) or digest != validated.file_hash
                or before["size_bytes"] != validated.file_size):
            return None
        fingerprint = {**validated.fingerprint, "path": os.path.abspath(path),
                       "size_bytes": before["size_bytes"], "mtime_ns": before["mtime_ns"], "sha256": digest}
        return replace(validated, file_hash=digest, file_size=before["size_bytes"],
                       file_mtime=os.path.getmtime(path), fingerprint=fingerprint)

    def _backup_sqlite_to_temp(self, source_path: str, temp_target_path: str, *, source: str) -> str:
        os.makedirs(os.path.dirname(temp_target_path), exist_ok=True)
        cooperative = source == "emergency_medical_standby" and self._medical_backup_defer_reason is not None
        if cooperative:
            self._check_medical_backup_can_continue()
        conn = None
        try:
            conn = sqlite3.connect(
                build_sqlite_file_uri(source_path, mode="ro"),
                uri=True,
                check_same_thread=False,
                isolation_level=None,
                timeout=0.25 if cooperative else 5.0,
            )
            configure_connection(conn, readonly=True, profile="network")
            if cooperative:
                conn.execute("PRAGMA busy_timeout = 250")
                self._check_medical_backup_can_continue()
            return backup_connection(
                conn,
                temp_target_path,
                validate=False,
                lock_path=None,
                source=source,
                pages=MEDICAL_STANDBY_BACKUP_PAGES if cooperative else -1,
                progress=self._medical_backup_progress() if cooperative else None,
            )
        except sqlite3.OperationalError as exc:
            error_code = int(getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
            if cooperative and error_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise SQLiteBackupDeferred("writer_busy") from exc
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _check_medical_backup_can_continue(self) -> None:
        reason = self._medical_backup_defer_reason()
        if reason:
            raise SQLiteBackupDeferred(reason)
        if db_writer_busy(self._medical_writer_lock_path):
            raise SQLiteBackupDeferred("writer_busy")

    def _medical_backup_progress(self):
        next_probe_at = 0.0

        def after_step(status: int, _remaining: int, _total: int) -> None:
            nonlocal next_probe_at
            status &= 0xFF
            if status == sqlite3.SQLITE_DONE:
                return
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise SQLiteBackupDeferred("writer_busy")
            now = time.monotonic()
            if now >= next_probe_at:
                self._check_medical_backup_can_continue()
                next_probe_at = time.monotonic() + MEDICAL_STANDBY_WRITER_PROBE_SEC

        return after_step

    def _new_generation_id(self) -> str:
        return f"gen_{uuid.uuid4().hex[:16]}"

    def _new_staging_dir(self) -> str:
        return os.path.join(standby_dir(self.root), f".staging.{uuid.uuid4().hex[:16]}")

    def _final_generation_error(
        self,
        metadata: EmergencyStandbyMetadata,
        medical_validation: SnapshotValidationResult,
        settings_validation: SnapshotValidationResult | None,
    ) -> str:
        if not medical_validation.ok:
            return f"final medical standby validation failed: {medical_validation.reason}"
        if settings_validation and not settings_validation.ok:
            return f"final settings standby validation failed: {settings_validation.reason}"
        return self._standby_hash_error(metadata, medical_validation, settings_validation)

    def _moved_generation_error(
        self,
        metadata: EmergencyStandbyMetadata,
        medical_validation: SnapshotValidationResult,
        settings_validation: SnapshotValidationResult | None,
    ) -> str:
        if not os.path.isfile(metadata.medical_db_path):
            return "final medical standby is missing"
        if os.path.getsize(metadata.medical_db_path) != int(medical_validation.file_size or 0):
            return "final medical standby size mismatch"
        if metadata.settings_db_path:
            if settings_validation is None or not os.path.isfile(metadata.settings_db_path):
                return "final settings standby is missing"
            if os.path.getsize(metadata.settings_db_path) != int(settings_validation.file_size or 0):
                return "final settings standby size mismatch"
        return self._final_generation_error(metadata, medical_validation, settings_validation)

    def _build_success_metadata(
        self,
        *,
        medical_validation: SnapshotValidationResult,
        settings_validation: SnapshotValidationResult | None,
        source_medical_validation: SnapshotValidationResult | None,
        source_settings_validation: SnapshotValidationResult | None,
        medical_db_path: str,
        settings_db_path: str | None,
        generation_id: str = "",
        generation_dir: str = "",
    ) -> EmergencyStandbyMetadata:
        now = datetime.now().replace(microsecond=0).isoformat()
        existing = self.store.get_latest_valid_standby()
        source_medical = source_medical_validation or medical_validation
        source_settings = source_settings_validation or settings_validation
        return EmergencyStandbyMetadata(
            standby_id=existing.standby_id if existing else f"standby_{uuid.uuid4().hex}",
            created_at=existing.created_at if existing else now,
            updated_at=now,
            source_remote_db_path=self.source_medical_db_path,
            source_remote_fingerprint=dict(source_medical.fingerprint),
            source_settings_db_path=self.source_settings_db_path if self.settings_required else None,
            source_settings_fingerprint=None if source_settings is None else dict(source_settings.fingerprint),
            remote_last_change_id=int(source_medical.last_change_id or medical_validation.last_change_id or 0),
            schema_version=int(source_medical.schema_version or medical_validation.schema_version or 0),
            app_version=APP_VERSION,
            medical_db_path=os.path.abspath(medical_db_path),
            medical_db_hash=medical_validation.file_hash,
            medical_db_size=medical_validation.file_size,
            medical_db_mtime=medical_validation.file_mtime,
            settings_db_path=None if settings_db_path is None else os.path.abspath(settings_db_path),
            settings_db_hash=None if settings_validation is None else settings_validation.file_hash,
            settings_db_size=None if settings_validation is None else settings_validation.file_size,
            settings_db_mtime=None if settings_validation is None else settings_validation.file_mtime,
            quick_check_status=medical_validation.reason,
            settings_quick_check_status=None if settings_validation is None else settings_validation.reason,
            validation_status="valid",
            validation_error=None,
            metadata_schema_version=1,
            generation_id=str(generation_id or ""),
            generation_dir="" if not generation_dir else os.path.abspath(generation_dir),
        )

    @staticmethod
    def _temp_standby_path(final_path: str) -> str:
        directory = os.path.dirname(final_path)
        base_name = os.path.basename(final_path)
        stem, ext = os.path.splitext(base_name)
        return os.path.join(directory, f"{stem}.tmp.{os.getpid()}{ext or '.db'}")
