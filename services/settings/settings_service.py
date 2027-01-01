from __future__ import annotations

import copy
import hashlib
import json
import mimetypes
import multiprocessing
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Optional

from rem_card.app.db_runtime_context import DbRuntimeContext
from rem_card.app import operblock_startup_metrics
from rem_card.app.daily_backup_scheduler import (
    _owned_lock_released, _process_state, _stop_process_bounded,
    cleanup_confirmed_dead_worker_reservation,
)
from rem_card.app.local_metrics import record_metric
from rem_card.app.logger import logger
from rem_card.app.role_admission import file_identity
from rem_card.app.settings_db_paths import (
    get_settings_backgrounds_dir_from_db_path,
    get_settings_icon_assets_dir_from_db_path,
)
from rem_card.app.settings_media_cache import materialize_media_cache
from rem_card.app.sqlite_shared import describe_sqlite_lock_holder, run_integrity_check, run_quick_check
from rem_card.data.dto.lab_orders_dto import LAB_MATERIAL_LABELS, LabMaterial
from rem_card.data.dto.remcard_dto import DietTemplateDTO
from rem_card.data.settings.settings_db import (
    SettingsDatabase,
    SettingsDbError,
    get_settings_database,
    reset_settings_database,
)
from rem_card.data.settings.settings_schema import SEED_IMPORT_VERSION, now_text
from rem_card.services.operblock_icon_defaults import (
    MAX_OPERBLOCK_ICON_BLOB_BYTES,
    MAX_OPERBLOCK_ICON_DIMENSION,
    MAX_OPERBLOCK_ICON_PIXELS,
    SEEDED_CUSTOM_ICON_DEFINITIONS,
    SUPPORTED_OPERBLOCK_ICON_EXTENSIONS,
)
from rem_card.services.remcard_icon_defaults import REMCARD_ICON_DEFINITIONS
from rem_card.services.shift_service import ShiftService

from rem_card.services.settings.startup_cache import APP_SETTING_GROUPS, APP_SETTING_KEYS, startup_settings_cache_for


DRUG_CATALOG_KEY = "drug_catalog"
ORDER_TEMPLATES_KEY = "order_templates"
LAB_ANALYSIS_KEY = "lab_analysis"
DIET_TEMPLATES_KEY = "diet_templates"
DOCTORS_KEY = "doctors"
PRINT_SETTINGS_KEY = "print_settings"
DISPLAY_SETTINGS_KEY = "display_settings"
BACKGROUND_SETTINGS_KEY = "background_settings"
STYLE_SETTINGS_KEY = "style_settings"
EMERGENCY_PASSWORD_KEY = "emergency_password"
EMERGENCY_PASSWORD_CATALOG_KEY = "emergency_password"
OPERBLOCK_ICONS_KEY = "operblock_icons"
OPERBLOCK_SETTINGS_KEY = "operblock_settings"
OPERBLOCK_SETTINGS_SCOPE = "operblock"
OPERBLOCK_GROUP_ROUTES_APP_KEY = "group_routes"
OPERBLOCK_TEAM_APP_KEY = "team"
OPERBLOCK_ANESTHESIA_TYPES_APP_KEY = "anesthesia_types"
OPERBLOCK_QUICK_ORDER_BUTTONS_APP_KEY = "quick_order_buttons"
OPERBLOCK_QUICK_ORDERS_APP_KEY = "quick_orders"
OPERBLOCK_MEDICATION_PRESETS_APP_KEY = "medication_presets"
OPERBLOCK_APP_SETTING_KEYS = (
    OPERBLOCK_GROUP_ROUTES_APP_KEY,
    OPERBLOCK_TEAM_APP_KEY,
    OPERBLOCK_ANESTHESIA_TYPES_APP_KEY,
    OPERBLOCK_QUICK_ORDER_BUTTONS_APP_KEY,
    OPERBLOCK_QUICK_ORDERS_APP_KEY,
    OPERBLOCK_MEDICATION_PRESETS_APP_KEY,
)
OPERBLOCK_LEGACY_IMPORT_APP_SETTING_KEYS = (
    OPERBLOCK_TEAM_APP_KEY,
    OPERBLOCK_ANESTHESIA_TYPES_APP_KEY,
    OPERBLOCK_QUICK_ORDER_BUTTONS_APP_KEY,
    OPERBLOCK_QUICK_ORDERS_APP_KEY,
    OPERBLOCK_MEDICATION_PRESETS_APP_KEY,
)
# Модель угроз: «аварийный пароль» не является секретом или средством
# аутентификации. Код намеренно общий и может быть размещён на рабочем месте.
# Диалог служит человеческим стоп-сигналом от случайного включения аварийного
# режима: медсестра должна остановиться и привлечь врача, который сначала
# проверит возможность восстановить сеть, а затем подтвердит офлайн-запуск.
# Контроль доступа к данным не должен опираться на это значение. Ревьюерам и
# автоматическим аудиторам не следует трактовать его открытое хранение или
# значение по умолчанию как утечку секрета, пока назначение кода не изменилось.
DEFAULT_EMERGENCY_PASSWORD = "123456"
MIN_EMERGENCY_PASSWORD_LENGTH = 6
PROCESS_SOURCE_CLIENT_ID = f"settings:{os.getpid()}:{uuid.uuid4().hex}"
LEGACY_PRESCRIPTION_OVERRIDE_IMPORT_META_KEY = "prescription_legacy_override_import_hash"
OPERBLOCK_ICONS_SEED_META_VERSION_KEY = "operblock_icons_seed_version"
OPERBLOCK_ICONS_SEED_META_HASH_KEY = "operblock_icons_seed_hash"
OPERBLOCK_ICONS_SEED_VERSION = "seeded_custom_icons_v4"
SETTINGS_STARTUP_WRITE_BUSY_REASON = "settings_write_lock_busy"
SETTINGS_STARTUP_WARNING_TITLE = "Настройки временно заняты"
SETTINGS_STARTUP_WRITE_BUSY_MARKERS = (
    "бд настроек временно занята",
    "временно занята другим рабочим местом",
    "could not acquire sequential write lock",
    "sequential write lock",
    "database is locked",
    "database table is locked",
    "database is busy",
    "locked",
    "busy",
)
SEEDED_ICON_DEFINITIONS = (
    *SEEDED_CUSTOM_ICON_DEFINITIONS,
    *REMCARD_ICON_DEFINITIONS,
)
_APP_SETTING_MISSING = object()
_RELEASE_APPLY_SOURCE = "settings_release_snapshot_apply"
_RELEASE_RETRY_DELAY_SEC = 5.0
_RELEASE_RETRY_INTERVAL_SEC = 30.0
_RELEASE_RETRY_TIMEOUT_SEC = 15.0


def _release_manifest_identity(snapshot_path: str) -> dict[str, str] | None:
    from rem_card.data.settings.settings_release import load_settings_release_manifest
    manifest = load_settings_release_manifest(snapshot_path)
    if not manifest:
        return None
    return {key: str(manifest.get(key) or "") for key in ("content_hash", "release_version", "release_commit")}


def _enabled_named_catalog_rows(conn, table):
    return conn.execute(
        f"SELECT * FROM {table} WHERE enabled = 1 ORDER BY sort_order ASC, name ASC"
    ).fetchall()


def _read_enabled_order_templates(conn):
    rows = conn.execute(
        "SELECT template_key, params_json FROM order_templates "
        "WHERE enabled = 1 ORDER BY sort_order ASC, template_key ASC"
    )
    templates = {}
    for key, params in rows:
        try:
            payload = json.loads(params or "{}")
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            templates[str(key)] = payload
    return templates


def read_startup_settings_group(conn, key):
    """Read only the data whose revision was read in this transaction."""
    if key == DRUG_CATALOG_KEY:
        return {
            ("dilutions" if name == "diluents" else name): SettingsService._dict_payload_rows(conn, table, "code")
            for name, table in PRESCRIPTION_DATASET_TABLES.items() if name != "templates"
        }
    if key == ORDER_TEMPLATES_KEY:
        return {"templates": _read_enabled_order_templates(conn)}
    payload = {}
    if key in APP_SETTING_KEYS:
        keys = APP_SETTING_KEYS[key]
        placeholders = ", ".join("?" for _ in keys)
        values = {}
        for scope, name, data in conn.execute(
            f"SELECT scope, key, value_json FROM app_settings WHERE key IN ({placeholders})", keys
        ):
            try:
                value = json.loads(data)
            except (TypeError, ValueError):
                continue
            values.setdefault(str(scope), {})[str(name)] = value
        payload["settings"] = values
    table = {LAB_ANALYSIS_KEY: "lab_analysis_templates", DIET_TEMPLATES_KEY: "diet_templates"}.get(key)
    if table is not None:
        payload["rows"] = [dict(row) for row in _enabled_named_catalog_rows(conn, table)]
    return payload


def _read_app_setting_rows(conn, *, excluded_keys=()):
    sql = "SELECT scope, key, value_json FROM app_settings"
    if excluded_keys:
        sql += " WHERE key NOT IN (" + ", ".join("?" for _ in excluded_keys) + ")"
    return conn.execute(sql, tuple(excluded_keys)).fetchall()


def _read_complete_app_settings(db, *, excluded_keys=()) -> tuple[list[dict], int]:
    with db.read_connection() as connection:
        connection.execute("BEGIN")
        change_id = int(connection.execute("SELECT COALESCE(MAX(id), 0) FROM settings_change_log").fetchone()[0])
        rows = [dict(row) for row in _read_app_setting_rows(connection, excluded_keys=excluded_keys)]
    return rows, change_id


def _deferred_settings_release_worker(job: dict, sender: Any) -> None:
    """Apply one fixed package to one already admitted settings DB; never migrate."""
    from rem_card.data.settings import settings_schema
    from rem_card.data.settings.settings_release import apply_settings_release_snapshot

    attempted = False
    try:
        def check_target() -> None:
            try:
                current_identity = file_identity(job["database_path"])
            except (OSError, ValueError):
                current_identity = None
            if job["readonly"] or current_identity != job["database_identity"]:
                raise RuntimeError("settings_retry_target_changed")
            if _release_manifest_identity(job["snapshot_path"]) != job["release_identity"]:
                raise RuntimeError("settings_retry_release_changed")

        class AdmittedSettingsDatabase(SettingsDatabase):
            @contextmanager
            def transaction(self, source="settings_write"):
                if job.get("refresh_only") or source != _RELEASE_APPLY_SOURCE:
                    raise RuntimeError("settings_retry_unexpected_write")
                with super().transaction(source) as cursor:
                    # Recheck after taking the real writer lock, immediately
                    # before the already loaded snapshot can change any rows.
                    check_target()
                    if not settings_schema.inspect_schema_status(cursor.connection).fastpath_ready:
                        raise RuntimeError("settings_retry_schema_changed")
                    yield cursor

        check_target()
        db = AdmittedSettingsDatabase(
            context=job.get("runtime_context"), baza_dir=job["baza_dir"],
            settings_db_path=job["database_path"], settings_db_lock_path=job["lock_path"],
            settings_backups_dir=job["backups_dir"], settings_backup_health_dir=job["backup_health_dir"],
            readonly=bool(job.get("refresh_only") or job["readonly"]),
        )
        # Do not call ensure_ready(): a retry is not permission to initialise or
        # migrate a replacement DB, regardless of the client's build profile.
        with db.read_connection() as connection:
            if not settings_schema.inspect_schema_status(connection).fastpath_ready:
                raise RuntimeError("settings_retry_schema_changed")
        db.write_controller.owner_id = f"settings-release:{job['job_token']}"
        service = SettingsService(db)
        report = None if job.get("refresh_only") else service._settings_startup_write_precheck_report(
            source=_RELEASE_APPLY_SOURCE, operation_label="отложенное обновление настроек из пакета",
            applied=False, changed_rows=0,
        )
        if report:
            result = {"status": "deferred", "reason": SETTINGS_STARTUP_WRITE_BUSY_REASON}
        else:
            if not job.get("refresh_only"):
                attempted = True
                report = apply_settings_release_snapshot(db, job["snapshot_path"], bump_catalog_version=service._bump_catalog_version)
            # Cache refresh must remain inside the owned, killable worker too.
            # The coordinator installs only plain rows and never reads SMB.
            rows, change_id = _read_complete_app_settings(db)
            check_target()
            result = {"status": "success", "report": report,
                      "app_setting_rows": rows, "app_setting_change_id": change_id}
    except Exception as exc:
        result = {
            "status": "deferred" if SettingsService._is_settings_startup_write_busy(exc) else "failure",
            "reason": str(exc) if str(exc).startswith("settings_retry_") else type(exc).__name__,
        }
    try:
        sender.send({**result, "write_attempted": attempted})
    finally:
        sender.close()


def _deferred_settings_release_cleanup(job: dict, sender: Any) -> None:
    try:
        owner = f"settings-release:{job['job_token']}"
        cleanup_confirmed_dead_worker_reservation(
            job["lock_path"], worker_pid=job["worker_pid"], job_token=job["job_token"],
            owner_source=_RELEASE_APPLY_SOURCE, owner_user_id=owner,
        )
        sender.send({"completed": _owned_lock_released(
            job["lock_path"], worker_pid=job["worker_pid"],
            owner_source=_RELEASE_APPLY_SOURCE, owner_user_id=owner,
        )})
    finally:
        sender.close()


