"""Versioned read snapshots for the settings used during normal startup."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

from rem_card.app.local_metrics import record_metric
from rem_card.app.settings_db_paths import get_settings_db_path
from rem_card.app.settings_media_cache import settings_cache_namespace
from rem_card.data.settings import settings_schema

logger = logging.getLogger(__name__)

# A separate local file for each settings source and cache format.
_FORMAT = 2
_active_cache: StartupSettingsCache | None = None

APP_SETTING_KEYS = {
    "display_settings": ("display_settings", "lab_orders_columns"),
    "print_settings": ("print_config",),
    "background_settings": ("background_settings",),
    "lab_analysis": ("lab_materials",),
}
CATALOG_KEYS = (
    "drug_catalog", "order_templates", "diet_templates", *APP_SETTING_KEYS,
)
APP_SETTING_GROUPS = {key: group for group, keys in APP_SETTING_KEYS.items() for key in keys}
_PAYLOAD_KEYS = {
    "drug_catalog": {"drugs", "groups", "dilutions", "forms", "admin_types"},
    "order_templates": {"templates"},
    "diet_templates": {"rows"},
    "lab_analysis": {"settings", "rows"},
    "display_settings": {"settings"},
    "print_settings": {"settings"},
    "background_settings": {"settings"},
}


class _SettingsSourceUnavailable(RuntimeError):
    pass


def _cache_path(settings_db_path: str) -> Path:
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return local / "RemCard" / "cache" / "settings" / settings_cache_namespace(settings_db_path) / f"snapshots-{_FORMAT}.sqlite"


def _local_fingerprint(group, version, digest, body):
    metadata = json.dumps((group, version, digest), ensure_ascii=False)
    return hashlib.sha256((metadata + "\n" + body).encode("utf-8")).hexdigest()


class StartupSettingsCache:
    def __init__(self, source_path: str, *, local_path: Path | None = None):
        self.source_path = os.path.normcase(os.path.abspath(source_path))
        self.local_path = local_path if local_path is not None else _cache_path(self.source_path)
        self._refresh_lock = threading.Lock()
        self._snapshots = {}
        self.status = "pending"
        self._last_attempt = 0.0
        self._verified_change_id = None
        self._restore_local()

    def _restore_local(self):
        try:
            if self.local_path.is_file():
                with closing(sqlite3.connect(self.local_path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)) as local:
                    self._snapshots = self._read_local(local)
        except (OSError, sqlite3.Error):
            logger.debug("Не удалось прочитать локальный кэш настроек", exc_info=True)

    @staticmethod
    def _read_local(local):
        snapshots = {}
        rows = local.execute("SELECT group_key, version, digest, payload, fingerprint FROM snapshots")
        for group, version, digest, body, fingerprint in rows:
            if (group not in CATALOG_KEYS or type(version) is not int or not isinstance(digest, str)
                    or not isinstance(body, str) or fingerprint != _local_fingerprint(group, version, digest, body)):
                continue
            try:
                payload = json.loads(body)
            except (TypeError, ValueError):
                continue
            if (isinstance(payload, dict) and _PAYLOAD_KEYS[group] == payload.keys()
                    and all(isinstance(value, list if key == "rows" else dict) for key, value in payload.items())):
                snapshots[group] = ((version, digest), payload)
        return snapshots

    def snapshot(self, group):
        return self._snapshots.get(group)

    def prescription_snapshots(self):
        snapshots = self._snapshots
        return snapshots.get("drug_catalog"), snapshots.get("order_templates")

    def start_refresh(self):
        threading.Thread(
            target=self.refresh, kwargs={"wait": False}, daemon=True, name="SettingsStartupCache",
        ).start()

    def refresh_if_changed(self, change_id: int, *, wait: bool = False) -> bool:
        if self.status == "verified" and self._verified_change_id == change_id:
            return True
        if not wait and self.status == "unverified" and time.monotonic() - self._last_attempt < 15:
            return False
        return self.refresh(wait=wait)

    def refresh(self, *, wait: bool = True) -> bool:
        """Publish a complete read transaction. Concurrent readers retain the previous snapshot."""
        if not self._refresh_lock.acquire(blocking=wait):
            return False
        started = time.monotonic()
        self._last_attempt = started
        updated_count = 0
        try:
            try:
                self.local_path.parent.mkdir(parents=True, exist_ok=True)
                snapshots, change_id, updated_count = self._refresh_local_store()
            except (OSError, sqlite3.Error):
                # Disk or a sibling process may prevent persistence. Normal
                # refresh still works from the source for this session.
                logger.debug("Не удалось записать локальный кэш настроек", exc_info=True)
                previous = self._snapshots
                changed, change_id = self._read_source(previous)
                snapshots, updated_count = {**previous, **changed}, len(changed)
            self._snapshots = snapshots
            self._verified_change_id = change_id
            self.status = "verified"
            return True
        except _SettingsSourceUnavailable:
            self.status = "unverified"
            logger.debug("Не удалось сверить версии локальных настроек", exc_info=True)
            return False
        finally:
            status = self.status
            self._refresh_lock.release()
            record_metric(
                "startup_settings_cache_refresh_ms", round((time.monotonic() - started) * 1000, 3),
                status=status, groups_reloaded=updated_count,
            )

    def _refresh_local_store(self):
        try:
            return self._refresh_file(self.local_path)
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", 0) not in {sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT}:
                raise
            # Rebuild from the authoritative source before replacing a bad file.
            broken = self.local_path.stat()
            with tempfile.TemporaryDirectory(dir=self.local_path.parent) as temp:
                replacement = Path(temp) / self.local_path.name
                snapshots, change_id, updated = self._refresh_file(replacement)
                current = self.local_path.stat()
                if (broken.st_ino, broken.st_mtime_ns) == (current.st_ino, current.st_mtime_ns):
                    os.replace(replacement, self.local_path)
                return snapshots, change_id, updated

    def _refresh_file(self, path: Path):
        with closing(sqlite3.connect(path, timeout=0.1)) as local:
            local.execute(
                "CREATE TABLE IF NOT EXISTS snapshots ("
                "group_key TEXT PRIMARY KEY, version INTEGER, digest TEXT, payload TEXT NOT NULL, "
                "fingerprint TEXT NOT NULL)"
            )
            # Serialize app processes before reading the source; readers keep the committed cache.
            with local:
                local.execute("BEGIN IMMEDIATE")
                previous = self._read_local(local)
                changed, change_id = self._read_source(previous)
                for key, ((version, digest), payload) in changed.items():
                    body = json.dumps(payload, ensure_ascii=False)
                    local.execute(
                        "INSERT OR REPLACE INTO snapshots (group_key, version, digest, payload, fingerprint) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (key, version, digest, body, _local_fingerprint(key, version, digest, body)),
                    )
        return {**previous, **changed}, change_id, len(changed)

    def _read_source(self, previous):
        from rem_card.data.settings.settings_db import SettingsDatabase
        from rem_card.services.settings.settings_service import read_startup_settings_group

        source = SettingsDatabase(settings_db_path=self.source_path, readonly=True)
        try:
            with source.read_connection() as central:
                central.execute("BEGIN")
                placeholders = ", ".join("?" for _ in CATALOG_KEYS)
                rows = central.execute(
                    "SELECT catalog_key, version, content_hash, "
                    "(SELECT value FROM settings_meta WHERE key = ?) AS schema_version, "
                    "(SELECT COALESCE(MAX(id), 0) FROM settings_change_log) AS change_id "
                    f"FROM settings_catalog_versions WHERE catalog_key IN ({placeholders})",
                    (settings_schema.SCHEMA_VERSION_KEY, *CATALOG_KEYS),
                ).fetchall()
                if len(rows) != len(CATALOG_KEYS) or any(
                    str(row["schema_version"]) != str(settings_schema.SCHEMA_VERSION) for row in rows
                ):
                    raise ValueError("Неполный список версий или несовместимая схема настроек")
                versions = {row["catalog_key"]: (int(row["version"]), str(row["content_hash"])) for row in rows}
                changed = {
                    key: (versions[key], read_startup_settings_group(central, key)) for key in CATALOG_KEYS
                    if key not in previous or previous[key][0] != versions[key]
                }
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise _SettingsSourceUnavailable() from exc
        return changed, int(rows[0]["change_id"])


def activate_startup_settings_cache(baza_dir: str) -> StartupSettingsCache:
    global _active_cache
    cache = StartupSettingsCache(get_settings_db_path(baza_dir))
    _active_cache = cache
    return cache


def startup_settings_cache_for(settings_db_path: str) -> StartupSettingsCache | None:
    cache = _active_cache
    if cache is not None and cache.source_path == os.path.normcase(os.path.abspath(settings_db_path)):
        return cache
    return None
