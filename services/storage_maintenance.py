"""Manual and scheduled maintenance of recognized shared diagnostic artifacts.

Never opens SQLite. Unknown, active and pending files are preserved. The caller
must pass the current network runtime's root; no global paths or timers here.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path

from rem_card.app.log_retention_policy import (
    CRASH_QUARANTINE_DAYS, CRASH_SUMMARY_DAYS, MAINTENANCE_DAYS, METRICS_DAYS,
    PROCESSED_CRASH_DAYS, TECHNICAL_AUDIT_DAYS, TEXT_LOG_DAYS,
)


DAY = 86400
MAX_SCAN = 20000
MAX_DELETE = 500
MAX_SCAN_SECONDS = 30
LOCK_NAME = ".service_cleanup.lock"
CRASHES = "logs/diagnostics/crashes"
HISTORY = "logs/maintenance"
LOG_RE = re.compile(
    r"(audit|metrics|doctor|nurse|operblock|rem_card|startup|updater|log_maintenance|path_setup)_"
    r"(\d{8})(?:_p\d+_s[0-9a-f]{32}_\d{6,}_(active|closed))?\.(log|jsonl)"
)


@dataclass(frozen=True)
class Candidate:
    relative_path: str
    category: str
    days: int
    size: int
    mtime_ns: int
    device: int
    inode: int


@dataclass
class Inspection:
    root: str
    candidates: list[Candidate] = field(default_factory=list)
    preserved: int = 0
    errors: list[str] = field(default_factory=list)
    truncated: bool = False
    incoming: list[Candidate] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return sum(item.size for item in self.candidates)


def _plain(path: Path) -> bool:
    for part in (path, *path.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
    return True


def _valid_date(value: str, fmt: str) -> bool:
    try:
        datetime.strptime(value, fmt)
        return True
    except ValueError:
        return False


def _policy(relative: str) -> tuple[str, int] | None:
    """Exact directory and filename allowlist; no recursive wildcard deletion."""
    path = Path(relative)
    parent = path.parent.as_posix()
    name = path.name
    if parent == HISTORY and re.fullmatch(r"maintenance_\d{8}_\d{6}_[0-9a-f]{32}\.json", name):
        return "Журнал обслуживания", MAINTENANCE_DAYS
    if parent == "logs" or re.fullmatch(r"logs/audit/\d{4}/\d{2}", parent):
        match = LOG_RE.fullmatch(name)
        if not match or match[3] == "active" or not _valid_date(match[2], "%Y%m%d"):
            return None
        kind = match[1]
        if parent != "logs" and (kind != "audit" or parent != f"logs/audit/{match[2][:4]}/{match[2][4:6]}"):
            return None
        if match[4] != ("jsonl" if kind in {"audit", "metrics"} else "log"):
            return None
        if kind == "audit":
            return "Аудит", TECHNICAL_AUDIT_DAYS
        if kind == "metrics":
            return "Метрики", METRICS_DAYS
        return "Технические логи", TEXT_LOG_DAYS
    if parent in {"backup_health", "settings/backup_health"}:
        match = re.fullmatch(r"daily_backup_(\d{4}-\d{2}-\d{2})\.done\.json", name)
        if match and _valid_date(match[1], "%Y-%m-%d"):
            return "История проверки бэкапов", 90
        match = re.fullmatch(r"daily_backup_report_(\d{4}-\d{2}-\d{2})_[a-z0-9_]+\.json", name)
        if match and _valid_date(match[1], "%Y-%m-%d"):
            return "История проверки бэкапов", 90
        if re.fullmatch(r"startup_quick_check_state\.json\.tmp_\d+_\d+_\d+", name):
            return "Временные файлы", 7
    if parent == "locks/replica_snapshots" and re.fullmatch(
        r"\.[\w.-]+\.lock\.[\w.-]+\.\d+\.[0-9a-f]{32}\.tmp", name
    ):
        return "Временные файлы", 7
    if parent == "quarantine/locks" and re.fullmatch(
        r"[\w.-]+\.lock\.\d{8}_\d{6}_\d{6}\.[0-9a-f]{12}\.[0-9a-f]{8}\.malformed", name
    ):
        return "Карантин блокировок", 30
    if re.fullmatch(r"logs/diagnostics/crashes/processed/\d{4}/(?:0[1-9]|1[0-2])", parent):
        if re.fullmatch(r"[0-9a-f]{32}\.json", name):
            return "Обработанные отчёты", PROCESSED_CRASH_DAYS
    if parent == f"{CRASHES}/summaries" and re.fullmatch(
        r"crash-summary_(?:\d{8}_\d{6}\.md|\d{4}(?:0[1-9]|1[0-2])\.(?:md|json))", name
    ):
        return "Сводки диагностики", CRASH_SUMMARY_DAYS
    if parent == f"{CRASHES}/quarantine" and re.fullmatch(
        r"(?:\d{4}-\d{2}-\d{2}_[0-9a-f]{32}|[0-9a-f]{32}\.json\.processing)\.invalid\.(json|reason\.txt)", name
    ):
        return "Карантин отчётов", CRASH_QUARANTINE_DAYS
    return None


def _signature(info) -> tuple[int, int, int, int]:
    return info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino


def _expected(item: Candidate) -> tuple[int, int, int, int]:
    return item.size, item.mtime_ns, item.device, item.inode


@cache
def _file_api():
    if os.name != "nt":
        raise OSError("Очистка поддерживается только в Windows")
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    kernel.SetFileTime.restype = wintypes.BOOL
    return kernel


@contextmanager
def _exclusive_file(path: Path, *, extra_access: int = 0):
    """Windows/SMB: deny concurrent opens and operate on the verified handle."""
    kernel = _file_api()
    import msvcrt

    access = 0x80000000 | extra_access
    handle = kernel.CreateFileW(str(path), access, 0, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(handle)
        raise
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise OSError("Недопустимый тип файла")
        yield fd, _signature(info), kernel, handle
    finally:
        os.close(fd)


def read_exclusive(path: Path, info: os.stat_result, limit: int) -> bytes:
    with _exclusive_file(path) as (fd, signature, _, _handle):
        if signature != _signature(info):
            raise OSError("Отчёт изменился после проверки")
        if info.st_size > limit:
            raise ValueError(f"Файл превышает лимит {limit} байт")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise OSError("Отчёт прочитан не полностью")
        return data


def renew_archive(path: Path, info: os.stat_result, now: datetime):
    """A previous run may have stopped between archiving and acknowledging."""
    if info.st_mtime >= now.timestamp():
        return
    with _exclusive_file(path, extra_access=0x100) as (_, signature, kernel, handle):  # FILE_WRITE_ATTRIBUTES
        if signature != _signature(info):
            raise OSError("Архивный отчёт изменился после проверки")
        # FILETIME is the number of 100 ns ticks since 1601-01-01 UTC.
        ticks = ctypes.c_uint64(round(now.timestamp() * 10_000_000) + 116444736000000000)
        if not kernel.SetFileTime(handle, None, None, ctypes.byref(ticks)):
            raise ctypes.WinError(ctypes.get_last_error())


def _delete_exclusive(path: Path, item: Candidate) -> bool:
    from ctypes import wintypes

    with _exclusive_file(path, extra_access=0x10000) as (_, signature, kernel, handle):  # DELETE
        if signature != _expected(item):
            return False
        disposition = wintypes.BOOL(True)
        if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())
        return True


def remove_unchanged(path: Path, info: os.stat_result) -> bool:
    """Retire an input only after durable publication and a final identity check."""
    return _plain(path) and _delete_exclusive(path, Candidate(path.name, "", 0, *_signature(info)))


class MaintenanceBusy(RuntimeError):
    """Another workstation or a legacy cleanup owns the shared reservation."""


@contextmanager
def _maintenance_lock(root: Path):
    # CREATE_NEW also excludes legacy clients using mkdir at the same path.
    # Delete-on-close releases the reservation even on abrupt process exit.
    if os.name != "nt":
        raise OSError("Обслуживание поддерживается только в Windows")
    try:
        fd = os.open(root / LOCK_NAME, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY, 0o600)
    except (FileExistsError, PermissionError) as exc:
        if isinstance(exc, PermissionError) and not (root / LOCK_NAME).exists():
            raise
        raise MaintenanceBusy("Обслуживание уже запущено или осталось незавершённым. Проверьте предыдущий запуск.") from exc
    try:
        yield
    finally:
        os.close(fd)


def _write_json(path: Path, payload: dict):
    if path.exists() and not _plain(path):
        raise ValueError("Файл отчёта обслуживания является ссылкой")
    fd, name = tempfile.mkstemp(suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _subdirectory(relative: str) -> bool:
    return relative in {
        HISTORY, "logs/audit", "logs/diagnostics", CRASHES,
        f"{CRASHES}/incoming", f"{CRASHES}/processed", f"{CRASHES}/summaries", f"{CRASHES}/quarantine",
    } or bool(re.fullmatch(r"(?:logs/audit|logs/diagnostics/crashes/processed)/\d{4}(?:/(?:0[1-9]|1[0-2]))?", relative))


def _never_cancel():
    return False


class StorageMaintenanceService:
    def __init__(self, root: str | Path):
        if not str(root).strip():
            raise ValueError("Не задана папка данных")
        self.root = Path(os.path.abspath(root))

    def _validate_root(self, *, require_database=True):
        if not _plain(self.root) or not self.root.is_dir():
            raise ValueError("Недопустимая папка базы")
        if require_database:
            marker = self.root / "archiv" / "rao_journal.db"
            if not marker.is_file() or not _plain(marker):
                raise ValueError("В выбранной папке не найдена основная база RemCard")

    def inspect(self, *, now: float | None = None) -> Inspection:
        self._validate_root()
        return self._scan(time.time() if now is None else now, "manual")

    def _scan(self, now: float, scope: str, *, retention_days=None, cancelled=_never_cancel) -> Inspection:
        from rem_card.services.crash_report_processor import is_incoming

        result = Inspection(str(self.root))
        started = time.monotonic()
        directories = [CRASHES] if scope == "cli" else ["logs"]
        if scope == "manual":
            directories.extend(["backup_health", "settings/backup_health", "locks/replica_snapshots", "quarantine/locks"])
        seen = 0
        while directories:
            relative = directories.pop()
            directory = self.root / relative
            try:
                if not directory.exists():
                    continue
                if not _plain(directory):
                    result.errors.append(f"Пропущена ссылка: {relative}")
                    continue
                with os.scandir(directory) as entries:
                    for entry in entries:
                        seen += 1
                        if cancelled() or seen > MAX_SCAN or time.monotonic() - started > MAX_SCAN_SECONDS:
                            result.truncated = True
                            return result
                        rel = f"{relative}/{entry.name}"
                        if entry.is_dir(follow_symlinks=False):
                            if _subdirectory(rel):
                                directories.append(rel)
                            continue
                        incoming = relative == f"{CRASHES}/incoming" and is_incoming(entry.name)
                        rule = ("К обработке", 0) if incoming else _policy(rel)
                        if rule is None:
                            result.preserved += 1
                            continue
                        days = rule[1] if incoming or retention_days is None else retention_days
                        # Windows caches mtime in the directory listing. Avoid an
                        # extra SMB request per fresh log, but never trust this
                        # cache for a positive deletion or identity decision.
                        if not incoming and entry.stat(follow_symlinks=False).st_mtime >= now - days * DAY:
                            result.preserved += 1
                            continue
                        info = os.lstat(entry.path)
                        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                or getattr(info, "st_file_attributes", 0) & 0x400
                                or (not incoming and info.st_mtime >= now - days * DAY)):
                            result.preserved += 1
                            continue
                        items = result.incoming if incoming else result.candidates
                        items.append(Candidate(rel, rule[0], days, *_signature(info)))
            except OSError as exc:
                result.errors.append(f"{relative}: {exc}")
        # Delete the readable summary before its recovery index. If the
        # summary is busy or a batch stops at MAX_DELETE the index survives.
        result.candidates.sort(key=lambda item: (item.relative_path.startswith(f"{CRASHES}/summaries/")
                                                and item.relative_path.endswith(".json"),
                                                item.mtime_ns, item.relative_path))
        result.incoming.sort(key=lambda item: item.relative_path)
        return result

    def last_report(self) -> dict:
        path = self.root / HISTORY / "last.json"
        if not path.exists():
            # Read-only compatibility with the last manual cleanup before migration.
            path = self.root / "service_cleanup_last.json"
            if not path.exists():
                return {}
        if not _plain(path) or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError("Повреждён отчёт обслуживания")
        payload = json.loads(path.read_text(encoding="utf-8"))
        counts = ("processed", "invalid", "skipped", "removed", "bytes", "remaining", "error_count")
        if (not isinstance(payload, dict) or not isinstance(payload.get("status"), str)
                or not isinstance(payload.get("errors", []), list)
                or not isinstance(payload.get("index_warnings", {}), dict)
                or any(not isinstance(payload.get(key, 0), int) for key in counts)):
            raise ValueError("Некорректный отчёт обслуживания")
        if payload.get("status") == "finished" and not payload.get("errors") and "scope" not in payload:
            payload.setdefault("last_success", payload.get("at"))
        return payload

    def _report(self, payload: dict):
        directory = self.root / HISTORY
        for folder in (directory.parent, directory):
            folder.mkdir(exist_ok=True)
            if not _plain(folder):
                raise ValueError("Папка отчётов обслуживания является ссылкой")
        _write_json(directory / payload["journal"], payload)
        _write_json(directory / "last.json", payload)

    def clean(self, inspection: Inspection) -> dict:
        if inspection.root != str(self.root) or inspection.errors or inspection.truncated:
            raise ValueError("Нужна полная успешная инспекция этой базы")
        return self._run("manual", datetime.now(), preview=inspection)

    def run_daily(self, *, now: datetime, cancelled=_never_cancel) -> dict:
        if now.hour or now.minute or cancelled():
            return {"status": "not_due"}
        try:
            return self._run("daily", now, cancelled=cancelled)
        except MaintenanceBusy:
            return {"status": "busy"}

    def run_crashes(self, *, now: datetime | None = None, retention_days: int | None = None) -> dict:
        if retention_days is not None:
            retention_days = max(1, int(retention_days))
        result = self._run("cli", now or datetime.now(), retention_days=retention_days)
        result.update(removed_older_than_days=result["removed"], retention_days=retention_days,
                      crash_root=str(self.root / CRASHES))
        return result

    def _run(self, scope, now, *, preview=None, retention_days=None, cancelled=_never_cancel):
        self._validate_root(require_database=scope != "cli")
        with _maintenance_lock(self.root):
            previous = self.last_report()
            day = now.date().isoformat()
            if scope == "daily" and previous.get("daily_attempt") == day:
                return {"status": "already_run"}
            if cancelled():
                return {"status": "cancelled"}
            result = {
                "scope": scope, "status": "started", "at": now.astimezone().isoformat(timespec="seconds"),
                "journal": f"maintenance_{now:%Y%m%d_%H%M%S}_{uuid.uuid4().hex}.json",
                "last_success": previous.get("last_success"),
                "daily_attempt": day if scope == "daily" else previous.get("daily_attempt"),
                "processed": 0, "invalid": 0, "removed": 0, "bytes": 0, "skipped": 0, "errors": [],
                "remaining": 0, "summary_path": "", "index_warnings": {},
            }
            # No mutations without a durable start record. A failed daily run
            # stays visible and cannot start again on another workstation today.
            self._report(result)
            try:
                fresh = self._scan(now.timestamp(), scope, retention_days=retention_days, cancelled=cancelled)
                if fresh.errors or fresh.truncated:
                    result["errors"].extend(fresh.errors or ["Инспекция не завершена"])
                else:
                    self._apply(preview or fresh, fresh, result, now, cancelled)
            except Exception as exc:
                result["errors"].append(str(exc))
            if cancelled():
                result["status"] = "cancelled"
            elif result["errors"]:
                result["status"] = "failed"
            else:
                result["status"] = "finished"
                if scope != "cli":
                    result["last_success"] = result["at"]
            result["error_count"] = len(result["errors"])
            result["errors"] = [str(error)[:512] for error in result["errors"][:30]]
            result["index_warnings"] = {month: warning[:512] for month, warning in
                                        list(result["index_warnings"].items())[:30]}
            result["report_written"] = True
            try:
                self._report(result)
            except (OSError, ValueError) as exc:
                result["report_written"] = False
                result["status"] = "failed"
                result["last_success"] = previous.get("last_success")
                result["errors"].append(f"Не удалось записать итоговый отчёт: {exc}")
                result["error_count"] += 1
            return result

    def _apply(self, preview, fresh, result, now, cancelled):
        from rem_card.services.crash_report_processor import expired_index_warnings, process_locked

        approved = set(preview.incoming).intersection(fresh.incoming)
        result["skipped"] = len(preview.incoming) - len(approved)
        defer_summaries = len(approved) != len(fresh.incoming)
        if approved and not cancelled():
            inputs = {Path(i.relative_path).name: _expected(i) for i in approved}
            counts = process_locked(self.root, now=now, allowed=inputs, cancelled=cancelled)
            result["processed"] = counts["processed"]
            result["invalid"] = counts["invalid"]
            result["skipped"] += counts["skipped"]
            result["errors"].extend(counts["errors"])
            result["summary_path"] = counts["summary_path"]
            result["index_warnings"] = counts["index_warnings"]
            # A damaged index has a known month. Other failures may concern
            # any month, so keep all summaries until the next complete run.
            defer_summaries |= len(counts["errors"]) > counts["blocked_inputs"]
        elif not cancelled() and any(
            item.relative_path.startswith((f"{CRASHES}/summaries/", f"{CRASHES}/processed/"))
            for item in fresh.candidates
        ):
            summaries = self.root / CRASHES / "summaries"
            if summaries.exists() and _plain(summaries):
                result["index_warnings"] = expired_index_warnings(summaries)
        protected = tuple(
            prefix for month in result["index_warnings"]
            for prefix in (f"{CRASHES}/summaries/crash-summary_{month}.",
                           f"{CRASHES}/processed/{month[:4]}/{month[4:]}/")
        )
        # Never expire an archive or index needed by an interrupted batch.
        pending_ids = {Path(item.relative_path).name.split(".", 1)[0][-32:] for item in fresh.incoming}
        allowed = set(fresh.candidates)
        attempts = 0
        for index, item in enumerate(preview.candidates):
            if cancelled():
                result["remaining"] = len(preview.candidates) - index
                break
            path = self.root / item.relative_path
            if (item not in allowed or item.relative_path.startswith(protected)
                    or (defer_summaries and item.relative_path.startswith(f"{CRASHES}/summaries/"))
                    or (item.relative_path.startswith(f"{CRASHES}/processed/") and path.stem in pending_ids)):
                result["skipped"] += 1
                continue
            allowed.remove(item)
            if attempts >= MAX_DELETE:
                result["remaining"] = len(preview.candidates) - index
                break
            attempts += 1
            try:
                if (item.relative_path.startswith(f"{CRASHES}/summaries/") and path.suffix == ".json"
                        and path.with_suffix(".md").exists()):
                    result["skipped"] += 1
                    continue
                if not _plain(path) or not _delete_exclusive(path, item):
                    result["skipped"] += 1
                    continue
                result["removed"] += 1
                result["bytes"] += item.size
            except OSError as exc:
                result["skipped"] += 1
                result["errors"].append(f"{item.relative_path}: {exc}")