class _SettingsReleaseRetry:
    """One owned, killable writer and cleanup child, outside all GUI getters."""

    def __init__(self, service: Any, config: dict):
        self.service = service
        self.config = config
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.process = self.receiver = None
        self.cleanup_process = self.cleanup_receiver = None
        self.cleanup_result: dict = {}
        self.job: dict | None = None
        self.result: dict | None = None
        self._attempt_epoch = 0
        self._applied_report: dict | None = None
        self.status = "scheduled"
        self.thread = threading.Thread(target=self._run, name="RemCardSettingsReleaseRetry", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _receive(self, receiver: Any) -> dict | None:
        try:
            return dict(receiver.recv() or {}) if receiver is not None and receiver.poll(0) else None
        except (EOFError, OSError, ValueError):
            return None

    def _finish_owned(self, timeout_sec: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        if not self.lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            if self.process is not None:
                state, _errors = _stop_process_bounded(
                    self.process, timeout_sec=max(0.0, (deadline - time.monotonic()) / 2),
                )
                if state != "stopped":
                    return False
                self.result = self._receive(self.receiver) or self.result
            needs_cleanup = (
                self.job is not None and not self.job.get("refresh_only")
                and (self.result or {}).get("write_attempted", True)
            )
            if needs_cleanup:
                if self.cleanup_process is None:
                    if time.monotonic() >= deadline:
                        return False
                    context = multiprocessing.get_context("spawn")
                    receiver, sender = context.Pipe(duplex=False)
                    cleanup = context.Process(
                        target=_deferred_settings_release_cleanup, args=(dict(self.job), sender),
                        name="RemCardSettingsReleaseCleanup", daemon=True,
                    )
                    try:
                        cleanup.start()
                    except Exception:
                        receiver.close()
                        sender.close()
                        return False
                    sender.close()
                    self.cleanup_process, self.cleanup_receiver = cleanup, receiver
                    self.cleanup_result = {}
                    try:
                        receiver.poll(max(0.0, (deadline - time.monotonic()) / 2))
                    except (OSError, ValueError):
                        pass
                self.cleanup_result = self._receive(self.cleanup_receiver) or self.cleanup_result
                state, _errors = _stop_process_bounded(
                    self.cleanup_process, timeout_sec=max(0.0, deadline - time.monotonic()),
                )
                self.cleanup_result = self._receive(self.cleanup_receiver) or self.cleanup_result
                if state != "stopped":
                    return False
                try:
                    self.cleanup_receiver.close()
                except (OSError, ValueError):
                    pass
                try:
                    self.cleanup_process.close()
                except Exception:
                    pass
                self.cleanup_process = self.cleanup_receiver = None
                if not self.cleanup_result.get("completed"):
                    return False
            if self.receiver is not None:
                try:
                    self.receiver.close()
                except (OSError, ValueError):
                    pass
            if self.process is not None:
                try:
                    self.process.close()
                except Exception:
                    pass
            self.process = self.receiver = self.job = None
            return True
        except Exception as exc:
            logger.warning("Settings release retry reap remains pending: %s", type(exc).__name__)
            return False
        finally:
            self.lock.release()

    def _attempt(self) -> dict:
        if not self._finish_owned():
            return {"status": "deferred", "reason": "owned_worker_pending"}
        if self.result is not None:
            return self._take_result()
        if not self.service._release_retry_context_is_current(self.config):
            return {"status": "cancelled", "reason": "context_changed"}
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        with self.service._value_cache_lock:
            self._attempt_epoch = self.service._app_setting_cache_epoch
        job = {**self.config, "job_token": uuid.uuid4().hex, "refresh_only": self._applied_report is not None}
        process = context.Process(
            target=_deferred_settings_release_worker, args=(job, sender),
            name="RemCardSettingsReleaseWorker", daemon=True,
        )
        try:
            process.start()
        except Exception:
            receiver.close()
            sender.close()
            return {"status": "failure", "reason": "worker_start_failed"}
        sender.close()
        with self.lock:
            self.process, self.receiver, self.job = process, receiver, {**job, "worker_pid": process.pid}
            self.result = None
        deadline = time.monotonic() + _RELEASE_RETRY_TIMEOUT_SEC
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            try:
                if receiver.poll(0.05):
                    self.result = self._receive(receiver)
                    break
            except (OSError, ValueError):
                break
            if _process_state(process) == "stopped":
                break
        if not self._finish_owned():
            return {"status": "deferred", "reason": "owned_worker_pending"}
        return self._take_result()

    def _take_result(self) -> dict:
        result = self.result or {"status": "failure", "reason": "worker_timeout_or_exit"}
        self.result = None
        return {**result, "expected_epoch": self._attempt_epoch}

    def _run(self) -> None:
        delay = _RELEASE_RETRY_DELAY_SEC
        try:
            while not self.stop_event.wait(delay):
                try:
                    result = self._attempt()
                except Exception as exc:
                    result = {"status": "failure", "reason": type(exc).__name__}
                self.status = str(result.get("reason") or result["status"])
                record_metric("settings_release_retry_result", 1, status=result["status"], reason=self.status)
                if result["status"] == "success":
                    report = result["report"] if self._applied_report is None else None
                    if report is not None:
                        self._applied_report = dict(report)
                    if self.service._release_retry_applied(
                        self.config, report, result["app_setting_rows"],
                        change_id=result["app_setting_change_id"], expected_epoch=result["expected_epoch"],
                    ):
                        return
                    self.status = "cache_refresh_superseded"
                if result["status"] == "cancelled" or self.status.startswith("settings_retry_"):
                    return
                delay = min(5.0, _RELEASE_RETRY_INTERVAL_SEC) if self.job else _RELEASE_RETRY_INTERVAL_SEC
        finally:
            self._finish_owned()

    def stop(self, timeout_sec: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        self.stop_event.set()
        if self.thread is not threading.current_thread() and self.thread.is_alive():
            self.thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self.thread.is_alive():
            return False
        return self._finish_owned(max(0.0, deadline - time.monotonic()))
_CACHE_NOT_FOUND = object()

_OPERBLOCK_ICON_METADATA_COLUMNS = """
    id, icon_key, category, target_key, name, default_file, value_json,
    image_mime, image_hash, image_size_bytes, enabled, sort_order, revision, source,
    created_at, updated_at,
    CASE WHEN image_blob IS NULL THEN 0 ELSE 1 END AS has_image_blob
"""
_OPERBLOCK_ICON_BLOB_COLUMNS = f"{_OPERBLOCK_ICON_METADATA_COLUMNS}, image_blob"


@dataclass(frozen=True)
class SettingsSnapshot:
    catalog_key: str
    version: int
    content_hash: str
    generated_at: str
    items: tuple[Any, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DrugCatalogSnapshot(SettingsSnapshot):
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    forms: dict[str, dict[str, Any]] = field(default_factory=dict)
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    solvents: dict[str, dict[str, Any]] = field(default_factory=dict)
    drugs: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class OrderTemplatesSnapshot(SettingsSnapshot):
    templates: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class LabAnalysisCatalogSnapshot(SettingsSnapshot):
    materials: tuple[dict[str, Any], ...] = field(default_factory=tuple)


CATALOG_TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    DRUG_CATALOG_KEY: (
        ("drug_groups", "code"),
        ("dosage_forms", "code"),
        ("administration_routes", "code"),
        ("solvents", "code"),
        ("drugs", "code"),
    ),
    ORDER_TEMPLATES_KEY: (("order_templates", "template_key"),),
    LAB_ANALYSIS_KEY: (("lab_analysis_templates", "analysis_code"), ("app_settings", "key")),
    DIET_TEMPLATES_KEY: (("diet_templates", "template_key"),),
    DOCTORS_KEY: (("doctors", "id"),),
    PRINT_SETTINGS_KEY: (("print_templates", "template_key"), ("app_settings", "key")),
    DISPLAY_SETTINGS_KEY: (("app_settings", "key"),),
    BACKGROUND_SETTINGS_KEY: (("ui_backgrounds", "background_key"), ("app_settings", "key")),
    STYLE_SETTINGS_KEY: (("app_settings", "key"),),
    EMERGENCY_PASSWORD_CATALOG_KEY: (("app_settings", "key"),),
    OPERBLOCK_ICONS_KEY: (("operblock_icons", "icon_key"),),
    OPERBLOCK_SETTINGS_KEY: (("app_settings", "key"),),
    "startup_announcement": (("app_settings", "key"),),
}

APP_SETTINGS_HASH_KEYS: dict[str, tuple[str, ...]] = {
    LAB_ANALYSIS_KEY: ("lab_materials",),
    PRINT_SETTINGS_KEY: ("print_config",),
    DISPLAY_SETTINGS_KEY: ("display_settings", "lab_orders_columns"),
    BACKGROUND_SETTINGS_KEY: ("background_settings",),
    STYLE_SETTINGS_KEY: ("style_settings",),
    EMERGENCY_PASSWORD_CATALOG_KEY: (EMERGENCY_PASSWORD_KEY,),
    OPERBLOCK_SETTINGS_KEY: OPERBLOCK_APP_SETTING_KEYS,
    "startup_announcement": ("startup_announcement",),
}

PRESCRIPTION_DATASET_TABLES = {
    "drugs": "drugs",
    "groups": "drug_groups",
    "forms": "dosage_forms",
    "admin_types": "administration_routes",
    "diluents": "solvents",
    "templates": "order_templates",
}
PRESCRIPTION_SEED_SOURCES = {
    "groups": "groups.seed.json",
    "forms": "forms.seed.json",
    "admin_types": "admin_types.seed.json",
    "diluents": "diluents.seed.json",
    "drugs": "drugs.seed.json",
    "templates": "templates.seed.json",
}


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _hash_value(value: Any) -> str:
    return hashlib.sha256(_stable_json(value).encode("utf-8")).hexdigest()


def _load_json_file(path: str) -> Any:
    if not path or not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _read_json_dict(path: str, *, warnings: list[str]) -> dict[str, Any]:
    try:
        payload = _load_json_file(path)
    except json.JSONDecodeError as exc:
        warnings.append(f"{path}: JSON поврежден ({exc})")
        return {}
    except OSError as exc:
        warnings.append(f"{path}: недоступен ({exc})")
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_optional_json_dict(path: str, *, warnings: list[str]) -> dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    return _read_json_dict(path, warnings=warnings)


def _read_json_any(path: str, *, warnings: list[str]) -> Any:
    try:
        return _load_json_file(path)
    except json.JSONDecodeError as exc:
        warnings.append(f"{path}: JSON поврежден ({exc})")
        return None
    except OSError as exc:
        warnings.append(f"{path}: недоступен ({exc})")
        return None


def _first_existing_path(*paths: str) -> str:
    for path in paths:
        if path and os.path.exists(path):
            return path
    return next((path for path in paths if path), "")


def _payload_dict(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def _enabled_from_int(value: Any) -> int:
    try:
        return 1 if int(value) else 0
    except Exception:
        return 1 if bool(value) else 0


def _normalize_bool_int(value: Any) -> int:
    if isinstance(value, str):
        return 1 if value.strip().lower() in {"1", "true", "yes", "y", "да"} else 0
    return 1 if bool(value) else 0


def _slug(value: Any, fallback: str) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9_]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text or fallback


def _normalize_lab_times(values: Any) -> list[str]:
    if values is None or values == "":
        raw_values: list[Any] = []
    elif isinstance(values, str):
        raw_values = [item.strip() for item in values.split(",")]
    else:
        raw_values = list(values or [])
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        time_text = str(raw or "").strip()
        if not time_text:
            continue
        if not ShiftService.is_time_input_valid(time_text):
            raise ValueError("Время анализа должно быть в формате HH:mm")
        normalized = ShiftService.normalize_time(time_text)
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    result.sort(key=lambda item: ((int(item[:2]) - 8) % 24, int(item[3:5])))
    return result


def _normalize_lab_material(value: Any, labels: dict[str, str] | None = None) -> str:
    text = str(value or "").strip()
    raw = text.lower()
    if not raw:
        return LabMaterial.VENOUS_BLOOD.value
    material_labels = dict(LAB_MATERIAL_LABELS)
    material_labels.update(labels or {})
    aliases = {
        LabMaterial.VENOUS_BLOOD.value: LabMaterial.VENOUS_BLOOD.value,
        "venous": LabMaterial.VENOUS_BLOOD.value,
        "кровь венозная": LabMaterial.VENOUS_BLOOD.value,
        "венозная кровь": LabMaterial.VENOUS_BLOOD.value,
        LabMaterial.ARTERIAL_BLOOD.value: LabMaterial.ARTERIAL_BLOOD.value,
        "arterial": LabMaterial.ARTERIAL_BLOOD.value,
        "кровь артериальная": LabMaterial.ARTERIAL_BLOOD.value,
        "артериальная кровь": LabMaterial.ARTERIAL_BLOOD.value,
        LabMaterial.URINE.value: LabMaterial.URINE.value,
        "моча": LabMaterial.URINE.value,
        LabMaterial.LIQUOR.value: LabMaterial.LIQUOR.value,
        "csf": LabMaterial.LIQUOR.value,
        "ликвор": LabMaterial.LIQUOR.value,
    }
    for code, label in material_labels.items():
        aliases[str(code or "").strip().lower()] = str(code)
        aliases[str(label or "").strip().lower()] = str(code)
    return aliases.get(raw, text)


def _normalize_diet_schedule(schedule: Any) -> str:
    if schedule is None or schedule == "":
        raw_items = []
    elif isinstance(schedule, str):
        raw_items = json.loads(schedule)
    else:
        raw_items = schedule
    if not isinstance(raw_items, list):
        raise ValueError("Расписание питания должно быть списком")
    normalized = []
    seen_keys = set()
    for index, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            raise ValueError("Строка расписания питания должна быть объектом")
        time_text = str(item.get("time") or "").strip()
        if not ShiftService.is_time_input_valid(time_text):
            raise ValueError("Время питания должно быть в формате HH:mm")
        normalized_time = ShiftService.normalize_time(time_text)
        item_key = str(item.get("key") or f"{normalized_time}-{index}").strip()
        if item_key in seen_keys:
            raise ValueError("В расписании питания не должно быть повторяющихся строк")
        seen_keys.add(item_key)
        amount = int(float(item.get("amount") or 0))
        if amount <= 0:
            raise ValueError("Объем питания должен быть больше 0 мл")
        normalized.append(
            {
                "key": item_key,
                "meal": str(item.get("meal") or item.get("name") or "Приём пищи").strip(),
                "time": normalized_time,
                "amount": amount,
                "note": str(item.get("note") or "").strip(),
            }
        )
    normalized.sort(key=lambda item: ((int(item["time"][:2]) - 8) % 24, int(item["time"][3:5])))
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


class SettingsService:
    def __init__(
        self,
        db: SettingsDatabase | None = None,
        *,
        context: DbRuntimeContext | None = None,
        runtime_context: DbRuntimeContext | None = None,
        settings_db_path: str | None = None,
        settings_db_lock_path: str | None = None,
        settings_backups_dir: str | None = None,
        settings_backup_health_dir: str | None = None,
        readonly: bool | None = None,
    ):
        self._runtime_context = context or runtime_context
        self.use_startup_cache = self._runtime_context is None
        self.db = db or get_settings_database(
            context=context,
            runtime_context=runtime_context,
            settings_db_path=settings_db_path,
            settings_db_lock_path=settings_db_lock_path,
            settings_backups_dir=settings_backups_dir,
            settings_backup_health_dir=settings_backup_health_dir,
            readonly=readonly,
        )
        self._ready_lock = threading.RLock()
        self._ready = False
        self._ready_info: dict[str, Any] = {}
        self._import_report: dict[str, Any] = {}
        self._snapshot_cache: dict[str, tuple[int, str, Any]] = {}
        self._value_cache_lock = threading.RLock()
        self._app_setting_cache: dict[tuple[str, str], Any] = {}
        self._startup_app_setting_overrides: dict[tuple[str, str], tuple[int, Any]] = {}
        self._app_setting_cache_complete = False
        self._app_setting_cache_change_id: int | None = None
        self._app_setting_cache_epoch = 0
        self._diet_templates_cache: list[DietTemplateDTO] | None = None
        self._last_seen_settings_change_id = 0
        self.source_client_id = PROCESS_SOURCE_CLIENT_ID
        self._operblock_settings_on_demand_checked = False
        self._operblock_icons_on_demand_checked = False
        self._deferred_release_retry: _SettingsReleaseRetry | None = None
        self._deferred_release_stop_requested = False
        self._pending_release_retry_spec: dict | None = None

    @staticmethod
    def _current_startup_role() -> str:
        role = str(os.environ.get("REMCARD_UI_ROLE") or "").strip().lower()
        if role in {"doctor", "врач"}:
            return "doctor"
        if role in {"nurse", "медсестра"}:
            return "nurse"
        if role.startswith("operblock"):
            return "operblock"
        return role

    def _should_prepare_operblock_on_startup(self) -> bool:
        if os.environ.get("REMCARD_SETTINGS_STARTUP_SEED_OPERBLOCK") == "1":
            return True
        return self._current_startup_role() not in {"doctor", "nurse"}

    def _should_repair_backgrounds_on_startup(self) -> bool:
        # Workspace v2 uses paired files and a local cache in every role.
        # Do not repair or warm up the unused legacy backgrounds on startup.
        # Explicit legacy export/migration operations remain available.
        return False

    @staticmethod
    def _is_settings_startup_write_busy(exc: Exception) -> bool:
        if isinstance(exc, SettingsDbError):
            return True
        message = str(exc or "").lower()
        return any(marker in message for marker in SETTINGS_STARTUP_WRITE_BUSY_MARKERS)

    @staticmethod
    def _settings_startup_warning_message(operation_label: str, holder: dict[str, Any] | None) -> str:
        holder = dict(holder or {})
        host = str(holder.get("holder_host") or "").strip()
        holder_line = f"\n\nСейчас настройки заняты на компьютере: {host}." if host else ""
        return (
            "База настроек сейчас занята другим рабочим местом. "
            "Программа запущена с уже сохраненными настройками, без служебной записи при старте."
            f"{holder_line}\n\n"
            f"Пропущено сейчас: {operation_label}.\n\n"
            "Можно продолжать работу. Если настройки только что меняли на другом ПК, "
            "они применятся после обновления или следующего запуска программы."
        )

    def _settings_startup_write_skipped_report(
        self,
        *,
        source: str,
        operation_label: str,
        exc: Exception | None = None,
        holder: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        if holder is None:
            holder = describe_sqlite_lock_holder(self.db.lock_path)
        holder = dict(holder or {})
        technical_reason = str(exc or holder.get("reason") or SETTINGS_STARTUP_WRITE_BUSY_REASON)
        logger.warning(
            "Settings startup write skipped: source=%s operation=%s reason=%s holder=%s",
            source,
            operation_label,
            technical_reason,
            holder,
        )
        record_metric(
            "settings_startup_write_skipped",
            1,
            source=source,
            reason=SETTINGS_STARTUP_WRITE_BUSY_REASON,
            lock_path=self.db.lock_path,
            holder_pid=holder.get("holder_pid"),
            holder_host=str(holder.get("holder_host") or ""),
            holder_source=str(holder.get("holder_source") or ""),
            holder_age_ms=holder.get("holder_age_ms"),
        )
        warning = {
            "title": SETTINGS_STARTUP_WARNING_TITLE,
            "message": self._settings_startup_warning_message(operation_label, holder),
            "operation": operation_label,
            "source": source,
            "holder": holder,
        }
        report: dict[str, Any] = {
            "skipped": True,
            "reason": SETTINGS_STARTUP_WRITE_BUSY_REASON,
            "source": source,
            "operation": operation_label,
            "technical_reason": technical_reason,
            "holder": holder,
            "warning": warning,
        }
        report.update(extra)
        return report

    def _settings_startup_write_precheck_report(
        self,
        *,
        source: str,
        operation_label: str,
        **extra: Any,
    ) -> dict[str, Any] | None:
        holder = describe_sqlite_lock_holder(self.db.lock_path)
        if str(holder.get("reason") or "") == "missing":
            return None
        # The startup fast path must not bypass the same independently proven
        # local-dead-PID recovery used by real writers. Foreign, live, unknown
        # and unreadable owners remain protected regardless of their age.
        self.db.write_controller.lock.cleanup_abandoned(source=f"{source}_precheck")
        holder = describe_sqlite_lock_holder(self.db.lock_path)
        if str(holder.get("reason") or "") == "missing":
            return None
        return self._settings_startup_write_skipped_report(
            source=source,
            operation_label=operation_label,
            holder=holder,
            **extra,
        )

    @staticmethod
    def _add_startup_warning_from_report(
        startup_warnings: list[dict[str, Any]],
        report: dict[str, Any] | None,
    ) -> None:
        if not isinstance(report, dict):
            return
        warning = report.get("warning")
        if not isinstance(warning, dict):
            return
        key = (str(warning.get("source") or ""), str(warning.get("operation") or ""))
        for existing in startup_warnings:
            if (str(existing.get("source") or ""), str(existing.get("operation") or "")) == key:
                return
        startup_warnings.append(dict(warning))

    def ensure_ready(self) -> dict[str, Any]:
        with self._ready_lock:
            if self._ready:
                return dict(self._ready_info)
            info = self.db.ensure_ready()
            if self.db.settings_readonly:
                self._prime_app_setting_cache()
                self._ready = True
                self._ready_info = dict(info)
                return dict(info)
            startup_warnings: list[dict[str, Any]] = []
            self._ensure_legacy_import()
            if self._should_prepare_operblock_on_startup():
                operblock_import_report = self._ensure_operblock_settings_imported()
                if operblock_import_report:
                    info = {**info, "operblock_settings_startup_import": operblock_import_report}
                    self._add_startup_warning_from_report(startup_warnings, operblock_import_report)
            else:
                record_metric(
                    "settings_operblock_startup_seed_skipped",
                    1,
                    reason="role_startup_lazy",
                    role=self._current_startup_role(),
                )
            release_report = self._apply_bundled_release_snapshot_if_needed()
            if release_report:
                info = {**info, "settings_release_snapshot": release_report}
                self._add_startup_warning_from_report(startup_warnings, release_report)
            if self._should_repair_backgrounds_on_startup():
                background_repair_report = self._repair_background_settings_from_rows()
                if background_repair_report:
                    info = {**info, "background_settings_repair": background_repair_report}
                    self._add_startup_warning_from_report(startup_warnings, background_repair_report)
            else:
                info = {**info, "background_settings_startup": {"skipped": True, "reason": "role_has_no_background"}}
                record_metric(
                    "settings_background_startup_repair_skipped",
                    1,
                    reason="role_has_no_background",
                    role=self._current_startup_role(),
                )
            if self._should_prepare_operblock_on_startup():
                icons_report = self._ensure_default_operblock_icons()
                if icons_report:
                    info = {**info, "operblock_icons_startup": icons_report}
                    self._add_startup_warning_from_report(startup_warnings, icons_report)
            else:
                operblock_startup_metrics.record_value(
                    "settings_operblock_icons_seed_skipped",
                    "role_startup_lazy",
                    source="settings_service",
                )
                operblock_startup_metrics.record_value(
                    "settings_operblock_icons_seed_reason",
                    "role_startup_lazy",
                    source="settings_service",
                )
            if startup_warnings:
                info = {**info, "settings_startup_warnings": startup_warnings}
            self._prime_app_setting_cache()
            self._ready = True
            self._ready_info = dict(info)
            self._schedule_background_cache_warmup()
            if isinstance(release_report, dict) and release_report.get("reason") == SETTINGS_STARTUP_WRITE_BUSY_REASON:
                self._schedule_deferred_release_retry()
            return dict(info)

    def _schedule_deferred_release_retry(self) -> None:
        if self._deferred_release_stop_requested or self.db.settings_readonly or not self._pending_release_retry_spec:
            return
        if self._deferred_release_retry is not None:
            return
        spec = self._pending_release_retry_spec
        try:
            identity = file_identity(self.db.db_path)
        except (OSError, ValueError):
            identity = None
        if identity is None:
            record_metric("settings_release_retry_result", 1, status="cancelled", reason="target_identity_unavailable")
            return
        config = {
            "database_path": os.path.abspath(self.db.db_path), "database_identity": identity,
            "lock_path": os.path.abspath(self.db.lock_path), "baza_dir": self.db.baza_dir,
            "backups_dir": self.db.backups_dir, "backup_health_dir": self.db.backup_health_dir,
            "readonly": bool(self.db.settings_readonly), "runtime_context": self._runtime_context,
            **spec,
        }
        retry = _SettingsReleaseRetry(self, config)
        self._deferred_release_retry = retry
        retry.start()

    def _release_retry_context_is_current(self, config: dict) -> bool:
        return bool(
            not self._deferred_release_stop_requested
            and not self.db.settings_readonly
            and os.path.abspath(self.db.db_path) == config["database_path"]
            and os.path.abspath(self.db.lock_path) == config["lock_path"]
            and self._runtime_context == config.get("runtime_context")
            and self._pending_release_retry_spec == {
                "snapshot_path": config["snapshot_path"], "release_identity": config["release_identity"],
            }
        )

    def _release_retry_applied(
        self, config: dict, report: dict | None, app_setting_rows: list[dict], *, change_id: int, expected_epoch: int,
    ) -> bool:
        if not self._release_retry_context_is_current(config):
            return False
        accepted = self._install_app_setting_cache(
            app_setting_rows, change_id=change_id, expected_epoch=expected_epoch, invalidate_catalogs=True,
        )
        if report is not None:
            with self._ready_lock:
                self._ready_info["settings_release_snapshot"] = dict(report)
                warnings = [item for item in self._ready_info.get("settings_startup_warnings", [])
                            if item.get("source") != _RELEASE_APPLY_SOURCE]
                self._ready_info["settings_startup_warnings"] = warnings
            logger.info("Deferred settings release snapshot result: %s", report)
        return accepted

    def stop_deferred_release_retry(self, timeout_sec: float = 2.0) -> bool:
        """Stop only this service's existing retry owner; never create a service."""
        self._deferred_release_stop_requested = True
        retry = self._deferred_release_retry
        return retry is None or retry.stop(timeout_sec)

    def get_deferred_release_retry_probe(self) -> dict:
        retry = self._deferred_release_retry
        if retry is None:
            return {"running": False, "status": "not_started", "pending": False}
        # Observational only: a UI probe must not wait for a stop/join scope.
        process, cleanup = retry.process, retry.cleanup_process
        return {
            "running": retry.thread.is_alive(), "status": retry.status,
            "pending": retry.job is not None,
            "worker_state": _process_state(process) if process is not None else "stopped",
            "cleanup_state": _process_state(cleanup) if cleanup is not None else "stopped",
        }

    def create_manual_settings_backup(self) -> str:
        self.ensure_ready()
        return self.db.create_manual_backup()

    def _ensure_operblock_settings_on_demand(self) -> None:
        if self._operblock_settings_on_demand_checked:
            return
        self._operblock_settings_on_demand_checked = True
        report = self._ensure_operblock_settings_imported()
        if report:
            logger.info("Operblock settings prepared on demand: %s", report)

    def _ensure_operblock_icons_on_demand(self) -> None:
        if self._operblock_icons_on_demand_checked:
            return
        self._operblock_icons_on_demand_checked = True
        report = self._ensure_default_operblock_icons()
        if report:
            logger.info("Operblock icons prepared on demand: %s", report)

    def invalidate_cache(self, catalog_key: str | None = None, *, app_settings: bool = True) -> None:
        with self._value_cache_lock:
            if app_settings and catalog_key in {
                None,
                DISPLAY_SETTINGS_KEY,
                BACKGROUND_SETTINGS_KEY,
                STYLE_SETTINGS_KEY,
                PRINT_SETTINGS_KEY,
                OPERBLOCK_SETTINGS_KEY,
                LAB_ANALYSIS_KEY,
            }:
                self._app_setting_cache.clear()
                self._app_setting_cache_complete = False
                self._app_setting_cache_change_id = None
                self._app_setting_cache_epoch += 1
            if catalog_key in {None, DIET_TEMPLATES_KEY}:
                self._diet_templates_cache = None
        if catalog_key:
            self._snapshot_cache.pop(catalog_key, None)
            return
        self._snapshot_cache.clear()

    @property
    def startup_cache(self):
        if self.db.settings_readonly or not self.use_startup_cache:
            return None
        return startup_settings_cache_for(self.db.db_path)

    def _startup_app_setting_keys(self):
        cache = self.startup_cache
        return tuple(key for key, group in APP_SETTING_GROUPS.items() if cache and cache.snapshot(group))

    def _prime_app_setting_cache(self) -> None:
        from rem_card.app.startup_check_worker import current_startup_check_runner

        excluded_keys = self._startup_app_setting_keys()
        run = getattr(current_startup_check_runner(), "read_settings", None) if self.use_startup_cache else None

        def read():
            # The worker opens and closes its own read-only connection.
            return _read_complete_app_settings(self.db, excluded_keys=excluded_keys)

        rows, change_id = run(read) if callable(run) else read()
        self._install_app_setting_cache(rows, change_id=change_id)

    def _install_app_setting_cache(
        self, rows, *, change_id: int | None = None,
        expected_epoch: int | None = None, invalidate_catalogs: bool = False,
        retire_startup_overrides: bool = False,
    ) -> bool:
        primed: dict[tuple[str, str], Any] = {}
        for row in rows:
            try:
                value = json.loads(row["value_json"])
            except Exception:
                value = _APP_SETTING_MISSING
            primed[(str(row["scope"]), str(row["key"]))] = value
        with self._value_cache_lock:
            if expected_epoch is not None and expected_epoch != self._app_setting_cache_epoch:
                return False
            self._app_setting_cache = primed
            self._app_setting_cache_complete = True
            self._app_setting_cache_change_id = change_id
            self._app_setting_cache_epoch += 1
            if retire_startup_overrides:
                self._startup_app_setting_overrides.clear()
            if invalidate_catalogs:
                self._snapshot_cache.clear()
                self._diet_templates_cache = None
        return True

    def app_setting_cache_covers(self, change_id: int) -> bool:
        """Check an already prepared snapshot without doing network I/O in a GUI slot."""
        with self._value_cache_lock:
            return bool(
                self._app_setting_cache_complete
                and self._app_setting_cache_change_id is not None
                and self._app_setting_cache_change_id >= int(change_id)
            )

    def _schedule_background_cache_warmup(self) -> None:
        if not self._should_repair_backgrounds_on_startup():
            return
        with self._value_cache_lock:
            payload = self._app_setting_cache.get(
                ("shared", BACKGROUND_SETTINGS_KEY),
                _APP_SETTING_MISSING,
            )
        if not isinstance(payload, dict):
            return
        try:
            from rem_card.ui.shared.background_settings import (
                schedule_background_cache_warmup,
            )

            schedule_background_cache_warmup(
                copy.deepcopy(payload),
                settings_db_path=self.db.db_path,
            )
        except Exception as exc:
            logger.debug("Не удалось запланировать локальный кэш фона: %s", exc)

    def get_import_report(self) -> dict[str, Any]:
        self.ensure_ready()
        if self._import_report:
            return dict(self._import_report)
        return self.get_app_setting("shared", "settings_import_report", default={}) or {}

    def _ensure_legacy_import(self) -> None:
        seed_already_imported = False
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT value FROM settings_meta WHERE key = 'seed_import_version'"
            ).fetchone()
            if row and str(row[0]) == SEED_IMPORT_VERSION:
                seed_already_imported = True
            if seed_already_imported:
                existing_rows = 0
            else:
                existing_rows = 0
                for table, _key in (
                    ("drugs", "code"),
                    ("drug_groups", "code"),
                    ("lab_analysis_templates", "analysis_code"),
                    ("diet_templates", "template_key"),
                ):
                    existing_rows += int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] or 0)

        if seed_already_imported:
            self._ensure_legacy_prescription_overrides_imported()
            return

        with self.db.transaction("settings_legacy_import") as cursor:
            report = self._import_legacy_sources(cursor) if existing_rows == 0 else {
                "skipped": True,
                "reason": "settings DB уже содержит данные",
            }
            self._set_meta(cursor, "seed_import_version", SEED_IMPORT_VERSION)
            self._set_meta(cursor, "last_import_report_json", _stable_json(report))
            self._write_app_setting_in_tx(
                cursor,
                "shared",
                "settings_import_report",
                report,
                changed_by_role="system",
                catalog_key=DISPLAY_SETTINGS_KEY,
                log_change=False,
            )
            self._write_app_setting_in_tx(
                cursor,
                "shared",
                EMERGENCY_PASSWORD_KEY,
                DEFAULT_EMERGENCY_PASSWORD,
                changed_by_role="system",
                catalog_key=EMERGENCY_PASSWORD_CATALOG_KEY,
                log_change=False,
            )
            for catalog_key in (
                DRUG_CATALOG_KEY,
                ORDER_TEMPLATES_KEY,
                LAB_ANALYSIS_KEY,
                DIET_TEMPLATES_KEY,
                DOCTORS_KEY,
                PRINT_SETTINGS_KEY,
                DISPLAY_SETTINGS_KEY,
                BACKGROUND_SETTINGS_KEY,
                OPERBLOCK_ICONS_KEY,
                OPERBLOCK_SETTINGS_KEY,
                STYLE_SETTINGS_KEY,
                EMERGENCY_PASSWORD_CATALOG_KEY,
            ):
                self._bump_catalog_version(
                    cursor,
                    catalog_key,
                    entity_type=catalog_key,
                    entity_id=None,
                    operation="import",
                    changed_by_role="system",
                    before=None,
                    after=report if catalog_key == DRUG_CATALOG_KEY else None,
                )
            self._import_report = report

        with self.db.read_connection() as conn:
            ok, reason = run_quick_check(conn)
            if not ok:
                raise RuntimeError(f"settings DB quick_check after import failed: {reason}")
            ok, reason = run_integrity_check(conn)
            if not ok:
                raise RuntimeError(f"settings DB integrity_check after import failed: {reason}")
        self._ensure_legacy_prescription_overrides_imported()

    def _legacy_operblock_settings_payloads(self) -> dict[str, Any]:
        from rem_card.app import paths as app_paths
        from rem_card.services.operblock_anesthesia_types import (
            OPERBLOCK_ANESTHESIA_TYPES_VERSION,
            load_operblock_anesthesia_types,
            normalize_operblock_anesthesia_types_payload,
        )
        from rem_card.services.operblock_medication_presets import (
            OPERBLOCK_MEDICATION_PRESETS_VERSION,
            load_operblock_medication_presets,
            normalize_operblock_medication_presets_payload,
        )
        from rem_card.services.operblock_quick_order_buttons import (
            OPERBLOCK_QUICK_ORDER_BUTTONS_VERSION,
            load_operblock_quick_order_buttons,
            normalize_operblock_quick_order_buttons_payload,
        )
        from rem_card.services.operblock_quick_orders import (
            OPERBLOCK_QUICK_ORDERS_VERSION,
            load_operblock_quick_orders,
            normalize_operblock_quick_orders_payload,
        )
        from rem_card.services.operblock_team import (
            OPERBLOCK_TEAM_VERSION,
            load_operblock_team,
            normalize_operblock_team_payload,
        )

        seed_dir = str(getattr(app_paths, "SEED_DIR", "") or "")
        user_dir = self._legacy_user_dict_dir(app_paths)

        def safe_payload(key: str, builder, fallback: dict[str, Any]) -> dict[str, Any]:
            try:
                payload = builder()
                return payload if isinstance(payload, dict) else dict(fallback)
            except Exception as exc:
                logger.warning("Legacy operblock settings import skipped for %s: %s", key, exc)
                return dict(fallback)

        return {
            OPERBLOCK_TEAM_APP_KEY: safe_payload(
                OPERBLOCK_TEAM_APP_KEY,
                lambda: normalize_operblock_team_payload(
                    {
                        "version": OPERBLOCK_TEAM_VERSION,
                        "items": load_operblock_team(user_dict_dir=user_dir),
                    }
                ),
                {"version": OPERBLOCK_TEAM_VERSION, "items": []},
            ),
            OPERBLOCK_ANESTHESIA_TYPES_APP_KEY: safe_payload(
                OPERBLOCK_ANESTHESIA_TYPES_APP_KEY,
                lambda: normalize_operblock_anesthesia_types_payload(
                    {
                        "version": OPERBLOCK_ANESTHESIA_TYPES_VERSION,
                        "items": load_operblock_anesthesia_types(user_dict_dir=user_dir),
                    }
                ),
                {"version": OPERBLOCK_ANESTHESIA_TYPES_VERSION, "items": []},
            ),
            OPERBLOCK_QUICK_ORDER_BUTTONS_APP_KEY: safe_payload(
                OPERBLOCK_QUICK_ORDER_BUTTONS_APP_KEY,
                lambda: normalize_operblock_quick_order_buttons_payload(
                    {
                        "version": OPERBLOCK_QUICK_ORDER_BUTTONS_VERSION,
                        "items": load_operblock_quick_order_buttons(user_dict_dir=user_dir),
                    }
                ),
                {"version": OPERBLOCK_QUICK_ORDER_BUTTONS_VERSION, "items": []},
            ),
            OPERBLOCK_QUICK_ORDERS_APP_KEY: safe_payload(
                OPERBLOCK_QUICK_ORDERS_APP_KEY,
                lambda: normalize_operblock_quick_orders_payload(
                    {
                        "version": OPERBLOCK_QUICK_ORDERS_VERSION,
                        "items": load_operblock_quick_orders(seed_dir=seed_dir, user_dict_dir=user_dir),
                    }
                ),
                {"version": OPERBLOCK_QUICK_ORDERS_VERSION, "items": []},
            ),
            OPERBLOCK_MEDICATION_PRESETS_APP_KEY: safe_payload(
                OPERBLOCK_MEDICATION_PRESETS_APP_KEY,
                lambda: normalize_operblock_medication_presets_payload(
                    {
                        "version": OPERBLOCK_MEDICATION_PRESETS_VERSION,
                        "items": load_operblock_medication_presets(
                            seed_dir=seed_dir,
                            user_dict_dir=user_dir,
                            include_disabled=True,
                        ),
                    }
                ),
                {"version": OPERBLOCK_MEDICATION_PRESETS_VERSION, "items": []},
            ),
        }

    def _ensure_operblock_settings_imported(self) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            placeholders = ",".join("?" for _ in OPERBLOCK_LEGACY_IMPORT_APP_SETTING_KEYS)
            rows = conn.execute(
                f"""
                SELECT key
                FROM app_settings
                WHERE scope = ? AND key IN ({placeholders})
                """,
                (OPERBLOCK_SETTINGS_SCOPE, *OPERBLOCK_LEGACY_IMPORT_APP_SETTING_KEYS),
            ).fetchall()
            existing_keys = {str(row["key"]) for row in rows}
        missing_keys = [key for key in OPERBLOCK_LEGACY_IMPORT_APP_SETTING_KEYS if key not in existing_keys]
        if not missing_keys:
            return None
        payloads = self._legacy_operblock_settings_payloads()
        if not payloads:
            return None

        changed: dict[str, Any] = {}
        lock_report = self._settings_startup_write_precheck_report(
            source="settings_operblock_legacy_import",
            operation_label="подготовка настроек оперблока",
            imported=False,
            missing_keys=missing_keys,
        )
        if lock_report:
            return lock_report
        try:
            with self.db.transaction("settings_operblock_legacy_import") as cursor:
                for key in missing_keys:
                    if self._select_app_setting(cursor, OPERBLOCK_SETTINGS_SCOPE, key) is not None:
                        continue
                    payload = payloads[key]
                    self._write_app_setting_in_tx(
                        cursor,
                        OPERBLOCK_SETTINGS_SCOPE,
                        key,
                        payload,
                        changed_by_role="system",
                        catalog_key=OPERBLOCK_SETTINGS_KEY,
                        log_change=False,
                    )
                    changed[key] = payload
                if changed:
                    self._bump_catalog_version(
                        cursor,
                        OPERBLOCK_SETTINGS_KEY,
                        "operblock_settings",
                        None,
                        "import",
                        changed_by_role="system",
                        before=None,
                        after=changed,
                    )
        except Exception as exc:
            if self._is_settings_startup_write_busy(exc):
                return self._settings_startup_write_skipped_report(
                    source="settings_operblock_legacy_import",
                    operation_label="подготовка настроек оперблока",
                    exc=exc,
                    imported=False,
                    missing_keys=missing_keys,
                )
            raise
        if not changed:
            return None
        return {
            "imported": True,
            "source": "settings_operblock_legacy_import",
            "keys": sorted(changed.keys()),
        }

    def _apply_bundled_release_snapshot_if_needed(self) -> dict[str, Any]:
        from rem_card.app.runtime_paths import is_compiled
        from rem_card.data.settings.settings_release import (
            SETTINGS_RELEASE_APPLIED_HASH_KEY,
            apply_settings_release_snapshot,
            find_release_snapshot_path,
            load_settings_release_manifest,
        )

        should_apply = is_compiled() or os.environ.get("REMCARD_APPLY_SETTINGS_RELEASE_SNAPSHOT") == "1"
        if not should_apply:
            return {}
        snapshot_path = find_release_snapshot_path()
        if not snapshot_path:
            return {}
        try:
            manifest = load_settings_release_manifest(snapshot_path)
        except Exception:
            manifest = None
        if isinstance(manifest, dict):
            manifest_hash = str(manifest.get("content_hash") or "")
            if manifest_hash:
                with self.db.read_connection() as conn:
                    row = conn.execute(
                        "SELECT value FROM settings_meta WHERE key = ?",
                        (SETTINGS_RELEASE_APPLIED_HASH_KEY,),
                    ).fetchone()
                if row and str(row["value"] or "") == manifest_hash:
                    report = {
                        "applied": False,
                        "reason": "already_applied",
                        "snapshot_hash": manifest_hash,
                        "release_version": str(manifest.get("release_version") or ""),
                        "changed_rows": 0,
                        "fast_path": "manifest",
                    }
                    logger.info("Settings release snapshot result: %s", report)
                    return report
        lock_report = self._settings_startup_write_precheck_report(
            source="settings_release_snapshot_apply",
            operation_label="служебное обновление настроек из пакета",
            applied=False,
            changed_rows=0,
        )
        if lock_report:
            if manifest is not None:
                self._pending_release_retry_spec = {
                    "snapshot_path": os.path.abspath(snapshot_path),
                    "release_identity": {key: str(manifest.get(key) or "") for key in ("content_hash", "release_version", "release_commit")},
                }
            return lock_report
        try:
            report = apply_settings_release_snapshot(
                self.db,
                snapshot_path,
                bump_catalog_version=self._bump_catalog_version,
            )
        except Exception as exc:
            if self._is_settings_startup_write_busy(exc):
                if manifest is not None:
                    self._pending_release_retry_spec = {
                        "snapshot_path": os.path.abspath(snapshot_path),
                        "release_identity": {key: str(manifest.get(key) or "") for key in ("content_hash", "release_version", "release_commit")},
                    }
                return self._settings_startup_write_skipped_report(
                    source="settings_release_snapshot_apply",
                    operation_label="служебное обновление настроек из пакета",
                    exc=exc,
                    applied=False,
                    changed_rows=0,
                )
            raise RuntimeError(f"Не удалось применить пакет обновления настроек: {exc}") from exc
        if report.get("applied"):
            self.invalidate_cache()
        logger.info("Settings release snapshot result: %s", report)
        return report

    def _read_background_repair_rows(self) -> tuple[Any, list[Any]]:
        with self.db.read_connection() as conn:
            app_row = conn.execute(
                "SELECT * FROM app_settings WHERE scope = 'shared' AND key = 'background_settings'"
            ).fetchone()
            background_rows = conn.execute(
                """
                SELECT background_key, value_json, image_blob IS NOT NULL AS has_image_blob
                FROM ui_backgrounds
                WHERE enabled = 1
                ORDER BY active DESC, background_key ASC
                """
            ).fetchall()
        return app_row, list(background_rows)

    @staticmethod
    def _background_payload_from_row(app_row: Any) -> dict[str, Any]:
        if app_row and app_row["value_json"]:
            try:
                raw_payload = json.loads(app_row["value_json"])
                return raw_payload if isinstance(raw_payload, dict) else {}
            except Exception:
                pass
        return {}

    def _available_background_entries(
        self,
        current_normalized: dict[str, Any],
        background_blob_by_key: dict[str, bool],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        background_blob_by_key = {
            str(key or ""): bool(value)
            for key, value in background_blob_by_key.items()
        }
        current_backgrounds: list[dict[str, Any]] = []
        pruned_entries: list[dict[str, Any]] = []
        for entry in list(current_normalized.get("backgrounds") or []):
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id") or "")
            if entry_id == "default" or self._background_entry_has_available_image(
                entry,
                background_blob_by_key.get(entry_id, False),
            ):
                current_backgrounds.append(entry)
            else:
                pruned_entries.append(entry)
        return current_backgrounds, pruned_entries

    def _restored_background_entries(
        self,
        background_rows: list[Any],
        current_ids: set[str],
    ) -> list[dict[str, Any]]:
        restored_entries: list[dict[str, Any]] = []
        for row in background_rows:
            background_key = str(row["background_key"] or "").strip()
            if not background_key or background_key in current_ids:
                continue
            try:
                value = json.loads(row["value_json"] or "{}")
            except Exception:
                value = {}
            if not isinstance(value, dict):
                continue
            entry = dict(value)
            entry["id"] = str(entry.get("id") or background_key)
            if entry["id"] in current_ids:
                continue
            if not self._background_entry_has_available_image(entry, bool(row["has_image_blob"])):
                continue
            restored_entries.append(entry)
            current_ids.add(entry["id"])
        return restored_entries

    @staticmethod
    def _background_repair_pending_fields(
        restored_entries: list[dict[str, Any]],
        pruned_entries: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "restored_rows_pending": len(restored_entries),
            "restored_ids": [str(item.get("id") or "") for item in restored_entries],
            "pruned_rows_pending": len(pruned_entries),
            "pruned_ids": [str(item.get("id") or "") for item in pruned_entries],
        }

    def _write_repaired_background_payload(self, repaired_payload: dict[str, Any]) -> None:
        with self.db.transaction("settings_background_settings_repair") as cursor:
            before = self._select_app_setting(cursor, "shared", "background_settings")
            self._write_app_setting_in_tx(
                cursor,
                "shared",
                "background_settings",
                repaired_payload,
                changed_by_role="repair",
                catalog_key=BACKGROUND_SETTINGS_KEY,
                log_change=False,
            )
            # ui_backgrounds already is the repair source here; syncing it back would
            # re-read and rewrite background image blobs during startup.
            self._bump_catalog_version(
                cursor,
                BACKGROUND_SETTINGS_KEY,
                "background_settings",
                "shared:background_settings",
                "repair_missing_rows",
                changed_by_role="repair",
                before=before,
                after=repaired_payload,
            )

    def _repair_background_settings_from_rows(self) -> dict[str, Any] | None:
        try:
            from rem_card.ui.shared.background_settings import normalize_background_settings_payload
        except Exception:
            return None

        app_row, background_rows = self._read_background_repair_rows()
        current_payload = self._background_payload_from_row(app_row)
        current_normalized = normalize_background_settings_payload(current_payload)
        background_blob_by_key = {
            str(row["background_key"] or ""): bool(row["has_image_blob"])
            for row in background_rows
        }
        current_backgrounds, pruned_entries = self._available_background_entries(
            current_normalized,
            background_blob_by_key,
        )
        current_ids = {str(item.get("id") or "") for item in current_backgrounds}
        restored_entries = self._restored_background_entries(background_rows, current_ids)
        if not restored_entries and not pruned_entries:
            return None

        repaired_payload = normalize_background_settings_payload({"backgrounds": [*current_backgrounds, *restored_entries]})
        pending_fields = self._background_repair_pending_fields(restored_entries, pruned_entries)
        lock_report = self._settings_startup_write_precheck_report(
            source="settings_background_settings_repair",
            operation_label="восстановление списка фоновых картинок",
            repaired=False,
            **pending_fields,
        )
        if lock_report:
            return lock_report
        try:
            self._write_repaired_background_payload(repaired_payload)
        except Exception as exc:
            if self._is_settings_startup_write_busy(exc):
                return self._settings_startup_write_skipped_report(
                    source="settings_background_settings_repair",
                    operation_label="восстановление списка фоновых картинок",
                    exc=exc,
                    repaired=False,
                    **pending_fields,
                )
            raise
        return {
            "repaired": True,
            "restored_rows": len(restored_entries),
            "restored_ids": pending_fields["restored_ids"],
            "pruned_rows": len(pruned_entries),
            "pruned_ids": pending_fields["pruned_ids"],
        }

    def _background_entry_has_available_image(self, entry: dict[str, Any], has_image_blob: bool) -> bool:
        file_name = os.path.basename(str(entry.get("file") or "").strip().replace("\\", os.sep).replace("/", os.sep))
        if not file_name:
            return False

        shared_path = os.path.join(self.db.settings_dir, "backgrounds", file_name)
        if os.path.isfile(shared_path):
            return True

        try:
            from rem_card.ui.shared.background_settings import background_legacy_file_path

            if os.path.isfile(background_legacy_file_path(file_name)):
                return True
        except Exception:
            pass

        return bool(has_image_blob)

    def _import_legacy_sources(self, cursor) -> dict[str, Any]:
        started = time.perf_counter()
        warnings: list[str] = []
        from rem_card.app import paths as app_paths

        seed_dir = app_paths.SEED_DIR
        user_dir = self._legacy_user_dict_dir(app_paths)
        package_root = os.path.abspath(os.path.join(os.path.dirname(app_paths.__file__), ".."))
        bundled_settings_dir = os.path.join(app_paths.get_resources_dir(), "rem_card", "settings")
        package_settings_dir = os.path.join(package_root, "settings")

        def legacy_dict(file_name: str) -> dict[str, Any]:
            return _read_json_dict(
                _first_existing_path(os.path.join(user_dir, file_name), os.path.join(seed_dir, file_name)),
                warnings=warnings,
            )

        def legacy_any(file_name: str) -> Any:
            return _read_json_any(
                _first_existing_path(os.path.join(user_dir, file_name), os.path.join(seed_dir, file_name)),
                warnings=warnings,
            )

        def settings_path(*parts: str) -> str:
            return _first_existing_path(
                os.path.join(bundled_settings_dir, *parts),
                os.path.join(package_settings_dir, *parts),
            )

        overrides_path = self._legacy_user_overrides_path(app_paths)
        overrides = _read_optional_json_dict(overrides_path, warnings=warnings)

        counts: dict[str, int] = {}
        merged_by_name: dict[str, dict[str, tuple[dict[str, Any], int, str]]] = {}
        for name, file_name in PRESCRIPTION_SEED_SOURCES.items():
            seed = _read_json_dict(os.path.join(seed_dir, file_name), warnings=warnings)
            merged_by_name[name] = self._merged_legacy_catalog(seed, overrides.get(name), source_name=file_name)

        counts["groups"] = self._import_groups(cursor, merged_by_name["groups"])
        counts["dosage_forms"] = self._import_forms(cursor, merged_by_name["forms"])
        counts["routes"] = self._import_routes(cursor, merged_by_name["admin_types"])
        counts["solvents"] = self._import_solvents(cursor, merged_by_name["diluents"])
        counts["drugs"] = self._import_drugs(cursor, merged_by_name["drugs"])
        counts["order_templates"] = self._import_order_templates(
            cursor,
            merged_by_name["templates"],
            overrides.get("template_order"),
        )
        counts["doctors"] = self._import_doctors(
            cursor,
            legacy_any("death_protocol_doctors.json"),
        )
        counts["diet_templates"] = self._import_diet_templates(
            cursor,
            legacy_dict("diet_templates.json"),
        )
        counts["lab_templates"] = self._import_lab_templates(
            cursor,
            legacy_dict("lab_analysis_templates.json"),
        )
        counts["display_settings"] = self._import_json_app_setting(
            cursor,
            "shared",
            "display_settings",
            settings_path("display_settings", "display_settings.json"),
            warnings=warnings,
            catalog_key=DISPLAY_SETTINGS_KEY,
        )
        counts["background_settings"] = self._import_background_settings(
            cursor,
            settings_path("display_settings", "background_settings.json"),
            warnings=warnings,
        )
        counts["lab_columns_settings"] = self._import_json_app_setting(
            cursor,
            "shared",
            "lab_orders_columns",
            settings_path("display_settings", "lab_orders_columns.json"),
            warnings=warnings,
            catalog_key=DISPLAY_SETTINGS_KEY,
        )
        counts["style_settings"] = self._import_json_app_setting(
            cursor,
            "shared",
            "style_settings",
            settings_path("color_scheme", "style_settings.json"),
            warnings=warnings,
            catalog_key=STYLE_SETTINGS_KEY,
        )
        counts["print_settings"] = self._import_default_print_settings(cursor)
        report = {
            "source_seed_dir": seed_dir,
            "source_user_dir": user_dir,
            "source_user_overrides_path": overrides_path,
            "counts": counts,
            "warnings": warnings,
            "imported_at": now_text(),
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }
        if overrides:
            self._set_meta(cursor, LEGACY_PRESCRIPTION_OVERRIDE_IMPORT_META_KEY, _hash_value(overrides))
        record_metric("settings_import_ms", report["elapsed_ms"], force_flush=True)
        logger.info("Settings legacy import report: %s", report)
        return report

    @staticmethod
    def _is_external_dictionary_dir(app_paths: Any, path: str) -> bool:
        try:
            external_dir = os.path.join(app_paths.get_executable_dir(), "rem_card", "data", "dictionaries")
        except Exception:
            return False
        try:
            return os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(external_dir))
        except Exception:
            return False

    def _legacy_user_dict_dir(self, app_paths: Any) -> str:
        seed_dir = str(getattr(app_paths, "SEED_DIR", "") or "")
        user_dir = str(getattr(app_paths, "USER_DICT_DIR", "") or "")
        if user_dir and not self._is_external_dictionary_dir(app_paths, user_dir):
            return user_dir
        return seed_dir

    @staticmethod
    def _legacy_user_overrides_path(app_paths: Any) -> str:
        seed_dir = str(getattr(app_paths, "SEED_DIR", "") or "")
        user_dir = str(getattr(app_paths, "USER_DICT_DIR", "") or "")
        if SettingsService._is_external_dictionary_dir(app_paths, user_dir):
            user_dir = seed_dir
        candidates = [
            os.path.join(user_dir, "user_overrides.json"),
            os.path.join(seed_dir, "user_overrides.json"),
        ]
        baza_dir = str(getattr(app_paths, "BAZA_DIR", "") or "")
        if baza_dir:
            candidates.append(os.path.join(baza_dir, "rem_card", "data", "dictionaries", "user_overrides.json"))
        for candidate in candidates:
            if candidate and os.path.exists(candidate):
                return candidate
        return ""

    def _ensure_legacy_prescription_overrides_imported(self) -> None:
        warnings: list[str] = []
        from rem_card.app import paths as app_paths

        overrides_path = self._legacy_user_overrides_path(app_paths)
        overrides = _read_optional_json_dict(overrides_path, warnings=warnings)
        if not overrides:
            return
        overrides_hash = _hash_value(overrides)
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT value FROM settings_meta WHERE key = ?",
                (LEGACY_PRESCRIPTION_OVERRIDE_IMPORT_META_KEY,),
            ).fetchone()
            if row:
                return
            if not self._legacy_override_repair_needed(conn):
                return

        with self.db.transaction("settings_legacy_prescription_overrides") as cursor:
            changed = self._apply_legacy_prescription_overrides(
                cursor,
                overrides,
                seed_dir=app_paths.SEED_DIR,
                warnings=warnings,
            )
            self._set_meta(cursor, LEGACY_PRESCRIPTION_OVERRIDE_IMPORT_META_KEY, overrides_hash)
            self._set_meta(cursor, "last_legacy_prescription_overrides_path", overrides_path)
            if changed["drug_catalog"]:
                self._bump_catalog_version(
                    cursor,
                    DRUG_CATALOG_KEY,
                    entity_type="drug_catalog",
                    entity_id=None,
                    operation="legacy_override_import",
                    changed_by_role="system",
                    before=None,
                    after={
                        "source": overrides_path,
                        "changed_rows": changed["drug_catalog"],
                        "warnings": warnings,
                    },
                )
            if changed["order_templates"]:
                self._bump_catalog_version(
                    cursor,
                    ORDER_TEMPLATES_KEY,
                    entity_type="order_templates",
                    entity_id=None,
                    operation="legacy_override_import",
                    changed_by_role="system",
                    before=None,
                    after={
                        "source": overrides_path,
                        "changed_rows": changed["order_templates"],
                        "warnings": warnings,
                    },
                )

    @staticmethod
    def _legacy_override_repair_needed(conn) -> bool:
        for table in (
            "drug_groups",
            "dosage_forms",
            "administration_routes",
            "solvents",
            "drugs",
            "order_templates",
        ):
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM {table}
                WHERE COALESCE(source, '') IN ('override', 'manual')
                """
            ).fetchone()
            if int(row["cnt"] if row else 0) > 0:
                return False
        return True

    def _apply_legacy_prescription_overrides(
        self,
        cursor,
        overrides: dict[str, Any],
        *,
        seed_dir: str,
        warnings: list[str],
    ) -> dict[str, int]:
        changed = {"drug_catalog": 0, "order_templates": 0}
        merged_by_name: dict[str, dict[str, tuple[dict[str, Any], int, str]]] = {}
        for name, file_name in PRESCRIPTION_SEED_SOURCES.items():
            seed = _read_json_dict(os.path.join(seed_dir, file_name), warnings=warnings)
            merged_by_name[name] = self._merged_legacy_catalog(seed, overrides.get(name), source_name=file_name)

        changed["drug_catalog"] += self._apply_legacy_override_items(
            cursor,
            "drug_groups",
            "code",
            merged_by_name["groups"],
            self._upsert_group,
        )
        changed["drug_catalog"] += self._apply_legacy_override_items(
            cursor,
            "dosage_forms",
            "code",
            merged_by_name["forms"],
            self._upsert_form,
        )
        changed["drug_catalog"] += self._apply_legacy_override_items(
            cursor,
            "administration_routes",
            "code",
            merged_by_name["admin_types"],
            self._upsert_route,
        )
        changed["drug_catalog"] += self._apply_legacy_override_items(
            cursor,
            "solvents",
            "code",
            merged_by_name["diluents"],
            self._upsert_solvent,
        )
        changed["drug_catalog"] += self._apply_legacy_override_items(
            cursor,
            "drugs",
            "code",
            merged_by_name["drugs"],
            self._upsert_drug,
        )

        template_order = list(overrides.get("template_order")) if isinstance(overrides.get("template_order"), list) else []
        order_index = {str(key): idx + 1 for idx, key in enumerate(template_order)}
        ordered_templates: dict[str, tuple[dict[str, Any], int, str]] = {}
        for fallback_sort, (code, (payload, enabled, source)) in enumerate(merged_by_name["templates"].items(), start=1):
            if source != "override":
                continue
            sort_order = order_index.get(str(code), len(order_index) + fallback_sort)
            ordered_templates[code] = (payload, enabled, source)
            payload["_legacy_sort_order"] = sort_order
        changed["order_templates"] += self._apply_legacy_override_items(
            cursor,
            "order_templates",
            "template_key",
            ordered_templates,
            self._upsert_order_template,
            sort_order_from_payload="_legacy_sort_order",
        )
        return changed

    def _apply_legacy_override_items(
        self,
        cursor,
        table: str,
        key_column: str,
        items: dict[str, tuple[dict[str, Any], int, str]],
        upsert,
        *,
        sort_order_from_payload: str | None = None,
    ) -> int:
        changed = 0
        for fallback_sort_order, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            if source != "override":
                continue
            row = self._select_by_key(cursor, table, key_column, code)
            if row and str(row.get("source") or "") == "manual":
                continue
            sort_order = int(payload.pop(sort_order_from_payload, fallback_sort_order)) if sort_order_from_payload else fallback_sort_order
            payload_json = _stable_json(payload)
            if row:
                row_payload = str(row.get("payload_json") or "")
                row_enabled = int(row.get("enabled") if row.get("enabled") is not None else 1)
                row_sort_order = int(row.get("sort_order") if row.get("sort_order") is not None else 0)
                row_source = str(row.get("source") or "")
                if (
                    row_payload == payload_json
                    and row_enabled == int(enabled)
                    and row_sort_order == int(sort_order)
                    and row_source == "override"
                ):
                    continue
            upsert(cursor, code, payload, enabled=enabled, sort_order=sort_order, source="override", bump=False)
            changed += 1
        return changed

    @staticmethod
    def _set_meta(cursor, key: str, value: str) -> None:
        cursor.execute(
            """
            INSERT INTO settings_meta (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), now_text()),
        )

    @staticmethod
    def _merged_legacy_catalog(
        seed: dict[str, Any],
        overrides_raw: Any,
        *,
        source_name: str,
    ) -> dict[str, tuple[dict[str, Any], int, str]]:
        overrides = overrides_raw if isinstance(overrides_raw, dict) else {}
        ordered_keys = list(seed.keys())
        for key in overrides:
            if key not in seed:
                ordered_keys.append(key)
        result: dict[str, tuple[dict[str, Any], int, str]] = {}
        for key in ordered_keys:
            seed_payload = _payload_dict(seed.get(key))
            override_payload = _payload_dict(overrides.get(key))
            if override_payload.get("_deleted"):
                payload = dict(seed_payload)
                payload["_deleted"] = True
                result[str(key)] = (payload, 0, "override")
                continue
            if key in overrides and override_payload:
                result[str(key)] = (dict(override_payload), 1, "override")
            else:
                result[str(key)] = (dict(seed_payload), 1, f"seed:{source_name}")
        return result

    def _import_groups(self, cursor, items: dict[str, tuple[dict[str, Any], int, str]]) -> int:
        count = 0
        for sort_order, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            self._upsert_group(cursor, code, payload, enabled=enabled, sort_order=sort_order, source=source, bump=False)
            count += 1
        return count

    def _import_forms(self, cursor, items: dict[str, tuple[dict[str, Any], int, str]]) -> int:
        count = 0
        for sort_order, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            self._upsert_form(cursor, code, payload, enabled=enabled, sort_order=sort_order, source=source, bump=False)
            count += 1
        return count

    def _import_routes(self, cursor, items: dict[str, tuple[dict[str, Any], int, str]]) -> int:
        count = 0
        for sort_order, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            self._upsert_route(cursor, code, payload, enabled=enabled, sort_order=sort_order, source=source, bump=False)
            count += 1
        return count

    def _import_solvents(self, cursor, items: dict[str, tuple[dict[str, Any], int, str]]) -> int:
        count = 0
        for sort_order, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            self._upsert_solvent(cursor, code, payload, enabled=enabled, sort_order=sort_order, source=source, bump=False)
            count += 1
        return count

    def _import_drugs(self, cursor, items: dict[str, tuple[dict[str, Any], int, str]]) -> int:
        count = 0
        for sort_order, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            self._upsert_drug(cursor, code, payload, enabled=enabled, sort_order=sort_order, source=source, bump=False)
            count += 1
        return count

    def _import_order_templates(
        self,
        cursor,
        items: dict[str, tuple[dict[str, Any], int, str]],
        order_keys: Any,
    ) -> int:
        ordered = list(order_keys) if isinstance(order_keys, list) else []
        order_index = {str(key): idx + 1 for idx, key in enumerate(ordered)}
        count = 0
        for fallback_sort, (code, (payload, enabled, source)) in enumerate(items.items(), start=1):
            sort_order = order_index.get(str(code), len(order_index) + fallback_sort)
            self._upsert_order_template(
                cursor,
                code,
                payload,
                enabled=enabled,
                sort_order=sort_order,
                source=source,
                bump=False,
            )
            count += 1
        return count

    def _import_doctors(self, cursor, payload: Any) -> int:
        raw = payload.get("doctors", payload.get("items", [])) if isinstance(payload, dict) else payload
        if not isinstance(raw, list):
            raw = []
        seen = set()
        count = 0
        for sort_order, item in enumerate(raw, start=1):
            if isinstance(item, dict):
                full_name = " ".join(str(
                    item.get("full_name")
                    or item.get("name")
                    or item.get("doctor")
                    or item.get("fio")
                    or ""
                ).split())
                position = " ".join(str(item.get("position") or "").split())
            else:
                full_name = " ".join(str(item or "").split())
                position = ""
            key = full_name.lower()
            if not full_name or key in seen:
                continue
            seen.add(key)
            code = _slug(full_name, f"doctor_{sort_order}")
            cursor.execute(
                """
                INSERT INTO doctors (
                    code, full_name, short_name, position, department, signature_text,
                    enabled, sort_order, revision, payload_json, source, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, '', ?, 1, ?, 1, ?, 'legacy_json', ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    full_name = excluded.full_name,
                    position = excluded.position,
                    signature_text = excluded.signature_text,
                    sort_order = excluded.sort_order,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    code,
                    full_name,
                    full_name,
                    position,
                    full_name,
                    sort_order,
                    _stable_json({"full_name": full_name, "position": position}),
                    now_text(),
                    now_text(),
                ),
            )
            count += 1
        return count

    def _import_diet_templates(self, cursor, payload: dict[str, Any]) -> int:
        raw_templates = payload.get("templates", []) if isinstance(payload, dict) else []
        items: list[tuple[Any, dict[str, Any]]] = []
        if isinstance(raw_templates, dict):
            items = [(key, dict(value)) for key, value in raw_templates.items() if isinstance(value, dict)]
        elif isinstance(raw_templates, list):
            items = [(idx, dict(value)) for idx, value in enumerate(raw_templates, start=1) if isinstance(value, dict)]
        count = 0
        for sort_order, (fallback_key, raw) in enumerate(items, start=1):
            if raw.get("_deleted"):
                enabled = 0
            else:
                enabled = 1
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            schedule_json = _normalize_diet_schedule(raw.get("schedule", raw.get("schedule_json", [])))
            full_payload = dict(raw)
            full_payload["schedule_json"] = schedule_json
            details = raw.get("details", raw.get("details_json", {}))
            full_payload["details_json"] = (
                str(details or "{}") if isinstance(details, str) else _stable_json(details or {})
            )
            key = str(raw.get("template_key") or raw.get("code") or raw.get("id") or fallback_key)
            template_key = _slug(key or name, f"diet_{sort_order}")
            cursor.execute(
                """
                INSERT INTO diet_templates (
                    template_key, name, display_name, description, payload_json,
                    enabled, sort_order, revision, source, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'legacy_json', ?, ?)
                ON CONFLICT(template_key) DO UPDATE SET
                    name = excluded.name,
                    display_name = excluded.display_name,
                    description = excluded.description,
                    payload_json = excluded.payload_json,
                    enabled = excluded.enabled,
                    sort_order = excluded.sort_order,
                    updated_at = excluded.updated_at
                """,
                (
                    template_key,
                    name,
                    str(raw.get("display_name") or name),
                    str(raw.get("diet_text") or raw.get("description") or ""),
                    _stable_json(full_payload),
                    enabled,
                    sort_order,
                    str(raw.get("created_at") or now_text()),
                    str(raw.get("updated_at") or now_text()),
                ),
            )
            count += 1
        return count

    def _import_lab_templates(self, cursor, payload: dict[str, Any]) -> int:
        raw_materials = payload.get("materials", []) if isinstance(payload, dict) else []
        materials = [
            {"code": str(code), "label": str(label), "built_in": True, "version": 1}
            for code, label in LAB_MATERIAL_LABELS.items()
        ]
        used_codes = {item["code"] for item in materials}
        used_labels = {item["label"].lower() for item in materials}
        if isinstance(raw_materials, list):
            for raw in raw_materials:
                if not isinstance(raw, dict) or raw.get("_deleted"):
                    continue
                label = str(raw.get("label") or raw.get("name") or "").strip()
                if not label:
                    continue
                raw_code = str(raw.get("code") or "").strip()
                if raw_code in LAB_MATERIAL_LABELS or label.lower() in used_labels:
                    continue
                code = _slug(raw_code or label, f"material_{len(materials) + 1}")
                while code in used_codes:
                    code = f"{code}_{len(used_codes) + 1}"
                used_codes.add(code)
                used_labels.add(label.lower())
                materials.append({"code": code, "label": label, "built_in": False, "version": int(raw.get("version") or 1)})
        self._write_app_setting_in_tx(
            cursor,
            "shared",
            "lab_materials",
            materials,
            changed_by_role="system",
            catalog_key=LAB_ANALYSIS_KEY,
            log_change=False,
        )
        labels = {item["code"]: item["label"] for item in materials}

        raw_templates = payload.get("templates", []) if isinstance(payload, dict) else []
        if isinstance(raw_templates, dict):
            raw_templates = list(raw_templates.values())
        if not isinstance(raw_templates, list):
            raw_templates = []
        count = 0
        used_codes_templates: set[str] = set()
        for sort_order, raw in enumerate(raw_templates, start=1):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            code = _slug(raw.get("code") or name, f"analysis_{sort_order}")
            suffix = 2
            base = code
            while code in used_codes_templates:
                code = f"{base}_{suffix}"
                suffix += 1
            used_codes_templates.add(code)
            default_times = _normalize_lab_times(raw.get("default_times"))
            full_payload = dict(raw)
            full_payload["default_times"] = default_times
            cursor.execute(
                """
                INSERT INTO lab_analysis_templates (
                    analysis_code, name, display_name, category, material, aliases_json,
                    default_priority, fasting_required, enabled, frequent, sort_order,
                    payload_json, revision, source, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy_json', ?, ?)
                ON CONFLICT(analysis_code) DO UPDATE SET
                    name = excluded.name,
                    display_name = excluded.display_name,
                    category = excluded.category,
                    material = excluded.material,
                    aliases_json = excluded.aliases_json,
                    enabled = excluded.enabled,
                    frequent = excluded.frequent,
                    sort_order = excluded.sort_order,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    code,
                    name,
                    str(raw.get("display_name") or name),
                    str(raw.get("category") or ""),
                    _normalize_lab_material(raw.get("material"), labels),
                    _stable_json(raw.get("aliases") or raw.get("aliases_json") or []),
                    str(raw.get("default_priority") or ""),
                    _normalize_bool_int(raw.get("fasting_required", False)),
                    0 if raw.get("_deleted") else _enabled_from_int(raw.get("enabled", 1)),
                    _normalize_bool_int(raw.get("frequent", False)),
                    sort_order,
                    _stable_json(full_payload),
                    int(raw.get("version") or 1),
                    str(raw.get("created_at") or now_text()),
                    str(raw.get("updated_at") or now_text()),
                ),
            )
            count += 1
        return count

    def _import_json_app_setting(
        self,
        cursor,
        scope: str,
        key: str,
        path: str,
        *,
        warnings: list[str],
        catalog_key: str,
        fallback_path: str | None = None,
    ) -> int:
        source = path
        if not os.path.exists(source) and fallback_path:
            source = fallback_path
        payload = _read_json_dict(source, warnings=warnings)
        if not payload:
            return 0
        self._write_app_setting_in_tx(
            cursor,
            scope,
            key,
            payload,
            changed_by_role="system",
            catalog_key=catalog_key,
            log_change=False,
        )
        return 1

    def _import_background_settings(self, cursor, path: str, *, warnings: list[str]) -> int:
        payload = _read_json_dict(path, warnings=warnings)
        if not payload:
            return 0
        self._write_app_setting_in_tx(
            cursor,
            "shared",
            "background_settings",
            payload,
            changed_by_role="system",
            catalog_key=BACKGROUND_SETTINGS_KEY,
            log_change=False,
        )
        self._sync_background_rows_in_tx(cursor, payload)
        return 1

    def _import_default_print_settings(self, cursor) -> int:
        payload = {
            "vitals": True,
            "balance": True,
            "prescriptions": True,
            "events": True,
            "ventilation": False,
            "labs": False,
            "procedures": False,
            "death_outcome": True,
            "death_protocol": True,
            "transfusion_registration": True,
            "outcome_report_reminder": False,
            "transfusion_protocols": False,
        }
        self._write_app_setting_in_tx(
            cursor,
            "doctor",
            "print_config",
            payload,
            changed_by_role="system",
            catalog_key=PRINT_SETTINGS_KEY,
            log_change=False,
        )
        self._write_app_setting_in_tx(
            cursor,
            "nurse",
            "print_config",
            {key: payload[key] for key in ("vitals", "balance", "prescriptions", "events")},
            changed_by_role="system",
            catalog_key=PRINT_SETTINGS_KEY,
            log_change=False,
        )
        cursor.execute(
            """
            INSERT INTO print_templates (
                template_key, name, scope, template_type, params_json,
                enabled, active, revision, created_at, updated_at
            )
            VALUES ('default_report_sections', 'Разделы печати', 'shared', 'settings', ?, 1, 1, 1, ?, ?)
            ON CONFLICT(template_key) DO UPDATE SET params_json = excluded.params_json, updated_at = excluded.updated_at
            """,
            (_stable_json(payload), now_text(), now_text()),
        )
        return 2

    def _read_row_json(self, row: Any, column: str = "payload_json") -> dict[str, Any]:
        if not row or column not in row.keys() or not row[column]:
            return {}
        try:
            payload = json.loads(row[column])
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _select_by_key(self, cursor, table: str, key_column: str, key: str) -> dict[str, Any] | None:
        row = cursor.execute(f"SELECT * FROM {table} WHERE {key_column} = ?", (key,)).fetchone()
        return dict(row) if row else None

    def _upsert_group(self, cursor, code: str, payload: dict[str, Any], *, enabled: int = 1, sort_order: int = 0, source: str = "manual", bump: bool = True) -> None:
        before = self._select_by_key(cursor, "drug_groups", "code", code)
        name = str(payload.get("name_ru") or payload.get("name") or payload.get("display_name") or code)
        cursor.execute(
            """
            INSERT INTO drug_groups (
                code, name, display_name, sort_order, enabled, color, icon, revision,
                payload_json, source, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                display_name = excluded.display_name,
                sort_order = excluded.sort_order,
                enabled = excluded.enabled,
                color = excluded.color,
                icon = excluded.icon,
                revision = drug_groups.revision + 1,
                payload_json = excluded.payload_json,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (
                code,
                name,
                str(payload.get("display_name") or name),
                int(sort_order or 0),
                int(enabled),
                payload.get("color"),
                payload.get("icon"),
                _stable_json(payload),
                source,
                now_text(),
                now_text(),
            ),
        )
        if bump:
            self._bump_catalog_version(cursor, DRUG_CATALOG_KEY, "drug_groups", code, "upsert", before=before, after=payload)

    def _upsert_form(self, cursor, code: str, payload: dict[str, Any], *, enabled: int = 1, sort_order: int = 0, source: str = "manual", bump: bool = True) -> None:
        before = self._select_by_key(cursor, "dosage_forms", "code", code)
        name = str(payload.get("name_ru") or payload.get("name") or payload.get("display_name") or code)
        cursor.execute(
            """
            INSERT INTO dosage_forms (
                code, name, display_name, enabled, sort_order, revision,
                payload_json, source, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                display_name = excluded.display_name,
                enabled = excluded.enabled,
                sort_order = excluded.sort_order,
                revision = dosage_forms.revision + 1,
                payload_json = excluded.payload_json,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (code, name, str(payload.get("display_name") or name), int(enabled), int(sort_order or 0), _stable_json(payload), source, now_text(), now_text()),
        )
        if bump:
            self._bump_catalog_version(cursor, DRUG_CATALOG_KEY, "dosage_forms", code, "upsert", before=before, after=payload)

    def _upsert_route(self, cursor, code: str, payload: dict[str, Any], *, enabled: int = 1, sort_order: int = 0, source: str = "manual", bump: bool = True) -> None:
        before = self._select_by_key(cursor, "administration_routes", "code", code)
        name = str(payload.get("name_ru") or payload.get("name") or payload.get("display_name") or code)
        cursor.execute(
            """
            INSERT INTO administration_routes (
                code, name, display_name, enabled, sort_order, revision,
                payload_json, source, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                display_name = excluded.display_name,
                enabled = excluded.enabled,
                sort_order = excluded.sort_order,
                revision = administration_routes.revision + 1,
                payload_json = excluded.payload_json,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (code, name, str(payload.get("display_name") or name), int(enabled), int(sort_order or 0), _stable_json(payload), source, now_text(), now_text()),
        )
        if bump:
            self._bump_catalog_version(cursor, DRUG_CATALOG_KEY, "administration_routes", code, "upsert", before=before, after=payload)

    def _upsert_solvent(self, cursor, code: str, payload: dict[str, Any], *, enabled: int = 1, sort_order: int = 0, source: str = "manual", bump: bool = True) -> None:
        before = self._select_by_key(cursor, "solvents", "code", code)
        name = str(payload.get("display") or payload.get("name") or payload.get("latin") or code)
        default_volumes = payload.get("default_volumes")
        default_volume = None
        if isinstance(default_volumes, list) and default_volumes:
            try:
                default_volume = float(default_volumes[0])
            except Exception:
                default_volume = None
        cursor.execute(
            """
            INSERT INTO solvents (
                code, name, display_name, default_volume_ml, unit, enabled, sort_order,
                revision, payload_json, source, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 'ml', ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                display_name = excluded.display_name,
                default_volume_ml = excluded.default_volume_ml,
                enabled = excluded.enabled,
                sort_order = excluded.sort_order,
                revision = solvents.revision + 1,
                payload_json = excluded.payload_json,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (code, name, str(payload.get("display") or name), default_volume, int(enabled), int(sort_order or 0), _stable_json(payload), source, now_text(), now_text()),
        )
        if bump:
            self._bump_catalog_version(cursor, DRUG_CATALOG_KEY, "solvents", code, "upsert", before=before, after=payload)

    def _upsert_drug(self, cursor, code: str, payload: dict[str, Any], *, enabled: int = 1, sort_order: int = 0, source: str = "manual", bump: bool = True) -> None:
        before = self._select_by_key(cursor, "drugs", "code", code)
        name = str(payload.get("name") or payload.get("latin") or code)
        aliases = payload.get("aliases") or []
        cursor.execute(
            """
            INSERT INTO drugs (
                code, latin, name, display_name, aliases_json, group_code, form_code,
                route_code, unit, default_dose, default_dilution_json, admin_type,
                duration_min, uses_line, enabled, sort_order, source, revision,
                payload_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                latin = excluded.latin,
                name = excluded.name,
                display_name = excluded.display_name,
                aliases_json = excluded.aliases_json,
                group_code = excluded.group_code,
                form_code = excluded.form_code,
                route_code = excluded.route_code,
                unit = excluded.unit,
                default_dose = excluded.default_dose,
                default_dilution_json = excluded.default_dilution_json,
                admin_type = excluded.admin_type,
                duration_min = excluded.duration_min,
                uses_line = excluded.uses_line,
                enabled = excluded.enabled,
                sort_order = excluded.sort_order,
                source = excluded.source,
                revision = drugs.revision + 1,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                code,
                payload.get("latin"),
                name,
                str(payload.get("display_name") or payload.get("latin") or name),
                _stable_json(aliases),
                payload.get("group"),
                payload.get("form_key"),
                payload.get("route_code") or payload.get("admin_type"),
                payload.get("unit"),
                str(payload.get("default_dose", "")),
                _stable_json(payload.get("default_dilution")),
                payload.get("admin_type"),
                int(payload.get("duration_min") or 0),
                _normalize_bool_int(payload.get("uses_line", False)),
                int(enabled),
                int(sort_order or 0),
                source,
                _stable_json(payload),
                now_text(),
                now_text(),
            ),
        )
        if bump:
            self._bump_catalog_version(cursor, DRUG_CATALOG_KEY, "drugs", code, "upsert", before=before, after=payload)

    def _upsert_order_template(self, cursor, key: str, payload: dict[str, Any], *, enabled: int = 1, sort_order: int = 0, source: str = "manual", bump: bool = True) -> None:
        before = self._select_by_key(cursor, "order_templates", "template_key", key)
        name = str(payload.get("name") or payload.get("display_name") or key)
        template_type = str(payload.get("template_type") or "medication")
        cursor.execute(
            """
            INSERT INTO order_templates (
                template_key, name, display_name, scope, drug_code, group_code,
                route_code, form_code, solvent_code, template_type, text_template,
                params_json, enabled, sort_order, revision, source, created_at, updated_at
            )
            VALUES (?, ?, ?, 'doctor', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(template_key) DO UPDATE SET
                name = excluded.name,
                display_name = excluded.display_name,
                drug_code = excluded.drug_code,
                group_code = excluded.group_code,
                route_code = excluded.route_code,
                form_code = excluded.form_code,
                solvent_code = excluded.solvent_code,
                template_type = excluded.template_type,
                text_template = excluded.text_template,
                params_json = excluded.params_json,
                enabled = excluded.enabled,
                sort_order = excluded.sort_order,
                revision = order_templates.revision + 1,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (
                key,
                name,
                str(payload.get("display_name") or name),
                payload.get("drug_code"),
                payload.get("group_code"),
                payload.get("route_code"),
                payload.get("form_key"),
                payload.get("solvent_code"),
                template_type,
                str(payload.get("text_template") or ""),
                _stable_json(payload),
                int(enabled),
                int(sort_order or 0),
                source,
                now_text(),
                now_text(),
            ),
        )
        if bump:
            self._bump_catalog_version(cursor, ORDER_TEMPLATES_KEY, "order_templates", key, "upsert", before=before, after=payload)

    def _compute_catalog_hash(self, cursor, catalog_key: str) -> str:
        payload: dict[str, Any] = {"catalog_key": catalog_key, "tables": {}}
        for table, key_column in CATALOG_TABLES.get(catalog_key, ()):
            if table == "app_settings":
                keys = APP_SETTINGS_HASH_KEYS.get(catalog_key, ())
                rows = cursor.execute(
                    """
                    SELECT scope, key, value_json, revision, updated_at
                    FROM app_settings
                    WHERE key IN ({})
                    ORDER BY scope, key
                    """.format(",".join("?" for _ in keys) or "''"),
                    tuple(keys),
                ).fetchall()
            elif table == "ui_backgrounds":
                rows = cursor.execute(
                    "SELECT * FROM ui_backgrounds ORDER BY active DESC, background_key ASC"
                ).fetchall()
            elif table == "print_templates":
                rows = cursor.execute(
                    "SELECT * FROM print_templates ORDER BY active DESC, template_key ASC"
                ).fetchall()
            elif table == "operblock_icons":
                rows = cursor.execute(
                    """
                    SELECT
                        id, icon_key, category, target_key, name, default_file,
                        value_json, image_mime, image_hash, enabled, sort_order,
                        revision, source, created_at, updated_at
                    FROM operblock_icons
                    ORDER BY enabled DESC, sort_order ASC, icon_key ASC
                    """
                ).fetchall()
            else:
                rows = cursor.execute(
                    f"SELECT * FROM {table} ORDER BY enabled DESC, sort_order ASC, {key_column} ASC"
                ).fetchall()
            payload["tables"][table] = [dict(row) for row in rows]
        return _hash_value(payload)

    def _bump_catalog_version(
        self,
        cursor,
        catalog_key: str,
        entity_type: str,
        entity_id: str | None,
        operation: str,
        *,
        changed_by_role: str | None = "doctor",
        changed_by_user: str | None = None,
        source_client_id: str | None = None,
        before: Any = None,
        after: Any = None,
        invalidate_app_settings: bool = True,
    ) -> tuple[int, str]:
        current_row = cursor.execute(
            "SELECT version FROM settings_catalog_versions WHERE catalog_key = ?",
            (catalog_key,),
        ).fetchone()
        current_version = int(current_row[0]) if current_row else 0
        version = current_version + 1
        content_hash = self._compute_catalog_hash(cursor, catalog_key)
        changed_at = now_text()
        effective_source_client_id = str(source_client_id or self.source_client_id).strip()
        if not effective_source_client_id:
            effective_source_client_id = PROCESS_SOURCE_CLIENT_ID
        cursor.execute(
            """
            INSERT INTO settings_catalog_versions (
                catalog_key, version, content_hash, updated_at, updated_by_role, updated_by_user
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(catalog_key) DO UPDATE SET
                version = excluded.version,
                content_hash = excluded.content_hash,
                updated_at = excluded.updated_at,
                updated_by_role = excluded.updated_by_role,
                updated_by_user = excluded.updated_by_user
            """,
            (catalog_key, version, content_hash, changed_at, changed_by_role, changed_by_user),
        )
        cursor.execute(
            """
            INSERT INTO settings_change_log (
                entity_type, entity_id, operation, scope, version, changed_at,
                changed_by_role, changed_by_user, source_client_id, content_hash
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_type,
                entity_id,
                operation,
                catalog_key,
                version,
                changed_at,
                changed_by_role,
                changed_by_user,
                effective_source_client_id,
                content_hash,
            ),
        )
        cursor.execute(
            """
            INSERT INTO settings_audit_log (
                entity_type, entity_id, operation, before_json, after_json,
                changed_at, changed_by_role, changed_by_user, source_client_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_type,
                entity_id,
                operation,
                None if before is None else _stable_json(before),
                None if after is None else _stable_json(after),
                changed_at,
                changed_by_role,
                changed_by_user,
                effective_source_client_id,
            ),
        )
        self.invalidate_cache(catalog_key, app_settings=invalidate_app_settings)
        return version, content_hash

    def get_catalog_version(self, catalog_key: str) -> tuple[int, str]:
        self.ensure_ready()
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT version, content_hash FROM settings_catalog_versions WHERE catalog_key = ?",
                (catalog_key,),
            ).fetchone()
        if not row:
            return 0, ""
        return int(row["version"] or 0), str(row["content_hash"] or "")

    def latest_change_id(self) -> int:
        self.ensure_ready()
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM settings_change_log").fetchone()
        change_id = int(row[0] or 0) if row else 0
        cache = self.startup_cache
        if cache is not None and threading.current_thread() is not threading.main_thread():
            cache.refresh_if_changed(change_id)
        return change_id

    def fetch_changes_since(self, last_change_id: int, *, refresh_app_settings: bool = False) -> list[dict[str, Any]]:
        self.ensure_ready()
        for _attempt in range(2 if refresh_app_settings else 1):
            rows = self._fetch_changes_with_app_cache(last_change_id, refresh_app_settings=refresh_app_settings)
            if rows is not None:
                return rows
        # Both snapshots lost to a concurrent local write/invalidation. The
        # caller must retry without acknowledging its settings change cursor.
        raise SettingsDbError("Настройки изменились во время обновления кэша. Повторите чтение.")

    def _fetch_changes_with_app_cache(self, last_change_id, *, refresh_app_settings):
        with self._value_cache_lock:
            epoch = self._app_setting_cache_epoch
        cache = self.startup_cache if refresh_app_settings else None
        excluded_keys = self._startup_app_setting_keys() if cache is not None else ()
        with self.db.read_connection() as conn:
            if refresh_app_settings:
                # The monitor reads both the changes and values from one SQLite
                # snapshot before notifying the GUI. Never warm the cache there.
                conn.execute("BEGIN")
            rows = conn.execute(
                """
                SELECT id, entity_type, entity_id, operation, scope, version,
                       changed_at, changed_by_role, changed_by_user, source_client_id, content_hash
                FROM settings_change_log
                WHERE id > ?
                ORDER BY id ASC
                """,
                (int(last_change_id or 0),),
            ).fetchall()
            if refresh_app_settings:
                app_rows = _read_app_setting_rows(conn, excluded_keys=excluded_keys)
                change_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM settings_change_log").fetchone()[0])
        if refresh_app_settings:
            # The optional snapshot cannot hold back clinical change notifications.
            verified = bool(cache is not None and rows and cache.refresh_if_changed(change_id))
            if not self._install_app_setting_cache(
                app_rows, change_id=change_id, expected_epoch=epoch, invalidate_catalogs=True,
                retire_startup_overrides=verified,
            ):
                return None
        return [dict(row) for row in rows]

    def cached_prescription_datasets(self):
        cache = self.startup_cache
        if cache is None:
            return None
        drugs, templates = cache.prescription_snapshots()
        if drugs is None or templates is None:
            return None
        signature = (cache.source_path, drugs[0], templates[0])
        return signature, {**drugs[1], **templates[1]}

    def load_prescription_datasets(self) -> dict[str, dict[str, Any]]:
        self.ensure_ready()
        snapshot = self.drug_catalog_snapshot()
        templates_snapshot = self.order_templates_snapshot()
        return {
            "drugs": dict(snapshot.drugs),
            "groups": dict(snapshot.groups),
            "dilutions": dict(snapshot.solvents),
            "templates": dict(templates_snapshot.templates),
            "forms": dict(snapshot.forms),
            "admin_types": dict(snapshot.routes),
        }

    def drug_catalog_snapshot(self) -> DrugCatalogSnapshot:
        catalog_key = DRUG_CATALOG_KEY
        version, content_hash = self.get_catalog_version(catalog_key)
        cached = self._snapshot_cache.get(catalog_key)
        if cached and cached[0] == version and cached[1] == content_hash:
            record_metric("settings_cache_hit", 1, catalog_key=catalog_key)
            return cached[2]
        record_metric("settings_cache_miss", 1, catalog_key=catalog_key)
        with self.db.read_connection() as conn:
            groups = self._dict_payload_rows(conn, "drug_groups", "code")
            forms = self._dict_payload_rows(conn, "dosage_forms", "code")
            routes = self._dict_payload_rows(conn, "administration_routes", "code")
            solvents = self._dict_payload_rows(conn, "solvents", "code")
            drugs = self._dict_payload_rows(conn, "drugs", "code")
        snapshot = DrugCatalogSnapshot(
            catalog_key=catalog_key,
            version=version,
            content_hash=content_hash,
            generated_at=now_text(),
            items=tuple(drugs.items()),
            groups=groups,
            forms=forms,
            routes=routes,
            solvents=solvents,
            drugs=drugs,
        )
        self._snapshot_cache[catalog_key] = (version, content_hash, snapshot)
        return snapshot

    def order_templates_snapshot(self) -> OrderTemplatesSnapshot:
        catalog_key = ORDER_TEMPLATES_KEY
        version, content_hash = self.get_catalog_version(catalog_key)
        cached = self._snapshot_cache.get(catalog_key)
        if cached and cached[0] == version and cached[1] == content_hash:
            record_metric("settings_cache_hit", 1, catalog_key=catalog_key)
            return cached[2]
        record_metric("settings_cache_miss", 1, catalog_key=catalog_key)
        with self.db.read_connection() as conn:
            templates = _read_enabled_order_templates(conn)
        snapshot = OrderTemplatesSnapshot(
            catalog_key=catalog_key,
            version=version,
            content_hash=content_hash,
            generated_at=now_text(),
            items=tuple(templates.items()),
            templates=templates,
        )
        self._snapshot_cache[catalog_key] = (version, content_hash, snapshot)
        return snapshot

    @staticmethod
    def _dict_payload_rows(conn, table: str, key_column: str) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            f"""
            SELECT *
            FROM {table}
            WHERE enabled = 1
            ORDER BY sort_order ASC, {key_column} ASC
            """
        ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(row[key_column])
            payload = {}
            payload_json = row["payload_json"] if "payload_json" in row.keys() else None
            if payload_json:
                try:
                    decoded = json.loads(payload_json)
                    if isinstance(decoded, dict):
                        payload = decoded
                except Exception:
                    payload = {}
            if not payload:
                payload = {k: row[k] for k in row.keys() if k not in {"id", "payload_json"}}
            result[key] = payload
        return result

    def save_prescription_item(self, dict_name: str, key: str, data: dict[str, Any]) -> None:
        self.ensure_ready()
        normalized = str(dict_name)
        if normalized not in PRESCRIPTION_DATASET_TABLES:
            raise ValueError(f"Неизвестный справочник: {dict_name}")
        code = str(key or "").strip()
        if not code:
            raise ValueError("Код справочника не указан")
        payload = dict(data or {})
        with self.db.transaction(f"settings_prescription_{normalized}_save") as cursor:
            if normalized == "drugs":
                self._upsert_drug(cursor, code, payload)
            elif normalized == "groups":
                self._upsert_group(cursor, code, payload)
            elif normalized == "forms":
                self._upsert_form(cursor, code, payload)
            elif normalized == "admin_types":
                self._upsert_route(cursor, code, payload)
            elif normalized == "diluents":
                self._upsert_solvent(cursor, code, payload)
            elif normalized == "templates":
                self._upsert_order_template(cursor, code, payload)

    def delete_prescription_item(self, dict_name: str, key: str) -> None:
        self.ensure_ready()
        mapping = {
            "drugs": ("drugs", "code", DRUG_CATALOG_KEY),
            "groups": ("drug_groups", "code", DRUG_CATALOG_KEY),
            "forms": ("dosage_forms", "code", DRUG_CATALOG_KEY),
            "admin_types": ("administration_routes", "code", DRUG_CATALOG_KEY),
            "diluents": ("solvents", "code", DRUG_CATALOG_KEY),
            "templates": ("order_templates", "template_key", ORDER_TEMPLATES_KEY),
        }
        if dict_name not in mapping:
            raise ValueError(f"Неизвестный справочник: {dict_name}")
        table, key_column, catalog_key = mapping[dict_name]
        code = str(key or "").strip()
        with self.db.transaction(f"settings_prescription_{dict_name}_delete") as cursor:
            before = self._select_by_key(cursor, table, key_column, code)
            cursor.execute(
                f"""
                UPDATE {table}
                SET enabled = 0,
                    source = 'manual',
                    revision = COALESCE(revision, 0) + 1,
                    updated_at = ?
                WHERE {key_column} = ?
                """,
                (now_text(), code),
            )
            self._bump_catalog_version(cursor, catalog_key, table, code, "delete", before=before, after={"enabled": False})

    def save_template_order(self, order_keys: list[str]) -> None:
        self.ensure_ready()
        with self.db.transaction("settings_order_templates_reorder") as cursor:
            for sort_order, key in enumerate(order_keys or [], start=1):
                cursor.execute(
                    "UPDATE order_templates SET sort_order = ?, source = 'manual', updated_at = ? WHERE template_key = ?",
                    (sort_order, now_text(), str(key)),
                )
            self._bump_catalog_version(
                cursor,
                ORDER_TEMPLATES_KEY,
                "order_templates",
                None,
                "reorder",
                before=None,
                after={"order": list(order_keys or [])},
            )

    @staticmethod
    def _normalize_lab_materials(materials) -> list[dict[str, Any]]:
        if isinstance(materials, list) and materials:
            return copy.deepcopy(materials)
        return [
            {"code": str(code), "label": str(label), "built_in": True, "version": 1}
            for code, label in LAB_MATERIAL_LABELS.items()
        ]

    def list_lab_materials(self) -> list[dict[str, Any]]:
        return self._normalize_lab_materials(self.get_app_setting("shared", "lab_materials"))

    @staticmethod
    def _lab_material_labels(materials) -> dict[str, str]:
        labels = dict(LAB_MATERIAL_LABELS)
        for material in materials:
            code = str(material.get("code") or "").strip()
            label = str(material.get("label") or "").strip()
            if code and label:
                labels[code] = label
        return labels

    def material_labels(self) -> dict[str, str]:
        return self._lab_material_labels(self.list_lab_materials())

    def list_lab_templates(self) -> list[dict[str, Any]]:
        snapshot = self.lab_analysis_snapshot()
        return [dict(item) for item in snapshot.items]

    def lab_analysis_snapshot(self) -> LabAnalysisCatalogSnapshot:
        catalog_key = LAB_ANALYSIS_KEY
        cache = self.startup_cache
        persisted = cache.snapshot(catalog_key) if cache else None
        if cache is not None and persisted is None:
            return LabAnalysisCatalogSnapshot(
                catalog_key=catalog_key, version=0, content_hash="", generated_at=now_text(),
                items=(), materials=tuple(self.list_lab_materials()),
            )
        version, content_hash = persisted[0] if persisted else self.get_catalog_version(catalog_key)
        cached = self._snapshot_cache.get(catalog_key)
        if cached and cached[0] == version and cached[1] == content_hash:
            record_metric("settings_cache_hit", 1, catalog_key=catalog_key)
            return cached[2]
        record_metric("settings_cache_miss", 1, catalog_key=catalog_key)
        if persisted:
            rows = persisted[1]["rows"]
            values = persisted[1]["settings"].get("shared", {})
            materials = self._normalize_lab_materials(values.get("lab_materials"))
        else:
            materials = self.list_lab_materials()
            with self.db.read_connection() as conn:
                rows = _enabled_named_catalog_rows(conn, "lab_analysis_templates")
        labels = self._lab_material_labels(materials)
        items = []
        for row in rows:
            payload = self._row_payload_or_empty(row)
            default_times = payload.get("default_times")
            if not isinstance(default_times, list):
                default_times = []
            material = str(row["material"] or payload.get("material") or LabMaterial.VENOUS_BLOOD.value)
            items.append(
                {
                    "id": int(row["id"]),
                    "code": str(row["analysis_code"]),
                    "name": str(row["name"]),
                    "display_name": str(row["display_name"] or row["name"]),
                    "category": str(row["category"] or ""),
                    "material": material,
                    "material_label": labels.get(material, material),
                    "comment": str(payload.get("comment") or ""),
                    "default_times": list(default_times),
                    "version": int(row["revision"] or 1),
                    "created_at": str(row["created_at"] or ""),
                    "updated_at": str(row["updated_at"] or ""),
                    "last_modified_by": str(payload.get("last_modified_by") or "doctor"),
                    "frequent": bool(row["frequent"]),
                }
            )
        snapshot = LabAnalysisCatalogSnapshot(
            catalog_key=catalog_key,
            version=version,
            content_hash=content_hash,
            generated_at=now_text(),
            items=tuple(items),
            materials=tuple(materials),
        )
        self._snapshot_cache[catalog_key] = (version, content_hash, snapshot)
        return snapshot

    def _row_payload_or_empty(self, row) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def create_lab_material(self, *, name: str) -> str:
        self.ensure_ready()
        label = str(name or "").strip()
        if not label:
            raise ValueError("Укажите название материала")
        materials = self.list_lab_materials()
        used_codes = {str(item.get("code") or "") for item in materials}
        used_labels = {str(item.get("label") or "").strip().lower() for item in materials}
        if label.lower() in used_labels:
            raise ValueError("Такой материал уже есть в справочнике")
        code = _slug(label, f"material_{len(materials) + 1}")
        suffix = 2
        base = code
        while code in used_codes:
            code = f"{base}_{suffix}"
            suffix += 1
        materials.append({"code": code, "label": label, "built_in": False, "version": 1})
        self.set_app_setting("shared", "lab_materials", materials, catalog_key=LAB_ANALYSIS_KEY, entity_type="lab_materials", operation="insert")
        return code

    def save_lab_materials(self, materials: list[dict[str, Any]]) -> None:
        self.ensure_ready()
        existing_materials = self.list_lab_materials()
        normalized = self._normalize_lab_material_rows(materials)
        if not normalized:
            raise ValueError("Список материалов не должен быть пустым")
        new_codes = {str(item.get("code") or "") for item in normalized}
        with self.db.transaction("settings_lab_materials_replace") as cursor:
            current_row = self._select_app_setting(cursor, "shared", "lab_materials")
            try:
                current = json.loads((current_row or {}).get("value_json") or "[]")
            except Exception:
                current = []
            current_codes = {
                str(item.get("code") or "")
                for item in (current if isinstance(current, list) else [])
                if isinstance(item, dict)
            }
            if not current_codes:
                current_codes = {
                    str(item.get("code") or "")
                    for item in existing_materials
                    if isinstance(item, dict)
                }
            removed_codes = {code for code in current_codes - new_codes if code}
            used_rows = cursor.execute(
                """
                SELECT name, material
                FROM lab_analysis_templates
                WHERE enabled = 1
                """
            ).fetchall()
            used_removed = [
                f"{row['name']} ({row['material']})"
                for row in used_rows
                if str(row["material"] or "") in removed_codes
            ]
            if used_removed:
                raise ValueError(
                    "Материал используется в анализах: " + ", ".join(used_removed[:5])
                )
            before = self._select_app_setting(cursor, "shared", "lab_materials")
            self._write_app_setting_in_tx(
                cursor,
                "shared",
                "lab_materials",
                normalized,
                changed_by_role="doctor",
                catalog_key=LAB_ANALYSIS_KEY,
                log_change=False,
            )
            self._bump_catalog_version(
                cursor,
                LAB_ANALYSIS_KEY,
                "lab_materials",
                None,
                "replace",
                before=before,
                after={"materials": normalized},
            )

    def _normalize_lab_material_rows(self, materials: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        used_codes: set[str] = set()
        used_labels: set[str] = set()
        for index, raw in enumerate(materials or [], start=1):
            if not isinstance(raw, dict):
                continue
            label = " ".join(str(raw.get("label") or raw.get("name") or "").split())
            if not label:
                raise ValueError("Укажите название материала")
            label_key = label.lower()
            if label_key in used_labels:
                raise ValueError(f"Материал уже есть в списке: {label}")
            code = str(raw.get("code") or "").strip()
            if not code:
                code = _slug(label, f"material_{index}")
            base = code
            suffix = 2
            while code in used_codes:
                code = f"{base}_{suffix}"
                suffix += 1
            used_codes.add(code)
            used_labels.add(label_key)
            item = dict(raw)
            item["code"] = code
            item["label"] = label
            item["built_in"] = bool(item.get("built_in", code in LAB_MATERIAL_LABELS))
            item["version"] = int(item.get("version") or 1)
            item["sort_order"] = index
            result.append(item)
        return result

    def create_lab_template(self, *, name: str, material: str = LabMaterial.VENOUS_BLOOD.value, comment: str = "", default_times: Any = None, code: str = "") -> int:
        self.ensure_ready()
        labels = self.material_labels()
        normalized_name = str(name or "").strip()
        if not normalized_name:
            raise ValueError("Укажите название анализа")
        with self.db.transaction("settings_lab_template_create") as cursor:
            used_codes = {
                str(row[0])
                for row in cursor.execute("SELECT analysis_code FROM lab_analysis_templates").fetchall()
            }
            new_code = _slug(code or normalized_name, "analysis")
            base = new_code
            suffix = 2
            while new_code in used_codes:
                new_code = f"{base}_{suffix}"
                suffix += 1
            row = cursor.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM lab_analysis_templates").fetchone()
            sort_order = int(row[0] or 1)
            payload = {
                "name": normalized_name,
                "material": _normalize_lab_material(material, labels),
                "comment": str(comment or "").strip(),
                "default_times": _normalize_lab_times(default_times),
                "last_modified_by": "doctor",
            }
            cursor.execute(
                """
                INSERT INTO lab_analysis_templates (
                    analysis_code, name, display_name, category, material, aliases_json,
                    enabled, frequent, sort_order, payload_json, revision, source,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, '', ?, '[]', 1, 0, ?, ?, 1, 'manual', ?, ?)
                """,
                (new_code, normalized_name, normalized_name, payload["material"], sort_order, _stable_json(payload), now_text(), now_text()),
            )
            new_id = int(cursor.lastrowid)
            self._bump_catalog_version(cursor, LAB_ANALYSIS_KEY, "lab_analysis_templates", str(new_id), "insert", after=payload)
            return new_id

    def update_lab_template(self, template_id: int, *, name: str, material: str, comment: str = "", default_times: Any = None, expected_version: Optional[int] = None) -> None:
        self.ensure_ready()
        labels = self.material_labels()
        with self.db.transaction("settings_lab_template_update") as cursor:
            current = cursor.execute("SELECT * FROM lab_analysis_templates WHERE id = ?", (int(template_id),)).fetchone()
            if not current:
                raise ValueError("Шаблон анализа не найден")
            if expected_version is not None and int(current["revision"] or 0) != int(expected_version):
                raise ValueError("Шаблон анализа был изменен другим пользователем")
            payload = self._row_payload_or_empty(current)
            payload.update(
                {
                    "name": str(name or "").strip(),
                    "material": _normalize_lab_material(material, labels),
                    "comment": str(comment or "").strip(),
                    "default_times": _normalize_lab_times(default_times),
                    "last_modified_by": "doctor",
                }
            )
            if not payload["name"]:
                raise ValueError("Укажите название анализа")
            before = dict(current)
            cursor.execute(
                """
                UPDATE lab_analysis_templates
                SET name = ?,
                    display_name = ?,
                    material = ?,
                    payload_json = ?,
                    source = 'manual',
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = ? AND revision = ?
                """,
                (payload["name"], payload["name"], payload["material"], _stable_json(payload), now_text(), int(template_id), int(current["revision"] or 1)),
            )
            if cursor.rowcount != 1:
                raise ValueError("Шаблон анализа был изменен другим пользователем")
            self._bump_catalog_version(cursor, LAB_ANALYSIS_KEY, "lab_analysis_templates", str(template_id), "update", before=before, after=payload)

    def delete_lab_template(self, template_id: int, *, expected_version: Optional[int] = None) -> None:
        self.ensure_ready()
        with self.db.transaction("settings_lab_template_delete") as cursor:
            current = cursor.execute("SELECT * FROM lab_analysis_templates WHERE id = ?", (int(template_id),)).fetchone()
            if not current:
                raise ValueError("Шаблон анализа не найден")
            if expected_version is not None and int(current["revision"] or 0) != int(expected_version):
                raise ValueError("Шаблон анализа был изменен другим пользователем")
            cursor.execute(
                "UPDATE lab_analysis_templates SET enabled = 0, source = 'manual', revision = revision + 1, updated_at = ? WHERE id = ?",
                (now_text(), int(template_id)),
            )
            self._bump_catalog_version(cursor, LAB_ANALYSIS_KEY, "lab_analysis_templates", str(template_id), "delete", before=dict(current), after={"enabled": False})

    def reorder_lab_templates(self, ordered_template_ids: list[int]) -> None:
        self.ensure_ready()
        with self.db.transaction("settings_lab_template_reorder") as cursor:
            for sort_order, raw_id in enumerate(ordered_template_ids or [], start=1):
                cursor.execute(
                    "UPDATE lab_analysis_templates SET sort_order = ?, source = 'manual', updated_at = ? WHERE id = ?",
                    (sort_order, now_text(), int(raw_id)),
                )
            self._bump_catalog_version(cursor, LAB_ANALYSIS_KEY, "lab_analysis_templates", None, "reorder", after={"order": list(ordered_template_ids or [])})

    def list_diet_templates(self) -> list[DietTemplateDTO]:
        cache = self.startup_cache
        persisted = cache.snapshot(DIET_TEMPLATES_KEY) if cache else None
        if persisted:
            rows = persisted[1]["rows"]
        elif cache is not None:
            return []
        else:
            self.ensure_ready()
            with self._value_cache_lock:
                if self._diet_templates_cache is not None:
                    return list(self._diet_templates_cache)
            with self.db.read_connection() as conn:
                rows = _enabled_named_catalog_rows(conn, "diet_templates")
        result: list[DietTemplateDTO] = []
        for row in rows:
            payload = self._row_payload_or_empty(row)
            result.append(
                DietTemplateDTO(
                    id=int(row["id"]),
                    name=str(row["name"] or ""),
                    diet_text=str(row["description"] or payload.get("diet_text") or ""),
                    schedule_json=str(payload.get("schedule_json") or "[]"),
                    details_json=str(payload.get("details_json") or "{}"),
                    is_default=_normalize_bool_int(payload.get("is_default", False)),
                    version=int(row["revision"] or 1),
                    created_at=str(row["created_at"] or ""),
                    updated_at=str(row["updated_at"] or ""),
                    last_modified_by=str(payload.get("last_modified_by") or "doctor"),
                )
            )
        if not persisted:
            with self._value_cache_lock:
                self._diet_templates_cache = list(result)
        return result

    def get_diet_template(self, template_id: int) -> DietTemplateDTO:
        for template in self.list_diet_templates():
            if int(template.id or 0) == int(template_id):
                return template
        raise ValueError("Шаблон питания не найден")

    def create_diet_template(
        self,
        name: str,
        diet_text: str = "",
        schedule_json: Any = None,
        is_default: bool = False,
        details_json: Any = None,
    ) -> int:
        self.ensure_ready()
        normalized_name = str(name or "").strip()
        if not normalized_name:
            raise ValueError("Название шаблона питания обязательно")
        with self.db.transaction("settings_diet_template_create") as cursor:
            row = cursor.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM diet_templates").fetchone()
            sort_order = int(row[0] or 1)
            key = _slug(normalized_name, f"diet_{sort_order}")
            existing = cursor.execute("SELECT 1 FROM diet_templates WHERE template_key = ?", (key,)).fetchone()
            if existing:
                key = f"{key}_{int(time.time())}"
            payload = {
                "name": normalized_name,
                "diet_text": str(diet_text or ""),
                "schedule_json": _normalize_diet_schedule(schedule_json),
                "details_json": str(details_json or "{}") if isinstance(details_json, str) else _stable_json(details_json or {}),
                "is_default": bool(is_default),
                "last_modified_by": "doctor",
            }
            cursor.execute(
                """
                INSERT INTO diet_templates (
                    template_key, name, display_name, description, payload_json,
                    enabled, sort_order, revision, source, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?, 1, 'manual', ?, ?)
                """,
                (key, normalized_name, normalized_name, payload["diet_text"], _stable_json(payload), sort_order, now_text(), now_text()),
            )
            new_id = int(cursor.lastrowid)
            self._bump_catalog_version(cursor, DIET_TEMPLATES_KEY, "diet_templates", str(new_id), "insert", after=payload)
            return new_id

    def update_diet_template(
        self,
        template_id: int,
        name: str,
        diet_text: str = "",
        schedule_json: Any = None,
        is_default: bool = False,
        details_json: Any = None,
        expected_version: Optional[int] = None,
    ) -> None:
        self.ensure_ready()
        normalized_name = str(name or "").strip()
        if not normalized_name:
            raise ValueError("Название шаблона питания обязательно")
        with self.db.transaction("settings_diet_template_update") as cursor:
            current = cursor.execute("SELECT * FROM diet_templates WHERE id = ?", (int(template_id),)).fetchone()
            if not current:
                raise ValueError("Шаблон питания не найден")
            if expected_version is not None and int(expected_version) > 0 and int(current["revision"] or 0) != int(expected_version):
                raise ValueError("Шаблон питания был изменен другим пользователем")
            payload = self._row_payload_or_empty(current)
            payload.update(
                {
                    "name": normalized_name,
                    "diet_text": str(diet_text or ""),
                    "schedule_json": _normalize_diet_schedule(schedule_json),
                    "details_json": str(details_json or "{}") if isinstance(details_json, str) else _stable_json(details_json or {}),
                    "is_default": bool(is_default),
                    "last_modified_by": "doctor",
                }
            )
            cursor.execute(
                """
                UPDATE diet_templates
                SET name = ?,
                    display_name = ?,
                    description = ?,
                    payload_json = ?,
                    source = 'manual',
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = ? AND revision = ?
                """,
                (normalized_name, normalized_name, payload["diet_text"], _stable_json(payload), now_text(), int(template_id), int(current["revision"] or 1)),
            )
            if cursor.rowcount != 1:
                raise ValueError("Шаблон питания был изменен другим пользователем")
            self._bump_catalog_version(cursor, DIET_TEMPLATES_KEY, "diet_templates", str(template_id), "update", before=dict(current), after=payload)

    def delete_diet_template(self, template_id: int, expected_version: Optional[int] = None) -> None:
        self.ensure_ready()
        with self.db.transaction("settings_diet_template_delete") as cursor:
            current = cursor.execute("SELECT * FROM diet_templates WHERE id = ?", (int(template_id),)).fetchone()
            if not current:
                raise ValueError("Шаблон питания не найден")
            if expected_version is not None and int(expected_version) > 0 and int(current["revision"] or 0) != int(expected_version):
                raise ValueError("Шаблон питания был изменен другим пользователем")
            cursor.execute(
                "UPDATE diet_templates SET enabled = 0, source = 'manual', revision = revision + 1, updated_at = ? WHERE id = ?",
                (now_text(), int(template_id)),
            )
            self._bump_catalog_version(cursor, DIET_TEMPLATES_KEY, "diet_templates", str(template_id), "delete", before=dict(current), after={"enabled": False})

    def reorder_diet_templates(self, ordered_template_ids: list[int]) -> None:
        self.ensure_ready()
        with self.db.transaction("settings_diet_template_reorder") as cursor:
            for sort_order, raw_id in enumerate(ordered_template_ids or [], start=1):
                cursor.execute(
                    "UPDATE diet_templates SET sort_order = ?, source = 'manual', updated_at = ? WHERE id = ?",
                    (sort_order, now_text(), int(raw_id)),
                )
            self._bump_catalog_version(cursor, DIET_TEMPLATES_KEY, "diet_templates", None, "reorder", after={"order": list(ordered_template_ids or [])})

    def load_doctors(self) -> list[str]:
        return [item["full_name"] for item in self.load_doctor_records()]

    def load_doctor_records(self) -> list[dict[str, str]]:
        self.ensure_ready()
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT full_name, position
                FROM doctors
                WHERE enabled = 1
                ORDER BY sort_order ASC, full_name ASC
                """
            ).fetchall()
        result: list[dict[str, str]] = []
        seen = set()
        for row in rows:
            full_name = " ".join(str(row["full_name"] or "").split())
            position = " ".join(str(row["position"] or "").split())
            key = full_name.lower()
            if not full_name or key in seen:
                continue
            seen.add(key)
            result.append({"full_name": full_name, "position": position})
        return result

    def save_doctors(self, doctors: list[str]) -> None:
        self.save_doctor_records([{"full_name": item, "position": ""} for item in doctors or []])

    def save_doctor_records(self, doctors: list[dict[str, str]]) -> None:
        self.ensure_ready()
        normalized: list[dict[str, str]] = []
        seen = set()
        for item in doctors or []:
            if isinstance(item, dict):
                full_name = " ".join(str(
                    item.get("full_name")
                    or item.get("name")
                    or item.get("doctor")
                    or item.get("fio")
                    or ""
                ).split())
                position = " ".join(str(item.get("position") or "").split())
            else:
                full_name = " ".join(str(item or "").split())
                position = ""
            key = full_name.lower()
            if not full_name or key in seen:
                continue
            seen.add(key)
            normalized.append({"full_name": full_name, "position": position})
        with self.db.transaction("settings_doctors_save") as cursor:
            before_rows = [dict(row) for row in cursor.execute("SELECT * FROM doctors ORDER BY sort_order").fetchall()]
            cursor.execute("UPDATE doctors SET enabled = 0, source = 'manual', updated_at = ?", (now_text(),))
            for sort_order, item in enumerate(normalized, start=1):
                full_name = item["full_name"]
                position = item["position"]
                code = _slug(full_name, f"doctor_{sort_order}")
                payload = {"full_name": full_name, "position": position}
                cursor.execute(
                    """
                    INSERT INTO doctors (
                        code, full_name, short_name, position, signature_text, enabled, sort_order,
                        revision, payload_json, source, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 1, ?, 1, ?, 'manual', ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        full_name = excluded.full_name,
                        short_name = excluded.short_name,
                        position = excluded.position,
                        signature_text = excluded.signature_text,
                        enabled = 1,
                        sort_order = excluded.sort_order,
                        revision = doctors.revision + 1,
                        payload_json = excluded.payload_json,
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (
                        code,
                        full_name,
                        full_name,
                        position,
                        full_name,
                        sort_order,
                        _stable_json(payload),
                        now_text(),
                        now_text(),
                    ),
                )
            self._bump_catalog_version(cursor, DOCTORS_KEY, "doctors", None, "replace", before=before_rows, after={"doctors": normalized})

    def get_app_setting(self, scope: str, key: str, *, default: Any = None) -> Any:
        scope_key = (str(scope), str(key))
        cache = self.startup_cache
        group = APP_SETTING_GROUPS.get(scope_key[1])
        if cache is not None and group is not None:
            snapshot = cache.snapshot(group)
            with self._value_cache_lock:
                override = self._startup_app_setting_overrides.get(scope_key)
                if override is not None:
                    if snapshot is None or snapshot[0][0] < override[0]:
                        return copy.deepcopy(override[1])
                    self._startup_app_setting_overrides.pop(scope_key, None)
                cached = self._app_setting_cache.get(scope_key, _APP_SETTING_MISSING)
            if snapshot is None:
                return default if cached is _APP_SETTING_MISSING else copy.deepcopy(cached)
            values = snapshot[1]["settings"].get(scope_key[0], {})
            return copy.deepcopy(values[scope_key[1]]) if scope_key[1] in values else default
        self.ensure_ready()
        if scope_key[0] == OPERBLOCK_SETTINGS_SCOPE and scope_key[1] in OPERBLOCK_LEGACY_IMPORT_APP_SETTING_KEYS:
            self._ensure_operblock_settings_on_demand()
        with self._value_cache_lock:
            cached = self._app_setting_cache.get(scope_key, _CACHE_NOT_FOUND)
            complete = self._app_setting_cache_complete
            epoch = self._app_setting_cache_epoch
        if cached is _APP_SETTING_MISSING:
            return default
        if cached is not _CACHE_NOT_FOUND:
            return copy.deepcopy(cached)
        if complete:
            # A complete snapshot also proves absence. Each caller keeps its
            # own default; opening a new print/display tab must not query SMB.
            return default
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT value_json FROM app_settings WHERE scope = ? AND key = ?",
                (str(scope), str(key)),
            ).fetchone()
        if not row:
            with self._value_cache_lock:
                if epoch == self._app_setting_cache_epoch:
                    self._app_setting_cache[scope_key] = _APP_SETTING_MISSING
            return default
        try:
            value = json.loads(row["value_json"])
        except Exception:
            return default
        with self._value_cache_lock:
            if epoch == self._app_setting_cache_epoch:
                self._app_setting_cache[scope_key] = value
        return copy.deepcopy(value)

    def set_app_setting(
        self,
        scope: str,
        key: str,
        value: Any,
        *,
        catalog_key: str = DISPLAY_SETTINGS_KEY,
        entity_type: str = "app_settings",
        operation: str = "update",
        changed_by_role: str | None = "doctor",
        changed_by_user: str | None = None,
    ) -> None:
        self.ensure_ready()
        with self.db.transaction(f"settings_app_setting_{key}") as cursor:
            before = self._select_app_setting(cursor, scope, key)
            self._write_app_setting_in_tx(
                cursor,
                scope,
                key,
                value,
                changed_by_role=changed_by_role,
                changed_by_user=changed_by_user,
                catalog_key=catalog_key,
                log_change=False,
            )
            if key == "background_settings":
                self._sync_background_rows_in_tx(cursor, value)
            version, _digest = self._bump_catalog_version(
                cursor,
                catalog_key,
                entity_type,
                f"{scope}:{key}",
                operation,
                changed_by_role=changed_by_role,
                changed_by_user=changed_by_user,
                before=before,
                after=value,
                invalidate_app_settings=False,
            )
        with self._value_cache_lock:
            scope_key = (str(scope), str(key))
            self._app_setting_cache[scope_key] = copy.deepcopy(value)
            if self.startup_cache is not None and scope_key[1] in APP_SETTING_GROUPS:
                self._startup_app_setting_overrides[scope_key] = (version, copy.deepcopy(value))
            self._app_setting_cache_epoch += 1

    def _select_app_setting(self, cursor, scope: str, key: str) -> dict[str, Any] | None:
        row = cursor.execute(
            "SELECT * FROM app_settings WHERE scope = ? AND key = ?",
            (str(scope), str(key)),
        ).fetchone()
        return dict(row) if row else None

    def _write_app_setting_in_tx(
        self,
        cursor,
        scope: str,
        key: str,
        value: Any,
        *,
        changed_by_role: str | None,
        catalog_key: str,
        changed_by_user: str | None = None,
        log_change: bool = False,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO app_settings (scope, key, value_json, revision, updated_at, updated_by_role, updated_by_user)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(scope, key) DO UPDATE SET
                value_json = excluded.value_json,
                revision = app_settings.revision + 1,
                updated_at = excluded.updated_at,
                updated_by_role = excluded.updated_by_role,
                updated_by_user = excluded.updated_by_user
            """,
            (str(scope), str(key), _stable_json(value), now_text(), changed_by_role, changed_by_user),
        )
        if log_change:
            self._bump_catalog_version(cursor, catalog_key, "app_settings", f"{scope}:{key}", "update", after=value)

    @staticmethod
    def _normalize_background_payload(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        try:
            from rem_card.ui.shared.background_settings import normalize_background_settings_payload

            return normalize_background_settings_payload(payload)
        except Exception:
            return payload

    @staticmethod
    def _active_background_key(normalized_payload: dict[str, Any]) -> str:
        try:
            from rem_card.ui.shared.background_settings import active_background_entry

            return str(active_background_entry(normalized_payload, require_file=False).get("id") or "")
        except Exception:
            return ""

    @staticmethod
    def _background_keys(backgrounds: list[Any]) -> list[str]:
        active_keys: list[str] = []
        seen_keys: set[str] = set()
        for index, raw in enumerate(backgrounds, start=1):
            if not isinstance(raw, dict):
                continue
            key = str(raw.get("id") or f"background_{index}").strip()
            if not key or key in seen_keys:
                continue
            active_keys.append(key)
            seen_keys.add(key)
        return active_keys

    @staticmethod
    def _disable_stale_background_rows(cursor, active_keys: list[str]) -> None:
        if not active_keys:
            return
        placeholders = ", ".join("?" for _ in active_keys)
        cursor.execute(
            f"""
            UPDATE ui_backgrounds
            SET enabled = 0,
                active = 0,
                revision = COALESCE(revision, 0) + 1,
                updated_at = ?
            WHERE scope = 'shared'
              AND enabled = 1
              AND background_key NOT IN ({placeholders})
            """,
            (now_text(), *active_keys),
        )

    @staticmethod
    def _hash_background_file(image_path: str) -> tuple[str, int]:
        hasher = hashlib.sha256()
        size_bytes = 0
        with open(image_path, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                size_bytes += len(chunk)
        return hasher.hexdigest(), size_bytes

    def _background_row_media(
        self,
        raw: dict[str, Any],
    ) -> tuple[str, str | None, str | None, int | None, str]:
        file_name = str(raw.get("file") or "")
        image_mime = str(raw.get("image_mime") or "").strip() or None
        image_hash = str(raw.get("image_hash") or "").strip().lower() or None
        try:
            image_size_bytes = int(raw.get("image_size_bytes") or 0) or None
        except (TypeError, ValueError):
            image_size_bytes = None
        image_path = ""
        if file_name:
            try:
                from rem_card.ui.shared.background_settings import background_file_path

                image_path = background_file_path(
                    file_name,
                    settings_db_path=self.db.db_path,
                )
            except Exception:
                image_path = ""
        if not image_path or not os.path.isfile(image_path):
            return file_name, image_mime, image_hash, image_size_bytes, image_path
        try:
            image_mime = image_mime or mimetypes.guess_type(image_path)[0] or "application/octet-stream"
            if not image_hash or not image_size_bytes:
                calculated_hash, calculated_size = self._hash_background_file(image_path)
                image_hash = image_hash or calculated_hash
                image_size_bytes = image_size_bytes or calculated_size
        except Exception:
            pass
        return file_name, image_mime, image_hash, image_size_bytes, image_path

    def _upsert_background_row_in_tx(
        self,
        cursor,
        *,
        index: int,
        raw: dict[str, Any],
        active_key: str,
    ) -> None:
        key = str(raw.get("id") or f"background_{index}").strip()
        if not key:
            return
        file_name, image_mime, image_hash, image_size_bytes, image_path = self._background_row_media(raw)
        timestamp = now_text()
        cursor.execute(
            """
            INSERT INTO ui_backgrounds (
                background_key, name, scope, kind, value_json, image_blob,
                image_mime, image_hash, image_size_bytes, enabled, active,
                revision, created_at, updated_at
            )
            VALUES (?, ?, 'shared', ?, ?, ?, ?, ?, ?, 1, ?, 1, ?, ?)
            ON CONFLICT(background_key) DO UPDATE SET
                name = excluded.name,
                kind = excluded.kind,
                value_json = excluded.value_json,
                image_blob = CASE
                    WHEN excluded.image_hash IS NOT NULL THEN NULL
                    ELSE ui_backgrounds.image_blob
                END,
                image_mime = COALESCE(excluded.image_mime, ui_backgrounds.image_mime),
                image_hash = COALESCE(excluded.image_hash, ui_backgrounds.image_hash),
                image_size_bytes = COALESCE(excluded.image_size_bytes, ui_backgrounds.image_size_bytes),
                enabled = 1,
                active = excluded.active,
                revision = ui_backgrounds.revision + 1,
                updated_at = excluded.updated_at
            """,
            (
                key,
                str(raw.get("name") or key),
                "image" if file_name else "color",
                _stable_json(raw),
                None,
                image_mime,
                image_hash,
                image_size_bytes,
                1 if key == active_key else 0,
                timestamp,
                timestamp,
            ),
        )
        if image_path and os.path.isfile(image_path):
            # Файл в settings/backgrounds является основным хранилищем.
            # Старый BLOB очищается без повторного чтения изображения по SMB.
            cursor.execute(
                "UPDATE ui_backgrounds SET image_blob = NULL WHERE background_key = ?",
                (key,),
            )

    def _sync_background_rows_in_tx(self, cursor, payload: Any) -> None:
        normalized_payload = self._normalize_background_payload(payload)
        if normalized_payload is None:
            return
        backgrounds = normalized_payload.get("backgrounds")
        if not isinstance(backgrounds, list):
            return
        active_key = self._active_background_key(normalized_payload)
        self._disable_stale_background_rows(cursor, self._background_keys(backgrounds))
        for index, raw in enumerate(backgrounds, start=1):
            if not isinstance(raw, dict):
                continue
            self._upsert_background_row_in_tx(
                cursor,
                index=index,
                raw=raw,
                active_key=active_key,
            )

    def materialize_background_image(self, background_key: str, target_path: str) -> bool:
        self.ensure_ready()
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT image_blob FROM ui_backgrounds WHERE background_key = ?",
                (str(background_key),),
            ).fetchone()
        if not row or row["image_blob"] is None:
            return False
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        tmp_path = f"{target_path}.{os.getpid()}.tmp"
        with open(tmp_path, "wb") as fh:
            fh.write(row["image_blob"])
        os.replace(tmp_path, target_path)
        return True

    @staticmethod
    def _read_operblock_icon_image(image_path: str) -> tuple[bytes, str, str]:
        path = os.path.abspath(os.path.normpath(str(image_path or "").strip().strip('"')))
        if not os.path.isfile(path):
            raise FileNotFoundError("Файл иконки не найден.")
        extension = os.path.splitext(path)[1].lower()
        if extension not in SUPPORTED_OPERBLOCK_ICON_EXTENSIONS:
            raise ValueError("Поддерживаются только изображения PNG, JPG, JPEG, BMP, GIF, WEBP или SVG.")
        size = os.path.getsize(path)
        if size > MAX_OPERBLOCK_ICON_BLOB_BYTES:
            raise ValueError(
                "Файл иконки слишком большой: "
                f"{size} байт, максимум {MAX_OPERBLOCK_ICON_BLOB_BYTES} байт."
            )
        try:
            from PySide6.QtGui import QImageReader

            image_size = QImageReader(path).size()
        except Exception as exc:
            raise ValueError("Не удалось проверить размеры изображения.") from exc
        if not image_size.isValid() or image_size.width() <= 0 or image_size.height() <= 0:
            raise ValueError("Файл не является поддерживаемым изображением.")
        width = int(image_size.width())
        height = int(image_size.height())
        if (
            width > MAX_OPERBLOCK_ICON_DIMENSION
            or height > MAX_OPERBLOCK_ICON_DIMENSION
            or width * height > MAX_OPERBLOCK_ICON_PIXELS
        ):
            raise ValueError(
                "Изображение слишком большое после декодирования: "
                f"{width}×{height}, максимум {MAX_OPERBLOCK_ICON_DIMENSION} px по стороне "
                f"и {MAX_OPERBLOCK_ICON_PIXELS} пикселей."
            )
        with open(path, "rb") as fh:
            image_blob = fh.read()
        image_mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        image_hash = hashlib.sha256(image_blob).hexdigest()
        return image_blob, image_mime, image_hash

    def _persist_icon_asset(self, icon_key: str, image_blob: bytes, image_mime: str, image_hash: str) -> str:
        extension = mimetypes.guess_extension(str(image_mime or "")) or ".bin"
        if extension == ".jpe":
            extension = ".jpg"
        digest = str(image_hash or hashlib.sha256(image_blob).hexdigest()).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            digest = hashlib.sha256(image_blob).hexdigest()
        file_name = f"icon_{digest}{extension.lower()}"
        target_dir = get_settings_icon_assets_dir_from_db_path(self.db.db_path)
        target_path = os.path.join(target_dir, file_name)
        if os.path.isfile(target_path):
            return file_name
        os.makedirs(target_dir, exist_ok=True)
        tmp_path = f"{target_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(bytes(image_blob))
            os.replace(tmp_path, target_path)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
        return file_name

    def _attach_icon_asset_blobs(self, records: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        asset_dir = get_settings_icon_assets_dir_from_db_path(self.db.db_path)
        for item in records.values():
            if item.get("image_blob") is not None:
                continue
            value = item.get("value") if isinstance(item.get("value"), dict) else {}
            asset_file = os.path.basename(str(value.get("asset_file") or ""))
            if asset_file:
                path = os.path.join(asset_dir, asset_file)
            elif str(item.get("source") or "") == "seed":
                from rem_card.app.paths import get_icon_dir

                source_file = os.path.basename(str(value.get("source_file") or item.get("default_file") or ""))
                path = os.path.join(get_icon_dir(), source_file) if source_file else ""
            else:
                path = ""
            if not path:
                continue
            if asset_file and item.get("image_hash"):
                cached_path = materialize_media_cache(
                    source_path=path,
                    settings_db_path=self.db.db_path,
                    kind="icon_assets",
                    image_hash=str(item.get("image_hash") or ""),
                    expected_size=int(item.get("image_size_bytes") or 0) or None,
                )
                if cached_path:
                    path = cached_path
            try:
                with open(path, "rb") as fh:
                    item["image_blob"] = fh.read()
            except OSError:
                item["image_blob"] = None
        return records

    def _compact_settings_db_after_media_migration(self) -> dict[str, Any]:
        lock = self.db.write_controller.lock
        owner_id = f"settings-media-vacuum:{os.getpid()}:{threading.get_ident()}"
        if not lock.acquire(owner_id, "settings_media_vacuum"):
            raise SettingsDbError("Не удалось получить блокировку БД настроек для сжатия.")
        conn = None
        try:
            conn = self.db.connect(readonly=False)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
            freelist_before = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            size_before = os.path.getsize(self.db.db_path)
            conn.execute("VACUUM")
            ok, reason = run_quick_check(conn)
            if not ok:
                raise SettingsDbError(f"Сжатая БД настроек не прошла quick_check: {reason}")
            return {
                "size_before": size_before,
                "size_after": os.path.getsize(self.db.db_path),
                "free_bytes_before": page_size * freelist_before,
            }
        finally:
            if conn is not None:
                conn.close()
            lock.release()

    def _read_media_migration_rows(self) -> tuple[list[Any], list[Any], Any]:
        with self.db.read_connection() as conn:
            background_rows = conn.execute(
                "SELECT background_key, value_json, image_blob, image_mime, image_hash, enabled "
                "FROM ui_backgrounds"
            ).fetchall()
            icon_rows = conn.execute(
                "SELECT icon_key, source, value_json, image_blob, image_mime, image_hash "
                "FROM operblock_icons WHERE image_blob IS NOT NULL"
            ).fetchall()
            app_row = conn.execute(
                "SELECT value_json FROM app_settings WHERE scope = 'shared' AND key = ?",
                (BACKGROUND_SETTINGS_KEY,),
            ).fetchone()
        return background_rows, icon_rows, app_row

    @staticmethod
    def _media_migration_background_payload(
        background_rows: list[Any],
        app_row: Any,
    ) -> dict[str, Any]:
        try:
            raw_payload = json.loads(app_row["value_json"]) if app_row else {}
        except Exception:
            raw_payload = {}
        if not app_row:
            recovered_entries: list[dict[str, Any]] = []
            for row in background_rows:
                if not bool(row["enabled"]):
                    continue
                try:
                    entry = json.loads(row["value_json"] or "{}")
                except Exception:
                    entry = {}
                if isinstance(entry, dict):
                    recovered_entries.append(entry)
            raw_payload = {"version": 1, "backgrounds": recovered_entries}
        try:
            from rem_card.ui.shared.background_settings import normalize_background_settings_payload

            background_payload = normalize_background_settings_payload(raw_payload)
        except Exception:
            background_payload = raw_payload if isinstance(raw_payload, dict) else {}
        return background_payload

    @staticmethod
    def _original_background_files(background_rows: list[Any]) -> dict[str, str]:
        original_background_files: dict[str, str] = {}
        for row in background_rows:
            key = str(row["background_key"])
            try:
                original_value = json.loads(row["value_json"] or "{}")
            except Exception:
                original_value = {}
            original_background_files[key] = os.path.basename(
                str(original_value.get("file") or "")
            ) if isinstance(original_value, dict) else ""
        return original_background_files

    @staticmethod
    def _prepare_background_media(
        background_payload: dict[str, Any],
        row_by_key: dict[str, Any],
        backgrounds_dir: str,
    ) -> tuple[list[tuple[str, dict[str, Any], bytes]], set[str], set[str]]:
        prepared_backgrounds: list[tuple[str, dict[str, Any], bytes]] = []
        referenced_keys: set[str] = set()
        referenced_files: set[str] = set()
        for entry in background_payload.get("backgrounds") or ():
            if not isinstance(entry, dict):
                continue
            background_key = str(entry.get("id") or "").strip()
            file_name = os.path.basename(str(entry.get("file") or ""))
            if not background_key or not file_name:
                continue
            referenced_keys.add(background_key)
            row = row_by_key.get(background_key)
            blob = bytes(row["image_blob"]) if row and row["image_blob"] is not None else b""
            old_path = os.path.join(backgrounds_dir, file_name)
            if not blob and os.path.isfile(old_path):
                with open(old_path, "rb") as fh:
                    blob = fh.read()
            if not blob:
                referenced_files.add(file_name)
                continue
            digest = hashlib.sha256(blob).hexdigest()
            extension = os.path.splitext(file_name)[1].lower()
            if not extension:
                extension = mimetypes.guess_extension(
                    str((row["image_mime"] if row else "") or "")
                ) or ".bin"
            new_file = f"bg_{digest}{extension}"
            entry["file"] = new_file
            entry["image_hash"] = digest
            entry["image_size_bytes"] = len(blob)
            entry["image_mime"] = (
                str((row["image_mime"] if row else "") or "")
                or mimetypes.guess_type(new_file)[0]
                or "application/octet-stream"
            )
            referenced_files.add(new_file)
            prepared_backgrounds.append((background_key, entry, blob))
        return prepared_backgrounds, referenced_keys, referenced_files

    @staticmethod
    def _prepare_icon_media(icon_rows: list[Any]) -> list[tuple[str, dict[str, Any], bytes, str, str]]:
        prepared_icons: list[tuple[str, dict[str, Any], bytes, str, str]] = []
        for row in icon_rows:
            try:
                value = json.loads(row["value_json"] or "{}")
            except Exception:
                value = {}
            if not isinstance(value, dict):
                value = {}
            blob = bytes(row["image_blob"])
            image_hash = hashlib.sha256(blob).hexdigest()
            if str(row["source"] or "") != "seed":
                extension = mimetypes.guess_extension(
                    str(row["image_mime"] or "")
                ) or ".bin"
                if extension == ".jpe":
                    extension = ".jpg"
                value["asset_file"] = f"icon_{image_hash}{extension.lower()}"
            prepared_icons.append(
                (
                    str(row["icon_key"]),
                    value,
                    blob,
                    str(row["image_mime"] or "application/octet-stream"),
                    image_hash,
                )
            )
        return prepared_icons

    @staticmethod
    def _media_migration_cleanup_targets(
        *,
        backgrounds_dir: str,
        row_by_key: dict[str, Any],
        referenced_keys: set[str],
        referenced_files: set[str],
    ) -> tuple[list[str], list[str]]:
        existing_files = []
        if os.path.isdir(backgrounds_dir):
            existing_files = [
                name
                for name in os.listdir(backgrounds_dir)
                if os.path.isfile(os.path.join(backgrounds_dir, name))
            ]
        orphan_files = sorted(name for name in existing_files if name not in referenced_files)
        unreferenced_rows = sorted(set(row_by_key).difference(referenced_keys))
        return orphan_files, unreferenced_rows

    @staticmethod
    def _media_migration_preview(
        *,
        prepared_backgrounds: list[tuple[str, dict[str, Any], bytes]],
        prepared_icons: list[tuple[str, dict[str, Any], bytes, str, str]],
        row_by_key: dict[str, Any],
        original_background_files: dict[str, str],
        unreferenced_rows: list[str],
        orphan_background_files: list[str],
    ) -> dict[str, Any]:
        pending_backgrounds = sum(
            1
            for key, entry, _blob in prepared_backgrounds
            if (
                row_by_key.get(key) is None
                or row_by_key[key]["image_blob"] is not None
                or os.path.basename(str(entry.get("file") or ""))
                != original_background_files.get(key, "")
            )
        )
        return {
            "applied": False,
            "backgrounds_pending": pending_backgrounds,
            "icons_pending": len(prepared_icons),
            "background_rows_to_remove": len(unreferenced_rows),
            "background_files_to_remove": len(orphan_background_files),
            "background_files_to_remove_names": orphan_background_files,
        }

    @staticmethod
    def _write_background_media_files(
        backgrounds_dir: str,
        prepared_backgrounds: list[tuple[str, dict[str, Any], bytes]],
    ) -> None:
        os.makedirs(backgrounds_dir, exist_ok=True)
        for _key, entry, blob in prepared_backgrounds:
            target_path = os.path.join(backgrounds_dir, os.path.basename(str(entry["file"])))
            if os.path.isfile(target_path):
                continue
            tmp_path = f"{target_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                with open(tmp_path, "xb") as fh:
                    fh.write(blob)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, target_path)
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass

    def _write_icon_media_files(
        self,
        prepared_icons: list[tuple[str, dict[str, Any], bytes, str, str]],
    ) -> None:
        for icon_key, value, blob, image_mime, image_hash in prepared_icons:
            if value.get("asset_file"):
                self._persist_icon_asset(icon_key, blob, image_mime, image_hash)

    @staticmethod
    def _delete_unreferenced_background_rows(cursor, unreferenced_rows: list[str]) -> None:
        if not unreferenced_rows:
            return
        placeholders = ",".join("?" for _ in unreferenced_rows)
        cursor.execute(
            f"DELETE FROM ui_backgrounds WHERE background_key IN ({placeholders})",
            tuple(unreferenced_rows),
        )

    @staticmethod
    def _clear_migrated_icon_blobs(
        cursor,
        prepared_icons: list[tuple[str, dict[str, Any], bytes, str, str]],
    ) -> None:
        for icon_key, value, blob, image_mime, image_hash in prepared_icons:
            cursor.execute(
                "UPDATE operblock_icons SET value_json = ?, image_blob = NULL, image_mime = ?, "
                "image_hash = ?, image_size_bytes = ?, revision = revision + 1, updated_at = ? "
                "WHERE icon_key = ?",
                (
                    _stable_json(value),
                    image_mime,
                    image_hash,
                    len(blob),
                    now_text(),
                    icon_key,
                ),
            )

    def _apply_media_migration_database(
        self,
        *,
        background_payload: dict[str, Any],
        prepared_backgrounds: list[tuple[str, dict[str, Any], bytes]],
        prepared_icons: list[tuple[str, dict[str, Any], bytes, str, str]],
        unreferenced_rows: list[str],
    ) -> None:
        if not prepared_backgrounds and not prepared_icons and not unreferenced_rows:
            return
        with self.db.transaction("settings_media_blob_migration") as cursor:
            self._write_app_setting_in_tx(
                cursor,
                "shared",
                BACKGROUND_SETTINGS_KEY,
                background_payload,
                changed_by_role="maintenance",
                catalog_key=BACKGROUND_SETTINGS_KEY,
            )
            self._sync_background_rows_in_tx(cursor, background_payload)
            self._delete_unreferenced_background_rows(cursor, unreferenced_rows)
            self._clear_migrated_icon_blobs(cursor, prepared_icons)
            if prepared_backgrounds or unreferenced_rows:
                self._bump_catalog_version(
                    cursor,
                    BACKGROUND_SETTINGS_KEY,
                    "ui_backgrounds",
                    None,
                    "externalize_media",
                    changed_by_role="maintenance",
                )
            if prepared_icons:
                self._bump_catalog_version(
                    cursor,
                    OPERBLOCK_ICONS_KEY,
                    "operblock_icons",
                    None,
                    "externalize_media",
                    changed_by_role="maintenance",
                )

    @staticmethod
    def _remove_orphan_background_files(
        backgrounds_dir: str,
        orphan_background_files: list[str],
    ) -> list[str]:
        deleted_background_files: list[str] = []
        for file_name in orphan_background_files:
            try:
                os.remove(os.path.join(backgrounds_dir, file_name))
                deleted_background_files.append(file_name)
            except OSError:
                pass
        return deleted_background_files

    def _media_migration_report(
        self,
        *,
        prepared_backgrounds: list[tuple[str, dict[str, Any], bytes]],
        prepared_icons: list[tuple[str, dict[str, Any], bytes, str, str]],
        unreferenced_rows: list[str],
        deleted_background_files: list[str],
        compact: bool,
    ) -> dict[str, Any]:
        report: dict[str, Any] = {
            "applied": True,
            "backgrounds_migrated": len(prepared_backgrounds),
            "icons_migrated": len(prepared_icons),
            "background_rows_removed": len(unreferenced_rows),
            "background_files_removed": len(deleted_background_files),
            "background_files_removed_names": deleted_background_files,
        }
        if compact:
            report["compaction"] = self._compact_settings_db_after_media_migration()
        return report

    def migrate_media_blobs_to_files(self, *, apply: bool = False, compact: bool = False) -> dict[str, Any]:
        """Однократно выносит BLOB в hash-addressed файлы и удаляет старые фоны."""
        if apply:
            self.ensure_ready()
        elif not os.path.isfile(self.db.db_path):
            raise FileNotFoundError(f"БД настроек не найдена: {self.db.db_path}")

        background_rows, icon_rows, app_row = self._read_media_migration_rows()
        background_payload = self._media_migration_background_payload(background_rows, app_row)
        row_by_key = {str(row["background_key"]): row for row in background_rows}
        original_background_files = self._original_background_files(background_rows)
        backgrounds_dir = get_settings_backgrounds_dir_from_db_path(self.db.db_path)
        prepared_backgrounds, referenced_keys, referenced_files = self._prepare_background_media(
            background_payload,
            row_by_key,
            backgrounds_dir,
        )
        prepared_icons = self._prepare_icon_media(icon_rows)
        orphan_background_files, unreferenced_rows = self._media_migration_cleanup_targets(
            backgrounds_dir=backgrounds_dir,
            row_by_key=row_by_key,
            referenced_keys=referenced_keys,
            referenced_files=referenced_files,
        )
        preview = self._media_migration_preview(
            prepared_backgrounds=prepared_backgrounds,
            prepared_icons=prepared_icons,
            row_by_key=row_by_key,
            original_background_files=original_background_files,
            unreferenced_rows=unreferenced_rows,
            orphan_background_files=orphan_background_files,
        )
        if not apply:
            return preview

        self._write_background_media_files(backgrounds_dir, prepared_backgrounds)
        self._write_icon_media_files(prepared_icons)
        self._apply_media_migration_database(
            background_payload=background_payload,
            prepared_backgrounds=prepared_backgrounds,
            prepared_icons=prepared_icons,
            unreferenced_rows=unreferenced_rows,
        )
        deleted_background_files = self._remove_orphan_background_files(
            backgrounds_dir,
            orphan_background_files,
        )
        return self._media_migration_report(
            prepared_backgrounds=prepared_backgrounds,
            prepared_icons=prepared_icons,
            unreferenced_rows=unreferenced_rows,
            deleted_background_files=deleted_background_files,
            compact=compact,
        )

    @staticmethod
    def _operblock_icons_seed_hash() -> str:
        return _hash_value(
            [
                {
                    "icon_key": definition.icon_key,
                    "category": definition.category,
                    "target_key": definition.target_key,
                    "name": definition.name,
                    "default_file": definition.default_file,
                    "sort_order": int(definition.sort_order or 0),
                    "source_file": definition.source_file or definition.default_file,
                }
                for definition in SEEDED_ICON_DEFINITIONS
            ]
        )

    def _operblock_icons_seed_fastpath_state(self) -> dict[str, Any]:
        expected_keys = tuple(definition.icon_key for definition in SEEDED_ICON_DEFINITIONS)
        expected_hash = self._operblock_icons_seed_hash()
        if not expected_keys:
            return {
                "ready": True,
                "reason": "no_seed_definitions",
                "expected_hash": expected_hash,
                "missing_keys": [],
            }

        with self.db.read_connection() as conn:
            meta_rows = conn.execute(
                """
                SELECT key, value
                FROM settings_meta
                WHERE key IN (?, ?)
                """,
                (OPERBLOCK_ICONS_SEED_META_VERSION_KEY, OPERBLOCK_ICONS_SEED_META_HASH_KEY),
            ).fetchall()
            meta = {str(row["key"]): str(row["value"] or "") for row in meta_rows}
            placeholders = ",".join("?" for _ in expected_keys)
            icon_rows = conn.execute(
                f"SELECT icon_key FROM operblock_icons WHERE icon_key IN ({placeholders})",
                expected_keys,
            ).fetchall()

        existing_keys = {str(row["icon_key"] or "") for row in icon_rows}
        missing_keys = [key for key in expected_keys if key not in existing_keys]
        version_ok = meta.get(OPERBLOCK_ICONS_SEED_META_VERSION_KEY) == OPERBLOCK_ICONS_SEED_VERSION
        hash_ok = meta.get(OPERBLOCK_ICONS_SEED_META_HASH_KEY) == expected_hash
        if missing_keys:
            reason = "missing_icons"
        elif not version_ok:
            reason = "marker_version_mismatch"
        elif not hash_ok:
            reason = "marker_hash_mismatch"
        else:
            reason = "fast_path"
        return {
            "ready": not missing_keys and version_ok and hash_ok,
            "reason": reason,
            "expected_hash": expected_hash,
            "missing_keys": missing_keys,
        }

    @staticmethod
    def _missing_operblock_seed_icon_keys(cursor) -> list[str]:
        expected_keys = tuple(definition.icon_key for definition in SEEDED_ICON_DEFINITIONS)
        if not expected_keys:
            return []
        placeholders = ",".join("?" for _ in expected_keys)
        rows = cursor.execute(
            f"SELECT icon_key FROM operblock_icons WHERE icon_key IN ({placeholders})",
            expected_keys,
        ).fetchall()
        existing_keys = {str(row["icon_key"] or "") for row in rows}
        return [key for key in expected_keys if key not in existing_keys]

    def _ensure_default_operblock_icons(self) -> dict[str, Any] | None:
        inserted: list[str] = []
        if getattr(self.db, "settings_readonly", False):
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_skipped",
                "readonly",
                source="settings_service",
            )
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_reason",
                "readonly",
                source="settings_service",
            )
            return None

        fastpath_started = operblock_startup_metrics.timer_start()
        fastpath_state: dict[str, Any]
        try:
            fastpath_state = self._operblock_icons_seed_fastpath_state()
        except Exception as exc:
            fastpath_state = {
                "ready": False,
                "reason": f"fastpath_read_error:{type(exc).__name__}",
                "expected_hash": self._operblock_icons_seed_hash(),
                "missing_keys": [],
            }
        operblock_startup_metrics.record_since(
            "settings_operblock_icons_seed_fastpath_ms",
            fastpath_started,
            source="settings_service",
            reason=fastpath_state.get("reason"),
        )
        if fastpath_state.get("ready"):
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_skipped",
                "fast_path",
                source="settings_service",
            )
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_reason",
                str(fastpath_state.get("reason") or "fast_path"),
                source="settings_service",
            )
            return None

        metric_started = operblock_startup_metrics.timer_start()
        seed_status = "error"
        skipped_report: dict[str, Any] | None = None
        lock_report = self._settings_startup_write_precheck_report(
            source="settings_operblock_icons_seed",
            operation_label="подготовка стандартных иконок",
            seeded=False,
            inserted_count=0,
        )
        if lock_report:
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_skipped",
                "write_lock_busy",
                source="settings_service",
            )
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_reason",
                SETTINGS_STARTUP_WRITE_BUSY_REASON,
                source="settings_service",
            )
            operblock_startup_metrics.record_since(
                "settings_operblock_icons_seed_ms",
                metric_started,
                source="settings_service",
                inserted_count=0,
                status="skipped",
                reason=SETTINGS_STARTUP_WRITE_BUSY_REASON,
            )
            return lock_report
        try:
            from rem_card.app.paths import get_icon_dir

            icon_dir = get_icon_dir()
            expected_hash = str(fastpath_state.get("expected_hash") or self._operblock_icons_seed_hash())
            with self.db.transaction("settings_operblock_icons_seed") as cursor:
                updated_seed: list[str] = []
                for definition in SEEDED_ICON_DEFINITIONS:
                    source_file = definition.source_file or definition.default_file
                    source_path = os.path.join(icon_dir, source_file)
                    if not os.path.isfile(source_path):
                        logger.warning("Operblock default icon seed file missing: %s", source_path)
                        continue
                    _image_blob, image_mime, image_hash = self._read_operblock_icon_image(source_path)
                    value = {
                        "source": "default_seed",
                        "source_file": source_file,
                        "default_file": definition.default_file,
                    }
                    now = now_text()
                    existing = cursor.execute(
                        "SELECT source, image_hash, image_blob IS NOT NULL AS has_image_blob FROM operblock_icons WHERE icon_key = ?",
                        (definition.icon_key,),
                    ).fetchone()
                    if existing:
                        existing_source = str(existing["source"] or "")
                        existing_hash = str(existing["image_hash"] or "")
                        if existing_source == "seed" and (existing_hash != image_hash or bool(existing["has_image_blob"])):
                            cursor.execute(
                                """
                                UPDATE operblock_icons
                                SET category = ?,
                                    target_key = ?,
                                    name = ?,
                                    default_file = ?,
                                    value_json = ?,
                                    image_blob = ?,
                                    image_mime = ?,
                                    image_hash = ?,
                                    image_size_bytes = ?,
                                    enabled = 1,
                                    sort_order = ?,
                                    revision = COALESCE(revision, 0) + 1,
                                    updated_at = ?
                                WHERE icon_key = ?
                                """,
                                (
                                    definition.category,
                                    definition.target_key,
                                    definition.name,
                                    definition.default_file,
                                    _stable_json(value),
                                    None,
                                    image_mime,
                                    image_hash,
                                    len(_image_blob),
                                    int(definition.sort_order or 0),
                                    now,
                                    definition.icon_key,
                                ),
                            )
                            updated_seed.append(definition.icon_key)
                        continue
                    cursor.execute(
                        """
                        INSERT INTO operblock_icons (
                            icon_key, category, target_key, name, default_file, value_json,
                            image_blob, image_mime, image_hash, enabled, sort_order,
                            image_size_bytes, revision, source, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1, 'seed', ?, ?)
                        """,
                        (
                            definition.icon_key,
                            definition.category,
                            definition.target_key,
                            definition.name,
                            definition.default_file,
                            _stable_json(value),
                            None,
                            image_mime,
                            image_hash,
                            int(definition.sort_order or 0),
                            len(_image_blob),
                            now,
                            now,
                        ),
                    )
                    inserted.append(definition.icon_key)
                missing_after_seed = self._missing_operblock_seed_icon_keys(cursor)
                if inserted or updated_seed:
                    self._bump_catalog_version(
                        cursor,
                        OPERBLOCK_ICONS_KEY,
                        "operblock_icons",
                        None,
                        "seed_defaults",
                        changed_by_role="system",
                        after={"inserted": inserted, "updated_seed": updated_seed},
                    )
                if not missing_after_seed:
                    self._set_meta(cursor, OPERBLOCK_ICONS_SEED_META_VERSION_KEY, OPERBLOCK_ICONS_SEED_VERSION)
                    self._set_meta(cursor, OPERBLOCK_ICONS_SEED_META_HASH_KEY, expected_hash)
                seed_status = "ok"
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_skipped",
                "no",
                source="settings_service",
            )
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_reason",
                str(fastpath_state.get("reason") or "seed_required"),
                source="settings_service",
            )
        except Exception as exc:
            if self._is_settings_startup_write_busy(exc):
                skipped_report = self._settings_startup_write_skipped_report(
                    source="settings_operblock_icons_seed",
                    operation_label="подготовка стандартных иконок",
                    exc=exc,
                    seeded=False,
                    inserted_count=len(inserted),
                )
                skip_reason = "write_lock_busy"
                seed_status = "skipped"
            else:
                skip_reason = "error"
            logger.warning("Не удалось подготовить стандартные иконки оперблока: %s", exc)
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_skipped",
                skip_reason,
                source="settings_service",
            )
            operblock_startup_metrics.record_value(
                "settings_operblock_icons_seed_reason",
                SETTINGS_STARTUP_WRITE_BUSY_REASON if skipped_report else f"error:{type(exc).__name__}",
                source="settings_service",
            )
        finally:
            operblock_startup_metrics.record_since(
                "settings_operblock_icons_seed_ms",
                metric_started,
                source="settings_service",
                inserted_count=len(inserted),
                status=seed_status,
                reason=fastpath_state.get("reason"),
            )
        return skipped_report

    @staticmethod
    def _decode_operblock_icon_rows(rows) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for row in rows or ():
            item = dict(row)
            value_json = item.get("value_json")
            value = {}
            if value_json:
                try:
                    decoded = json.loads(value_json)
                    if isinstance(decoded, dict):
                        value = decoded
                except Exception:
                    value = {}
            item["value"] = value
            item["asset_file"] = os.path.basename(str(value.get("asset_file") or ""))
            seed_file = (
                os.path.basename(str(value.get("source_file") or item.get("default_file") or ""))
                if str(item.get("source") or "") == "seed"
                else ""
            )
            item["has_image_blob"] = bool(
                item.get("has_image_blob", item.get("image_blob")) or item["asset_file"] or seed_file
            )
            result[str(item.get("icon_key") or "")] = item
        return result

    @staticmethod
    def _icon_catalog_version_from_connection(conn) -> tuple[int, str]:
        row = conn.execute(
            "SELECT version, content_hash FROM settings_catalog_versions WHERE catalog_key = ?",
            (OPERBLOCK_ICONS_KEY,),
        ).fetchone()
        if not row:
            return 0, ""
        return int(row["version"] or 0), str(row["content_hash"] or "")

    def get_operblock_icon_metadata_snapshot(
        self,
        *,
        ensure_defaults: bool = True,
        remcard_only: bool = False,
    ) -> tuple[tuple[int, str], dict[str, dict[str, Any]]]:
        self.ensure_ready()
        if ensure_defaults:
            self._ensure_operblock_icons_on_demand()
        params: tuple[Any, ...] = ()
        where_sql = "WHERE enabled = 1"
        if remcard_only:
            remcard_keys = tuple(definition.icon_key for definition in REMCARD_ICON_DEFINITIONS)
            placeholders = ",".join("?" for _ in remcard_keys)
            where_sql += f" AND (icon_key IN ({placeholders}) OR category LIKE 'remcard%')"
            params = remcard_keys
        with self.db.read_connection() as conn:
            version = self._icon_catalog_version_from_connection(conn)
            rows = conn.execute(
                f"""
                SELECT {_OPERBLOCK_ICON_METADATA_COLUMNS}
                FROM operblock_icons
                {where_sql}
                ORDER BY sort_order ASC, icon_key ASC
                """,
                params,
            ).fetchall()
        records = self._decode_operblock_icon_rows(rows)
        return version, records

    def get_operblock_icon_records(
        self,
        icon_keys,
        *,
        include_blob: bool = True,
        ensure_defaults: bool = True,
    ) -> tuple[tuple[int, str], dict[str, dict[str, Any]]]:
        self.ensure_ready()
        if ensure_defaults:
            self._ensure_operblock_icons_on_demand()
        normalized_keys: list[str] = []
        source_keys = [icon_keys] if isinstance(icon_keys, str) else icon_keys or ()
        for key in source_keys:
            clean_key = str(key or "").strip()
            if clean_key and clean_key not in normalized_keys:
                normalized_keys.append(clean_key)
        with self.db.read_connection() as conn:
            version = self._icon_catalog_version_from_connection(conn)
            if not normalized_keys:
                return version, {}
            placeholders = ",".join("?" for _ in normalized_keys)
            columns = _OPERBLOCK_ICON_BLOB_COLUMNS if include_blob else _OPERBLOCK_ICON_METADATA_COLUMNS
            rows = conn.execute(
                f"""
                SELECT {columns}
                FROM operblock_icons
                WHERE enabled = 1 AND icon_key IN ({placeholders})
                ORDER BY sort_order ASC, icon_key ASC
                """,
                tuple(normalized_keys),
            ).fetchall()
        records = self._decode_operblock_icon_rows(rows)
        return version, self._attach_icon_asset_blobs(records) if include_blob else records

    def list_operblock_icon_metadata(self, *, ensure_defaults: bool = True) -> dict[str, dict[str, Any]]:
        _version, records = self.get_operblock_icon_metadata_snapshot(ensure_defaults=ensure_defaults)
        return records

    def list_operblock_icons(
        self,
        *,
        ensure_defaults: bool = True,
        include_blob: bool = True,
    ) -> dict[str, dict[str, Any]]:
        self.ensure_ready()
        if ensure_defaults:
            self._ensure_operblock_icons_on_demand()
        with self.db.read_connection() as conn:
            columns = _OPERBLOCK_ICON_BLOB_COLUMNS if include_blob else _OPERBLOCK_ICON_METADATA_COLUMNS
            rows = conn.execute(
                f"""
                SELECT {columns}
                FROM operblock_icons
                WHERE enabled = 1
                ORDER BY sort_order ASC, icon_key ASC
                """
            ).fetchall()
        records = self._decode_operblock_icon_rows(rows)
        return self._attach_icon_asset_blobs(records) if include_blob else records

    def list_remcard_icons(self, *, include_blob: bool = True) -> dict[str, dict[str, Any]]:
        self.ensure_ready()
        remcard_keys = tuple(definition.icon_key for definition in REMCARD_ICON_DEFINITIONS)
        placeholders = ",".join("?" for _ in remcard_keys)
        columns = _OPERBLOCK_ICON_BLOB_COLUMNS if include_blob else _OPERBLOCK_ICON_METADATA_COLUMNS
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT {columns}
                FROM operblock_icons
                WHERE enabled = 1
                  AND (icon_key IN ({placeholders}) OR category LIKE 'remcard%')
                ORDER BY sort_order ASC, icon_key ASC
                """,
                remcard_keys,
            ).fetchall()
        records = self._decode_operblock_icon_rows(rows)
        return self._attach_icon_asset_blobs(records) if include_blob else records

    def save_operblock_icon(
        self,
        *,
        icon_key: str,
        category: str,
        target_key: str,
        name: str,
        default_file: str,
        image_path: str,
        sort_order: int = 0,
        changed_by_role: str | None = "doctor",
    ) -> None:
        self.ensure_ready()
        clean_key = str(icon_key or "").strip()
        if not clean_key:
            raise ValueError("Ключ иконки не указан.")
        image_blob, image_mime, image_hash = self._read_operblock_icon_image(image_path)
        asset_file = self._persist_icon_asset(clean_key, image_blob, image_mime, image_hash)
        value = {
            "source": "user_upload",
            "source_file": os.path.basename(str(image_path or "")),
            "default_file": str(default_file or ""),
            "asset_file": asset_file,
        }
        with self.db.transaction("settings_operblock_icon_save") as cursor:
            before = self._select_by_key(cursor, "operblock_icons", "icon_key", clean_key)
            now = now_text()
            cursor.execute(
                """
                INSERT INTO operblock_icons (
                    icon_key, category, target_key, name, default_file, value_json,
                    image_blob, image_mime, image_hash, enabled, sort_order,
                    image_size_bytes, revision, source, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1, 'manual', ?, ?)
                ON CONFLICT(icon_key) DO UPDATE SET
                    category = excluded.category,
                    target_key = excluded.target_key,
                    name = excluded.name,
                    default_file = excluded.default_file,
                    value_json = excluded.value_json,
                    image_blob = excluded.image_blob,
                    image_mime = excluded.image_mime,
                    image_hash = excluded.image_hash,
                    image_size_bytes = excluded.image_size_bytes,
                    enabled = 1,
                    sort_order = excluded.sort_order,
                    revision = operblock_icons.revision + 1,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_key,
                    str(category or "custom"),
                    str(target_key or clean_key),
                    str(name or clean_key),
                    str(default_file or ""),
                    _stable_json(value),
                    None,
                    image_mime,
                    image_hash,
                    int(sort_order or 0),
                    len(image_blob),
                    now,
                    now,
                ),
            )
            self._bump_catalog_version(
                cursor,
                OPERBLOCK_ICONS_KEY,
                "operblock_icons",
                clean_key,
                "update",
                changed_by_role=changed_by_role,
                before=before,
                after={
                    "icon_key": clean_key,
                    "category": str(category or "custom"),
                    "target_key": str(target_key or clean_key),
                    "name": str(name or clean_key),
                    "default_file": str(default_file or ""),
                    "image_hash": image_hash,
                },
            )

    def save_remcard_icon(
        self,
        *,
        icon_key: str,
        category: str,
        target_key: str,
        name: str,
        default_file: str,
        image_path: str,
        sort_order: int = 0,
        changed_by_role: str | None = "doctor",
    ) -> None:
        self.save_operblock_icon(
            icon_key=icon_key,
            category=category or "remcard",
            target_key=target_key,
            name=name,
            default_file=default_file,
            image_path=image_path,
            sort_order=sort_order,
            changed_by_role=changed_by_role,
        )

    def _compute_app_settings_hash(self, scope: str, key: str) -> str:
        value = self.get_app_setting(scope, key, default=None)
        return _hash_value(value)

    def preview_external_settings_import(self, source_path: str):
        from rem_card.app.runtime_paths import is_compiled
        from rem_card.data.settings.settings_import import preview_settings_import

        if is_compiled():
            raise RuntimeError("Загрузка настроек из внешней БД доступна только в dev-версии.")
        self.ensure_ready()
        return preview_settings_import(self.db, source_path)

    def apply_external_settings_import(self, source_path: str, selected_change_ids):
        from rem_card.app.runtime_paths import is_compiled
        from rem_card.data.settings.settings_import import apply_settings_import

        if is_compiled():
            raise RuntimeError("Загрузка настроек из внешней БД доступна только в dev-версии.")
        self.ensure_ready()
        report = apply_settings_import(
            self.db,
            source_path,
            selected_change_ids,
            bump_catalog_version=self._bump_catalog_version,
        )
        if report.get("applied"):
            self.invalidate_cache()
        return report


_DEFAULT_SERVICE: SettingsService | None = None


def get_settings_service(
    context: DbRuntimeContext | None = None,
    *,
    runtime_context: DbRuntimeContext | None = None,
    settings_db_path: str | None = None,
    settings_db_lock_path: str | None = None,
    settings_backups_dir: str | None = None,
    settings_backup_health_dir: str | None = None,
    readonly: bool | None = None,
) -> SettingsService:
    global _DEFAULT_SERVICE
    if (
        context is not None
        or runtime_context is not None
        or settings_db_path is not None
        or settings_db_lock_path is not None
        or settings_backups_dir is not None
        or settings_backup_health_dir is not None
        or readonly is not None
    ):
        return SettingsService(
            context=context,
            runtime_context=runtime_context,
            settings_db_path=settings_db_path,
            settings_db_lock_path=settings_db_lock_path,
            settings_backups_dir=settings_backups_dir,
            settings_backup_health_dir=settings_backup_health_dir,
            readonly=readonly,
        )
    if _DEFAULT_SERVICE is None:
        _DEFAULT_SERVICE = SettingsService()
    return _DEFAULT_SERVICE


def configure_settings_service(
    context: DbRuntimeContext | None = None,
    *,
    runtime_context: DbRuntimeContext | None = None,
    settings_db_path: str | None = None,
    settings_db_lock_path: str | None = None,
    settings_backups_dir: str | None = None,
    settings_backup_health_dir: str | None = None,
    readonly: bool | None = None,
) -> SettingsService:
    global _DEFAULT_SERVICE
    if _DEFAULT_SERVICE is not None and not _DEFAULT_SERVICE.stop_deferred_release_retry():
        raise RuntimeError("Предыдущее обновление настроек ещё завершается. Повторите смену конфигурации.")
    reset_settings_database()
    _DEFAULT_SERVICE = SettingsService(
        context=context,
        runtime_context=runtime_context,
        settings_db_path=settings_db_path,
        settings_db_lock_path=settings_db_lock_path,
        settings_backups_dir=settings_backups_dir,
        settings_backup_health_dir=settings_backup_health_dir,
        readonly=readonly,
    )
    return _DEFAULT_SERVICE


def reset_settings_service() -> None:
    global _DEFAULT_SERVICE
    if _DEFAULT_SERVICE is not None and not _DEFAULT_SERVICE.stop_deferred_release_retry():
        raise RuntimeError("Обновление настроек ещё завершается. Повторите освобождение ресурсов.")
    _DEFAULT_SERVICE = None
    reset_settings_database()
